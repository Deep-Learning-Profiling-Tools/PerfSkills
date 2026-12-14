"""Derive and check a restricted CUDA launch-size relation."""

import re

from assembly_evidence import inspect as inspect_binary
from experiment_support import load, write
from integer_expression import ceiling_input, parse
from source_definition import _definitions, workspace_for


_ID = r"[A-Za-z_]\w*"
_VAR = re.compile(_ID)


def _source(run, state, snapshot, file, function):
    workspace = workspace_for(run, state, snapshot)
    path = (workspace / file).resolve()
    if not path.is_relative_to(workspace) or not path.is_file():
        raise ValueError("discovery needs a source file inside the selected snapshot")
    rows = list(_definitions(path, function))
    if len(rows) != 1:
        raise ValueError("discovery needs one unambiguous source definition")
    _, text, masked, start, opening, end = rows[0]
    return masked[opening + 1:end], {"file": file, "line": text.count("\n", 0, start) + 1}


def _single(pattern, text):
    values = re.findall(pattern, text)
    if len(values) != 1:
        raise ValueError("source expression did not resolve to one supported definition")
    return values[0]


def _layout(body):
    # Extract an immutable block width and a positively guarded one-dimensional
    # grid. The expression must represent ceil_div(n, block).
    shape = rf"\b({_ID})\.x\s*=\s*({_ID})\s*;\s*\1\.y\s*=\s*1\s*;\s*\1\.z\s*=\s*1\s*;"
    shapes = re.findall(shape, body)
    if len(shapes) != 2:
        raise ValueError("expected one block and one guarded one-dimensional grid")
    (block, width), (grid, count) = shapes
    if block == grid:
        raise ValueError("grid and block arguments could not be separated")
    amount = int(_single(rf"\bconst\s+(?:unsigned\s+)?(?:int|long|size_t|uint\d+_t)\s+{width}\s*=\s*([1-9]\d*)\s*;", body))
    if len(re.findall(rf"\b{width}\s*(?:[+*/%\-]?=(?!=)|\+\+|--)", body)) != 1 or amount > 1024:
        raise ValueError("unsupported block-width definition")
    guard = _single(rf"if\s*\(\s*{count}\s*<=\s*({_ID}|\d+)\s*\)\s*{{\s*{grid}\.x\s*=\s*{count}\s*;", body)
    limit = int(guard if guard.isdecimal() else _single(
        rf"\bconst\s+(?:unsigned\s+)?(?:int|long|size_t|uint\d+_t)\s+{guard}\s*=\s*([1-9]\d*)\s*;", body))
    expression = _single(rf"\b{count}\s*=(?!=)\s*([^;]+);", body)
    value = ceiling_input(parse(expression), width)
    if not value or limit <= 0:
        raise ValueError("no supported guarded ceiling-division expression")
    for variable in (count, value, guard):
        if _VAR.fullmatch(variable):
            writes = re.findall(rf"\b{variable}\s*(?:[+*/%\-]?=(?!=)|\+\+|--)", body)
            if len(writes) != (0 if variable == value else 1):
                raise ValueError("layout inputs are modified on the inspected path")
    return {"width": amount, "input": value, "grid_limit": limit,
            "expression": f"ceil({value} / {amount})"}


def predict(parent, candidate, observed):
    if not 0 < observed <= parent["grid_limit"]:
        raise ValueError("parent grid is outside its one-dimensional branch")
    n0 = (observed - 1) * parent["width"] + 1
    n1 = observed * parent["width"]
    if n1 > (1 << 31) - max(parent["width"], candidate["width"]):
        raise ValueError("prediction exceeds the supported integer range")
    first = (n0 + candidate["width"] - 1) // candidate["width"]
    last = (n1 + candidate["width"] - 1) // candidate["width"]
    if last > candidate["grid_limit"]:
        raise ValueError("prediction crosses the candidate grid branch")
    return {"same_input_range": [n0, n1], "candidate_grid_x": [first, last]}


