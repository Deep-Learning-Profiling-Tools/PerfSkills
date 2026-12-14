"""Inspect one named CUDA symbol and audit static predictions without launching it."""

from collections import Counter
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from compiler_evidence import parse_resources
from device_images import legacy_launcher_digest, occa_images, paths
from experiment_support import load, sha256, write
from assembly_calls import compare_calls, observed_launch
from kernel_identity import matching
from skill_binding import digest
from source_definition import workspace_for
from source_symbols import static_link
from sass_listing import decode_listing

_CLAIM = re.compile(r"([A-Z][A-Z0-9]{0,15}):(decrease|increase|same)")


def _binary(plan, run, state, snapshot):
    workspace = workspace_for(run, state, snapshot)
    images = paths(plan, run, workspace, snapshot)
    record = load(run / "compiler" / (snapshot + ".json"), {})
    expected = record.get("binary_sha256")
    if expected and legacy_launcher_digest(plan, run, workspace, snapshot, record):
        expected = None
    if len(images) > 1 and expected:
        images = [path for path in images if sha256(path) == expected]
    if len(images) != 1:
        raise ValueError("no unique ELF under the named run; JIT or library code needs its matched device image")
    return images[0], expected


def _architecture(run, selected):
    if selected is None:
        gpu = load(run / "startup-provenance.json", {}).get("gpu_inventory") or {}
        capabilities = {row.rsplit(",", 1)[-1].strip().replace(".", "")
                        for row in (gpu.get("output") or "").splitlines()}
        selected = "sm_" + capabilities.pop() if len(capabilities) == 1 else None
    if not re.fullmatch(r"sm_\d{2,3}[af]?", selected or ""):
        raise ValueError("provide --arch sm_NN for the measured device")
    return selected


def _tool(plan):
    paths = (plan.get("profiling") or {}).get("tool_paths") or {}
    configured = paths.get("cuobjdump")
    nvcc = paths.get("nvcc") or os.environ.get("CUDACXX")
    sibling = Path(nvcc).with_name("cuobjdump") if nvcc else None
    name = configured or (str(sibling) if sibling and sibling.is_file() else shutil.which("cuobjdump"))
    if not name or not os.access(name, os.X_OK):
        raise ValueError("cuobjdump is unavailable")
    return Path(name).resolve()


def _command(argv, *, input_text=None):
    result = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise ValueError((result.stderr or "binary tool failed").strip()[:250])
    return result.stdout


def _select(resources, target):
    exact = {item["symbol"] for item in resources if item["symbol"] == target}
    if len(exact) == 1:
        return exact.pop()
    if resources and (demangler := shutil.which("c++filt")):
        names = _command([demangler], input_text="\n".join(static_link(r["symbol"])[0] for r in resources))
        for row, name in zip(resources, names.splitlines(), strict=True):
            row["name"] = name if target.startswith("(anonymous namespace)::") else name.removeprefix("(anonymous namespace)::")
    matches, _ = matching({"all_kernels": resources}, target)
    symbols = {item["symbol"] for item in matches}
    if len(symbols) != 1:
        raise ValueError("target symbol absent or ambiguous in the selected architecture")
    return symbols.pop()


def _read(plan, run, state, snapshot, target, arch):
    jit = []
    if target.startswith("_occa_"):
        from edit_direction import activity_profiles
        observed = any(row.get("kind") == "gpu-kernel" and row.get("name") == target
                       for profile in activity_profiles(plan, run, state, snapshot)
                       for row in profile.get("hotspots", []))
        if observed:
            jit = occa_images(plan, run, workspace_for(run, state, snapshot), snapshot, target)
            if len(jit) > 1:
                raise ValueError("multiple OCCA CUDA cache images match the observed kernel name")
    binary, recorded = (jit[0], None) if jit else _binary(plan, run, state, snapshot)
    checksum = sha256(binary)
    if recorded and recorded != checksum:
        raise ValueError("snapshot ELF differs from its recorded compiler evidence")
    tool = _tool(plan)
    tool_stat = tool.stat()
    key = digest([1, checksum, arch, target, str(tool), tool_stat.st_mtime_ns, tool_stat.st_size])
    artifact = run / "assembly" / (key[:24] + ".json")
    document = load(artifact)
    if not document:
        args = ["--gpu-architecture", arch, str(binary)]
        resources = parse_resources(_command([str(tool), "--dump-resource-usage", *args]))
        symbol = _select(resources, target)
        listing = _command([str(tool), "--dump-sass", "--function", symbol, *args])
        instructions = decode_listing(listing, symbol)
        if sha256(binary) != checksum:
            raise ValueError("ELF changed during inspection")
        selected = [row for row in resources if row["symbol"] == symbol]
        document = {"symbol": symbol, "arch": arch, "binary_sha256": checksum,
                    "resources": {k: v for k, v in selected[0].items()
                                  if k not in {"name", "symbol"}} if len(selected) == 1 else None,
                    "opcode_counts": dict(Counter(row["opcode"] for row in instructions)),
                    "instructions": instructions,
                    "listing_sha256": digest([row["text"] for row in instructions])}
        write(artifact, document)
    identity = "recorded-compiler-hash" if recorded else "current-snapshot-elf"
    if jit:
        identity = "snapshot-jit-cache-name-match"
    return document | {"snapshot": snapshot, "artifact": str(artifact), "byte_identity": identity}


