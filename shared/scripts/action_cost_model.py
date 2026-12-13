"""Estimate the costs of concrete controller actions from measured calls."""

import json
import math
import socket
from statistics import median
import time

from action_value import RESOURCES, vector
from experiment_support import load


def runtime(plan):
    return ((plan.get("profiling") or {}).get("skill_runtime") or {})


def action_key(args):
    if args.command == "inspect":
        key = f"inspect:{args.section}:{args.group or 'summary'}"
        if key == "inspect:source:summary" and getattr(args, "target", None):
            return "inspect:source:slice"
        if key == "inspect:evidence:assembly":
            if getattr(args, "against", None):
                key += ":compare"
            if getattr(args, "instructions", 0):
                key += ":page"
        return key
    if args.command == "evidence":
        question = ",".join(sorted(set(args.need))) or args.evidence or ("phase" if args.phase else "recipe")
        return f"evidence:{args.provider or 'auto'}:{question}"
    if args.command == "check":
        return "check:build" if args.build_only else "check:observe" if args.observe else "check"
    return args.command


def _path(run):
    return run / "raw/experiment/action-costs.jsonl"


def record(plan, run, args, wall_s, request, response, status):
    key = action_key(args)
    settings = runtime(plan)
    binary = key.startswith("inspect:evidence:assembly")
    enabled = settings.get("decision_value", settings.get("edit_policy") in {"phase-tier-v2", "phase-tier-v3", "phase-tier-v4"})
    if settings.get("decision_value") is False or args.command == "usage":
        return
    if binary and settings.get("binary_audit") is False:
        return
    if not enabled and key != "plan-edit" and not binary:
        return
    # This is a wire-size proxy rather than a measurement of model reasoning,
    # cache billing, or the LLM's closed-loop response latency.
    tokens = math.ceil((len(request.encode()) + len(response.encode())) / 4)
    if status == "evidence-recommended":
        key = "prepare-batch:price-only"
    elif status in {"failed", "blocked"} and settings.get("information_policy"):
        key += ":failed"
    row = dict(key=key, host=socket.gethostname(), wall_s=wall_s, packet_tokens=tokens,
               status=status, token_basis="estimated-utf8-bytes-over-4")
    try:
        path = _path(run)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        # Accounting can be missing without invalidating a completed action.
        return


def _rows(run):
    path = _path(run)
    rows, host = [], socket.gethostname()
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
                if row["host"] == host:
                    rows.append(row)
            except (ValueError, KeyError):
                continue
    return rows


def samples(run):
    result = {}
    for row in _rows(run):
        result.setdefault(row["key"], []).append(row)
    return result


def record_client_window(run, usage, total):
    """Count an optional client interval only when it brackets one controller action."""
    rows = _rows(run)
    host, now = socket.gethostname(), time.monotonic()
    previous = usage.get("action_checkpoint") or {}
    if (previous.get("host") == host and previous.get("index") == len(rows)-1
            and now >= previous["time"] and total > previous["tokens"]):
        observed = usage.setdefault("action_intervals", {}).setdefault(host, {})
        action = rows[-1]["key"]
        window = observed.setdefault(action, [])
        window.append({"wall_s": now - previous["time"], "packet_tokens": total - previous["tokens"]})
        del window[:-20]
    usage["action_checkpoint"] = {"host": host, "time": now, "index": len(rows), "tokens": total}


def client_intervals(run):
    return (load(run / "session-usage.json", {}).get("action_intervals") or {}).get(socket.gethostname(), {})


def percentile80(values):
    ordered = sorted(values)
    return ordered[math.ceil(.8 * len(ordered)) - 1]


def estimate(history, action, quote=None, *, intervals=None):
    recent = history.get(action, [])[-20:]
    client = (intervals or {}).get(action, [])
    if quote is not None:
        quoted = dict(zip(RESOURCES, vector(quote, "cost quote"), strict=True))
    else:
        quoted = None
    if not recent:
        return ({"reserve": quoted, "p50": None, "samples": 0, "basis": "declared-prior"}
                if quoted is not None else None)
    reserve, typical = {}, {}
    for key in RESOURCES:
        values = [row[key] for row in recent]
        tail = percentile80(values)
        typical[key] = median(values)
        reserve[key] = max(tail, quoted[key]) if quoted is not None else tail
        if client:
            reserve[key] = max(reserve[key], percentile80([row[key] for row in client]))
    return {"reserve": reserve, "p50": typical, "samples": len(recent),
            "basis": "controller-wall-and-estimated-packet-size",
            **({"client_intervals": len(client),
                "client_basis": "elapsed-interval-and-cumulative-token-delta-around-one-action"} if client else {})}


def edit_estimate(history, quote=None, *, intervals=None):
    """Reserve candidate preparation plus evaluation when both have local samples."""
    preparation = "prepare-batch" if history.get("prepare-batch") else "prepare"
    stages = [estimate(history, action, intervals=intervals) for action in (preparation, "evaluate")]
    if any(stage is None for stage in stages):
        return estimate({}, "edit", quote)
    quoted = dict(zip(RESOURCES, vector(quote, "edit cost quote"), strict=True)) if quote is not None else {}
    reserve = {key: max(quoted.get(key, 0), sum(stage["reserve"][key] for stage in stages)) for key in RESOURCES}
    typical = {key: sum(stage["p50"][key] for stage in stages) for key in RESOURCES}
    return {"reserve": reserve, "p50": typical, "samples": min(stage["samples"] for stage in stages),
            "basis": "measured-preparation-plus-evaluation"}


def initialize_cost(initialize, argv):
    """Record initialization in its own run when the controller identity exists."""
    from types import SimpleNamespace
    from experiment_support import REPO
    started = time.monotonic()
    result = initialize(argv[2:])
    encoded = json.dumps(result, separators=(",", ":"))
    if result.get("controller"):
        path = REPO / result["controller"]
        plan = load(path, {})
        if runtime(plan).get("information_policy"):
            record(plan, path.parent, SimpleNamespace(command=argv[1]), time.monotonic()-started,
                   " ".join(argv[1:]), encoded, result.get("status"))
    return encoded
