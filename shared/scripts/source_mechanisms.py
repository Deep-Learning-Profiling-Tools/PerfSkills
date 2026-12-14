"""Summarize what a source change removes rather than how short it becomes."""

from pathlib import Path
import re

from source_definition import _CALL, _CONTROL, _definitions, _structure, workspace_for


_ARRAY = re.compile(r"^\s*(?:[A-Za-z_]\w*\s+)+([A-Za-z_]\w*)\s*\[\s*([1-9]\d*)\s*\]\s*;", re.M)


def _features(path, function):
    definitions = list(_definitions(path, function))
    if len(definitions) != 1:
        raise ValueError("source comparison requires one unambiguous function definition")
    _, source, masked, start, opening, end = definitions[0]
    body = masked[opening + 1:end]
    features = _structure(masked[opening:end + 1])
    calls = ["".join(match[1].split()) for match in _CALL.finditer(body)]
    calls = [name for name in calls if name not in _CONTROL]
    arrays = {name: int(size) for name, size in _ARRAY.findall(body)}
    return features | {"call_sites": len(calls), "callees": sorted(set(calls)),
                       "literal_local_arrays": arrays, "line": source.count("\n", 0, start) + 1}


def compare(run, state, previous, current, file, function):
    if Path(file).is_absolute():
        raise ValueError("source comparison requires a snapshot-relative path")
    sides = []
    for snapshot in (previous, current):
        workspace = workspace_for(run, state, snapshot)
        path = (workspace / file).resolve()
        if not path.is_relative_to(workspace) or not path.is_file():
            raise ValueError("source file is unavailable within the named snapshot")
        sides.append(_features(path, function))
    before, after = sides
    old = before["literal_local_arrays"]
    new = after["literal_local_arrays"]
    retired = {name: count for name, count in old.items() if name not in new}
    dropped = sorted(set(before["callees"]) - set(after["callees"]))
    checks = []
    if retired or dropped:
        checks.append("producer-consumer-order")
    if before["branches"] != after["branches"]:
        checks.append("branch-and-fallback-paths")
    if before["loop_nesting"] > 1 or after["loop_nesting"] > 1:
        checks.append("loop-carried-dependences")
    return {"file": file, "function": function, "parent": previous, "snapshot": current,
            "before": before, "after": after, "removed_literal_arrays": retired,
            "removed_callee_names": dropped, "review": checks,
            "basis": "source-structure-only"}
