"""Find nested expansion and indexed output assembly on a matched JIT source path."""

import re
from pathlib import Path

from experiment_support import load
from jit_host_binding import build_binding
from source_definition import _closing, document
from source_work import _loops


_NAME = r"[A-Za-z_]\w*"
_UNROLLED = re.compile(rf"(?m)^\s*#pragma\s+unroll\s+(\d{{1,3}})\s*\n\s*"
                       rf"for\s*\(\s*int\s+({_NAME})\s*=\s*0\s*;\s*\2\s*<\s*(\d{{1,3}})"
                       r"\s*;\s*(?:\+\+\2|\2\+\+)\s*\)\s*\{")
_VOLUME = re.compile(rf"\b__shared__\s+{_NAME}\s+({_NAME})\s*(?:\[[^\];\n]+\]\s*){{3}}")
_GATHER = re.compile(r"\bGather(?:Start|Finish)\s*\(([^();\n]{1,240})\)")
_OUTPUT = re.compile(rf"\b{_NAME}\s*\[\s*({_NAME})\s*\]\s*=(?!=)")
_SHARED_NAME = re.compile(rf"\b__shared__\s+{_NAME}\s+({_NAME})\s*\[")
_TAIL_WAIT = re.compile(r"\b__syncthreads\s*\(\s*\)\s*;\s*$")
_MUTATION = re.compile(r"\s*(?:=(?!=)|[+*/%&|^<>-]=|\+\+|--)")
_PRIVATE_ARRAY = re.compile(rf"(?m)^[ \t]*(?:const\s+)?{_NAME}\s+({_NAME})\s*\[\s*\d{{1,3}}\s*\]\s*;")


def shared_tile_rank(body):
    """Separate a full shared volume from a plane on the matched JIT build."""
    return 3 if _VOLUME.search(body) else 2


