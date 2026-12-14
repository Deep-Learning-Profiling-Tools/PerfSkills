"""Turn the retained leader's timing into one decision at a scope change."""

from application_phases import sample_for
from edit_leverage import enabled, threshold
from experiment_support import candidate_dir, load
from phase_opportunity import application_phases, process_breakdown
from selection_objective import kernel_mode
from source_focus import source_command


MIN_COMPETING_SHARE = .15


def _phase_choice(plan, run, state, cid, phases, margin_s, hint):
    """Carry a timed alternative to its shared loop without collecting a trace."""
    if hint.get("parent") != cid or hint.get("action") not in {"compare-edit-scopes", "inspect-phase"} or not phases:
        return {}
    lead = phases[0]
    alternative = next((row for row in phases[1:] if row["phase"] == hint.get("phase")
                        and row.get("marker") and row["seconds"] > margin_s), None)
    if not alternative:
        return {}
    from source_definition import workspace_for
    from source_phase_links import source_paths

    try:
        workspace = workspace_for(run, state, cid)
        source_filter = {"tool": {"name": "cupti-activity"}} if plan.get("cuda_binding") else {}
        paths, _ = source_paths(run, workspace, source_filter, [alternative], [], phase_detail=True)
    except (OSError, ValueError):
        return {}
    path = paths.get(alternative["phase"]) or {}
    # Shared callers locate a loop. Require a visible dataflow relation before
    # replacing the phase-level inspection with a specific loop.
    if not path.get("shared_loop") or not path.get("same_argument"):
        return {}
    return {"parent": cid, "phase": alternative["phase"], "phase_s": round(alternative["seconds"], 6),
            "cut_pct_if_scoped": {row["phase"]: round(100 * margin_s / row["seconds"], 1)
                                  for row in (lead, alternative)},
            "check": "Check whether the two calls can be combined or moved together. Preserve order and ownership.",
            "shared_loop": {k: path[k] for k in ("shared_loop", "at", "callers", "same_argument")},
            "inspect": source_command("definition", path["shared_loop"], cid)}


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
    from launch_boundary import find, unchanged_host_loop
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
            previous_root = workspace_for(run, state, snapshot)
            previous = (previous_root / boundary["file"]).resolve()
            if current.is_relative_to(current_root) and previous.is_relative_to(previous_root) and (
                    sites := unchanged_host_loop(current, previous, phase, boundary["kernel"])):
                activity = {key: boundary.pop(key) for key in ("calls", "kernel_sum_s", "activity_scope")}
                return boundary | sites | {"basis": "unchanged host launch loop",
                                   "historical_activity": {"snapshot": snapshot, **activity}}
        except (OSError, ValueError):
            pass
    return {}


def _launch_choice(plan, run, state, cid, leader, sample, prior_sample, phases, hint, crossed):
    lead = phases[0]
    previous = application_phases(run, plan, prior_sample)
    shifted = cid == leader and previous and previous[0]["phase"] != lead["phase"]
    margin_s = sample["wall_s"] * threshold(plan)
    # Retiring a large phase changes the competition even when the top label
    # stays the same. A crossed envelope likewise warrants checking the caller.
    retired = cid == leader and any(
        old["phase"] != lead["phase"] and old["share"] >= MIN_COMPETING_SHARE
        and any(p["phase"] == old["phase"] and p["seconds"] <= old["seconds"] / 4 for p in phases)
        for old in previous)
    action = hint.get("action")
    if not (shifted or retired or crossed or action == "compare-edit-scopes"
            or (cid != leader and action == "inspect-phase")):
        return {}
    if not lead.get("marker") or _already_compared(run, state["candidates"], cid, leader, "launch_boundary"):
        return {}
    boundary = _launch_boundary(plan, run, state, leader, lead)
    if not boundary:
        return {}
    choice = {"parent": leader, "phase": lead["phase"], "phase_s": round(lead["seconds"], 6),
              "launch_boundary": boundary, "cut_ms_to_clear_margin": round(1000 * margin_s, 1),
              "inspect": source_command("phase", lead["phase"], leader),
              "check": "If loop iterations are independent, batch them per launch. Check output capacity, "
                       "buffer ownership and host consumers before moving the wait. Measure wall time and launches."}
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
    if (not enabled(plan) or kernel_mode(state)
            or decision.get("status") not in {"observed-improvement", "no-clear-change", "regression"}):
        return {}
    from edit_followup import remaining
    if remaining(plan, state) < 1:
        return {}
    leader = decision["retained"]
    if (plan.get("metric") or {}).get("phase_scope") == "objective":
        from objective_source_work import find
        return find(plan, run, state, leader, after=cid)
    sample = sample_for(run, state, leader)
    envelope = process_breakdown(run, plan, sample)
    if not envelope:
        if (plan.get("metric") or {}).get("source") == "stdout":
            from jit_tile_work import find
            return find(plan, run, state, leader, after=cid)
        return {}
    candidates = state["candidates"]
    meta = candidates[cid]
    phases = application_phases(run, plan, sample)
    prior_sample = sample_for(run, state, meta.get("parent"))
    previous = process_breakdown(run, plan, prior_sample)
    crossed = bool(leader == cid and previous and previous["outside_s"] <= previous["inside_s"]
                   and envelope["outside_s"] > envelope["inside_s"])
    hurdle = sample["wall_s"] * threshold(plan)
    if not crossed and leader == cid and decision["status"] == "observed-improvement" and hurdle > 0:
        if pivot := _phase_choice(plan, run, state, cid, phases, hurdle, hint):
            return pivot
    if phases and (launch := _launch_choice(plan, run, state, cid, leader, sample, prior_sample, phases, hint, crossed)):
        if crossed:
            launch.update(outside_timer_s=round(envelope["outside_s"], 4),
                          cut_pct_if_scoped={phases[0]["phase"]: round(100 * hurdle / phases[0]["seconds"], 1),
                                             "outside_timer": round(100 * hurdle / envelope["outside_s"], 1)})
        return launch
    if envelope["outside_s"] <= envelope["inside_s"]:
        return {}
    if not crossed and hint.get("action") != "compare-edit-scopes":
        return {}
    if not crossed and _already_compared(run, candidates, cid, leader):
        return {}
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
