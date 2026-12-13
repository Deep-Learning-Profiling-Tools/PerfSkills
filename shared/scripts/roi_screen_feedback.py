"""Explain a regressing trial with activity from its measured parent and child."""

import math

from application_phases import sample_for
from evidence_scope import requires_roi


def _scope(profile, roi):
    scope = (profile or {}).get("scope") or {}
    tool = (profile or {}).get("tool") or {}
    if (scope.get("policy") != "nvtx-roi" or scope.get("name") != roi or
            tool.get("name") not in {"cupti-activity", "nsight-systems"}):
        return None
    return tool["name"], tool.get("version"), scope.get("exclusions"), scope.get("processes")


def _kernels(profile):
    return {h["name"]: h["self_time_s"] for h in profile.get("hotspots", [])
            if h.get("kind") == "gpu-kernel" and h.get("name") and
            type(h.get("self_time_s")) in (int, float) and math.isfinite(h["self_time_s"]) and h["self_time_s"] > 0}


def _unprofiled_metric(run, state, cid):
    sample = sample_for(run, state, cid)
    if not sample.get("profiled") and (sample.get("oracle") or {}).get("passed"):
        return sample.get("metric")
    result = (state["candidates"].get(cid) or {}).get("result") or {}
    if (result.get("correctness") or {}).get("passed") and result.get("measurement_role", "unprofiled") == "unprofiled":
        return (result.get("metric") or {}).get("median")
    return None


def regression(plan, run, state, cid, decision, timed_profile):
    """Compare the largest durations explicitly, without assuming a renamed kernel is equivalent."""
    from edit_direction import activity_profiles
    from edit_leverage import threshold

    leader = decision.get("retained")
    if (decision.get("status") != "regression" or leader != state["candidates"][cid].get("parent") or
            not requires_roi(plan) or (plan.get("metric") or {}).get("unit") not in {"s", "seconds"}):
        return {}
    current = timed_profile or {}
    roi = plan["profiling"].get("roi_name")
    key = _scope(current, roi)
    if not key or current.get("phase") != "variant" or current.get("variant") != cid:
        return {}
    historic = next((capture for capture in activity_profiles(plan, run, state, leader)
                     if _scope(capture, roi) == key), None)
    if not historic:
        return {}
    before, after = _kernels(historic), _kernels(current)
    if not before or not after:
        return {}
    slow, next_slow = max(before, key=before.get), max(after, key=after.get)
    change = after[next_slow] - before[slow]
    if change <= threshold(plan) * before[slow]:
        return {}
    feedback = {"parent": leader, "basis": "largest kernel duration sums in matched ROI captures",
                "parent_kernel": [slow[:90], round(1000 * before[slow], 2)],
                "trial_kernel": [next_slow[:90], round(1000 * after[next_slow], 2)]}
    parent_metric, trial_metric = (_unprofiled_metric(run, state, snapshot) for snapshot in (leader, cid))
    if parent_metric is not None and trial_metric is not None:
        feedback["objective_ms_added"] = round(1000 * (trial_metric - parent_metric), 2)
    missing = max(sorted(before.keys() - after.keys() - {slow}), key=before.get, default=None)
    if missing and before[missing] >= .1 * change:
        feedback["parent_kernel_absent_by_name"] = [missing[:90], round(1000 * before[missing], 2)]
    alternatives = (before.keys() & after.keys()) - {slow, next_slow}
    alternative = max(sorted(alternatives), key=before.get, default=None)
    if alternative and before[alternative] >= .1 * before[slow]:
        feedback["other_parent_kernel"] = [alternative[:90], round(1000 * before[alternative], 2)]
    return feedback
