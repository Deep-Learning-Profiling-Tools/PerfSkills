"""Read named phase intervals and related operations from a preserved trace."""

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3

from application_phases import from_sample, sample_for
from brief_facts import resolve_artifact
from capture_history import captures
from cupti_regions import named_ranges, union
from experiment_support import load


def settings(plan, phase):
    config = (plan.get("profiling") or {}).get("phase_breakdown") or {}
    names = (config.get("ranges") or {}).get(phase, [phase])
    return config, names


def _range_rows(con, names):
    placeholders = ",".join("?" for _ in names)
    return con.execute(f"""SELECT COALESCE(n.text,s.value), n.start, n.end, n.globalTid
        FROM NVTX_EVENTS n LEFT JOIN StringIds s ON s.id=n.textId
        WHERE n.end>n.start AND COALESCE(n.text,s.value) IN ({placeholders})
        ORDER BY n.start""", names)


def _operations(con, tables, by_thread, by_process):
    def sums(group, rows, has_bytes=False):
        windows = {key: union(value) for key, value in group.items()}
        ends = {key: [b for _, b in value] for key, value in windows.items()}
        count = size = duration = 0
        for key, start, end, *values in rows:
            if key not in windows or start is None or end is None or end <= start:
                continue
            spans = windows[key]
            index = bisect_right(ends[key], start)
            overlap = 0
            while index < len(spans) and spans[index][0] < end:
                a, b = spans[index]
                overlap += min(b, end) - max(a, start)
                index += 1
            if overlap > 0:
                count += 1
                duration += overlap
                size += (values[0] or 0) if has_bytes else 0
        result = {"calls": count, "overlap_s": round(duration / 1e9, 9)}
        if has_bytes:
            result["overlapping_event_bytes"] = size
        return result

    copies = None
    if "CUPTI_ACTIVITY_KIND_MEMCPY" in tables and by_process:
        events = con.execute("SELECT globalPid >> 24, start, end, bytes FROM CUPTI_ACTIVITY_KIND_MEMCPY")
        copies = sums(by_process, events, has_bytes=True)
    mpi_tables = sorted(table for table in tables if table.startswith("MPI_") and table.endswith("_EVENTS")
                        and table.replace("_", "").isalnum())
    mpi = None
    for table in mpi_tables:
        columns = {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}
        if {"globalTid", "start", "end"}.issubset(columns):
            events = con.execute(f'SELECT globalTid,start,end FROM "{table}"')
            observed = sums(by_thread, events)
            mpi = {key: (mpi or {}).get(key, 0) + value for key, value in observed.items()}
    return {"cuda_copies": copies, "mpi": mpi}


def _sqlite(path, names):
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"StringIds", "NVTX_EVENTS"}.issubset(tables):
                return []
            groups = defaultdict(list)
            for name, start, end, tid in _range_rows(con, names):
                groups[name].append((start, end, tid))
            result = []
            for name, rows in groups.items():
                by_thread, by_process = defaultdict(list), defaultdict(list)
                for start, end, tid in rows:
                    if tid is not None:
                        by_thread[tid].append((start, end))
                        by_process[tid >> 24].append((start, end))
                result.append({"range": name, "calls": len(rows),
                               "inclusive_s": round(sum(end - start for start, end, _ in rows) / 1e9, 9)}
                              | _operations(con, tables, by_thread, by_process))
            return result
    except sqlite3.Error:
        return []


def _cupti(path, names):
    artifact = load(path, {})
    records = artifact.get("records") or []
    if artifact.get("status") != "complete" or len(records) != 1 or records[0].get("dropped"):
        return []
    rows = defaultdict(list)
    for name, start, end in named_ranges(records[0]):
        if name in names:
            rows[name].append((start, end))
    return [{"range": name, "calls": len(spans),
             "inclusive_s": round(sum(end - start for start, end in spans) / 1e9, 9),
             "cuda_copies": None, "mpi": None} for name, spans in rows.items()]


