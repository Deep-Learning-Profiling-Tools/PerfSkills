"""Use ordinary screens to decide when to look beyond the current edit tier."""

from statistics import median

from application_phases import sample_for
from edit_forecast import TIERS, trial_metadata
from phase_opportunity import application_phases, process_breakdown
from screen_outcome import describe, ratio
from selection_objective import kernel_mode

MIN_PHASE_SHARE = .15
LINEAGE_POLICY = "phase-tier-v4"


def active(plan):
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    return (runtime.get("edit_policy") in {"phase-tier-v1", "phase-tier-v2", "phase-tier-v3", LINEAGE_POLICY}
            and (plan.get("sampling") or {}).get("measurement_policy") == "single-or-two-v3")


def _phases(plan, run, state, snapshot):
    if kernel_mode(state):
        return []
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    limit = None if runtime.get("edit_policy") in {"phase-tier-v3", LINEAGE_POLICY} else 3
    return application_phases(run, plan, sample_for(run, state, snapshot), limit=limit)


def _gain(state, cid, meta):
    result = meta.get("result") or {}
    ranking = result.get("ranking") or {}
    if (result.get("confidence") == "independent-final-pairs" or ranking.get("diagnostic_disagreement")
            or ranking.get("status") in {"invalid", "unstable", "resolution-limited"}):
        return None
    candidate, parent = ratio(state, cid), ratio(state, meta.get("parent"))
    return 1 - parent / candidate if candidate and parent else None


def _ancestry(candidates, parent):
    ancestry = {"baseline"}
    while parent in candidates and parent not in ancestry:
        ancestry.add(parent)
        parent = candidates[parent]["parent"]
    return ancestry


def _alternative_tier(candidates, state, parent, trial, hurdle, *, explore_order=True):
    """Compare the same phase along the retained ancestry, using actual screening costs."""
    ancestry = _ancestry(candidates, parent)
    rates = {tier: [] for tier in TIERS if tier != trial["tier"]}
    for cid, meta in candidates.items():
        other = meta.get("trial") or {}
        tier = other.get("tier")
        if meta["parent"] in ancestry and other.get("phase") == trial["phase"] and tier in rates:
            gain = _gain(state, cid, meta)
            cost = (meta.get("result") or {}).get("screen_cost_s")
            if gain is not None and cost and cost > 0:
                rates[tier].append((gain - hurdle) / cost)
    scores = {tier: median(rows[-8:]) for tier, rows in rates.items() if len(rows) >= 2}
    positive = {tier: score for tier, score in scores.items() if score > 0}
    if positive:
        return max(positive, key=positive.get)
    if explore_order:
        return next((tier for tier in TIERS[TIERS.index(trial["tier"]) + 1:] if tier not in scores), None)
    return None


def _lineage_hint(plan, run, state, cid, retained, hurdle, *, refresh=False):
    """Carry weak screens across provisional leaders on the same search path."""
    candidates = state.get("candidates") or {}
    ancestry = _ancestry(candidates, retained)
    if candidates[cid].get("parent") not in ancestry:
        return {}

    misses = 0
    explored = set()
    order = list(candidates)
    for key in reversed(order[:order.index(cid) + 1]):
        candidate = candidates[key]
        if candidate.get("parent") not in ancestry or _gain(state, key, candidate) is None:
            if key == cid:
                return {}
            continue
        if describe(plan, state, key)["status"] == "observed-improvement":
            break
        tagged = candidate.get("trial") or {}
        explored.update(tagged.get("phases") or [tagged.get("phase", "objective")])
        misses += 1
        if misses > 2 and not refresh:
            return {}
    if misses < 2 or misses % 2:
        return {}
    phases = _phases(plan, run, state, retained)
    if misses > 2:
        hint = {"action": "compare-edit-scopes", "parent": retained, "weak_screens": misses}
        if phases:
            hint["phase_seconds"] = {row["phase"]: round(row["seconds"], 6) for row in phases[:2]}
        prior = (candidates.get(retained) or {}).get("parent")
        prior_ratio, leader_ratio = ratio(state, prior), ratio(state, retained)
        if prior_ratio and leader_ratio and (1 - hurdle) * leader_ratio <= prior_ratio <= leader_ratio:
            hint["near_tie_parent"] = prior
            hint["near_tie_cut_pct_to_lead"] = round(100 * (1 - (1 - hurdle) * prior_ratio / leader_ratio), 2)
        return hint
    sample = sample_for(run, state, retained)
    process = process_breakdown(run, plan, sample)
    minimum_share = MIN_PHASE_SHARE * (process["inside_s"] / sample["wall_s"] if process else 1)
    if phases and "objective" in explored:
        explored.add(phases[0]["phase"])
    alternative = next((row for row in phases if row["phase"] not in explored
                        and row["share"] > hurdle and row["share"] >= minimum_share), None)
    if alternative:
        return {"action": "inspect-phase", "phase": alternative["phase"],
                "phase_s": round(alternative["seconds"], 6), "parent": retained}
    trial = candidates[cid].get("trial")
    if trial and (tier := _alternative_tier(candidates, state, retained, trial, hurdle, explore_order=False)):
        return {"action": "try-tier", "tier": tier, "phase": trial["phase"], "parent": retained}
    return {"action": "compare-edit-scopes", "parent": retained}


