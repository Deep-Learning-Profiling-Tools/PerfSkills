"""Look for the break-even point between a local trial and work across phases."""

from application_phases import sample_for
from experiment_support import candidate_dir, load
from phase_opportunity import application_phases
from screen_outcome import ratio


def competing_phase(plan, run, state, cid, decision):
    """Report paired changes, without assigning blame or summing overlapping timers.

    Consider an alternative when an edit saves a meaningful amount in its
    target but another timer rises enough to matter to the ranking. A competing
    edit at equal cost would have to match the last gain rate or the campaign
    threshold, whichever is larger. This is a conditional hurdle, not a forecast.
    """
    meta = state["candidates"][cid]
    trial = meta.get("trial") or {}
    parent, retained = meta.get("parent"), decision.get("retained")
    if (trial.get("phase") in {None, "objective"} or
            retained not in {cid, parent} or decision.get("status") not in
            {"observed-improvement", "no-clear-change", "regression"}):
        return {}
    before, after = (sample_for(run, state, key) for key in (parent, cid))
    key = "metric" if plan["metric"].get("phase_scope") == "objective" else "wall_s"
    p, c = before.get(key), after.get(key)
    if (not p or not c or min(p, c) <= 0 or not ratio(state, parent) or not ratio(state, cid)
            or plan["metric"].get("direction", "lower") != "lower"):
        return {}
    def timers(sample):
        return {(row["phase"], row.get("timer")): row for row in
                application_phases(run, plan, sample, limit=None)}
    previous, current = timers(before), timers(after)
    changes = {k: current[k]["seconds"] - previous[k]["seconds"] for k in previous.keys() & current.keys()}
    target = trial["phase"]
    keys = [k for k in changes if k[0] == target]
    hurdle = 1 - 1 / max(1., plan["sampling"].get("practical_threshold", 1.02))
    if len(keys) != 1 or -changes[keys[0]] <= hurdle * p:
        return {}
    progress = 1 - c / p
    alternatives = current if retained == cid else previous
    rising = [k for k, delta in changes.items() if k[0] != target and delta > 0 and
              (delta / p > hurdle or progress <= hurdle < progress + delta / p)
              and alternatives[k]["share"] > max(hurdle, progress)]
    if not rising:
        # A gain in one scope is also a useful comparison for remaining work.
        # Open a source route when a different measured phase could match it.
        if retained != cid or decision["status"] != "observed-improvement":
            return {}
        remaining = [k for k in changes if k[0] != target and current[k]["share"] > max(hurdle, progress)]
        if not remaining:
            return {}
        other = max(remaining, key=lambda k: (current[k]["share"], k[0]))
        packet = load(candidate_dir(run, parent) / "evidence.json", {}).get("agent") or {}
        prior = (packet.get("decision") or {}).get("next_trial") or {}
        if (prior.get("phase") == other[0] and abs(changes[other]) <= hurdle * p):
            return {}
        return {"action": "inspect-phase", "parent": retained, "phase": other[0],
                "equal_cost_cut_pct": round(100 * max(hurdle, progress) / current[other]["share"], 1)}
    other = max(rising, key=lambda k: (alternatives[k]["share"], changes[k], k[0]))
    return {"action": "compare-edit-scopes", "parent": retained, "phase": other[0],
            "phase_delta_s_vs_parent": {
                target: round(changes[keys[0]], 6), other[0]: round(changes[other], 6)},
            "equal_cost_cut_pct": round(100 * max(hurdle, progress) / alternatives[other]["share"], 1)}