def _profiles(run, state, cid):
    meta = (state.get("candidates") or {}).get(cid) or {}
    if cid == "baseline":
        yield load(run / "profile.baseline.json", {})
    profile = state.get("baseline_evidence") if cid == "baseline" else meta.get("profile")
    profile = profile or {}
    path = resolve_artifact(run, profile.get("profile_artifact"))
    if path and path.is_relative_to(run.resolve()) and profile.get("status") == "complete":
        yield load(path, {})
    yield from (doc for doc, _ in captures(run, cid, meta.get("measurement_fingerprint") or
                                         (state.get("contract_sha256") if cid == "baseline" else None)))


def _source_links(run, state, cid, rows):
    import re
    from source_definition import workspace_for
    from source_scan import matching_backend, source_files
    workspace = workspace_for(run, state, cid)
    files = [path for path in source_files([workspace]) if path.is_relative_to(workspace)]
    files = matching_backend(files, {"tool": {"name": "nsight-systems"}})
    names = {row["range"]: row for row in rows}
    pattern = re.compile(r'"(' + "|".join(map(re.escape, names)) + r')"')
    for path in files:
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            match = pattern.search(line)
            if match and not line.lstrip().startswith(("//", "*")):
                names[match[1]].setdefault("source", {"file": str(path.relative_to(workspace)), "line": number})
        if all("source" in row for row in rows):
            break


def inspect(run, plan, cid, phase, *, extra_trace=None):
    if not phase:
        raise ValueError("phase breakdown requires a phase name")
    state = load(run / "experiment-state.json", {})
    cid = cid or "baseline"
    if cid != "baseline" and cid not in (state.get("candidates") or {}):
        raise ValueError("unknown candidate: " + cid)
    _, names = settings(plan, phase)
    sample = sample_for(run, state, cid)
    timer = next((row for row in from_sample(run, sample, plan.get("metric")) if row["phase"] == phase), {})
    base = {"snapshot": cid, "phase": phase, "unprofiled_phase_s": timer.get("seconds")}
    traces = [Path(extra_trace)] if extra_trace else []
    if cid == "baseline":
        identity = load(run / "baseline-fingerprint.json", {}).get("contract_sha256")
    else:
        identity = state["candidates"][cid].get("measurement_fingerprint")
    traces.extend(path for path in (run / "raw" / "phase-breakdown" / cid).glob("*/capture.sqlite")
                  if identity and load(path.with_name("validated.json"), {}).get("fingerprint") == identity)
    for profile in _profiles(run, state, cid):
        snapshot = profile.get("variant") if profile.get("phase") in {"variant", "reprofile"} else profile.get("phase")
        if snapshot == cid:
            traces.extend(p for value in profile.get("raw_artifacts", [])
                          if (p := resolve_artifact(run, value))
                          and (p.suffix == ".sqlite" or p.name == "cupti-activity.json"))
    best = None
    for trace in dict.fromkeys(traces):
        if not trace.resolve().is_relative_to(run.resolve()):
            continue
        nsys = trace.suffix == ".sqlite"
        rows = _sqlite(trace.resolve(), names) if nsys else _cupti(trace, names)
        if rows:
            present = {row["range"] for row in rows}
            score = len(present), int(nsys)
            if best is None or score > best[0]:
                best = score, rows, trace, nsys, present
            if nsys and present == set(names):
                break
    if best:
        _, rows, trace, nsys, present = best
        _source_links(run, state, cid, rows)
        rows.sort(key=lambda row: row["inclusive_s"], reverse=True)
        basis = "profiled inclusive NVTX host durations"
        if nsys:
            basis += " with same-process CUDA copy and same-thread MPI overlap"
        return base | {"status": "complete" if present == set(names) else "partial",
                       "provider": "pw-nsight-systems" if nsys else "pw-cupti", "trace": str(trace),
                       "basis": basis, "ranges": rows,
                       "missing_ranges": [name for name in names if name not in present]}
    return base | {"status": "unavailable", "reason": "named ranges absent from saved captures",
                   "missing_ranges": names}
