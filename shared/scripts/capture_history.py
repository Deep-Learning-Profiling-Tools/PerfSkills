"""Keep complementary normalized captures for each measured snapshot outside profiler scratch.

The batch fingerprint identifies the measured inputs. The live snapshot is validated by
the caller before reuse for a verdict. Inspection can always read historical evidence.
"""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from experiment_support import REPO, load, sha256, write
from evidence_scope import roi_scope


def folder(run, candidate):
    return run / "candidates" / candidate / "observations"


def fingerprint(run, entry):
    path = run / "batches" / entry["id"] / "campaign-result.json"
    return (load(path, {}) or {}).get("fingerprint_after")


def preserve(run, candidate, capsule, identity):
    if (not identity or capsule.get("status") not in {"complete", "partial"} or capsule.get("cache") == "hit"
            or (capsule.get("ncu") or {}).get("disposition") == "reused"):
        return
    directory = run / "candidates" / candidate / "profile"
    source = REPO / (capsule.get("profile_artifact") or directory / "profile.json")
    if not source.is_file():
        return
    contents = source.read_bytes()
    profile = json.loads(contents)
    baseline = candidate == "baseline" and profile.get("phase") == "baseline"
    if not baseline and (profile.get("phase") != "variant" or profile.get("variant") != candidate):
        return
    root = folder(run, candidate)
    root.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256(contents).hexdigest()
    artifact = root / (checksum + ".json")
    if not artifact.exists():
        with NamedTemporaryFile(dir=root, delete=False) as stream:
            stream.write(contents)
        Path(stream.name).replace(artifact)
    entry = {"fingerprint": identity, "sha256": checksum, "tool": (profile.get("tool") or {}).get("name"),
             "scope": profile.get("scope"), "complete": capsule["status"] == "complete",
             "needs": (capsule.get("acquisition") or {}).get("needs"), "snapshot": candidate}
    from skill_experience import observed
    entry["capabilities"] = sorted(observed(capsule))
    entry["binding"] = capsule.get("capture_binding")
    entry["provider"] = (capsule.get("acquisition") or {}).get("provider")
    entry["target"] = (capsule.get("ncu") or {}).get("kernel") or (capsule.get("target") or {}).get("name")
    entry["summary"] = {k: capsule[k] for k in ("surface", "target", "next", "launches", "copy_calls", "timeline",
                      "copy_bytes", "observed_capabilities") if k in capsule}
    write(root / "index" / f"{time.time_ns()}-{checksum[:12]}.json", entry)
    capsule["profile_artifact"] = str(artifact)


def records(run, candidate, identity=None):
    root = folder(run, candidate)
    for record in sorted((root / "index").glob("*.json"), reverse=True):
        entry = load(record, {})
        if entry.get("snapshot") != candidate or (identity and entry.get("fingerprint") != identity):
            continue
        checksum = entry["sha256"]
        if not entry.get("complete"):
            continue
        path = root / (checksum + ".json")
        if path.is_file() and sha256(path) == checksum:
            yield entry, path


def captures(run, candidate, identity=None):
    seen = set()
    for _, path in records(run, candidate, identity):
        if path not in seen:
            seen.add(path)
            yield load(path, {}), path


def _timing_signature(name):
    return "".join((name or "").replace("<unnamed>", "(anonymous namespace)").split())


def reuse(run, candidate, identity, binding_key, needs, provider, target, need_roi, *, timing_profile=None):
    """Reuse only observed facts on this measured binary, target and environment."""
    from kernel_evidence import compact_ncu
    from kernel_identity import same_target
    resources = load(run / "compiler" / (candidate+".json"), {})
    required = {"gpu-hotspot" if need == "gpu-kernel-time" else need for need in needs}
    timing_sha256 = sha256(timing_profile) if timing_profile else None
    for entry, path in records(run, candidate, identity):
        if (entry.get("binding") != binding_key or (provider and entry.get("provider") != provider)
                or not required.issubset(entry.get("capabilities") or [])):
            continue
        timing = required <= {"gpu-hotspot", "roi-attribution", "transfer", "launch-overhead", "sync"}
        profile = load(path, {})
        scope = profile.get("scope") or {}
        observed_target = entry.get("target")
        signature = _timing_signature(target)
        same_signature = timing_sha256 and (signature == _timing_signature(observed_target) or
                            hashlib.sha256(signature.encode()).hexdigest() == scope.get("timing_target_sha256"))
        if (timing and need_roi and not roi_scope(entry.get("scope"))) or (
                not timing and (not target or not (same_signature or same_target(resources, target, observed_target)))):
            continue
        if timing_sha256:
            if scope.get("timing_profile_sha256") != timing_sha256:
                continue
            if any(row.get("amdahl_ceiling") is None and 0 < (row.get("pct_of_wall") or 0) < 100
                   for row in profile.get("hotspots", []) if (row.get("metrics") or {}).get("ncu")):
                continue
        return entry["summary"] | {"id": candidate, "status": "complete", "cache": "hit",
                "profile_artifact": str(path), "scope": profile.get("scope"), "ncu": compact_ncu(profile),
                "acquisition": {"provider": entry["provider"], "needs": needs, "reason": "snapshot-evidence-reused"}}