def _shared_reads_only(code, names):
    """Recognize scalar shared reads in a generated loop and reject escapes."""
    if not names or len(code) > 16384:
        return False
    uses = list(re.finditer(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b", code))
    for use in uses:
        prefix = code[:use.start()].rstrip()
        if prefix.endswith(("&", "++", "--")):
            return False
        end = use.end()
        while bracket := re.match(r"\s*\[", code[end:]):
            close = _closing(code, end + bracket.end() - 1, "[", "]")
            if close is None:
                return False
            end = close + 1
        if end == use.end() or _MUTATION.match(code, end):
            return False
        statement = prefix.rsplit(";", 1)[-1]
        assignment = re.search(r"(?<![=!<>])=(?!=)", statement)
        if not assignment or re.search(rf"\b{_NAME}\s*\(", statement[assignment.end():]):
            return False
    return bool(uses)


def read_only_wait(body):
    """Find a generated plane-loop tail barrier after the shared tile is ready."""
    if not _VOLUME.search(body):
        return {}
    names = set(_SHARED_NAME.findall(body))
    for start, end, index, header in _loops(body):
        init, _, clauses = header.partition(";")
        test, _, step = clauses.partition(";")
        bound = re.fullmatch(rf"\s*{index}\s*<\s*(\d{{1,3}})\s*", test)
        if (not bound or int(bound[1]) < 2 or not re.search(r"=\s*0\s*$", init)
                or re.sub(r"\s+", "", step) not in {index + "++", "++" + index}):
            continue
        scope = body[start + 1:end]
        if (wait := _TAIL_WAIT.search(scope)) and "__syncthreads" not in scope[:wait.start()]:
            if _shared_reads_only(scope[:wait.start()], names) and "threadIdx.x" in scope and "threadIdx.y" in scope:
                return {"loop": index, "trips": int(bound[1]), "tail": "__syncthreads"}
    return {}


def _separate_output(code, index):
    slots = {index}
    slots.update(re.findall(rf"\b({_NAME})\s*=(?!=)\s*[^;{{}}]*\b{index}\b[^;{{}}]*;", code))
    return bool(slots.intersection(_OUTPUT.findall(code)))


def _plane_state(body, start, end, index):
    """Show private arrays that would get runtime-indexed if the output loop rolls."""
    access = rf"\[\s*{index}\s*\]"
    names = [name for name in dict.fromkeys(_PRIVATE_ARRAY.findall(body[:start]))
             if re.search(rf"\b{name}{access}", body[start:end])]
    if not names:
        return {}
    result = {"private_plane_state": names[:2]}
    for tile in _VOLUME.findall(body[:start]):
        copy = re.search(rf"\b{tile}{access}(?:\[[^\]\n]+\]){{2}}\s*=\s*({_NAME}){access}\s*;", body[:start])
        if copy and copy[1] in names:
            result["staged_value"] = copy[1]
            break
    return result


def nested_unroll(body):
    """Find an explicitly expanded output loop around an expanded contraction."""
    if not _VOLUME.search(body):
        return {}
    for outer in _UNROLLED.finditer(body):
        factor, index, trips = outer.groups()
        if factor != trips or int(factor) < 4:
            continue
        end = _closing(body, outer.end() - 1, "{", "}")
        if end is None or "__syncthreads" in body[outer.end():end]:
            continue
        for inner in _UNROLLED.finditer(body, outer.end(), end):
            close = _closing(body, inner.end() - 1, "{", "}")
            if (inner[1] == inner[3] and int(inner[1]) >= 4 and close is not None and close < end
                    and "+=" in body[inner.end():close] and _separate_output(body[close + 1:end], index)):
                return {"output": [index, int(trips)], "contraction": [inner[2], int(inner[3])]} | _plane_state(
                    body, outer.start(), end, index)
    return {}


def _written_parameters(path, body, symbol):
    _, code = document(path)
    matches = list(re.finditer(rf"@kernel\s+void\s+{re.escape(symbol)}\s*\(", code))
    if len(matches) != 1:
        return 0, []
    end = _closing(code, matches[0].end() - 1, "(", ")")
    if end is None:
        return 0, []
    arguments = code[matches[0].end():end].split(",")
    names = [part.split()[-1].lstrip("*&") for part in arguments if part.strip()]
    if len(names) != len(arguments) or any(not re.fullmatch(_NAME, name) for name in names):
        return 0, []
    return len(names), [idx for idx, name in enumerate(names) if "*" in arguments[idx]
                        and re.search(rf"\b{name}\[[^;\n]+\]\s*=(?!=)", body)]


def _handoff(workspace, paths, symbol, count, outputs):
    calls = re.compile(rf"\b{symbol}\s*\(")
    for path in paths:
        _, code = document(path)
        gathers = list(_GATHER.finditer(code))
        if not gathers:
            continue
        for call in calls.finditer(code):
            end = _closing(code, call.end() - 1, "(", ")")
            if end is None:
                continue
            arguments = [arg.strip() for arg in code[call.end():end].split(",")]
            if len(arguments) != count:
                continue
            handles = {arguments[idx] for idx in outputs if re.fullmatch(_NAME, arguments[idx])}
            for gather in gathers:
                operands = [arg.strip() for arg in gather[1].split(",")]
                if len(operands) > 1 and operands[1] in handles and abs(gather.start() - call.start()) < 4096:
                    return {"buffer": operands[1],
                            "at": f"{path.relative_to(workspace)}:{code.count(chr(10), 0, gather.start()) + 1}"}
    return {}


def indexed_assembly(run, workspace, path, body, symbol, timing):
    """Link a written device buffer to an explicit host gather on the same handle."""
    consumer = next(((key, row) for key, row in timing.items()
                     if "gather" in row["name"].lower() and row["share"] >= .10), None)
    if not consumer:
        return {}
    count, outputs = _written_parameters(path, body, symbol)
    if not outputs:
        return {}
    host, kernel = build_binding(run, workspace, path, symbol)
    if not kernel:
        return {}
    inventory = load(run / "startup-provenance.json", {}).get("source_inventory") or []
    paths = [(workspace / row["path"]).resolve() for row in inventory
             if (workspace / row["path"]).parent == host.parent
             and Path(row["path"]).suffix in {".c", ".cc", ".cpp", ".cxx"}]
    paths = [p for p in paths[:32] if p.is_relative_to(workspace) and p.is_file() and p.stat().st_size < 2 ** 18]
    if link := _handoff(workspace, paths, kernel, count, outputs):
        return link | {"target": consumer[0], "roi_ms": round(1000 * consumer[1]["seconds"], 2)}
    return {}
