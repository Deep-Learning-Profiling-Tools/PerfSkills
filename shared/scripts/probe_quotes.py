"""Quote a specific capability with the same router and cost history as optional acquisition."""

import re
import time

from acquisition_limits import AcquisitionTimeout, seconds
from action_matrix import controller_price, history_for, known_capabilities, price_offer, useful
from action_cost_model import client_intervals, edit_estimate, runtime, samples
from capture_history import collection_failure
from evidence_router import route
from evidence_scope import requires_roi
from experiment_support import load
from probe_information import enabled
from resource_meter import ledger, price, totals


def quotes(plan, run, state, parent, need):
    """A quote is neither a new capture nor evidence that the probe will work."""
    if not enabled(plan):
        raise ValueError("this plan does not enable decision information")
    if parent != "baseline" and not (state.get("candidates", {}).get(parent) or {}).get("result"):
        raise ValueError("quote requires a measured snapshot")
    lookup = re.fullmatch(r"inspect:(source|harness|evidence):[a-z0-9:-]{1,64}", need or "")
    if not lookup and not re.fullmatch(r"[a-z][a-z0-9-]{0,60}", need or ""):
        raise ValueError("use a capability or a read-only inspection key from the action matrix")
    needs = [need] + (["roi-attribution"] if need == "gpu-hotspot" and requires_roi(plan) else [])
    result = {"snapshot": parent, "needs": needs, "offers": []}
    if lookup:
        return _lookup(plan, run, result, need)
    if set(needs) <= known_capabilities(run, state, parent):
        return result | {"status": "already-observed"}
    routing, history = history_for(plan, run, state)
    try:
        menu = route(plan, routing, {"tool": "kernel", "reason": "compare-proposed-edits",
                                     "question_origin": "agent"}, needs, menu=True)
    except AcquisitionTimeout:
        return result | {"status": "pricing-timeout"}
    if menu.get("unknown"):
        raise ValueError("unknown profiling capability " + need)
    if menu.get("unavailable"):
        result["unavailable"] = {x["skill"]: x.get("reason") for x in menu["unavailable"]}
    if not menu.get("candidates"):
        return result | {"status": "no-capable-provider"}
    edit = edit_estimate(samples(run), intervals=client_intervals(run))
    if edit:
        result["ordinary_trial_reserve"] = edit["reserve"]
    usage = ledger(run)
    spent = totals(run, usage)
    limit = seconds(plan, run)
    deadline = runtime(plan).get("campaign_deadline")
    if deadline:
        from edit_followup import remaining
        slots = 1 if (plan.get("budget") or {}).get("flexible") else remaining(plan, state)
        reserve = slots * edit["reserve"]["wall_s"] if edit else float("inf")
        limit = min(limit, deadline - time.time() - reserve)
    for candidate in menu["candidates"]:
        provider = candidate["skill"]
        cost, record = price_offer(history, candidate, needs)
        _, penalty = price(plan, usage, spent, provider, cost["wall_s"], cost["packet_tokens"])
        offer = {"provider": provider, **cost}
        if collection_failure(state, parent, candidate["tool"]):
            offer["disposition"] = "collection-failed-on-snapshot"
        elif record.get("consecutive_failures", 0) >= 2:
            offer["disposition"] = "rolled-back"
        elif cost["reserve_s"] > limit or penalty is None:
            offer["disposition"] = "insufficient-budget-or-meter"
        elif penalty:
            offer["resource_charge"] = penalty
        result["offers"].append(offer)
    return result


def inspect(plan, run, parent, need):
    state = load(run / "experiment-state.json", {})
    if parent in (None, "current"):
        parent = (state.get("confirmed") or state.get("best") or {}).get("id") or "baseline"
    return quotes(plan, run, state, parent, need)


def _lookup(plan, run, result, action):
    history, intervals = samples(run), client_intervals(run)
    if action.startswith("inspect:evidence:assembly") and runtime(plan).get("binary_audit") is False:
        return result | {"status": "binary-audit-disabled"}
    attempts = history.get(action, []) + history.get(action + ":failed", [])
    successes = [row for row in history.get(action, []) if useful(row)]
    if attempts and not successes:
        return result | {"status": "no-usable-lookup"}
    quote = controller_price(plan, history, intervals, action)
    if not quote:
        return result | {"status": "no-local-price"}
    trial = edit_estimate(history, intervals=intervals)
    if trial:
        result["ordinary_trial_reserve"] = trial["reserve"]
    reserve = quote["reserve"]
    deadline = runtime(plan).get("campaign_deadline")
    if deadline and (not trial or time.time() + reserve["wall_s"] + trial["reserve"]["wall_s"] > deadline):
        return result | {"status": "insufficient-time"}
    usage = ledger(run)
    _, penalty = price(plan, usage, totals(run, usage), action, reserve["wall_s"], reserve["packet_tokens"])
    if penalty is None:
        return result | {"status": "insufficient-resource-budget-or-meter"}
    result["offers"].append({"provider": action, "reserve_s": reserve["wall_s"], **reserve,
                             "coverage_prior": (1+len(successes))/(2+len(attempts)), "resource_charge": penalty,
                             "cost_basis": "host-local-p80", "token_basis": quote.get("client_basis") or quote["basis"]})
    return result
