"""Compare scopes for the next edit using evidence from the current run."""

from itertools import chain
import math

from application_phases import sample_for
from brief_facts import resolve_artifact
from capture_history import records
from edit_tiers import LINEAGE_POLICY
from evidence_scope import requires_roi, roi_scope
from experiment_support import load
from phase_opportunity import application_phases, process_breakdown
from selection_objective import kernel_mode


def enabled(plan):
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    return runtime.get("edit_policy") in {"phase-tier-v3", LINEAGE_POLICY}


def activity_profiles(plan, run, state, snapshot):
    """Yield only same-snapshot activity with the run's required ROI scope."""
    meta = (state.get("candidates") or {}).get(snapshot) or {}
    identity = meta.get("measurement_fingerprint")
    if snapshot == "baseline":
        paths = [run / "profile.baseline.json"]
        identity = state.get("contract_sha256")
    else:
        capsule = meta.get("profile") or {}
        artifact = resolve_artifact(run, capsule.get("profile_artifact")) if capsule.get("status") == "complete" else None
        paths = [artifact] if artifact else []
    stored = (path for entry, path in records(run, snapshot, identity) if entry.get("complete")) if identity else ()
    for path in chain(paths, stored):
        if not path.resolve().is_relative_to(run.resolve()):
            continue
        profile = load(path, {})
        scope = profile.get("scope") or {}
        name = (profile.get("tool") or {}).get("name")
        expected = profile.get("phase") == "baseline" if snapshot == "baseline" else (
            profile.get("phase") == "variant" and profile.get("variant") == snapshot)
        if (expected and name in {"cupti-activity", "nsight-systems"}
                and (not requires_roi(plan) or roi_scope(scope))):
            yield profile


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _hotspot(profile):
    wall = (profile.get("totals") or {}).get("wall_time_s")
    top = next((row for row in profile.get("hotspots") or []
                if row.get("kind") == "gpu-kernel" and _positive(row.get("self_time_s"))), None)
    if top is None or not _positive(wall):
        return {}
    # Only a bound for accelerating the already observed device work with the
    # rest of the execution fixed. Keep this separate from the native timer.
    return {"kernel_s": round(top["self_time_s"], 6), "captured_region_s": round(wall, 6),
            "kernel_only_save_at_most_pct": round(100 * min(1, top["self_time_s"] / wall), 1)}


def _objective(state, snapshot):
    if snapshot == "baseline":
        return state.get("objective_baseline") or {}
    return ((state.get("candidates") or {}).get(snapshot) or {}).get("objective_result") or {}


def compare(plan, run, state, snapshot, *, initial=False):
    if not enabled(plan):
        return {}
    if kernel_mode(state):
        measured = _objective(state, snapshot)
        if not _positive(measured.get("seconds")):
            return {}
        result = {"snapshot": snapshot, "kernel_objective_s": round(measured["seconds"], 6),
                  "compare": ["kernel-body", "launch-or-dataflow"]}
        if initial:
            profile = next(activity_profiles(plan, run, state, snapshot), {})
            top = next((h for h in profile.get("hotspots", []) if h.get("kind") == "gpu-kernel"), {})
            if top.get("name") in (measured.get("kernels") or []):
                _initial_comparison(plan, run, state, result, profile, [])
        return result
    sample = sample_for(run, state, snapshot)
    phases = application_phases(run, plan, sample)
    process = process_breakdown(run, plan, sample)
    profile = next(activity_profiles(plan, run, state, snapshot), {})
    hotspot = _hotspot(profile)
    if not phases and not hotspot and not process:
        return {}
    result = {"snapshot": snapshot}
    if phases:
        lead = phases[0]
        result.update(phase=lead["phase"], phase_s=round(lead["seconds"], 6),
                      objective_share_pct=round(lead["share"] * 100, 1))
    if hotspot:
        result.update(hotspot)
    if process:
        result["process_wall_breakdown"] = {
            "timer": process["timer"], "inside_s": round(process["inside_s"], 6),
            "outside_s": round(process["outside_s"], 6),
        }
        if process["outside_s"] > 0:
            result["process_wall_breakdown"]["ceiling_with_outside_fixed"] = round(
                sample["wall_s"] / process["outside_s"], 2)
        alternative = next((row for row in phases[1:] if row["seconds"] >= .15 * process["inside_s"]), None)
        if alternative:
            result["other_phase"] = {"phase": alternative["phase"], "seconds": round(alternative["seconds"], 6)}
    result["compare"] = ["kernel-body", "enclosing-phase"] if phases else ["kernel-body", "launch-or-dataflow"]
    if initial:
        _initial_comparison(plan, run, state, result, profile, phases)
    return result


