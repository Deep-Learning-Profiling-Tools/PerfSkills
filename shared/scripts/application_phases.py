"""Read explicitly labeled wall-clock phases from a passing application sample."""

import math
import re
from pathlib import Path

_LABEL = re.compile(r"\s*([A-Za-z][\w ./():/-]{0,95}):\s*")
_DIVIDER = re.compile(r"\s*[=-]{5,}\s*")
_TIMER = re.compile(
    r"\s*wall(?:[- ]clock)? time\s*[=:]\s*"
    r"(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:s|seconds?)\s*", re.I)


def _cumulative_table(lines, markers):
    """Read selected timers from a table with an explicit cumulative time unit."""
    rows = {}
    scale = None
    width, total_column = 7, 3
    for line in lines:
        cells = line.split()
        if cells == ["Timer", "Count", "Seconds"]:
            scale, width, total_column = 1., 3, 2
        if len(cells) >= 6 and cells[:2] == ["Name", "number"]:
            units = [cell.lower() for cell in cells[2:6]]
            scale = {"microsecs": 1e-6, "millisecs": 1e-3, "seconds": 1.0}.get(units[0]) if len(set(units)) == 1 else None
            width, total_column = 7, 3
        if not scale or len(cells) != width or cells[0] not in markers or not cells[1].isdigit():
            continue
        try:
            time = float(cells[total_column]) * scale
        except ValueError:
            continue
        name = cells[0]
        rows[name] = None if name in rows or not math.isfinite(time) or time <= 0 else {
            "phase": name, "timer": name, "seconds": time, "marker": markers[name]}
    return {(name, name): row for name, row in rows.items()}


def parse(stdout, metric=None):
    lines = stdout.splitlines()
    section = None
    phases = {}
    for index in range(1, len(lines)):
        line, previous = lines[index], lines[index - 1]
        label = _LABEL.fullmatch(line)
        if label and index + 1 < len(lines) and _DIVIDER.fullmatch(previous) and _DIVIDER.fullmatch(lines[index + 1]):
            section = label[1].strip()
        timer, heading = _TIMER.fullmatch(line), _LABEL.fullmatch(previous)
        if not (timer and heading):
            continue
        seconds = float(timer[1])
        if not math.isfinite(seconds) or seconds <= 0:
            continue
        name = heading[1].strip()
        key = (section or name, name)
        # Repeated labels may come from different ranks or phase invocations.
        phases[key] = None if key in phases else {"phase": key[0], "timer": name, "seconds": seconds}
    markers = (metric or {}).get("phase_timers") or {}
    if markers:
        phases.update(_cumulative_table(lines, markers))
    return sorted((row for row in phases.values() if row), key=lambda row: row["seconds"], reverse=True)[:8]


def from_sample(run, sample, metric=None):
    if sample.get("profiled") or not (sample.get("oracle") or {}).get("passed"):
        return []
    if "application_phases" in sample:
        return sample["application_phases"]
    # Older baseline records retain the same passing sample's stdout.
    path = Path(sample.get("stdout") or "").resolve()
    if path.is_file() and path.is_relative_to(run.resolve()):
        with path.open(errors="replace") as stream:
            return parse(stream.read(131072), metric)
    return []


def _screen_sample(row):
    samples = (row.get("samples") or {}).get("candidate") or []
    passing = [s for s in samples if (s.get("oracle") or {}).get("passed") and
               not s.get("profiled") and s.get("metric") is not None]
    center = (row.get("metric") or {}).get("median")
    return min(passing, key=lambda s: abs(s["metric"] - center) if center is not None else 0, default={})


def compact_sample(row):
    """Retain only the phase evidence from the sample closest to the screened median."""
    sample = _screen_sample(row)
    if not sample.get("application_phases"):
        return {}
    return {"oracle": {"passed": True}, "wall_s": sample["wall_s"],
            "metric": sample["metric"], "application_phases": sample["application_phases"]}


def sample_for(run, state, snapshot):
    if snapshot == "baseline":
        from experiment_support import load
        return load(run / "baseline-timing.json", {}).get("sample") or {}
    row = (state.get("candidates", {}).get(snapshot) or {}).get("result") or {}
    return row.get("phase_sample") or _screen_sample(row)
