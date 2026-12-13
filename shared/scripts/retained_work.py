"""Turn the retained leader's timing into one decision at a scope change."""

from application_phases import sample_for
from edit_leverage import enabled, threshold
from experiment_support import candidate_dir, load
from phase_opportunity import application_phases, process_breakdown
from selection_objective import kernel_mode
from source_focus import source_command


def _already_compared(run, candidates, cid, leader, field=None):
    previous = list(candidates)
    index = previous.index(cid)
    start = 0 if field else max(0, index - 4)
    for key in reversed(previous[start:index]):
        packet = load(candidate_dir(run, key) / "evidence.json", {}).get("agent") or {}
        choice = (packet.get("decision") or {}).get("scope_choice") or {}
        if choice.get("parent") == leader and (field is None or field in choice):
            return True
    return False


def _screen_tradeoff(plan, run, state, cid, leader, leader_sample, hurdle):
    """Show a favorable phase delta that failed to carry over to the objective."""
    if cid == leader or state["candidates"][cid].get("parent") != leader:
        return {}
    trial = sample_for(run, state, cid)
    wall_loss = (trial.get("wall_s") or 0) - leader_sample["wall_s"]
    if wall_loss <= 0:
        return {}
    previous = {(p["phase"], p.get("timer")): p["seconds"]
                for p in application_phases(run, plan, leader_sample, limit=None)}
    savings = [(previous[key] - p["seconds"], p["phase"], previous[key]) for p in
               application_phases(run, plan, trial, limit=None)
               if (key := (p["phase"], p.get("timer"))) in previous]
    saved, phase, previous_s = max(savings, default=(0, "", 0))
    if saved >= hurdle / 4:
        return {"candidate": cid, "phase": phase, "phase_ms_saved": round(1000 * saved, 1),
                "wall_ms_added": round(1000 * wall_loss, 1),
                "phase_cut_pct_to_clear_margin": round(100 * hurdle / previous_s, 1)}
    return {}


def _launch_boundary(plan, run, state, leader, phase):
    """Keep an unchanged host site visible when the leader has no activity capture."""
    from edit_direction import activity_profiles
    from launch_boundary import find
    from source_definition import workspace_for

    boundary = find(plan, run, state, leader, phase)
    if boundary or next(activity_profiles(plan, run, state, leader), None) is not None:
        return boundary
    snapshot = leader
    for _ in range(3):
        snapshot = state["candidates"].get(snapshot, {}).get("parent")
        if not snapshot:
            break
        if not (boundary := find(plan, run, state, snapshot, phase)):
            continue
        try:
            current_root = workspace_for(run, state, leader)
            current = (current_root / boundary["file"]).resolve()
            previous = workspace_for(run, state, snapshot) / boundary["file"]
            if (current.is_relative_to(current_root) and current.stat().st_size == previous.stat().st_size
                    and current.read_bytes() == previous.read_bytes()):
                activity = {key: boundary.pop(key) for key in ("calls", "kernel_sum_s", "activity_scope")}
                return boundary | {"basis": "unchanged host source",
                                   "historical_activity": {"snapshot": snapshot, **activity}}
        except (OSError, ValueError):
            pass
    return {}


def _launch_choice(plan, run, state, cid, leader, sample, prior_sample, phases, hint):
    lead = phases[0]
    previous = application_phases(run, plan, prior_sample)
    shifted = cid == leader and previous and previous[0]["phase"] != lead["phase"]
    action = hint.get("action")
    if not shifted and action != "compare-edit-scopes" and not (cid != leader and action == "inspect-phase"):
        return {}
    if not lead.get("marker") or _already_compared(run, state["candidates"], cid, leader, "launch_boundary"):
        return {}
    boundary = _launch_boundary(plan, run, state, leader, lead)
    if not boundary:
        return {}
    margin_s = sample["wall_s"] * threshold(plan)
    choice = {"parent": leader, "phase": lead["phase"], "phase_s": round(lead["seconds"], 6),
              "launch_boundary": boundary, "cut_ms_to_clear_margin": round(1000 * margin_s, 1),
              "inspect": source_command("phase", lead["phase"], leader),
              "check": "If loop iterations are independent, batch them per launch. Check buffer ownership "
                       "and wait dependencies. Compare wall time and launch count."}
    prior = {(row["phase"], row.get("timer")): row["seconds"] for row in previous}
    for row in phases[1:]:
        before = prior.get((row["phase"], row.get("timer")))
        if shifted and before and row["seconds"] - before >= margin_s:
            choice["other_phase_growth"] = {"phase": row["phase"], "before_s": round(before, 6),
                                             "after_s": round(row["seconds"], 6)}
            break
    return choice


def outside_choice(plan, run, state, cid, decision, hint):
    """Price two distinct scopes using the same unprofiled wall sample."""
    if (not enabled(plan) or kernel_mode(state) or (plan.get("metric") or {}).get("phase_scope") == "objective"
            or decision.get("status") not in {"observed-improvement", "no-clear-change", "regression"}):
        return {}
    leader = decision["retained"]
    sample = sample_for(run, state, leader)
    envelope = process_breakdown(run, plan, sample)
    if not envelope:
        return {}
    candidates = state["candidates"]
    meta = candidates[cid]
    phases = application_phases(run, plan, sample)
    prior_sample = sample_for(run, state, meta.get("parent"))
    if phases and (launch := _launch_choice(plan, run, state, cid, leader, sample, prior_sample, phases, hint)):
        return launch
    if envelope["outside_s"] <= envelope["inside_s"]:
        return {}
    previous = process_breakdown(run, plan, prior_sample)
    crossed = (leader == cid and previous and previous["outside_s"] <= previous["inside_s"])
    if not crossed and hint.get("action") != "compare-edit-scopes":
        return {}
    if not crossed and _already_compared(run, candidates, cid, leader):
        return {}
    hurdle = sample["wall_s"] * threshold(plan)
    if not phases or hurdle <= 0:
        return {}
    phase = phases[0]
    outside = envelope["outside_s"]
    result = {"parent": leader, "wall_s": round(sample["wall_s"], 4),
            "cut_ms_to_clear_margin": round(1000 * hurdle, 1),
            "cut_pct_if_scoped": {phase["phase"]: round(100 * hurdle / phase["seconds"], 1),
                                  "outside_timer": round(100 * hurdle / outside, 1)},
            "outside_timer_s": round(outside, 4), "timer": envelope["timer"],
            "check": "Separate setup and teardown from launcher time.",
            "inspect": source_command("phase", envelope["timer"], leader)}
    if tradeoff := _screen_tradeoff(plan, run, state, cid, leader, sample, hurdle):
        result["screen_tradeoff"] = tradeoff
    return result
