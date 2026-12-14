"""Bound declared edit predictions and expose their validation obligations."""

import math

from action_value import number
from application_phases import sample_for
from experiment_support import load
from phase_opportunity import application_phases
from selection_objective import kernel_mode

OBLIGATIONS = {
    "local": ["active-launch", "workload-oracle"],
    "dataflow": ["producer-consumer-order", "alias-and-boundary-cases", "workload-oracle"],
    "algorithm": ["domain-and-fallback", "numerical-or-semantic-reference", "workload-oracle"],
}
TIERS = tuple(OBLIGATIONS)


def phase_names(label, available):
    """Resolve a measured timer or a list of affected phases, without combining their times."""
    if not label or label == "objective":
        return ()
    if label in available:
        return (label,)
    names = tuple(part.strip() for part in label.split(","))
    return names if len(names) == len(set(names)) and all(name in available for name in names) else None


def trial_metadata(plan, run, state, parent, spec):
    """Tag an edit with application timing or a snapshot-local kernel handle."""
    if not spec:
        return {}
    from edit_tiers import active, _phases
    if not active(plan):
        raise ValueError("--trial requires the adaptive edit policy")
    tier, separator, scope = spec.partition(":")
    if tier not in TIERS or (separator and not scope):
        raise ValueError("--trial expects local|dataflow|algorithm[:phase or target-NN]")
    phases = phase_names(scope, {row["phase"] for row in _phases(plan, run, state, parent)})
    if phases is None:
        from region_leverage import measured_targets
        targets = measured_targets(plan, run, state, parent) if scope.startswith("target-") else {}
        if scope not in targets:
            raise ValueError(f"--trial needs a measured timer or ROI target from {parent}, or omit the scope")
        return {"trial": {"tier": tier, "phase": "objective", "source_target": scope,
                          "source_kernel": targets[scope]["name"]}}
    return {"trial": {"tier": tier, "phase": phases[0] if len(phases) == 1 else "objective",
                      **({"phases": list(phases)} if len(phases) > 1 else {})}}


def _resource_floors(roof):
    result = {}
    for resource, measured, limit in (("flop", "achieved_gflops", "compute_peak_gflops"),
                                      ("dram", "achieved_dram_gbs", "dram_peak_gbs")):
        actual, peak = roof.get(measured), roof.get(limit)
        if (type(actual) in (int, float) and type(peak) in (int, float)
                and math.isfinite(actual) and math.isfinite(peak) and 0 < actual <= peak):
            result[resource] = actual / peak
    return result


def scope_context(plan, run, state, snapshot):
    kernel = kernel_mode(state)
    from edit_direction import enabled
    phases = {} if kernel else {x["phase"]: x["share"] for x in
                                   application_phases(run, plan, sample_for(run, state, snapshot),
                                                      limit=None if enabled(plan) else 3)}
    meta = state.get("candidates", {}).get(snapshot, {})
    history = load(run / "profile.ncu.baseline.json", {}) if snapshot == "baseline" else {}
    if snapshot != "baseline":
        from kernel_capture_contract import locations
        history = load(locations(run, snapshot)[1], {})
    rows = (history.get("kernel_diagnostics") or {}).get("kernels") or []
    measured = (state.get("objective_baseline") if snapshot == "baseline" else meta.get("objective_result")) or {}
    kernels = measured.get("kernels") or []
    belongs = (history.get("phase") == "baseline" if snapshot == "baseline"
               else history.get("variant") == snapshot)
    match = next((row for row in rows if len(kernels) == 1 and row.get("name") == kernels[0]), {}) if belongs else {}
    roof = match.get("roofline") or {}
    ceiling = roof.get("kernel_speedup_ceiling")
    complete = (roof.get("status") == "complete" and type(ceiling) in (int, float)
                and math.isfinite(ceiling) and ceiling >= 1)
    return {"objective": "kernel" if kernel else "application", "phase_fractions": phases,
            "matched_kernel": match.get("name"), "fixed_work_ceiling": ceiling if kernel and complete else None,
            "resource_floors": _resource_floors(roof) if kernel and complete else {},
            "roofline_class": roof.get("classification"), "sol": match.get("throughput") or None}


