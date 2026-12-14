"""Use an ancestor's hotspot to locate a changed kernel in a current JIT build."""

from experiment_support import REPO, candidate_dir, load
from region_leverage import measured_targets
from source_definition import workspace_for
from source_inspect import index_path


def changed_target(plan, run, state, snapshot, workspace):
    """Return a current changed-source handle and a historical identity anchor."""
    candidates = state.get("candidates") or {}
    meta = candidates.get(snapshot) or {}
    result = meta.get("result") or {}
    fingerprint = meta.get("measurement_fingerprint")
    if not fingerprint or not (result.get("correctness") or {}).get("passed"):
        return {}, None
    changes = load(candidate_dir(run, snapshot) / "source-changes.json", {})
    if (changes.get("status") != "complete" or changes.get("candidate") != snapshot
            or changes.get("parent") != meta.get("parent") or changes.get("measurement_fingerprint") != fingerprint):
        return {}, None
    changed = {row["file"] for row in changes.get("files") or []}
    if not changed:
        return {}, None
    index = load(index_path(run, snapshot), {})
    if index.get("basis") != "changed-source-only-no-execution-evidence":
        return {}, None
    ancestor = meta.get("parent")
    for _ in range(4):
        if not ancestor:
            break
        measured = measured_targets(plan, run, state, ancestor)
        if not measured:
            ancestor = (candidates.get(ancestor) or {}).get("parent")
            continue
        handle = max(measured, key=lambda key: measured[key]["share"])
        targets = load(index_path(run, ancestor), {}).get("targets") or []
        old = next((row for row in targets if row["id"] == handle), {})
        origin = workspace_for(run, state, ancestor)
        old_path = (REPO / (old.get("source") or {}).get("path", "")).resolve()
        if not old.get("symbol") or old_path.suffix != ".okl" or not old_path.is_relative_to(origin):
            break
        relative = old_path.relative_to(origin).as_posix()
        if relative not in changed:
            break
        path = (workspace / relative).resolve()
        if not path.is_relative_to(workspace) or not path.is_file():
            break
        current = next((row for row in index.get("targets") or []
                        if (REPO / (row.get("source") or {}).get("path", "")).resolve() == path), {})
        if current.get("id"):
            return old | {"id": current["id"], "source": current["source"]}, ancestor
        break
    return {}, None
