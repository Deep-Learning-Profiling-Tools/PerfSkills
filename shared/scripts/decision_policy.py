"""Choose among feasible evidence questions, providers and continuing with existing facts."""

import time

from capture_reuse import remaining_time
from capture_history import collection_failure, known_capabilities
from acquisition_value import edit_context, forecast, score
from diagnostic_context import misses, opportunity, plateau_questions, refined, repeated_branch_loss
from decision_learning import memory_path, objective
from rewrite_evidence import enabled as lookahead
from contingent_policy import stop_reason, value as contingent_value
from resource_meter import ledger, price, totals
from evidence_opportunity import assess
from experiment_support import load, write
from skill_binding import binding, context, digest, recipe_key, store_path


def choose(plan, run, state, row, decision, campaign_s, router):
    reason = decision.get("reason")
    cid = row["id"]
    # Discovery, explicit requests, changed identities and collateral gates retain
    # their own capability contracts. Only discretionary evidence competes with editing.
    plateau = reason in {"plateau-needs-mechanism-evidence", "recent-mechanism-evidence-still-valid"}
    hurdle = plan.get("sampling", {}).get("practical_threshold", 1.02)
    if reason == "uncertain-timing-does-not-justify-counters":
        plateau = repeated_branch_loss(state, row) or (refined(plan) and misses(state, row, hurdle) >= 2)
    optional = plateau or reason in {"static-resource-growth", "large-gain-remap-hotspots",
                                    "aged-evidence-with-runtime-movement"}
    advanced = lookahead(plan)
    declared = ((state.get("candidates", {}).get(cid) or {}).get("hypothesis") or {}).get("alternatives") or {}
    if advanced and declared and reason in {"recent-mechanism-evidence-still-valid", "reuse-current-evidence",
                                            "timing-and-static-evidence-sufficient"}:
        optional, plateau = True, True
    early = stop_reason(plan, run, state, campaign_s)
    if early:
        state["early_stop"] = early
        return {"tool": "none", "reason": early, "action": "finish", "screening_only": True}
    target = ((state.get("best") or {}).get("id") or cid) if plateau else cid
    if plateau and (state.get("best") or {}).get("improvement", 1) <= 1:
        target = "baseline"
    if advanced and declared:
        target = cid
    refresh_roi = False
    if plateau and refined(plan) and not declared and misses(state, row, hurdle) >= 2:
        from application_phases import sample_for
        from edit_followup import remaining
        from evidence_scope import requires_roi
        from phase_opportunity import application_phase
        from region_leverage import active_capture
        from selection_objective import kernel_mode
        refresh_roi = (remaining(plan, state) > 0 and not kernel_mode(state) and requires_roi(plan)
                       and not application_phase(run, plan, sample_for(run, state, target))
                       and not active_capture(plan, run, state, target))
    from capture_reuse import before_optional, record as record_reuse
    reuse = None if refresh_roi else before_optional(plan, state, row, decision)
    if reuse:
        record_reuse(plan, run, state, row["id"], decision.get("reason"), reuse)
        return reuse
    if not optional:
        if reason == "uncertain-timing-does-not-justify-counters":
            decision = decision | {"action": "compare-source-hypotheses"}
        return router(plan, state, decision, None)
    nature = context(plan, state)
    from probe_information import enabled as priced_evidence
    from action_matrix import known_capabilities as initial_and_saved
    seen = (initial_and_saved if priced_evidence(plan) else known_capabilities)(run, state, target)
    phase = {}
    if refresh_roi:
        questions = [["gpu-hotspot", "roi-attribution"]]
        seen = set(seen) - set(questions[0])
        phase = {"kind": "missing-retained-roi", "snapshot": target}
    elif plateau:
        from phase_opportunity import current
        phase = current(run, plan, state, target)
        questions = plateau_questions(plan, nature, decision)
        if phase.get("kind") == "unattributed-gap":
            questions = [phase["needs"], *(decision.get("question_alternatives") or [])]
    elif reason == "static-resource-growth":
        questions = [["register-pressure", "gpu-occupancy"]]
    else:
        from evidence_scope import requires_roi
        questions = [["gpu-hotspot"] + (["roi-attribution"] if requires_roi(plan) else [])]
    if advanced and declared:
        questions = list(dict.fromkeys(tuple(q) for q in ([[q] for q in declared] + questions)))
        questions = [list(q) for q in questions]
    bound = binding(plan)
    local_binding = (state.get("skill_runtime") or {}).get("binding")
    routing_state = state if local_binding in {None, bound["key"]} else state | {"acquisition_costs": {}}
    recipes = load(store_path(plan, bound), {}).get("recipes", {}) if bound["observed"] else {}
    experience = load(memory_path(plan, bound["key"]), {}) if bound["observed"] else {}
    prior, learned, usage, spent = None, {}, [], {}
    if advanced:
        from evidence_dependencies import historical
        prior = historical(run, state, target, bound["key"])
        learned = load(memory_path(plan, bound["key"]).with_suffix(".rewrites.json"), {}) if bound["observed"] else {}
    if advanced or refresh_roi:
        usage = ledger(run)
        spent = totals(run, usage)
    wall = (load(run / "baseline-timing.json", {}).get("sample") or {}).get("wall_s")
    costs = edit_context(plan, state, campaign_s)
    bound_facts = assess(plan, state, row, decision)
    leverage = bound_facts.get("recoverable_roi_fraction_bound")
    if refined(plan) and (bound_facts.get("snapshot") != target or leverage is None):
        leverage = opportunity(plan, run, state, target)
    settings = plan["profiling"]["skill_runtime"]
    deadline = settings.get("campaign_deadline")
    slots = max(1, plan.get("budget", {}).get("iterations", 1) -
                sum(bool(m.get("result")) for m in state.get("candidates", {}).values()))
    edit_reserve = (min(slots, 1) if plan.get("budget", {}).get("flexible") else slots) * (costs["edit_s"] or 0)
    base = {k: v for k, v in decision.items() if k != "question_alternatives"}
    base.update(tool="activity" if refresh_roi else "kernel" if plateau else decision["tool"],
                question_origin="policy")
    if plateau:
        base["reason"] = "plateau-needs-mechanism-evidence"
    options, selected, best = [], None, float("-inf") if refresh_roi else 0.
    for needs in questions:
        if remaining_time() == 0:
            options.append({"disposition": "optional-acquisition-budget-exhausted"})
            break
        missing = set(needs) - seen
        if not missing:
            options.append({"needs": needs, "disposition": "already-observed"})
            continue
        menu = router(plan, routing_state, base, needs, menu=True)
        if not menu.get("candidates"):
            options.append({"needs": needs, "disposition": "unavailable", "unavailable": menu.get("unavailable")})
        for candidate in menu.get("candidates", []):
            if failure := collection_failure(state, target, candidate["tool"]):
                options.append({"provider": candidate["skill"], "needs": needs,
                                "disposition": "collection-failed-on-snapshot", "reason": failure})
                continue
            key = recipe_key(candidate, needs, nature)
            record = recipes.get(key) or {}
            history = experience.get(digest([key, objective(plan)])) or {}
            cost = forecast(candidate, record, history, wall)
            item = {"provider": candidate["skill"], "needs": needs, **cost}
            options.append(item)
            if record.get("consecutive_failures", 0) >= 2:
                item["disposition"] = "rolled-back"
                continue
            time_left = remaining_time()
            if deadline is not None:
                time_left = min(time_left if time_left is not None else float("inf"), deadline - time.time() - edit_reserve)
            if (time_left is not None and cost["reserve_s"] > time_left) or not costs["edit_s"]:
                item["disposition"] = "insufficient-time-or-cost-evidence"
                continue
            penalty = 0.
            if advanced or refresh_roi:
                estimate, penalty = price(plan, usage, spent, candidate["skill"], cost["wall_s"], cost["packet_tokens"])
                item["resource_forecast"] = estimate
                if penalty is None:
                    item["disposition"] = "insufficient-resource-budget-or-meter"
                    continue
            if refresh_roi:
                # Profiling the changed work mix replaces one more blind screen.
                # Compare observed local cost and keep the existing budget gates.
                item["ordinary_trial_s"] = costs["edit_s"]
                if cost["cost_basis"] != "run-question-wall" or cost["wall_s"] > costs["edit_s"]:
                    item["disposition"] = "retained-roi-refresh-available-on-request"
                    continue
                value = -cost["wall_s"]
            elif advanced:
                hypothesis = next((declared[n] for n in needs if n in declared), needs[0] + "-guided-rewrite")
                value, item["contingency"] = contingent_value(plan, costs, cost, record, history, leverage,
                    len(missing) / len(needs), slots, deadline-time.time() if deadline else None, penalty,
                    hypothesis, learned, candidate["skill"], nature, prior and prior["provider"] == candidate["skill"])
                from probe_information import gate
                value = gate(plan, item, value)
            else:
                value = score(costs, cost, record, history, leverage, len(missing) / len(needs))
            if not refresh_roi:
                item["net_value"] = value
            if value > best:
                best = value
                selected = base | {"tool": candidate["tool"], "provider": candidate["skill"],
                    "needs": needs, "cost_key": candidate["cost_key"], "measured_cost_s": candidate["measured_s"],
                    "cost_basis": cost["cost_basis"], "action": "profile-then-edit", "policy_target": target}
    exhausted = remaining_time() == 0
    if exhausted:
        selected = None
    roi_quote = refresh_roi and not exhausted and any(
        item.get("disposition") == "retained-roi-refresh-available-on-request" for item in options)
    action = selected or {"tool": "none", "reason": "optional-acquisition-budget-exhausted" if exhausted else "use-existing-evidence",
                          "action": "review-retained-roi-quote" if roi_quote else
                                    "compare-source-hypotheses" if plateau else "edit",
                          "screening_only": True}
    if prior and not selected:
        action["historical_fact"] = prior
    early = stop_reason(plan, run, state, campaign_s, action) if options else None
    if early:
        state["early_stop"] = early
        action.update(action="finish", reason=early)
    write(run / "candidates" / cid / "acquisition-decision.json",
          {"policy": settings["decision_policy"], "trigger": reason, "snapshot": target, "edit": costs,
           "opportunity_bound": leverage, "campaign_edit_reserve_s": edit_reserve if deadline else None,
           "options": options, "selected": action, "historical_prior": prior,
           "phase_opportunity": phase or None,
           "score_role": "measured-roi-refresh-cost-vs-one-screen" if refresh_roi else
                         "scheduling-heuristic-in-log-gain-units"})
    return action