def discover(plan, run, state, snapshot, spec):
    if (set(spec) - {"kind", "against", "kernel", "arch", "file", "function"}
            or not all(isinstance(spec.get(k), str) and spec[k] for k in ("against", "kernel", "file", "function"))
            or not _VAR.fullmatch(spec["function"])):
        raise ValueError("launch discovery requires against, kernel, file, and one source function")
    report = inspect_binary(plan, run, snapshot, spec["kernel"], spec.get("arch"), spec["against"])
    if report.get("status") != "complete":
        return {"status": "unresolved", "reason": report.get("reason")}
    return _verify(run, state, report, spec["file"], spec["function"])


def _verify(run, state, report, file, function):
    compare = report.get("comparison") or {}
    launches = compare.get("first_launch") or {}
    if not launches.get("parent") or not launches.get("candidate"):
        return {"status": "unresolved", "reason": "same-image observed launches are required"}
    against, snapshot = compare["against"], report["snapshot"]
    previous, previous_source = _source(run, state, against, file, function)
    current, current_source = _source(run, state, snapshot, file, function)
    previous_layout, current_layout = _layout(previous), _layout(current)
    if previous_layout["input"] != current_layout["input"] or previous_layout["width"] == current_layout["width"]:
        raise ValueError("expected a changed width over the same named input")
    a, b = launches["parent"], launches["candidate"]
    for launch, shape in ((a, previous_layout), (b, current_layout)):
        if launch.get("block") != [shape["width"], 1, 1] or launch.get("grid", [])[1:] != [1, 1]:
            raise ValueError("observed launch does not match the restricted source layout")
    if any(a.get(field) != b.get(field) for field in ("basis", "scope")):
        raise ValueError("captured launch scopes differ")
    prediction = predict(previous_layout, current_layout, a["grid"][0])
    low, high = prediction["candidate_grid_x"]
    return {"status": "complete", "snapshot": snapshot, "against": against,
            "basis": "restricted-source-guard-and-matched-binary-launch",
            "parent": previous_layout | previous_source, "candidate": current_layout | current_source,
            "prediction": prediction, "observed_grid_x": b["grid"][0],
            "consistent_under_same_input": low <= b["grid"][0] <= high,
            "same_entry_sass": compare.get("same_instruction_listing"),
            "binary_evidence": report["artifact"], "limit": "first launch under equal positive input"}


def record_discovery(run, state, report):
    """Try changed functions from the measured patch after an existing assembly comparison."""
    comparison = report.get("comparison") or {}
    first = comparison.get("first_launch") or {}
    if (comparison.get("against_symbol") != report.get("symbol") or first.get("same_geometry")
            or not first.get("parent") or not first.get("candidate")):
        return
    snapshot = report["snapshot"]
    meta = (state.get("candidates") or {}).get(snapshot) or {}
    changes = load(run / "candidates" / snapshot / "source-changes.json", {})
    if (changes.get("status") != "complete" or changes.get("parent") != comparison.get("against")
            or not meta.get("measurement_fingerprint")
            or meta["measurement_fingerprint"] != changes.get("measurement_fingerprint")):
        return
    sites = [(row["file"], function) for row in changes.get("files", []) if "file" in row
             for function in sorted(set(row.get("functions_parent") or []) &
                                    set(row.get("functions_candidate") or [])) if _VAR.fullmatch(function)]
    if not 1 <= len(sites) <= 8:
        return
    witnesses = []
    for file, function in sites:
        try:
            found = _verify(run, state, report, file, function)
        except (OSError, ValueError):
            continue
        if found["status"] == "complete":
            witnesses.append(found)
    if len(witnesses) != 1:
        return
    from evidence_acquisition import validate_snapshot

    try:
        for name in (comparison["against"], snapshot):
            validate_snapshot(run, state, name)
    except ValueError:
        return
    write(run / "assembly" / (f"launch-{snapshot}-{report['binary_sha256'][:12]}.json"), witnesses[0])
