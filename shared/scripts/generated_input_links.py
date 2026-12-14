"""Find lexical links from repeated record writes to timed consumers."""

import re
from pathlib import Path

from experiment_support import load
from source_definition import _CALL, _closing, _definitions, document
from source_scan import SOURCE_SUFFIXES, matching_backend
from source_work import _loops


_ID = r"[A-Za-z_]\w*"
_KEY = r"[\w./:-]{1,64}"
_CALLEE = rf"(?:{_ID}::)*{_ID}(?:<[^;()<>]{{1,100}}>)?"
_FIELDS = re.compile(rf'\b({_ID})\s*=\s*{_CALLEE}\s*\(\s*(?:{_ID}\s*,\s*)?"({_KEY})"')
_READS = re.compile(rf'{_CALLEE}\s*\(\s*"({_KEY})"\s*\)')
_VIEWS = re.compile(rf"\b({_ID})\s*=\s*({_ID})\s*(?:\.|->)\s*getView\s*\(")
_INIT = re.compile(rf"\b({_ID})\s*=\s*({_ID})\s*\([^;{{}}]{{1,128}}\)\s*;")
_ALIAS = re.compile(rf"\b({_ID})\s*=\s*({_ID})\s*\[[^;\n]{{1,100}}\]\s*;")
_COPY = re.compile(rf"\b({_ID})\s*\(\s*{_ID}\s*\)\s*=\s*({_ID})\.({_ID})\s*;")
_ASSIGN = re.compile(rf"\b({_ID})\[\s*({_ID})\s*\]\.({_ID})\s*=\s*([^;{{}}]{{1,140}});")
_FOR = re.compile(r"\bfor\s*\(")


def documents(run, workspace, phases, cuda):
    inventory = load(run / "startup-provenance.json", {}).get("source_inventory", [])
    sources = [Path(row["path"]) for row in inventory if Path(row["path"]).suffix.lower() in SOURCE_SUFFIXES]
    if len(sources) > 256:
        stems = {row["phase"].lower() for row in phases}
        roots = {p.parts[0] for p in sources if len(p.parts) > 1 and p.stem.lower() in stems}
        sources = [p for p in sources if len(p.parts) == 1 or p.parts[0] in roots]
    paths = [(workspace / p).resolve() for p in sources]
    paths = sorted({p for p in paths if p.is_relative_to(workspace) and p.is_file()})
    if not paths or len(paths) > 256 or sum(p.stat().st_size for p in paths) > 2 ** 21:
        return {}
    profile = {"tool": {"name": "cupti-activity"}} if cuda else {}
    return {p: document(p) for p in matching_backend(paths, profile)}


def _location(workspace, path, code, pos):
    return f"{path.relative_to(workspace)}:{code.count(chr(10), 0, pos) + 1}"


def _record_runs(code, records):
    """Recognize a straight-line run writing fields independent of its two advancing indices."""
    for start, end, index, header in _loops(code):
        _, _, clauses = header.partition(";")
        test, _, step = clauses.partition(";")
        bound = re.fullmatch(rf"\s*{index}\s*<\s*({_ID}|[0-9]+)\s*", test)
        advances = re.sub(r"\s+", "", step).split(",")
        indices = {word.strip("+") for word in advances if re.fullmatch(rf"(?:\+\+{_ID}|{_ID}\+\+)", word)}
        if not bound or bound[1] in {"0", "1"} or index not in indices or len(indices) != len(advances):
            continue
        body = code[start + 1:end]
        writes = list(_ASSIGN.finditer(body))
        if len(writes) < 2 or _ASSIGN.sub("", body).strip():
            continue
        fields = set()
        for match in writes:
            array, slot, field, rhs = match.groups()
            tokens = set(re.findall(_ID, rhs))
            if (array != records or slot not in indices or slot != writes[0][2] or field in fields
                    or tokens & indices or re.search(rf"{_ID}\s*\(|\+\+|--|(?<![=!<>])=(?!=)", rhs)):
                break
            fields.add(field)
        if len(fields) == len(writes):
            yield start, bound[1], fields


def producers(workspace, docs):
    for path, (text, code) in docs.items():
        fields = {m[1]: m[2] for m in _FIELDS.finditer(text) if code[m.start()] == text[m.start()]}
        if not fields:
            continue
        views = fields | {m[1]: fields[m[2]] for m in _VIEWS.finditer(code) if m[2] in fields}
        aliases = {m[1]: m[2] for m in _ALIAS.finditer(code)}
        copies = [(views[m[1]], aliases[m[2]], m[3]) for m in _COPY.finditer(code)
                  if m[1] in views and m[2] in aliases]
        for generated, symbol in _INIT.findall(code):
            linked = {key: field for key, result, field in copies if result == generated}
            if not linked:
                continue
            definitions = list(_definitions(path, symbol, (text, code)))
            if len(definitions) != 1:
                continue
            _, _, _, definition, opening, end = definitions[0]
            body = code[opening + 1:end]
            returns = re.findall(rf"\breturn\s+({_ID})\s*;", body)
            if len(returns) != 1:
                continue
            for pos, bound, members in _record_runs(body, returns[0]):
                keys = {key for key, field in linked.items() if field in members}
                if keys:
                    line = opening + 1 + pos
                    offset = max(0, code.count("\n", definition, line) - 16)
                    assigned = re.findall(rf"\b{bound}\s*=\s*([\w ./+*-]{{1,64}});", code[opening:line])
                    if len(assigned) == 1:
                        bound = f"{bound} = {assigned[0].strip()}"
                    yield symbol, offset, _location(workspace, path, code, line), bound, keys


def _dispatch_loop(workspace, path, code, start, call):
    """Point to an enclosing for loop without inferring that its calls are independent."""
    for loop in reversed(list(_FOR.finditer(code, start, call.start()))):
        header = _closing(code, loop.end() - 1, "(", ")")
        if header is None:
            continue
        brace = re.match(r"\s*\{", code[header + 1:call.start()])
        end = _closing(code, header + brace.end(), "{", "}") if brace else None
        if end is not None and end > call.start():
            return _location(workspace, path, code, loop.start())
    return None


def consumer_reads(workspace, docs, phase):
    """Use the timer TU and definitions of its direct qualified calls as lexical anchors."""
    marker = re.compile(r"\b" + re.escape(phase["marker"]) + r"\s*\([^();]*\b"
                        + re.escape(phase.get("timer") or phase["phase"]) + r"\b[^();]*\)")
    sites = [(path, m) for path, (_, code) in docs.items() for m in marker.finditer(code)]
    if len(sites) != 1:
        return {}
    path, timer = sites[0]
    code = docs[path][1]
    opening = code.rfind("{", 0, timer.start())
    end = _closing(code, opening, "{", "}") if opening >= 0 else None
    calls = {}
    for match in _CALL.finditer(code, timer.end(), end if end is not None else timer.end()):
        if "::" in match[1]:
            calls.setdefault(match[1], match)
    # More than one overload in the same file is fine for navigation. An
    # ambiguous definition across files does not identify a consumer.
    anchors = {path: None}
    for name, call in list(calls.items())[:16]:
        matches = {p for p, doc in docs.items() if list(_definitions(p, name, doc))}
        if len(matches) == 1:
            target = next(iter(matches))
            anchors.setdefault(target, _dispatch_loop(workspace, path, code, timer.end(), call))
    reads = {}
    for p, loop in sorted(anchors.items()):
        text, masked = docs[p]
        for match in _READS.finditer(text):
            if masked[match.start()] == text[match.start()]:
                reads.setdefault(match[1], (_location(workspace, p, masked, match.start()), loop))
    return reads
