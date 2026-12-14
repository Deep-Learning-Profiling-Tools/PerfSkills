"""Tie a measured kernel to a host launch and wait in an application timer."""

import math
import re

from edit_direction import activity_profiles
from kernel_identity import simple_base
from source_definition import _closing, document, workspace_for
from source_phase_links import _files


_WAIT = re.compile(r"\b((?:cuda|hip|gpu)(?:Device|Stream)Synchronize)\s*\(")
_LOOP = re.compile(r"\b(?:for|while)\s*\(")


def _enclosing_loop(code, launch, wait):
    for loop in reversed(list(_LOOP.finditer(code, 0, launch))):
        end = _closing(code, loop.end() - 1, "(", ")")
        if end is None:
            continue
        body = re.match(r"\s*\{", code[end + 1:launch])
        if body:
            close = _closing(code, end + body.end(), "{", "}")
            if close is not None and close > wait:
                return loop.start(), close
    return None


def _sites(docs, marker, label, symbol):
    suffix = {"START": "STOP", "BEGIN": "END"}.get(marker.rsplit("_", 1)[-1])
    if not suffix:
        return {}
    stop = marker.rsplit("_", 1)[0] + "_" + suffix
    timers = re.compile(r"\b(" + re.escape(marker) + "|" + re.escape(stop) +
                        r")\s*\([^();]*?\b" + re.escape(label) + r"\b[^();]*\)")
    dispatch = re.compile(r"\b" + re.escape(symbol) + r"\s*<<<")
    result = {}
    for path, (_, code) in docs.items():
        markers = list(timers.finditer(code))
        for before, after in zip(markers, markers[1:]):
            if before[1] != marker or after[1] != stop:
                continue
            launches = list(dispatch.finditer(code, before.end(), after.start()))
            if len(launches) != 1:
                continue
            launch = launches[0]
            wait = _WAIT.search(code, launch.end(), after.start())
            loop = _enclosing_loop(code, launch.start(), wait.start()) if wait else None
            if not loop:
                continue
            if result:
                return {}
            result = {"path": path, "loop_source": code[loop[0]:loop[1] + 1],
                      "loop_line": code.count("\n", 0, loop[0]) + 1,
                      "launch_line": code.count("\n", 0, launch.start()) + 1,
                      "wait_line": code.count("\n", 0, wait.start()) + 1, "wait": wait[1]}
    return result


def unchanged_host_loop(current, previous, phase, symbol):
    """Re-anchor a historical launch only when the timer-delimited loop agrees."""
    def sites(path):
        if path.stat().st_size > 2 ** 20:
            return {}
        return _sites({path: document(path)}, phase["marker"], phase.get("timer") or phase["phase"], symbol)

    before, after = sites(previous), sites(current)
    if not before or not after or before["loop_source"] != after["loop_source"]:
        return {}
    return {k: after[k] for k in ("loop_line", "launch_line", "wait_line", "wait")}


def find(plan, run, state, snapshot, phase):
    """A repeated launch is measured. The matching wait site describes source structure."""
    if not phase.get("marker"):
        return {}
    try:
        workspace = workspace_for(run, state, snapshot)
        for profile in activity_profiles(plan, run, state, snapshot):
            top = next((h for h in profile.get("hotspots") or [] if h.get("kind") == "gpu-kernel"), {})
            symbol = simple_base(top.get("name"))
            calls, seconds = top.get("calls"), top.get("self_time_s")
            if (not symbol or type(calls) is not int or calls < 2 or type(seconds) not in (int, float)
                    or not math.isfinite(seconds) or seconds <= 0):
                continue
            docs, _ = _files(run, workspace, profile, [phase])
            if sites := _sites(docs, phase["marker"], phase.get("timer") or phase["phase"], symbol):
                path = sites.pop("path")
                sites.pop("loop_source")
                return {"kernel": symbol, "calls": calls, "kernel_sum_s": round(seconds, 6),
                        "file": str(path.relative_to(workspace)), **sites,
                        "activity_scope": (profile.get("scope") or {}).get("policy"),
                        "basis": "measured kernel activity and lexical launch loop"}
    except (OSError, ValueError):
        return {}
    return {}
