"""Use ordinary screens to decide when to look beyond the current edit tier."""

from statistics import median

from application_phases import sample_for
from phase_opportunity import application_phases
from screen_outcome import ratio
from selection_objective import kernel_mode

TIERS = ("local", "dataflow", "algorithm")
MIN_PHASE_SHARE = .15


def active(plan):
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    return (runtime.get("edit_policy") == "phase-tier-v1"
            and (plan.get("sampling") or {}).get("measurement_policy") == "single-or-two-v3")


def _phases(plan, run, state, snapshot):
    if kernel_mode(state):
        return []
    return application_phases(run, plan, sample_for(run, state, snapshot))


def trial_metadata(plan, run, state, parent, spec):
    if not spec:
        return {}
    if not active(plan):
        raise ValueError("--trial requires the adaptive edit policy")
    tier, sep, phase = spec.partition(":")
    if tier not in TIERS or (sep and not phase):
        raise ValueError("--trial expects local|dataflow|algorithm[:measured phase]")
    phase = phase or "objective"
    if phase != "objective" and phase not in {row["phase"] for row in _phases(plan, run, state, parent)}:
        raise ValueError("--trial phase must be a delivered timer for " + parent)
    return {"trial": {"tier": tier, "phase": phase}}


def _gain(state, cid, meta):
    result = meta.get("result") or {}
    ranking = result.get("ranking") or {}
    if (result.get("confidence") == "independent-final-pairs" or ranking.get("diagnostic_disagreement")
            or ranking.get("status") in {"invalid", "unstable", "resolution-limited"}):
        return None
    candidate, parent = ratio(state, cid), ratio(state, meta.get("parent"))
    return 1 - parent / candidate if candidate and parent else None


def _alternative_tier(candidates, state, parent, trial, hurdle):
    """Compare the same phase along the retained ancestry, using actual screening costs."""
    ancestry = {"baseline"}
    while parent in candidates and parent not in ancestry:
        ancestry.add(parent)
        parent = candidates[parent]["parent"]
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
    return next((tier for tier in TIERS[TIERS.index(trial["tier"]) + 1:] if tier not in scores), None)


def next_trial(plan, run, state, cid, decision):
    """Send one advisory hint when a pair of comparable screens stops making progress."""
    if not active(plan) or decision.get("status") not in {"regression", "no-clear-change"}:
        return {}
    candidates = state.get("candidates") or {}
    meta = candidates.get(cid) or {}
    parent, trial = meta.get("parent"), meta.get("trial")
    retained = decision.get("retained")
    if (ratio(state, retained) or 0) < 1:
        retained = "baseline"
    if parent != retained:
        return {}
    hurdle = 1 - 1 / max(1., plan["sampling"].get("practical_threshold", 1.02))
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
        tier = _alternative_tier(candidates, state, parent, trial, hurdle)
        if tier:
            return {"tier": tier, "phase": target, "parent": parent}
    return {}
