"""Find short, lexical paths from native timers to shared work in their bodies."""

from collections import defaultdict
from pathlib import Path
import re

from experiment_support import load
from source_definition import _CALL, _CONTROL, _closing, _definitions, document
from source_scan import SOURCE_SUFFIXES, matching_backend


def calls(body):
    names = dict.fromkeys(match[1].split("::")[-1].strip() for match in _CALL.finditer(body))
    return [name for name in names if name not in _CONTROL]


def location(workspace, row):
    path, text, _, start, _, end = row
    return f"{path.relative_to(workspace)}:{text.count(chr(10), 0, start)+1}-{text.count(chr(10), 0, end)+1}"


def _files(run, workspace, profile, phases):
    # Reuse the declared inventory. Never scan dependency trees for an implicit
    # hint. Large projects fall back to matching the timer's translation unit.
    inventory = load(run / "startup-provenance.json", {}).get("source_inventory", [])
    files = [item for item in inventory if Path(item["path"]).suffix.lower() in SOURCE_SUFFIXES]
    exhaustive = len(files) <= 256 and sum(row["bytes"] for row in files) <= 2 ** 21
    stems = {phase["phase"].lower() for phase in phases}
    paths = []
    for row in files:
        name = Path(row["path"])
        if not exhaustive and name.stem.lower() not in stems:
            continue
        path = (workspace / name).resolve()
        if path.is_relative_to(workspace) and path.is_file():
            paths.append(path)
    result, remaining = {}, 2 ** 21
    for path in matching_backend(paths, profile):
        remaining -= path.stat().st_size
        if remaining < 0:
            return {}, False
        result[path] = document(path)
    return result, exhaustive


def _definitions_for(names, docs):
    """Ignore missing and overloaded calls. Do not infer dynamic dispatch."""
    if not names:
        return {}
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\s*\(")
    matches = defaultdict(list)
    for path, parsed in docs.items():
        for name in set(pattern.findall(parsed[1])):
            matches[name].extend(_definitions(path, name, parsed))
    return {name: rows[0] for name, rows in matches.items() if len(rows) == 1}


def _member_calls_in_loop(body):
    """Find receiver calls with the same written argument, without alias analysis."""
    member = re.compile(r"\b([A-Za-z_]\w*)\s*(?:->|\.)\s*([A-Za-z_]\w*)\s*\(\s*([A-Za-z_]\w*)\s*\)")
    loops = re.finditer(r"\b(?:do\s*\{|(?:for|while)\s*\()", body)
    for loop in loops:
        opening = loop.end() - 1
        if body[opening] == "(":
            close = _closing(body, opening, "(", ")")
            brace = re.match(r"\s*\{", body[close + 1:]) if close is not None else None
            if not brace:
                continue
            opening = close + brace.end()
        end = _closing(body, opening, "{", "}")
        if end is None:
            continue
        first = {}
        for receiver, name, arg in member.findall(body[opening + 1:end]):
            previous = first.setdefault(arg, (receiver, name))
            if previous[0] != receiver and previous[1] != name:
                return {"argument": arg, "calls": [previous[1], name]}
    return {}


def _shared_call(workspace, bodies, docs, *, detail=False):
    parents = defaultdict(set)
    names = list(dict.fromkeys(n for body in bodies for n in calls(body)))[:24]
    for name, (_, _, code, _, opening, end) in _definitions_for(names, docs).items():
        for callee in calls(code[opening:end])[:24]:
            parents[callee].add(name)
    shared = sorted(name for name, users in parents.items() if len(users) >= 2)
    choices = []
    for name, row in _definitions_for(shared[:24], docs).items():
        body = row[2][row[4]:row[5]]
        loops = len(re.findall(r"\b(?:for|while)\s*\(", body))
        if loops:
            choices.append((len(parents[name]), loops, name, row))
    if choices:
        _, _, name, row = max(choices)
        path = {"callers": sorted(parents[name])[:3], "shared_loop": name, "at": location(workspace, row)}
        if detail and (flow := _member_calls_in_loop(row[2][row[4]:row[5]])):
            path["same_argument"] = flow
        return path
    return {}


def _sites(phase, workspace, docs, exhaustive, *, detail=False):
    marker = phase["marker"]
    opposite = {"START": "STOP", "BEGIN": "END"}.get(marker.split("_")[-1])
    end = marker.rsplit("_", 1)[0] + "_" + opposite if opposite else None
    names = [marker, end] if end else [marker]
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, names)) +
                         r")\s*\([^();]*?\b" + re.escape(phase["phase"]) + r"\b[^();]*\)")
    sites, bodies = [], []
    for path, (_, code) in docs.items():
        opened = []
        for match in pattern.finditer(code):
            if match[1] == marker:
                line = code.count("\n", 0, match.start()) + 1
                sites.append(f"{path.relative_to(workspace)}:{line}")
                opened.append(match.end())
            elif opened:
                bodies.append(code[opened.pop():match.start()])
    if not sites:
        return {}
    result = {"sites": sites[:2]}
    if bodies and exhaustive:
        result.update(_shared_call(workspace, bodies, docs, detail=detail))
    return result


def source_paths(run, workspace, profile, phases, names, focus=None, settings=None, *, phase_detail=False):
    phases = [p for p in phases if p.get("marker") and len(p["phase"]) <= 96][:2]
    if not phases and not names and not focus:
        return {}, []
    docs, exhaustive = _files(run, workspace, profile, phases)
    paths = {phase["phase"]: sites for phase in phases
             if (sites := _sites(phase, workspace, docs, exhaustive, detail=phase_detail))}
    symbols = list(dict.fromkeys(([focus] if focus else []) + names))
    definitions = _definitions_for(symbols, docs) if exhaustive else {}
    from source_work import direct_field_reads, reduction_advice, repeated_reduction
    if work := repeated_reduction(workspace, definitions):
        callee = work.pop("callee")
        # Connect the use to its dependencies only when there is one definition.
        reads = _definitions_for([callee], docs).get(callee)
        if reads:
            work["callee_at"] = location(workspace, reads)
            if fields := direct_field_reads(reads):
                work["callee_field_reads"] = fields
            from source_work_context import context
            if facts := context(workspace, work, definitions[work["within"]], docs,
                                lambda names: _definitions_for(names, docs), settings or {}):
                work["workload_evidence"] = facts
            work["advice"] = reduction_advice(work, profile)
            paths["repeated_work"] = work
    callees = [{"symbol": name, "at": location(workspace, definitions[name])}
               for name in names if name in definitions]
    return paths, callees[:3]