def next_trial(plan, run, state, cid, decision):
    """Reprice live proposals before falling back to the measured lineage."""
    if not active(plan):
        return {}
    candidates = state.get("candidates") or {}
    meta = candidates.get(cid) or {}
    from edit_leverage import enabled as leverage
    from edit_followup import reconsider, remaining
    ranked = leverage(plan)
    if ranked and (remaining(plan, state) < 1 or decision.get("declared_followup")):
        return {}
    if ranked and meta and _gain(state, cid, meta) is not None:
        if alternate := reconsider(plan, state, cid, decision):
            return alternate
        from tier_comparison import competing_phase
        if not kernel_mode(state) and (alternate := competing_phase(plan, run, state, cid, decision)):
            return alternate
    if decision.get("status") not in {"regression", "no-clear-change"}:
        return {}
    parent, trial = meta.get("parent"), meta.get("trial")
    retained = decision.get("retained")
    if (ratio(state, retained) or 0) < 1:
        retained = "baseline"
    hurdle = 1 - 1 / max(1., plan["sampling"].get("practical_threshold", 1.02))
    if plan["profiling"]["skill_runtime"]["edit_policy"] == LINEAGE_POLICY:
        return _lineage_hint(plan, run, state, cid, retained, hurdle, refresh=ranked) if meta else {}
    if parent != retained:
        return {}
    current_gain = _gain(state, cid, meta)
    if current_gain is None or current_gain > hurdle:
        return {}
    previous = []
    explored = set()
    for other_id, other in candidates.items():
        if other_id == cid:
            break
        if other.get("parent") != parent:
            continue
        gain = _gain(state, other_id, other)
        if gain is None:
            continue
        tag = other.get("trial")
        if tag:
            explored.add(tag["phase"])
        if tag == trial:
            previous.append(gain)
    # A third similar miss adds no new recommendation.
    if not previous or previous[-1] > hurdle or (len(previous) > 1 and previous[-2] <= hurdle):
        return {}
    phases = _phases(plan, run, state, parent)
    target = trial["phase"] if trial else "objective"
    if phases:
        current = phases[0]["phase"] if target == "objective" else target
        alternative = next((row for row in phases if row["phase"] != current
                            and row["phase"] not in explored and row["share"] >= MIN_PHASE_SHARE), None)
        if alternative:
            return {"phase": alternative["phase"], "phase_s": round(alternative["seconds"], 6),
                    "parent": parent}
    if trial:
        legacy_order = plan["profiling"]["skill_runtime"]["edit_policy"] == "phase-tier-v1"
        tier = _alternative_tier(candidates, state, parent, trial, hurdle, explore_order=legacy_order)
        if tier:
            return {"tier": tier, "phase": target, "parent": parent}
        if not legacy_order and plan["profiling"]["skill_runtime"].get("decision_value") is not False:
            return {"action": "plan-edit", "phase": target, "parent": parent}
    return {}