def _initial_comparison(plan, run, state, result, profile, phases):
    settings = (plan.get("profiling") or {}).get("skill_runtime") or {}
    if result["snapshot"] != "baseline" or settings.get("edit_policy") != LINEAGE_POLICY:
        return
    from source_focus import baseline_paths
    hurdle = 1 - 1 / max(1., plan["sampling"].get("practical_threshold", 1.02))
    options = [row for row in phases[:2] if row["share"] > hurdle]
    if options and hurdle:
        result["cut_ms_to_clear_margin"] = round(1000 * hurdle * options[0]["seconds"] / options[0]["share"], 1)
    from edit_leverage import enabled as leverage
    if leverage(plan):
        result["compare"] = "rank proposed cuts by expected objective reduction per time and token budget"
        if not phases and not kernel_mode(state):
            from region_leverage import cost_boundary, index_path
            targets = load(index_path(run, "baseline"), {}).get("targets", [])
            result.update(cost_boundary(plan, profile, targets))
    if len(options) > 1:
        other = options[1]
        result["other_phase"] = {"phase": other["phase"], "seconds": round(other["seconds"], 6)}
        if hurdle:
            result["phase_cut_pct_for_threshold"] = {
                row["phase"]: round(100 * hurdle / row["share"], 1) for row in options}
    if paths := baseline_paths(plan, run, state, profile, options):
        result["lexical_paths"] = paths


def other_phase_change(plan, run, state, cid, phases):
    """Flag a measured change outside the proposed phase without attributing its cause."""
    if not phases:
        return {}
    meta = state["candidates"][cid]
    parent = meta.get("parent") or "baseline"
    sample = sample_for(run, state, parent)
    before = application_phases(run, plan, sample, limit=None)
    if not before:
        return {}
    trial = meta.get("trial") or {}
    expected = trial.get("phase") or "objective"
    if expected == "objective":
        expected = before[0]["phase"]
    prior = {(row["phase"], row.get("timer")): row["seconds"] for row in before}
    deltas = [(row["phase"], prior[key], row["seconds"]) for row in phases
              if (key := (row["phase"], row.get("timer"))) in prior]
    if not deltas:
        return {}
    phase, earlier, current = max(deltas, key=lambda row: abs(row[2] - row[1]))
    threshold = (plan.get("sampling") or {}).get("practical_threshold", 1.02) - 1
    if phase in (trial.get("phases") or [expected]) or abs(current - earlier) <= threshold * (sample.get("metric") or sample["wall_s"]):
        return {}
    return {"phase": phase, "parent": parent, "parent_s": round(earlier, 6),
            "candidate_s": round(current, 6)}


def next_comparison(plan, run, state, cid, decision, phases):
    """Reopen the choice after a weak screen or a shift in the leading work."""
    if not enabled(plan):
        return {}
    snapshot = decision.get("retained") or "baseline"
    if decision["status"] in {"incorrect", "unresolved", "provisional"}:
        return {}
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    if (runtime.get("edit_policy") != LINEAGE_POLICY
            and decision["status"] in {"no-clear-change", "regression"}):
        if snapshot == cid and (decision.get("baseline_speedup") or 0) <= 1:
            snapshot = "baseline"
        return compare(plan, run, state, snapshot)
    parent = (state.get("candidates", {}).get(cid) or {}).get("parent") or "baseline"
    if kernel_mode(state):
        if _objective(state, parent).get("kernels") != _objective(state, snapshot).get("kernels"):
            return compare(plan, run, state, snapshot)
        return {}
    before = application_phases(run, plan, sample_for(run, state, parent))
    if runtime.get("edit_policy") == LINEAGE_POLICY and snapshot != cid:
        phases = application_phases(run, plan, sample_for(run, state, snapshot))
    if phases and (not before or before[0]["phase"] != phases[0]["phase"]):
        return compare(plan, run, state, snapshot)
    process = process_breakdown(run, plan, sample_for(run, state, snapshot))
    before_process = process_breakdown(run, plan, sample_for(run, state, parent))
    if (process and before_process and process["outside_s"] >= process["inside_s"]
            and before_process["outside_s"] < before_process["inside_s"]):
        return compare(plan, run, state, snapshot)
    if phases and phases[0]["share"] >= .25:
        result = compare(plan, run, state, snapshot)
        if result.get("kernel_only_save_at_most_pct", 100) <= 10:
            return result
    return {}