def forecast(edit, context):
    tier = edit["tier"]
    if tier not in OBLIGATIONS:
        raise ValueError("tier must be local, dataflow or algorithm")
    phase = edit.get("phase")
    if phase is not None and phase not in context["phase_fractions"]:
        raise ValueError("phase must be measured on this parent within the objective")
    # Amdahl applies only if the declared change is confined to this measured
    # phase. Fixed-work Roofline is a conditional model for the identical kernel.
    ceiling = context["fixed_work_ceiling"] if edit.get("fixed_work") is True else None
    bound = context["phase_fractions"].get(phase, 1.)
    if ceiling is not None:
        bound = min(bound, 1 - 1 / ceiling)
    work_basis = {}
    if "measured_work" in edit:
        if {"gain", "phase_speedups", "work_ratios"} & edit.keys() or edit.get("fixed_work"):
            raise ValueError("measured_work replaces other gain estimates and models changed work")
        from measured_work import estimate
        estimate_spec = edit["measured_work"]
        remaining = estimate_spec.get("remaining_work") if isinstance(estimate_spec, dict) else None
        worlds = context.get("worlds", len(remaining) if isinstance(remaining, list) else 0)
        if not 1 <= worlds <= 8:
            raise ValueError("measured_work requires 1–8 decision worlds")
        gains, work_basis = estimate(estimate_spec, context, phase, worlds)
        bound = min(bound, work_basis["share"])
    elif "phase_speedups" in edit:
        if phase is None or "gain" in edit or not isinstance(edit["phase_speedups"], list):
            raise ValueError("phase_speedups needs a measured phase and replaces gain")
        speedups = [number(value, "phase speedup") for value in edit["phase_speedups"]]
        if any(value < 1 for value in speedups):
            raise ValueError("phase speedup must be at least 1")
        gains = [context["phase_fractions"][phase] * (1 - 1 / value) for value in speedups]
    else:
        gains = [number(gain, "gain", 1) for gain in edit["gain"]]
    per_world = [bound] * len(gains)
    estimates = edit.get("work_ratios") or {}
    if (not isinstance(estimates, dict) or set(estimates) - {"flop", "dram"}
            or (estimates and edit.get("fixed_work") is True)):
        raise ValueError("work_ratios models changed work with flop and/or dram ratios per world")
    for resource, ratios in estimates.items():
        if not isinstance(ratios, list) or len(ratios) != len(gains):
            raise ValueError("work_ratios requires one ratio per world")
        floor = (context.get("resource_floors") or {}).get(resource)
        for i, value in enumerate(ratios):
            ratio = number(value, resource + " ratio")
            if floor is not None:
                per_world[i] = min(per_world[i], max(0., 1 - floor * ratio))
    validity = edit.get("p_valid", [1.] * len(gains))
    if len(validity) != len(gains):
        raise ValueError("p_valid requires one probability per world")
    cuts = [min(g, cap) for g, cap in zip(gains, per_world, strict=True)]
    incumbent = context.get("incumbent")
    if incumbent:
        relative, hurdle = incumbent["parent_over_incumbent"], incumbent["practical_cut"]
        cuts = [max(0., 1. - relative * (1. - cut) - hurdle) for cut in cuts]
    gains = [cut * number(p, "p_valid", 1) for cut, p in zip(cuts, validity, strict=True)]
    checks = list(OBLIGATIONS[tier])
    shape = context.get("source_shape") or {}
    if shape.get("branches") and tier != "local":
        checks.append("branch-and-fallback-paths")
    if shape.get("loop_nesting", 0) > 1:
        checks.append("loop-carried-dependences")
    return gains, {"tier": tier, "phase": phase, "max_fraction_saved_under_model": bound,
                   "validation_review": checks,
                   **({"measured_work": work_basis} if work_basis else {}),
                   **({"resource_caps_by_world": per_world} if estimates else {})}
