"""Find cross-iteration vector reuse from a measured axpy and local host calls."""

import re
from pathlib import Path

from experiment_support import REPO, load
from source_definition import _CALL, _closing, _definitions, document
from source_work import _loops


_NAME = r"[A-Za-z_]\w*"
_AXPY = re.compile(rf"\b({_NAME})\.axpy\s*\(([^;(){{}}]{{1,240}})\)")


def _arguments(call):
    args = [x.strip() for x in call[2].split(",")]
    return args if len(args) == 5 else []


def _axpy_contract(workspace, target):
    source = (REPO / (target.get("source") or {}).get("path", "")).resolve()
    if (not source.is_relative_to(workspace) or source.suffix != ".okl" or not source.is_file()
            or source.stat().st_size > 2 ** 16):
        return False
    _, code = document(source)
    entry = re.search(r"@kernel\s+void\s+axpy\s*\(", code)
    end = _closing(code, entry.end() - 1, "(", ")") if entry else None
    if end is None:
        return False
    args = re.findall(rf"\b({_NAME})\s*(?:,|$)", code[entry.end():end])
    if len(args) != 5:
        return False
    _, a, x, b, y = args
    access = rf"\[\s*({_NAME})\s*\]"
    site = rf"\b{y}\s*{access}\s*=\s*{a}\s*\*\s*{x}\[\s*\1\s*\]"
    return bool(re.search(site + rf"\s*\+\s*{b}\s*\*\s*{y}\[\s*\1\s*\]\s*;", code[end:]))


def same_vector_in_loop(workspace, path, parsed):
    """Link a loop write to a later helper that reads the same member vector."""
    _, code = parsed
    for start, end, _, _ in _loops(code):
        first = _AXPY.search(code, start, end)
        args = _arguments(first) if first else []
        if not args or not re.fullmatch(_NAME, args[4]):
            continue
        for call in _CALL.finditer(code, first.end(), end):
            name = call[1]
            if not re.fullmatch(_NAME, name):
                continue
            definitions = list(_definitions(path, name, parsed))
            if len(definitions) != 1:
                continue
            _, _, _, signature, opening, close = definitions[0]
            if re.search(rf"\b{args[4]}\b", code[signature:opening]):
                continue
            for later in _AXPY.finditer(code, opening, close):
                other = _arguments(later)
                if (other and later[1] == first[1] and other[0] == args[0] and other[2] == args[4]
                        and len({args[2], args[4], other[4]}) == 3):
                    return {"buffer": args[4], "file": str(path.relative_to(workspace)),
                            "update_line": code.count("\n", 0, first.start()) + 1,
                            "later_read_line": code.count("\n", 0, later.start()) + 1}
    return {}


def measured_reuse(run, workspace, targets, timing):
    """Price a lexical reuse opportunity on the same snapshot's ROI."""
    row = next((t for t in targets if t.get("symbol") == "axpy" and t.get("id") in timing), {})
    observed = timing.get(row.get("id"), {})
    if ((observed.get("share") or 0) < .15 or (observed.get("calls") or 0) < 2
            or not _axpy_contract(workspace, row)):
        return {}
    inventory = load(run / "startup-provenance.json", {}).get("source_inventory") or []
    files = [entry for entry in inventory if Path(entry["path"]).suffix in {".c", ".cc", ".cpp", ".cxx"}]
    if sum(entry["bytes"] for entry in files) > 2 ** 21:
        return {}
    for entry in files:
        path = (workspace / entry["path"]).resolve()
        if not path.is_relative_to(workspace) or not path.is_file() or path.stat().st_size > 2 ** 18:
            continue
        parsed = document(path)
        if len(_AXPY.findall(parsed[1])) < 2:
            continue
        if result := same_vector_in_loop(workspace, path, parsed):
            return result | {"target": row["id"], "roi_ms": round(1000 * observed["seconds"], 2)}
    return {}
