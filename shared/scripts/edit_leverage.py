"""Rank agent proposals on one measured parent. Never infer an edit from a workload name."""

import math
from types import SimpleNamespace

from edit_forecast import forecast, phase_names, scope_context
from edit_tiers import LINEAGE_POLICY, active
from screen_outcome import ratio
from selection_objective import kernel_mode


def enabled(plan):
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    return (active(plan) and runtime.get("enabled", True) and runtime.get("edit_policy") == LINEAGE_POLICY
            and runtime.get("proposal_ranking") == "leverage-v1")


def threshold(plan):
    return 1 - 1 / max(1., plan.get("sampling", {}).get("practical_threshold", 1.02))


def batch_args(spec, options, **kwargs):
    fields = spec.split(":", 3)
    if options:
        if len(fields) != 2:
            raise ValueError("use ID:PARENT with --option, the options supply the mechanisms")
        fields.append(None)
    if len(fields) < 3:
        raise ValueError("candidate spec is ID:PARENT:MECHANISM[:DESCRIPTION]")
    return SimpleNamespace(id=fields[0], parent=fields[1], mechanism=fields[2],
                           description=fields[-1], options=options, **kwargs)


def _number(value, percentage=False):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("a numeric cut, validity and cost are required") from exc
    invalid = not 0 <= number <= 100 if percentage else number <= 0 or not math.isfinite(100 / number)
    if isinstance(value, bool) or not math.isfinite(number) or invalid:
        raise ValueError("use 0–100 for cut and validity, positive factors for time and tokens")
    return number / 100 if percentage else number


def _quote(context, option, relative, hurdle):
    label, reduction, probability, duration, tokens, mechanism = option
    first, pair, second = (s.strip() for s in mechanism.partition("=>"))
    tier, _, phase = label.partition(":")
    fixed = tier.endswith("+fixed")
    tier = tier.removesuffix("+fixed")
    if not first or len(mechanism) > 240 or (":" in label and not phase):
        raise ValueError("use a nonempty mechanism (up to 240 characters) and a known phase")
    phases = phase_names(phase, context["phase_fractions"])
    if phases is None:
        raise ValueError("use the selected parent's measured timers, scoped target or whole objective")
    phase = phases[0] if len(phases) == 1 else None
    if pair and (not second or "=>" in second or phase or fixed):
        raise ValueError("linked edits require a whole-objective quote and 'first => follow-up'")
    share = context["phase_fractions"].get(phase, 1.)
    cut, valid = _number(reduction, True), _number(probability, True)
    time_factor, token_factor = _number(duration), _number(tokens)
    # Apply the same physical constraints as plan-edit. A fixed-work bound
    # requires an explicit assertion, never an inference from the tier.
    gains, review = forecast({"tier": tier, "phase": phase, "fixed_work": fixed,
                              "gain": [share * cut]}, context)
    # relative is parent time / incumbent time. A slower branch must first
    # recover this deficit. A failed edit leaves the incumbent intact.
    saved = max(0., 1 - relative * (1 - gains[0]))
    cost = max(time_factor, token_factor)
    return {"mechanism": first, **({"follow_up": second} if pair else {}),
            **({"phases": list(phases)} if len(phases) > 1 else {}),
            "tier": tier, "phase": phase or "objective",
            "share": share, "cut": cut, "p_valid": valid, "fixed_work": fixed,
            "time_factor": time_factor, "token_factor": token_factor,
            "parent_cut": gains[0], "valid_cut_vs_leader": saved,
            "expected_cut": saved * valid, "score": valid * max(0., saved - hurdle) / cost,
            "validation_review": review["validation_review"]}


