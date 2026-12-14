"""Join current timing and source with separately labeled reference mechanism evidence."""

from compiler_evidence import for_target
from experiment_support import load
from application_phases import sample_for
from phase_opportunity import application_phases
from screen_outcome import describe
from selection_objective import kernel_mode


def complete(plan, run, state, cid, view, source_path, targets, *, timeline=None, timed_profile=None):
    if not targets:
        from changed_sources import ensure
        targets = ensure(run, state, cid, (view.get("source") or {}).get("changes") or [])
    meta = state.get("candidates", {}).get(cid) or {}
    measured = meta.get("objective_result") or {}
    obs = view["observations"]
    if timeline:
        needs = (view.get("acquisition") or {}).get("needs") or []
        fields = ({"sync_calls", "leading_sync_api"} if "sync" in needs else set())
        if "launch-overhead" in needs:
            fields.update(("kernel_launches", "leading_launch_api"))
        if fields & timeline.keys():
            obs["timeline"] = {k: v for k, v in timeline.items() if k in fields}
    if kernel_mode(state) and measured.get("status") == "measured":
        names = measured.get("kernels") or []
        # Keep another snapshot's counters under reference_evidence. This timing
        # belongs to the candidate's immutable primary capture, even on reuse.
        reference = obs.get("reference_evidence")
        if obs.get("status") == "no-new-capture":
            obs = {"snapshot": cid, "status": "measured-primary-reference-mechanism" if reference else "measured-primary"}
            scope = measured.get("scope")
            if isinstance(scope, list) and len(scope) == 2:
                obs["scope"] = {"policy": scope[0], "name": scope[1]}
            if reference:
                obs["reference_evidence"] = reference
            view["observations"] = obs
            view["unknowns"] = [s for s in view["unknowns"] if s != "No new dynamic evidence for this evaluation."]
        if not obs.get("target") and names:
            obs["target"] = names[0]
        if obs.get("status") in {"measured-primary", "measured-primary-reference-mechanism"}:
            obs["kernel_sum_ms"] = measured["seconds"] * 1000 if measured.get("seconds") is not None else None
            obs["provider"] = state["selection_objective"]["provider"]
        if not (view.get("static") or {}).get("registers") and names:
            resources = for_target(load(run / "compiler" / (cid + ".json"), {}), names[0])
            actual = (resources.get("kernels") or [{}])[0]
            if actual:
                view["static"] = {"target": names[0], **{k: actual[k] for k in
                    ("registers", "local_bytes", "shared_bytes", "stack_bytes") if k in actual}}
                view["unknowns"] = [s for s in view["unknowns"] if s != "Static resources for the observed target are unresolved."]
    source = view.setdefault("source", {})
    source.pop("slice", None)
    source.update(snapshot=cid, targets=str(source_path))
    match = next((t for t in targets if t.get("hotspot") == obs.get("target")), None)
    if match:
        source["slice"] = (match.get("slice") or {}).get("path")
        source["target"] = match.get("id")
    elif targets:
        source.pop("slice", None)
        source["target"] = targets[0].get("id")
    if (not match and obs.get("target") and any(item.get("hotspot") == obs["target"]
            for item in load(source_path, {}).get("unresolved", []))):
        source["unresolved_hotspot"] = obs["target"]
    source["inspect"] = {"candidate": cid}
    if source.get("target"):
        source["inspect"]["target"] = source["target"]
    if alternate := next_hotspot(timed_profile or {}, targets, obs.get("target")):
        obs["next_hotspot"] = alternate
    if timed_profile and (meta.get("trial") or {}).get("tier") == "dataflow":
        if shift := work_shift(run, state, meta, timed_profile, obs.get("target")):
            obs["kernel_work_shift"] = shift
    frontier = connections(targets)
    if frontier:
        source["frontier"] = frontier
    decision = describe(plan, state, cid)
    phases = [] if kernel_mode(state) else application_phases(run, plan, sample_for(run, state, cid))
    if phases:
        decision["phase_timing_s"] = {phase["phase"]: round(phase["seconds"], 6) for phase in phases}
    if cid == "baseline":
        view["decision"] = decision
        return
    from edit_tiers import LINEAGE_POLICY, next_trial
    from edit_followup import boundary
    decision.update(boundary(plan, state, cid, decision))
    hint = next_trial(plan, run, state, cid, decision)
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    from edit_leverage import enabled as leverage
    if leverage(plan) and timed_profile and not phases and not kernel_mode(state):
        from region_leverage import cost_boundary
        if decision.get("retained") == cid and decision["status"] in {"observed-improvement", "no-clear-change"}:
            decision.update(cost_boundary(plan, timed_profile, targets))
        from roi_screen_feedback import regression
        if feedback := regression(plan, run, state, cid, decision, timed_profile):
            decision["roi_regression"] = feedback
            if hint.get("action") in {"try-tier", "compare-edit-scopes"}:
                hint = {}
    if runtime.get("edit_policy") == LINEAGE_POLICY:
        from edit_direction import other_phase_change
        if not hint.get("phase_delta_s_vs_parent") and (phase_change := other_phase_change(plan, run, state, cid, phases)):
            decision["phase_change"] = phase_change
    from retained_work import outside_choice
    choice = outside_choice(plan, run, state, cid, decision, hint)
    from structural_followup import compare as compare_structure
    alternate, structural = compare_structure(plan, run, state, cid, decision, hint, choice)
    if structural:
        choice, hint = alternate, structural
    if choice:
        decision["scope_choice"] = choice
        if choice.get("shared_loop") and not structural:
            hint = {}
    if not choice and (not hint or runtime.get("edit_policy") != LINEAGE_POLICY):
        from edit_direction import next_comparison
        if comparison := next_comparison(plan, run, state, cid, decision, phases):
            decision["edit_comparison"] = comparison
    if hint:
        if decision.get("followup_cut_pct_to_lead") and hint.get("parent") != cid:
            hint["also_compare_continuation_from"] = cid
        if (runtime.get("edit_policy") != LINEAGE_POLICY and decision.get("status") == "regression"
                and (meta.get("trial") or {}).get("tier") == "dataflow"
                and (view.get("acquisition") or {}).get("action") == "compare-source-hypotheses"):
            hint["compare"] = "changed-kernel-and-other-kernel-durations"
        decision["next_trial"] = hint
    view["decision"] = decision