def inspect(plan, run, snapshot, target, arch=None, against=None, claim=None, offset=0, limit=0,
            against_target=None, opcode_filter=None):
    if ((plan.get("profiling") or {}).get("skill_runtime") or {}).get("binary_audit") is False:
        raise ValueError("binary audit is disabled for this plan")
    if not target or len(target) > 1024:
        raise ValueError("assembly inspection requires one exact or unambiguous kernel name")
    if claim and (not against or not _CLAIM.fullmatch(claim)):
        raise ValueError("--claim requires --against and OPCODE:decrease|increase|same")
    if not 0 <= limit <= 8 or (opcode_filter and (not limit or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", opcode_filter))):
        raise ValueError("request 0–8 instructions and use an opcode root only with a positive page size")
    snapshot = snapshot or "baseline"
    observed_at_start_ns = time.time_ns()
    state = load(run / "experiment-state.json", {})
    try:
        arch = _architecture(run, arch)
        current = _read(plan, run, state, snapshot, target, arch)
        parent = _read(plan, run, state, against, against_target or target, arch) if against else None
        if claim and any(image["byte_identity"] == "snapshot-jit-cache-name-match" for image in (current, parent)):
            raise ValueError("a JIT cache name match does not establish the loaded module for a claim audit")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"status": "unavailable", "snapshot": snapshot, "reason": str(exc)[:280]}
    rows = current.pop("instructions")
    counts = current.pop("opcode_counts")
    result = current | {"status": "complete", "basis": "static-sass", "instruction_sites": len(rows),
                        "top_opcodes": Counter(counts).most_common(6)}
    if limit:
        selected = rows if not opcode_filter else [row for row in rows if row["opcode"] == opcode_filter]
        end = min(len(selected), offset + limit)
        result.update(page=selected[offset:end], next_offset=end if end < len(selected) else None)
    if parent:
        result["comparison"] = {"against": against, "artifact": parent["artifact"],
                                "against_symbol": parent["symbol"],
                                "same_instruction_listing": parent["listing_sha256"] == current["listing_sha256"]}
        if counts.get("CALL") or parent["opcode_counts"].get("CALL"):
            result["comparison"]["scope"] = "entry-only"
            if not claim:
                result["comparison"]["device_calls"] = compare_calls(plan, run, state, parent, current, rows)
        before, after = (observed_launch(plan, run, state, image) for image in (parent, current))
        if before or after:
            comparable = before and after and all(before.get(k) == after.get(k) for k in ("basis", "scope"))
            result["comparison"]["first_launch"] = {
                "parent": before, "candidate": after,
                "same_geometry": all(before[k] == after[k] for k in ("grid", "block")) if comparable else None,
            }
        if claim:
            op, expected = claim.split(":")
            a, b = parent["opcode_counts"].get(op, 0), counts.get(op, 0)
            observed = "decrease" if b < a else "increase" if b > a else "same"
            result["comparison"]["claim"] = {"opcode": op, "expected": expected, "parent_sites": a,
                                              "candidate_sites": b, "supported": observed == expected}
            audit = {"snapshot": snapshot, "target": target, "against": against, "claim": claim,
                     "against_target": against_target, "arch": arch, "supported": observed == expected,
                     "started_ns": observed_at_start_ns,
                     "binary_sha256": current["binary_sha256"], "against_sha256": parent["binary_sha256"]}
            audit_id = digest(audit)[:20]
            write(run / "assembly" / ("audit-" + audit_id + ".json"), audit)
            result["audit_id"] = audit_id
            if not limit:
                result.pop("top_opcodes")
        if os.environ.get("PROFILEWEAVER_SHADOW_DISCOVERY") == "1" and not claim and not limit:
            from launch_discovery import record_discovery
            try:
                record_discovery(run, state, result)
            except (OSError, ValueError):
                # Sidecar output is independent of the requested assembly comparison.
                pass
    return result


def current_audit(plan, run, state, audit):
    """Reject saved claims when either inspected ELF no longer matches its bytes."""
    for snapshot, expected in ((audit["snapshot"], audit["binary_sha256"]),
                               (audit["against"], audit["against_sha256"])):
        binary, _ = _binary(plan, run, state, snapshot)
        if sha256(binary) != expected:
            return False
    return True
