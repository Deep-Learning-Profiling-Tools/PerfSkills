"""Compare a continuation with the retained leader without launching another trial."""

from edit_leverage import enabled, threshold
from screen_outcome import ratio


def remaining(plan, state):
    ceiling = (plan.get("budget") or {}).get("iterations")
    if not ceiling:
        return float("inf")
    return ceiling - sum(bool(row.get("result")) for row in state["candidates"].values())


def boundary(plan, state, cid, decision):
    """Give slower correct branches a price, never a fictitious speedup."""
    if not enabled(plan) or remaining(plan, state) < 1:
        return {}
    if decision.get("status") not in {"regression", "observed-improvement", "no-clear-change"}:
        return {}
    meta = state["candidates"][cid]
    comparison = meta.get("leverage")
    winner = comparison["options"][comparison["order"][0]] if comparison else {}
    follow_up = winner.get("follow_up")
    current = ratio(state, cid)
    best = ratio(state, decision.get("retained"))
    if not current or not best or (current >= best and not follow_up):
        return {}
    # A follow-up has to make up the current gap and clear the practical
    # threshold. This comparison uses unprofiled times for application goals.
    cut = 1 - (1 - threshold(plan)) * current / max(best, current)
    note = {"followup_cut_pct_to_lead": round(100 * cut, 2)}
    if follow_up:
        note["declared_followup"] = follow_up[:90]
    return note


def reconsider(plan, state, cid, decision):
    """Reprice only real, untried alternatives on their original parent.

    A loss or near-tie can release a second hypothesis immediately. Never
    transplant an old kernel percentage onto a different source snapshot.
    """
    if decision.get("status") not in {"no-clear-change", "regression"}:
        return {}
    candidates = state["candidates"]
    meta = candidates[cid]
    comparison = meta.get("leverage") or {}
    if not comparison or comparison["options"][comparison["order"][0]].get("follow_up"):
        return {}
    parent = comparison["parent"]
    reference = ratio(state, parent)
    incumbent = ratio(state, decision.get("retained"))
    if not reference or not incumbent:
        return {}
    attempted = set()
    for key, item in candidates.items():
        if item.get("parent") == parent:
            attempted.add(item.get("mechanism"))
        if key == cid:
            break
    relative = max(1., incumbent, reference) / reference
    priced = []
    for row in comparison["options"]:
        if row["mechanism"] in attempted or (row.get("follow_up") and remaining(plan, state) < 2):
            continue
        excess = 1 - relative * (1 - row["parent_cut"]) - threshold(plan)
        valid = row["p_valid"] * row.get("premise_probability", 1.)
        value = excess * valid / max(row["time_factor"], row["token_factor"])
        if value > 0:
            priced.append((value, row))
    if not priced:
        return {}
    score, choice = max(priced, key=lambda pair: pair[0])
    return {"action": "compare-untried-edit", "parent": parent,
            "tier": choice["tier"], "phase": choice["phase"], "mechanism": choice["mechanism"][:90],
            "modeled_score_pct": round(100 * score, 4)}
