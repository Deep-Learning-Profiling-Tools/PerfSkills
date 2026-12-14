"""Connect pre-edit counterfactuals to this campaign's measurements and costs."""

import json
import re
import time

from action_cost_model import client_intervals, runtime, samples
from action_matrix import controller_price
from action_value import RESOURCES, choose, vector
from edit_forecast import forecast, scope_context
from experiment_support import load, write
from rewrite_evidence import identity
from skill_binding import digest

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._,+-]{0,95}")


def _options(spec, name):
    options = spec.get(name, [])
    if not isinstance(options, list) or len(options) > 6:
        raise ValueError(f"{name} accepts at most six objects")
    names = set()
    for item in options:
        key = item.get("name") if isinstance(item, dict) else None
        if not isinstance(key, str) or not _NAME.fullmatch(key) or key in names:
            raise ValueError(f"{name} require distinct short names")
        names.add(key)
    return options


def run_decision(plan, run, snapshot, encoded):
    settings = runtime(plan)
    if settings.get("decision_value") is False:
        raise ValueError("decision value is disabled for this plan")
    if len(encoded.encode()) > 14000:
        raise ValueError("plan-edit expects a compact model of the next decision")
    spec = json.loads(encoded)
    if not isinstance(spec, dict):
        raise ValueError("plan-edit model must be a JSON object")
    state = load(run / "experiment-state.json", {})
    snapshot = snapshot or (state.get("best") or {}).get("id") or "baseline"
    stamp = identity(state, snapshot)
    if not stamp:
        raise ValueError("plan-edit requires a measured snapshot")
    context = scope_context(plan, run, state, snapshot)
    options = _options(spec, "edits")
    forecast_context = context
    if any("measured_work" in edit for edit in options):
        from action_value import _probabilities
        from edit_leverage import threshold
        from region_leverage import measured_targets
        from screen_outcome import ratio
        incumbent = (state.get("confirmed") or state.get("best") or {}).get("id") or "baseline"
        parent_ratio, best_ratio = ratio(state, snapshot), ratio(state, incumbent)
        if not parent_ratio or not best_ratio:
            raise ValueError("measured_work requires a correct parent and measured incumbent")
        row = ((state.get("candidates") or {}).get(snapshot) or {}).get("result") or {}
        quality = row.get("ranking") or {}
        if quality.get("status") in {"invalid", "unstable", "resolution-limited"}:
            raise ValueError("measured_work requires a reliable parent screen")
        if (plan.get("metric") or {}).get("direction", "lower") != "lower":
            raise ValueError("measured_work requires a lower-is-better objective")
        targets = {} if quality.get("diagnostic_disagreement") else measured_targets(plan, run, state, snapshot)
        context["incumbent"] = {"id": incumbent, "parent_over_incumbent": max(1., parent_ratio, best_ratio) / parent_ratio,
                                "practical_cut": threshold(plan)}
        forecast_context = context | {"worlds": len(_probabilities(spec["prior"], [])), "work_targets": targets}
    if spec.get("source"):
        from source_definition import inspect
        source = inspect(run, plan, snapshot, spec["source"])
        context["source_shape"] = {"symbol": source.get("symbol"), "content_id": source.get("content_id"),
                                   **(source.get("structure") or {})}
        forecast_context["source_shape"] = context["source_shape"]
    history = samples(run)
    intervals = client_intervals(run)
    edits, probes, missing, records = [], [], [], []
    for kind in ("edits", "probes"):
        for trial in options if kind == "edits" else _options(spec, kind):
            action = trial.get("action") or ("edit" if kind == "edits" else None)
            if not isinstance(action, str) or not _NAME.fullmatch(action):
                raise ValueError("supply an action key for each probe")
            if action.startswith("inspect:evidence:assembly") and settings.get("binary_audit") is False:
                missing.append({"name": trial["name"], "action": action, "reason": "binary-audit-disabled"})
                continue
            cost = controller_price(plan, history, intervals, action, trial.get("cost"))
            if not cost:
                missing.append({"name": trial["name"], "action": action, "reason": "unquoted-action-cost"})
                continue
            item = {"name": trial["name"], "cost": cost["reserve"]}
            record = item | {"kind": kind, "action": action, "forecast": cost}
            if kind == "edits":
                gains, constraints = forecast(trial, forecast_context)
                edits.append(item | {"gain": gains})
                records.append(record | constraints)
            else:
                probes.append(item | {"likelihood": trial["likelihood"]})
                records.append(record | ({"assembly": trial["assembly"]} if trial.get("assembly") else {}))
    decision = choose(spec["prior"], edits, probes, spec["budget"], spec["prices"])
    document = {"snapshot": snapshot, "fingerprint": stamp, "context": context,
                "options": records, "missing": missing, **decision,
                "model_basis": "agent-declared-hypotheses-and-bounded-cost-forecasts"}
    if spec.get("conditioned_on"):
        document["conditioned_on"] = spec["conditioned_on"]
    token = digest([snapshot, stamp, spec, document])[:16]
    artifact = run / "decisions" / (token + ".json")
    created = (load(artifact, {}) or {}).get("created_ns") or time.time_ns()
    write(artifact, document | {"model": spec, "created_ns": created})
    return document | {"decision_id": token, "artifact": str(artifact)}