def rank(plan, run, state, parent, options):
    """Select one offered edit. The agent may still choose any edit directly."""
    if not enabled(plan):
        raise ValueError("--option requires a leverage-enabled adaptive plan")
    if not 2 <= len(options) <= 5:
        raise ValueError("compare two to five --option proposals on the same parent")
    if not kernel_mode(state) and (plan.get("metric") or {}).get("direction", "lower") != "lower":
        raise ValueError("--option models reductions in a lower-is-better objective")
    best = (state.get("confirmed") or state.get("best") or {}).get("id") or "baseline"
    measured, leader = ratio(state, parent), ratio(state, best)
    if not measured or not leader:
        raise ValueError("ranking needs a correct measured parent and incumbent")
    disagreements = []
    for key in dict.fromkeys((best, parent)):
        result = (state.get("candidates", {}).get(key) or {}).get("result") or {}
        quality = result.get("ranking") or {}
        if quality.get("status") in {"invalid", "unstable", "resolution-limited"}:
            raise ValueError("unreliable timing cannot price an edit, use a direct candidate")
        if quality.get("diagnostic_disagreement"):
            disagreements.append(key)
    relative = max(1., leader, measured) / measured
    if not math.isfinite(relative):
        raise ValueError("unusable parent/leader timing ratio")
    context = scope_context(plan, run, state, parent)
    labels = [opt[0].partition(":")[2] for opt in options]
    proxy = any(label.startswith("target-") for label in labels)
    if proxy:
        if parent in disagreements:
            raise ValueError("profile disagrees with ranking, compare using native timers or the whole objective")
        from region_leverage import measured_targets
        targets = measured_targets(plan, run, state, parent)
        if not all(label in targets for label in labels):
            raise ValueError("ROI comparisons require every option to use a measured target on this parent")
        context["phase_fractions"] = {k: v["share"] for k, v in targets.items()}
    hurdle = threshold(plan)
    proposals = [_quote(context, option, relative, hurdle) for option in options]
    if len(set(row["mechanism"] for row in proposals)) != len(proposals):
        raise ValueError("give each proposed edit its own mechanism")
    from edit_followup import remaining
    slots = remaining(plan, state)
    eligible = [i for i, row in enumerate(proposals) if slots >= (2 if row.get("follow_up") else 1)]
    if not eligible:
        raise ValueError("no proposed edit fits the remaining iteration budget")
    # Never break ties by tier. When none clears the hurdle, prefer the
    # largest expected reduction and disclose the weak comparison.
    order = sorted(eligible, key=lambda i: (
        proposals[i]["score"], proposals[i]["expected_cut"]), reverse=True)
    return {"policy": "leverage-v1", "parent": parent, "incumbent": best if leader >= 1 else "baseline",
            "hurdle": hurdle, "parent_to_incumbent": relative,
            "basis": "agent-estimates-constrained-by-parent-measurements",
            **({"diagnostic_disagreement": disagreements} if disagreements else {}),
            **({"roi_proxy": {k: targets[k]["name"] for k in labels}} if proxy else {}),
            "fixed_work_ceiling": context.get("fixed_work_ceiling"),
            "options": proposals, "order": order}


def select(plan, run, state, parent, args):
    """Turn the winning proposal into ordinary trial metadata, before editing."""
    options = getattr(args, "options", None)
    probe = getattr(args, "probe", None)
    if not options:
        if probe:
            raise ValueError("--probe requires competing --option proposals")
        return {}
    if getattr(args, "trial", None):
        raise ValueError("--option supplies its own tier, omit --trial")
    from skill_binding import digest
    key = digest([parent, options, probe])
    stored = (state["candidates"].get(args.id) or {}).get("leverage") or {}
    if stored.get("request") == key:
        comparison = stored
    else:
        comparison = rank(plan, run, state, parent, options) | {"request": key}
        if probe:
            from edit_probe import decide
            comparison["probe"] = decide(plan, run, state, comparison, probe)
    winner = comparison["options"][comparison["order"][0]]
    args.mechanism = args.description = winner["mechanism"]
    scoped = winner["phase"] != "objective" and not comparison.get("roi_proxy")
    scopes = ",".join(winner.get("phases") or ([winner["phase"]] if scoped else []))
    args.trial = winner["tier"] + (":" + scopes if scopes else "")
    return {"leverage": comparison}


def _tie(comparison):
    """The runner-up's required cut at its own validity, cost and measured share."""
    order = comparison["order"]
    if len(order) < 2:
        return {}
    first, other = (comparison["options"][i] for i in order[:2])
    if first["score"] <= 0:
        return {}
    cost = max(other["time_factor"], other["token_factor"])
    valid = other["p_valid"] * other.get("premise_probability", 1.)
    needed = first["score"] * cost / valid if valid else math.inf
    cut = 1 - (1 - comparison["hurdle"] - needed) / comparison["parent_to_incumbent"]
    ceiling = comparison.get("fixed_work_ceiling") if other["fixed_work"] else None
    limit = min(other["share"], 1 - 1 / ceiling) if ceiling else other["share"]
    if cut > limit + 1e-12 or not other["share"]:
        return {"runner_up": order[1] + 1, "tie": "outside-model-bound"}
    return {"runner_up": order[1] + 1, "cut_pct_to_tie": round(100 * cut / other["share"], 2)}


def summary(comparison):
    if not comparison:
        return {}
    rows, order = comparison["options"], comparison["order"]
    winner = rows[order[0]]
    return {"leverage": {"pick": order[0] + 1, "mechanism": winner["mechanism"],
                         "tier": winner["tier"], "phase": winner["phase"],
                         **({"phases": winner["phases"]} if "phases" in winner else {}),
                         "modeled_scores_pct": [round(100 * row["score"], 4) if i in order else None
                                                for i, row in enumerate(rows)],
                         **_tie(comparison),
                         **({"probe": comparison["probe"]} if "probe" in comparison else {}),
                         **({"follow_up": winner["follow_up"]} if "follow_up" in winner else {}),
                         **({"diagnostic_disagreement": comparison["diagnostic_disagreement"]}
                            if comparison.get("diagnostic_disagreement") else {}),
                         **({"scope": "profiled-ROI-proxy"} if comparison.get("roi_proxy") else {}),
                         "review": winner["validation_review"],
                         **({"below_threshold": True} if not winner["score"] else {})}}