def next_hotspot(profile, targets, primary):
    """Expose one other measured kernel with its source handle in the same snapshot."""
    if (profile.get("tool") or {}).get("name") not in {"cupti-activity", "nsight-systems"}:
        return None
    for item in profile.get("hotspots") or []:
        name, seconds = item.get("name"), item.get("self_time_s")
        if (item.get("kind") != "gpu-kernel" or not name or name == primary or not seconds or
                (item.get("pct_of_wall") or 0) < 10):
            continue
        source = next((t for t in targets if not t.get("dependency") and t.get("hotspot") == name), {})
        if source.get("id"):
            return {"name": name[:105], "kernel_sum_ms": round(1000 * seconds, 3),
                    "source_target": source["id"]}
    return None


def work_shift(run, state, meta, profile, target):
    from capture_history import captures
    from profile_delta import kernel_work_shift

    parent = meta.get("parent")
    if not parent or not target or not (profile.get("scope") or {}).get("name"):
        return None
    if parent == "baseline":
        profiles = [(load(run / "profile.baseline.json", {}), None)]
    else:
        identity = (state.get("candidates", {}).get(parent) or {}).get("measurement_fingerprint")
        if not identity:
            return None
        profiles = captures(run, parent, identity)
    for prior, _ in profiles:
        if shift := kernel_work_shift(prior, profile, target):
            return {"parent": parent, **shift}
    return None


def connections(targets):
    """Expose different connected scopes before spending both slots on sibling variants."""
    groups = []
    for relations in ({"writer", "reader", "transfer-or-allocation"}, {"existing-variant"}, {"callee"}):
        groups.append([t for t in targets if (t.get("dependency") or {}).get("relation") in relations])
    chosen = [group[0] for group in groups if group][:2]
    for target in (item for group in groups for item in group):
        if len(chosen) < 2 and target not in chosen:
            chosen.append(target)
    return [{"id": t.get("id"), "relation": t["dependency"]["relation"],
             "symbol": t.get("symbol") or t.get("hotspot")} for t in chosen]
