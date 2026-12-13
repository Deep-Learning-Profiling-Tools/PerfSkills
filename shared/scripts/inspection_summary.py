"""Keep routine inspections focused on source changes, errors and measured outcomes."""

import json
import re
from pathlib import Path
from brief_facts import token_counter
from experiment_support import load


def harness(run, plan):
    """One unprofiled reference, one contract. Full provenance stays in --group detail."""
    from selection_objective import summary
    from startup_provenance import visibility
    state = load(run / "experiment-state.json", {})
    timing = load(run / "baseline-timing.json", {})
    sample = timing.get("sample") or {}
    execution = plan.get("execution") or {}
    settings = (plan.get("profiling") or {}).get("skill_runtime") or {}
    return {"snapshot": "baseline", "selection_objective": summary(state),
            "command": execution.get("command"), "build": execution.get("build"),
            "metric": plan.get("metric"), "oracle": plan.get("oracle"),
            "reported": load(run / "application-facts.json", {}).get("facts", []),
            "baseline_metric": sample.get("metric"), "wall_s": sample.get("wall_s"),
            "correct": (sample.get("oracle") or {}).get("passed"),
            "qualification": (timing.get("qualification") or {}).get("status"),
            "provider": load(run / "baseline-acquisition.json", {}).get("provider"),
            "edit_policy": settings.get("edit_policy"), "ranking": settings.get("proposal_ranking"),
            "gpu_visibility": visibility(run), "expand": "--group detail"}


def patch_regions(run, cid, limit=4, *, literal=False):
    path = run / "candidates" / cid / "change.patch"
    if not path.is_file():
        return []
    file, regions, group, old, new = None, [], None, 0, 0
    for line in path.read_text().splitlines():
        if line.startswith("+++ candidate/"):
            file = line.removeprefix("+++ candidate/")
        match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match:
            a,_,c,_ = match.groups()
            old,new,group = int(a),int(c),None
        elif file and line[:1] in {"+", "-"} and not line.startswith(("+++", "---")):
            if group is None:
                group = {"file": file, "parent": [old,0], "candidate": [new,0]}
                if literal:
                    group.update(removed=[], added=[])
                regions.append(group)
            index = "candidate" if line.startswith("+") else "parent"
            group[index][1] += 1
            if literal:
                group["added" if index == "candidate" else "removed"].append(line[1:])
            new += line.startswith("+")
            old += line.startswith("-")
        elif line.startswith(" "):
            old,new,group = old+1,new+1,None
    return regions[:limit]


def benchmarks(run, state, limit, offset=0):
    rows = [(cid, m) for cid,m in state.get("candidates", {}).items() if m.get("result")]
    items = []
    for cid,m in rows[offset:offset+min(limit,10)]:
        result = m["result"]
        record = {"id": cid, "parent": m["parent"], "mechanism": m.get("mechanism"),
                  "correct": (result.get("correctness") or {}).get("passed"), "runs": result.get("runs"),
                  "metric": (result.get("metric") or {}).get("median"),
                  "speedup": (result.get("improvement") or {}).get("point"),
                  "quality": (result.get("ranking") or {}).get("status")}
        if m.get("objective_result"):
            record["selection"] = {k:m["objective_result"].get(k) for k in ("seconds","speedup","status")}
        items.append(record)
    counter,_ = token_counter()
    while len(items)>1 and counter(json.dumps(items,separators=(",",":"))) > 700:
        items.pop()
    end = offset+len(items)
    return {"candidates": items, "total": len(rows), "next_offset": end if end<len(rows) else None,
            "detail": "inspect --section benchmarks --candidate ID --group detail"}


def failure(path, limit=3, *, head=0):
    """Read bounded diagnostics from the saved output streams."""
    path = Path(path)
    driver = re.compile(r"\b(?:CUDA|HIP)(?:\s+Error\s*\[|_ERROR_|Error[A-Z])", re.I)
    error = re.compile(r"fatal error|error\s*:|undefined reference|not declared|No such file|not found|"
                       r"could not start|is undefined|"
                       r"segmentation fault|signal:\s+\S|illegal memory access", re.I)
    selected = []
    for log in (path, path.with_name(path.name.replace(".stderr.txt", ".stdout.txt"))):
        if not log.is_file():
            continue
        with log.open("rb") as stream:
            prefix = stream.read(head)
            stream.seek(max(len(prefix), log.stat().st_size - 16384))
            output = prefix + b"\n" + stream.read(16384)
            for line in output.decode(errors="replace").splitlines():
                if (error.search(line) or driver.search(line)) and line.strip() not in selected:
                    selected.append(line.strip())
    selected.sort(key=lambda line: ("undefined reference" not in line, not driver.search(line)))
    selected = selected[:limit]
    return " | ".join(line[:350] for line in selected)


def build_failure(run, candidate, path):
    from source_inspect import missing_definition
    detail = failure(path)
    if header := missing_definition(Path(run), candidate, detail):
        return f"{detail} | check {header}"
    if missing := re.search(r"undefined reference to [^\w]?([\w.$@]+)", detail):
        return f"{detail} | inspect --section harness --group link --candidate {candidate} --target {missing[1]}"
    return detail
