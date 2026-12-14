"""Estimate an edit from one timed scope and an explicit change to its work."""

import re

from action_value import number


def estimate(spec, context, phase, worlds):
    if (not isinstance(spec, dict)
            or set(spec) - {"scope", "remaining_work", "added_objective_cost"}
            or not isinstance(spec.get("scope"), str)):
        raise ValueError("measured_work needs one scope, remaining_work, and optional added_objective_cost")
    scope = spec["scope"]
    if re.fullmatch(r"target-[0-9]+", scope):
        target = context.get("work_targets", {}).get(scope)
        if phase is not None or not target:
            raise ValueError("measured_work needs a same-snapshot ROI target or one measured native phase")
        share, basis = target["share"], "matched-kernel-roi-proxy"
    else:
        share, basis = context["phase_fractions"].get(scope), "unprofiled-native-phase"
        if share is None or (phase is not None and phase != scope):
            raise ValueError("measured_work scope must match a measured native phase")
    remaining = spec.get("remaining_work")
    added = spec.get("added_objective_cost", [0.] * worlds)
    if any(not isinstance(values, list) or len(values) != worlds for values in (remaining, added)):
        raise ValueError("measured_work needs one estimate per decision world")
    ratios = [number(value, "remaining_work") for value in remaining]
    overhead = [number(value, "added_objective_cost", 1.) for value in added]
    cuts = [max(0., share * (1. - ratio) - cost) for ratio, cost in zip(ratios, overhead, strict=True)]
    return cuts, {"scope": scope, "share": share, "basis": basis,
                  "assumption": "cost-proportional-to-remaining-work",
                  "max_fraction_saved": share,
                  "modeled_cut_by_world": cuts}
