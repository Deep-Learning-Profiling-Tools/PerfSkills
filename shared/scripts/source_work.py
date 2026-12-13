"""Extract a bounded reduction and reuse question from literal source."""

import re

from source_definition import _closing


_FOR = re.compile(r"\bfor\s*\(")
_INDEX = re.compile(r"^\s*(?:[\w:]+\s+)*([A-Za-z_]\w*)\s*=(?!=)")
_UPDATE = re.compile(r"(?<![.>:\w])([A-Za-z_]\w*)\s*([+*-]=)\s*((?:[A-Za-z_]\w*::)*[A-Za-z_]\w*)\s*\(")
_EXIT = re.compile(r"\bif\s*\(([^(){};\n]{1,72})\)\s*(?:\{[^{}]{0,260}?)?\bbreak\s*;")
_ARG = re.compile(r"(?:[+-]?\d+|[A-Za-z_]\w*(?:(?:\.|->)[A-Za-z_]\w*)*)")
_FIELD_READ = re.compile(r"(?<![=<>!])=\s*[A-Za-z_]\w*(?:(?:\.|->)[A-Za-z_]\w*|\[\w+\]){0,8}"
                         r"(?:\.|->)([A-Za-z_]\w*)\s*;")


def _loops(code):
    for match in _FOR.finditer(code):
        header = _closing(code, match.end() - 1, "(", ")")
        if header is None:
            continue
        init = _INDEX.match(code[match.end():header].partition(";")[0])
        opening = re.match(r"\s*\{", code[header + 1:])
        if init and opening:
            start = header + opening.end()
            if (end := _closing(code, start, "{", "}")) is not None:
                yield start, end, init[1], code[match.end():header]


def _reductions(workspace, symbol, row):
    path, text, code, _, opening, end = row
    if end - opening > 16384:
        return
    body = code[opening + 1:end]
    loops = list(_loops(body))
    for match in _UPDATE.finditer(body):
        enclosing = [(stop, index, header) for start, stop, index, header in loops if start < match.start() < stop]
        if not enclosing:
            continue
        stop, _, _ = enclosing[-1]
        close = _closing(body, match.end() - 1, "(", ")")
        if close is None or close >= stop or not body[close + 1:stop].lstrip().startswith(";"):
            continue
        args = [arg.strip() for arg in body[match.end():close].split(",")]
        if not all(_ARG.fullmatch(arg) for arg in args) or len(", ".join(args)) > 112:
            continue
        loop_args = [index for _, index, _ in enclosing if index in args]
        other_args = [arg for arg in args if arg not in loop_args]
        if not loop_args or not other_args:
            continue
        operation = f"{match[1]} {match[2]} {match[3]}({', '.join(args)})"
        if len(operation) > 160:
            continue
        line = text.count("\n", 0, opening + 1 + match.start()) + 1
        site = {"within": symbol, "at": f"{path.relative_to(workspace)}:{line}", "operation": operation,
                "loop_arguments": loop_args, "callee": match[3],
                "headers": [(index, header) for _, index, header in enclosing],
                "other_args": other_args, "position": opening + 1 + match.start()}
        # The lexical test is useful to preserve even if control conditions vary.
        exit_test = next((item[1].strip() for item in _EXIT.finditer(body, close + 1, stop)
                          if re.search(rf"\b{re.escape(match[1])}\b", item[1])), None)
        if exit_test:
            site["nearby_break_if"] = exit_test
        site["threshold_search"] = bool(match[2] in {"+=", "-="} and exit_test and re.fullmatch(
            rf"{re.escape(match[1])}\s*(?:<=|<|>=|>)\s*[+-]?\d+(?:\.\d+)?", exit_test))
        yield (len(loop_args), len(enclosing), bool(exit_test)), site


def repeated_reduction(workspace, definitions):
    """Find one concrete question without claiming a call is pure or dynamically hot."""
    candidates = (item for symbol, row in definitions.items() for item in _reductions(workspace, symbol, row))
    best = max(candidates, key=lambda item: item[0], default=None)
    if best:
        return best[1] | {"basis": "lexical", "loop_depth": best[0][1]}
    return None


def direct_field_reads(row):
    """Show a few literal RHS field names whose values may belong in a reuse key."""
    _, _, code, _, opening, end = row
    return list(dict.fromkeys(_FIELD_READ.findall(code[opening + 1:min(end, opening + 16384)])))[:3]


def reduction_advice(work, profile):
    """State the tradeoffs of this source pattern and the scope of the available timing."""
    nested = work.pop("loop_depth") > 1
    threshold_search = work.pop("threshold_search")
    bound = "product of loop trip-count bounds" if nested else "loop trip-count bound"
    early = " Early exits can reduce this." if work.get("nearby_break_if") else ""
    advice = {}
    if not (work.get("workload_evidence") or {}).get("max_terms_if_bounds_match"):
        advice["work"] = f"At most N helper calls per reduction, with N the {bound}.{early}"
    if threshold_search:
        advice["decision"] = ("Short scans limit savings. A prefix table builds and stores O(N) terms per key "
                              "for O(log N) search with monotone crossings. Check reuse and threshold rounding.")
    else:
        advice["decision"] = ("Hoist verified invariant reads, or cache terms by a stable key to save helper evaluations. "
                              "The reduction still visits the terms. Check writes, side effects and order.")
    kernel = next((row for row in profile.get("hotspots", [])
                   if row.get("kind") == "gpu-kernel" and row.get("self_time_s")), None)
    if kernel and work.get("callee_field_reads"):
        advice["gpu_tradeoff"] = ("Hoisting can remove repeated dependent loads. A table can increase cache misses, scatter loads "
                                  "across lanes, or introduce divergent search paths.")
    if kernel:
        advice["readout"] = ("Timing is kernel-wide. Compare kernel, table setup and unprofiled objective times. "
                             "Price gpu-source-line only if locating the hotspot would change the choice.")
    return advice
