"""Open one lexical definition in an active workload snapshot on demand."""

import hashlib
import re
from pathlib import Path

from brief_facts import token_counter
from experiment_support import REPO, load, source_files as fingerprint_files
from source_inspect import index_path
from source_scan import SOURCE_SUFFIXES, matching_backend, source_files

_IDENTIFIER = r"[A-Za-z_]\w*"
_QUALIFIED = rf"{_IDENTIFIER}(?:::{_IDENTIFIER})*"
_LITERALS = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""")
_CALL = re.compile(rf"\b((?:{_IDENTIFIER}\s*::\s*)*{_IDENTIFIER})\s*(?:<<<[^;\n]+?>>>\s*)?\(")
_CONTROL = {"if", "for", "while", "switch", "catch", "sizeof", "alignof", "decltype",
            "return", "static_cast", "reinterpret_cast", "const_cast", "dynamic_cast"}
_AFTER_SIGNATURE = re.compile(r"\s*(?:(?:const|override|final|noexcept)\b\s*)*([{};])")


def workspace_for(run, state, snapshot):
    meta = (state.get("candidates") or {}).get(snapshot) or {}
    if snapshot != "baseline" and not meta.get("workspace"):
        raise ValueError("unknown candidate: " + snapshot)
    path = Path(meta.get("workspace") or run / "baseline-source").resolve()
    if not path.is_dir() or not path.is_relative_to(run.resolve()):
        raise ValueError("requested workload snapshot is unavailable")
    return path


def _mask(match):
    return "".join("\n" if char == "\n" else " " for char in match[0])


def _closing(text, start, left, right):
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == left:
            depth += 1
        elif char == right:
            depth -= 1
            if depth == 0:
                return index
    return None


def document(path):
    text = path.read_text(errors="replace")
    return text, _LITERALS.sub(_mask, text)


def _definitions(path, symbol, parsed=None):
    text, code = parsed or document(path)
    qualified = r"\s*::\s*".join(map(re.escape, symbol.split("::")))
    for match in re.finditer(rf"\b{qualified}\s*\(", code):
        close = _closing(code, match.end() - 1, "(", ")")
        follow = _AFTER_SIGNATURE.match(code, close + 1) if close is not None else None
        if not follow or follow[1] != "{":
            continue
        opening = follow.start(1)
        end = _closing(code, opening, "{", "}")
        if end is None:
            continue
        start = code.rfind("\n", 0, match.start()) + 1
        previous = code.rfind("\n", 0, max(0, start - 1)) + 1
        if code[previous:start].strip().endswith("::"):
            start = previous
        yield path, text, code, start, opening, end


def _structure(code):
    loops, boundaries = 0, []
    for match in re.finditer(r"\b(?:for|while)\s*\(", code):
        loops += 1
        end = _closing(code, match.end() - 1, "(", ")")
        body = re.compile(r"\s*\{").match(code, end + 1) if end is not None else None
        if body and (close := _closing(code, body.end() - 1, "{", "}")) is not None:
            boundaries.extend([(body.end() - 1, 1), (close, -1)])
    depth = peak = 0
    for _, delta in sorted(boundaries):
        depth += delta
        peak = max(peak, depth)
    return {"basis": "lexical-source-braced-loops", "lines": sum(bool(line.strip()) for line in code.splitlines()),
            "branches": len(re.findall(r"\b(?:if|switch)\s*\(", code)),
            "loops": loops, "loop_nesting": peak}


def inspect(run, plan, snapshot, target, offset=0, known=None, *, anchor=None):
    snapshot = snapshot or "baseline"
    if not target:
        raise ValueError("source definition requires --target SYMBOL or target-NN")
    state = load(run / "experiment-state.json", {})
    workspace = workspace_for(run, state, snapshot)
    if anchor is None:
        rows = load(index_path(run, snapshot), {}).get("targets", [])
        anchor = next((row for row in rows if row["id"] == target), {})
        named = [row for row in rows if row.get("symbol") == target and not row.get("dependency")]
        if not anchor and len(named) == 1 and (named[0].get("source") or {}).get("path", "").endswith(".okl"):
            anchor = named[0]
    symbol = anchor.get("symbol") or target.replace(" ", "")
    if not re.fullmatch(_QUALIFIED, symbol):
        raise ValueError("request one C/C++ function name, optionally qualified with ::")
    source = anchor.get("source") or {}
    preferred = (REPO / source.get("path", "")).resolve()
    matches = list(_definitions(preferred, symbol)) if (
        preferred.is_relative_to(workspace) and preferred.is_file()) else []
    match_line = source.get("match_line")
    guard = None
    generated = preferred.suffix == ".okl" and (anchor.get("hotspot") or "").startswith("_occa_")
    if len(matches) > 1 and preferred.suffix == ".okl":
        from source_jit import select
        matches, guard = select(plan, run, workspace, snapshot, anchor.get("hotspot"), matches)
    if len(matches) > 1 and not generated and match_line and anchor.get("id") == target:
        anchored = [item for item in matches if item[1].count("\n", 0, item[3]) < match_line
                    <= item[1].count("\n", 0, item[5]) + 1]
        if len(anchored) == 1:
            matches = anchored
    if not matches:
        listed = fingerprint_files(workspace, (plan.get("source") or {}).get("fingerprint_globs") or [])
        files = [p.resolve() for p in listed if p.suffix.lower() in SOURCE_SUFFIXES]
        files = [p for p in (files or source_files([workspace])) if p.is_relative_to(workspace)]
        profile = load(run / "profile.baseline.json", {}) or {"tool": {"name": "cupti-activity"}}
        matches = [item for path in matching_backend(files, profile) for item in _definitions(path, symbol)]
    result = {"snapshot": snapshot, "symbol": symbol, "basis": "lexical-workload-source"}
    if guard:
        result["jit_build"] = guard
    if len(matches) != 1:
        return result | {"status": "ambiguous" if matches else "definition-unresolved",
                         "locations": [{"file": str(path), "line": text.count("\n", 0, start) + 1}
                                       for path, text, _, start, _, _ in matches[:5]]}
    return definition_page(matches[0], result, offset, known)


def definition_page(row, result, offset, known):
    path, text, code, start, opening, end = row
    lines = text[start:end + 1].splitlines()
    if not 0 <= offset < len(lines):
        raise ValueError("source offset exceeds definition")
    content = hashlib.sha256(text[start:end + 1].encode()).hexdigest()[:16]
    result.update(file=str(path), content_id=content, structure=_structure(code[opening:end + 1]))
    if offset == 0 and known == content:
        return result | {"unchanged": True}
    count, _ = token_counter()
    stop = min(offset + 80, len(lines))
    while stop > offset + 1 and count("\n".join(lines[offset:stop])) > 900:
        stop -= 1
    page_start = start + sum(len(line) + 1 for line in lines[:offset])
    page_end = page_start + sum(len(line) + 1 for line in lines[offset:stop])
    calls = call_sites(text, code, max(page_start, opening + 1), min(page_end, end))
    # Prefer direct calls when the page contains many receiver methods.
    leading = sorted(calls.items(), key=lambda item: item[1][0])[:8]
    result.update(start_line=text.count("\n", 0, start) + offset + 1,
                  next_offset=stop if stop < len(lines) else None,
                  text="\n".join(lines[offset:stop]),
                  calls=[{"symbol": name, "line": line} for name, (_, line) in leading])
    return result


def call_sites(text, code, start, end):
    """Return lexical call names, member-call status and first line in source order."""
    calls = {}
    for call in _CALL.finditer(code, start, end):
        name = "".join(call[1].split())
        if name not in _CONTROL:
            prefix = code[max(0, call.start() - 24):call.start()].rstrip()
            calls.setdefault(name, (prefix.endswith((".", "->")), text.count("\n", 0, call.start()) + 1))
    return calls
