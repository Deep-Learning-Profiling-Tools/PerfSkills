"""Read one verified lexical edge, with no profiling or generated source index."""

from functools import lru_cache
from pathlib import Path
import re

from experiment_support import REPO, load, source_files as fingerprinted
from source_definition import _definitions, _QUALIFIED, definition_page, document
from source_jit import select
from source_phase_links import calls
from source_scan import SOURCE_SUFFIXES, matching_backend, source_files


def _calls(row):
    return calls(row[2][row[4] + 1:row[5]])


def _anchors(run, doc, workspace):
    for item in doc.get("targets", []):
        path = (REPO / (item.get("source") or {}).get("path", "")).resolve()
        symbol = item.get("symbol")
        if symbol and path.is_relative_to(workspace) and path.is_file():
            yield item, path


def connected(run, doc, snapshot, target, group, offset, known):
    message = "unknown emitted target or connected symbol, inspect --section source for the target IDs"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", snapshot) or snapshot in {".", ".."}:
        raise ValueError(message)
    parts = target.split("/")
    explicit = len(parts) > 1 or group == "calls"
    if len(parts) > 6 or not all(re.fullmatch(_QUALIFIED, name) for name in parts[int(explicit):]):
        raise ValueError(message)
    base = (run / "baseline-source").resolve()
    workspace = base if snapshot == "baseline" else (run / "candidates" / snapshot / "source").resolve()
    if not workspace.is_dir() or not workspace.is_relative_to(run.resolve()):
        raise ValueError(message)
    plan = load(run / "experiment-plan.json", {})
    parse = lru_cache(maxsize=10)(document)
    anchors = list(_anchors(run, doc, workspace))
    if explicit and doc.get("basis") == "changed-source-only-no-execution-evidence":
        # The old ID establishes a starting name only. Recheck every edge
        # in the requested candidate, including the definition of that name.
        for item, path in _anchors(run, load(run / "source-targets.json", {}), base):
            local = (workspace / path.relative_to(base)).resolve()
            if local.is_relative_to(workspace) and local.is_file():
                anchors.append((item, local))
    if explicit:
        anchors = [(item, path) for item, path in anchors if item["id"] == parts[0]]
    if not anchors:
        raise ValueError(message)

    @lru_cache(maxsize=1)
    def files():
        patterns = (plan.get("source") or {}).get("fingerprint_globs", [])
        listed = fingerprinted(workspace, patterns) if patterns else source_files([workspace])
        sources = {p.resolve() for p in listed if p.suffix.lower() in SOURCE_SUFFIXES
                   and p.resolve().is_relative_to(workspace)}
        return matching_backend(sorted(sources), load(run / "profile.baseline.json", {}))

    def unique(symbol):
        matches = [row for f in files() for row in _definitions(f, symbol, parse(f))]
        if len(matches) > 1:
            raise ValueError(f"no unique definition of {symbol} in this snapshot")
        return matches[0] if matches else None

    request = None if explicit else unique(target)
    for item, path in anchors:
        symbol = item["symbol"]
        matches = list(_definitions(path, symbol, parse(path)))
        matches, _ = select(plan, run, workspace, snapshot, item.get("hotspot"), matches)
        if len(matches) != 1:
            continue
        row, relation = matches[0], "anchor"
        if explicit:
            for name in parts[1:]:
                if name.split("::")[-1] not in _calls(row) or not (row := unique(name)):
                    raise ValueError(message)
                symbol, relation = name, "callee"
        elif request and target.split("::")[-1] in _calls(row):
            row, relation, symbol = request, "callee", target
        elif request and symbol.split("::")[-1] in _calls(request):
            row, relation, symbol = request, "caller", target
        else:
            continue
        result = {"snapshot": snapshot, "basis": "static-lexical-source", "symbol": symbol,
                  "source_file": str(row[0].relative_to(workspace)), "relation": relation,
                  "connected_to": item["id"]}
        if group == "calls":
            listed = _calls(row)
            return result | {"calls": listed[offset:offset + 16],
                             "next_offset": offset + 16 if len(listed) > offset + 16 else None}
        page = definition_page(row, result, offset, known)
        page.pop("file", None)
        return page
    raise ValueError(message)