def after_audit(plan, run, decision_id, audit_id):
    """Update a previously recorded decision using its named binary observation."""
    if runtime(plan).get("binary_audit") is False:
        raise ValueError("binary audit is disabled for this plan")
    if not re.fullmatch(r"[a-f0-9]{16}", decision_id) or not re.fullmatch(r"[a-f0-9]{20}", audit_id or ""):
        raise ValueError("resume requires a saved decision ID and assembly audit ID")
    previous = load(run / "decisions" / (decision_id + ".json"), {})
    audit = load(run / "assembly" / ("audit-" + audit_id + ".json"), {})
    state = load(run / "experiment-state.json", {})
    if (not previous or not audit or previous["choice"] != "observe"
            or identity(state, previous["snapshot"]) != previous["fingerprint"]):
        raise ValueError("no matching live observation decision")
    if (audit.get("started_ns") or 0) <= (previous.get("created_ns") or 0):
        raise ValueError("assembly observation must follow the saved decision")
    model = previous["model"]
    chosen = previous["probe"]
    source = next(probe for probe in model["probes"] if probe["name"] == chosen)
    expected = source.get("assembly") or {}
    fields = ("snapshot", "against", "target", "claim", "arch", "against_target")
    if (not all(expected.get(key) for key in fields[:5]) or len(source["likelihood"]) != 2
            or any(expected.get(key) != audit.get(key) for key in fields)):
        raise ValueError("audit must match the preregistered assembly claim and architecture")
    from assembly_evidence import current_audit
    if not current_audit(plan, run, state, audit):
        raise ValueError("stale assembly audit")
    likelihood = source["likelihood"][0 if audit["supported"] else 1]
    posterior = [p * q for p, q in zip(model["prior"], likelihood, strict=True)]
    total = sum(posterior)
    if total == 0:
        raise ValueError("observed result had zero probability; revise the hypothesis model")
    reserved = next(item["cost"] for item in previous["options"]
                    if item["kind"] == "probes" and item["name"] == chosen)
    budget = vector(model["budget"], "budget")
    cost = vector(reserved, "reserved cost")
    budget = dict(zip(RESOURCES, (b - c for b, c in zip(budget, cost, strict=True)), strict=True))
    result = run_decision(plan, run, previous["snapshot"], json.dumps(model | {
        "prior": [p / total for p in posterior], "budget": budget,
        "probes": [probe for probe in model["probes"] if probe["name"] != chosen],
        "conditioned_on": {"decision_id": decision_id, "audit_id": audit_id, "probe": chosen},
    }))
    return result | {"posterior": [p / total for p in posterior]}