def has_activity(profile, need_roi):
    return ((profile.get("totals") or {}).get("gpu_busy_s") is not None and
            (not need_roi or roi_scope(profile.get("scope"))) and
            not (profile.get("kernel_diagnostics") or {}).get("kernels"))


def measures_kernel(profile, target, need_roi):
    if (not target or (profile.get("tool") or {}).get("name") not in
            {"cupti-activity", "nsight-systems", "NVIDIA Nsight Systems"}
            or (need_roi and not roi_scope(profile.get("scope")))):
        return False
    symbol = _timing_signature(target)
    return sum(_timing_signature(row.get("name")) == symbol
               and 0 < (row.get("pct_of_wall") or 0) <= 100 and (row.get("self_time_s") or 0) > 0
               for row in profile.get("hotspots", [])) == 1


def timing_capture(run, candidate, entry, need_roi, binding_key=None, *, target=None):
    identity = fingerprint(run, entry) if entry else None
    fallback = None
    if identity:
        for item, path in records(run, candidate, identity):
            if binding_key and binding_key != item.get("binding"):
                continue
            profile = load(path, {})
            if target is None:
                if has_activity(profile, need_roi):
                    return profile, path
                continue
            if profile.get("variant") != candidate or profile.get("phase") != "variant":
                continue
            if measures_kernel(profile, target, need_roi):
                return profile, path
            first = (profile.get("hotspots") or [{}])[0].get("name")
            if fallback is None and measures_kernel(profile, first, need_roi):
                fallback = profile, path
    return fallback

def known_capabilities(run, state, snapshot):
    from skill_experience import observed
    meta = (state.get("candidates") or {}).get(snapshot) or {}
    current = meta.get("profile") or (state.get("baseline_evidence") if snapshot == "baseline" else {}) or {}
    known = observed(current) if current.get("status") == "complete" else set()
    if snapshot == "baseline":
        known.update(observed({"ncu": (state.get("kernel_profiles") or {}).get("baseline") or {}}))
    identity = meta.get("measurement_fingerprint") or (state.get("contract_sha256") if snapshot == "baseline" else None)
    target = (current.get("ncu") or {}).get("kernel") or (current.get("target") or {}).get("name")
    if identity:
        from kernel_identity import same_target
        resources = load(run / "compiler" / (snapshot+".json"), {})
        for index in (folder(run, snapshot) / "index").glob("*.json"):
            view = load(index, {})
            if view.get("complete") and view.get("fingerprint") == identity and target and same_target(resources,target,view.get("target")):
                known.update(view.get("capabilities") or [])
    return known


def _identity(state, snapshot):
    if snapshot == "baseline":
        return state.get("contract_sha256")
    return (state.get("candidates", {}).get(snapshot) or {}).get("measurement_fingerprint")


def record_collection_failure(state, snapshot, capsule):
    """Keep a collector failure tied to the measured snapshot and mode."""
    if (mode := capsule.get("failed_collection_mode")) and (identity := _identity(state, snapshot)):
        state.setdefault("collection_failures", {})[snapshot] = {
            "fingerprint": identity, "tool": mode, "reason": capsule["reason"]}


def collection_failure(state, snapshot, tool):
    failure = (state.get("collection_failures") or {}).get(snapshot) or {}
    if failure.get("tool") == tool and failure.get("fingerprint") == _identity(state, snapshot):
        return failure["reason"]
    return None


