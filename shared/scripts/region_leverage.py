"""Use a named GPU region as a proxy only when its source and capture agree."""

import math

from brief_facts import resolve_artifact
from edit_direction import activity_profiles
from evidence_scope import requires_roi, roi_scope
from experiment_support import load
from selection_objective import kernel_mode
from source_inspect import index_path


def active_capture(plan, run, state, snapshot):
    """Activity from the declared region on this exact measured snapshot."""
    region = (plan.get("profiling") or {}).get("roi_name")
    for profile in activity_profiles(plan, run, state, snapshot):
        scope = profile.get("scope") or {}
        if region and (scope.get("name") or scope.get("roi_name")) != region:
            continue
        wall = (profile.get("totals") or {}).get("wall_time_s")
        if type(wall) in (int, float) and math.isfinite(wall) and wall > 0:
            if any(h.get("kind") == "gpu-kernel" and type(h.get("self_time_s")) in (int, float)
                   and 0 < h["self_time_s"] <= wall for h in profile.get("hotspots") or []):
                return profile
    return {}


def targets_for_region(plan, profile, targets):
    scope = profile.get("scope") or {}
    expected = (plan.get("profiling") or {}).get("roi_name")
    wall = (profile.get("totals") or {}).get("wall_time_s")
    if (not requires_roi(plan) or not roi_scope(scope)
            or (scope.get("name") or scope.get("roi_name")) != expected
            or (profile.get("tool") or {}).get("name") not in {"nsight-systems", "cupti-activity"}
            or not isinstance(wall, (int, float)) or not math.isfinite(wall) or wall <= 0):
        return {}
    result = {}
    for target in targets:
        name = target.get("hotspot")
        if not name or target.get("dependency") or not target.get("id"):
            continue
        matches = [h for h in profile.get("hotspots", [])
                   if h.get("kind") == "gpu-kernel" and h.get("name") == name]
        if len(matches) != 1:
            continue
        seconds = matches[0].get("self_time_s")
        if type(seconds) in (int, float) and 0 < seconds <= wall:
            result[target["id"]] = {"name": name, "share": seconds / wall,
                                    "seconds": seconds, "calls": matches[0].get("calls")}
    return result


def measured_targets(plan, run, state, parent):
    """IDs are local to a single snapshot. Require the actual indexed activity profile."""
    if kernel_mode(state) or not requires_roi(plan):
        return {}
    doc = load(index_path(run, parent), {})
    path = resolve_artifact(run, doc.get("profile"))
    if not path or not path.resolve().is_relative_to(run.resolve()):
        return {}
    expected = load(path, {})
    if expected and any(expected == capture for capture in activity_profiles(plan, run, state, parent)):
        return targets_for_region(plan, expected, doc.get("targets", []))
    return {}


def cost_boundary(plan, profile, targets):
    """How much of each named kernel must disappear to clear the same region hurdle?

    This is an optimistic, one-at-a-time bound. Concurrent kernel sums are
    never added. Timing under instrumentation never replaces the objective.
    """
    from edit_leverage import threshold

    hurdle = threshold(plan)
    rows = targets_for_region(plan, profile, targets)
    if not rows or not hurdle:
        return {}
    ordered = sorted(rows, key=lambda k: -rows[k]["share"])
    cuts = {k: round(100 * hurdle / rows[k]["share"], 1)
            for k in ordered[:3] if rows[k]["share"] > hurdle}
    if len(cuts) < 2:
        return {}
    return {"kernel_cut_pct_for_roi_threshold": cuts,
            "roi_ms_and_launches_by_target": {k: [round(1000 * rows[k]["seconds"], 2), rows[k]["calls"]]
                                              for k in cuts}}
