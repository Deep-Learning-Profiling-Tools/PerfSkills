"""Compare statically reachable device functions on an explicit binary comparison."""

from collections import defaultdict, deque
from pathlib import Path
import re
import subprocess

from experiment_support import load, sha256, write
from kernel_identity import same_target, simple_base
from skill_binding import digest
from sass_listing import _FUNCTION, parse_block


def observed_launch(plan, run, state, image):
    """Return the first observed shape only when both artifacts name this image."""
    from edit_direction import activity_profiles

    snapshot = image["snapshot"]
    resources = load(run / "compiler" / (snapshot + ".json"), {})
    if image["binary_sha256"] != resources.get("binary_sha256"):
        return None
    for profile in activity_profiles(plan, run, state, snapshot):
        for row in profile.get("hotspots", []):
            launch = (row.get("metrics") or {}).get("first_launch") or {}
            if (row.get("kind") == "gpu-kernel" and launch.get("grid") and launch.get("block")
                    and same_target(resources, image["symbol"], row.get("name"))):
                return {**launch, "scope": (profile.get("scope") or {}).get("policy")}
    return None


_HEADER = re.compile(r"^\.section\s+\.rela?\.text\.(\S+)\s+RELA?\b")
_ENTRY = re.compile(r"^(0x[0-9a-fA-F]+)\s+(\S+)\s+R_CUDA_\S+(?:\s+(0x\w+))?\s*$")


def _relocations(text):
    """A relocation alone doesn't identify a call. Match it to an instruction below."""
    edges = defaultdict(lambda: defaultdict(set))
    seen, duplicate = set(), set()
    caller = None
    for line in text.splitlines():
        if line.startswith(".section"):
            match = _HEADER.match(line)
            caller = match[1] if match else None
            if caller in seen:
                duplicate.add(caller)
            if caller:
                seen.add(caller)
        elif caller and (entry := _ENTRY.match(line)) and entry[3] in {None, "0x0"}:
            edges[caller][int(entry[1], 16)].add(entry[2])
    return {name: sites for name, sites in edges.items() if name not in duplicate}


def _paths(symbol, rows, edges, bodies):
    """Walk only observed static CALL sites. Cycles and indirect calls cannot expand forever."""
    pending = deque([(symbol, rows, [])])
    visited, nodes, unresolved = set(), {}, 0
    while pending:
        name, instructions, path = pending.popleft()
        if name in visited:
            continue
        visited.add(name)
        children = []
        for op in instructions:
            if op["opcode"] != "CALL":
                continue
            values = edges.get(name, {}).get(int(op["pc"], 16), set())
            if len(values) != 1:
                unresolved += 1
                continue
            child, = values
            children.append(child)
            if child not in bodies:
                unresolved += 1
            else:
                pending.append((child, bodies[child], path + [child]))
        if name != symbol:
            nodes[name] = {"sites": len(instructions), "via": path,
                           "listing": digest([[op["text"] for op in instructions], children])}
    return {"nodes": nodes, "unresolved": unresolved}


def _graph(plan, run, state, image, rows):
    from assembly_evidence import _binary, _command, _tool
    if not any(op["opcode"] == "CALL" for op in rows):
        return {"nodes": {}, "unresolved": 0}
    if image.get("byte_identity") == "snapshot-jit-cache-name-match":
        raise ValueError("JIT image not bound to the running module")
    binary, _ = _binary(plan, run, state, image["snapshot"])
    if sha256(binary) != image["binary_sha256"]:
        raise ValueError("image changed before device call comparison")
    cache = Path(image["artifact"]).with_suffix(".calls-v2.json")
    saved = load(cache)
    if saved:
        return saved
    tool = str(_tool(plan))
    args = ["--gpu-architecture", image["arch"], str(binary)]
    edges = _relocations(_command([tool, "--dump-elf", *args]))
    root = image["symbol"]
    # Only disassemble potential destinations, then reject data references
    # and return addresses by checking the PC and opcode in the calling body.
    possible, pending = set(), [root]
    while pending:
        name = pending.pop()
        for refs in edges.get(name, {}).values():
            for ref in refs:
                if ref != root and ref not in possible and re.fullmatch(r"[\w.$]+", ref):
                    possible.add(ref)
                    pending.append(ref)
    bodies = {}
    if possible:
        # cuobjdump reprocesses the image for each --function. Batch a small
        # image once, keep only the call frontier and never send the dump.
        selection = [] if binary.stat().st_size <= 8 * 1024**2 else [
            "--function", ",".join(sorted(possible))]
        output = _command([tool, "--dump-sass", *selection, *args])
        blocks = _FUNCTION.split(output)
        duplicate = set()
        for name, block in zip(blocks[1::2], blocks[2::2]):
            if name not in possible:
                continue
            if name in bodies:
                duplicate.add(name)
            entries = parse_block(block)
            if entries:
                bodies[name] = entries
        for name in duplicate:
            bodies.pop(name)
    result = _paths(root, rows, edges, bodies)
    if sha256(binary) != image["binary_sha256"]:
        raise ValueError("image changed during device call comparison")
    write(cache, result)
    return result


def compare_calls(plan, run, state, parent, current, rows):
    """Keep static comparisons separate from launch identity, timing and claim audits."""
    try:
        before = _graph(plan, run, state, parent, parent["instructions"])
        after = _graph(plan, run, state, current, rows)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "unavailable", "reason": str(exc)[:120]}
    old, new = before["nodes"], after["nodes"]
    common = old.keys() & new.keys()
    changed = [name for name in common if old[name]["listing"] != new[name]["listing"]]
    changed.sort(key=lambda name: (-abs(new[name]["sites"] - old[name]["sites"]), name))
    inventory = load(run / "compiler" / (current["snapshot"] + ".json"), {})
    aliases = {row.get("symbol"): simple_base(row.get("name")) for row in inventory.get("all_kernels", [])
               if inventory.get("binary_sha256") == current["binary_sha256"]}
    return {"basis": "static-CALL-PC-and-relocation", "matched": len(common),
            "unresolved_sites": [before["unresolved"], after["unresolved"]],
            "changed": len(changed), "added": len(new.keys()-old.keys()), "removed": len(old.keys()-new.keys()),
            "examples": [{"path": [(aliases.get(sym) or sym)[:64] for sym in new[name]["via"][-4:]],
                          "sites_before_after": [old[name]["sites"], new[name]["sites"]]}
                         for name in changed[:2]]}
