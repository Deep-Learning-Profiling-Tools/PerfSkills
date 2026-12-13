"""Estimate the value of learning from the current branch, using measured progress."""

import math


def refined(plan):
    return (plan.get("profiling", {}).get("skill_runtime") or {}).get("decision_policy") == "budgeted-lookahead-v3"


def recent(state, row=None):
    rows = [(m.get("result") or {}) for m in state.get("candidates", {}).values() if m.get("result")]
    if row:
        rows = [r for r in rows if r.get("id") != row.get("id")] + [row]
    return rows[-5:]


def misses(state, row, threshold=1.02):
    count = 0
    for sample in reversed(recent(state, row)):
        if not (sample.get("correctness") or {}).get("passed"):
            break
        rank = sample.get("ranking") or {}
        point = (sample.get("improvement") or {}).get("point")
        if point is None or point >= max(1., rank.get("incumbent_at_screen") or 1.) * threshold:
            break
        count += 1
    return count


def repeated_branch_loss(state, row):
    """Check whether two linked correct edits missed the incumbent even at their upper bounds."""
    parent = (state.get("candidates", {}).get(row["id"]) or {}).get("parent")
    prior = (state.get("candidates", {}).get(parent) or {}).get("result") or {}
    for sample in (row, prior):
        ranking = sample.get("ranking") or {}
        envelope = ranking.get("speedup_envelope")
        if (not (sample.get("correctness") or {}).get("passed") or not envelope
                or envelope[1] >= max(1., ranking.get("incumbent_at_screen") or 1.)):
            return False
    return True


def plateau_questions(plan, nature, acquisition):
    if "gpu-idle-visible" in nature:
        options = [["sync", "launch-overhead"], ["call-context"], ["transfer"]]
    else:
        options = [["instruction-stalls"], ["memory-bandwidth", "gpu-occupancy"],
                   ["causal-stall-attribution"]]
        if refined(plan):
            options += [["gpu-pc", "instruction-stalls"], ["gpu-source-line", "instruction-stalls"]]
    options += acquisition.get("question_alternatives") or []
    if "gvprof" in ((plan.get("profiling") or {}).get("artifacts") or []):
        options.append(["value-redundancy"])
    return [list(q) for q in dict.fromkeys(tuple(sorted(q)) for q in options if q)]


def opportunity(plan, run, state, target):
    """A timing fraction is an Amdahl removal bound, never a Roofline prediction."""
    from region_leverage import active_capture
    profile = active_capture(plan, run, state, target)
    if not profile:
        return None
    wall = profile["totals"]["wall_time_s"]
    seconds = max(h["self_time_s"] for h in profile["hotspots"] if h.get("kind") == "gpu-kernel"
                  and type(h.get("self_time_s")) in (int, float) and 0 < h["self_time_s"] <= wall)
    return seconds / wall


def gains(plan, state, rows):
    from decision_learning import incumbent_gain
    from selection_objective import policy_row
    rows = [policy_row(state, row) for row in rows]
    prior = math.log(max(1.001, plan.get("sampling", {}).get("practical_threshold", 1.02)))
    observed = [g for row in rows if (g := incumbent_gain(row)) is not None]
    weights = [2. ** (i-len(observed)+1) for i in range(len(observed))]
    estimate = (prior + sum(w*g for w,g in zip(weights, observed))) / (1+sum(weights))
    positives = [g for g in observed if g > 0]
    return {"edit_gain": estimate, "win_magnitude": max([prior] + positives),
            "stable_screens": len(observed), "positive_screens": len(positives),
            "progress_basis": "recent-decayed-correct-observations" if observed else "cold-prior"}
