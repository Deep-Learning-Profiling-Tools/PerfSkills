"""Price generated-input reuse on the measured application objective."""

from application_phases import sample_for
from edit_leverage import enabled, threshold
from edit_tiers import MIN_PHASE_SHARE
from experiment_support import candidate_dir, load
from generated_input_links import consumer_reads, documents, producers
from phase_opportunity import application_phases
from selection_objective import kernel_mode
from source_definition import workspace_for
from source_focus import source_command


def _active(plan, state):
    metric = plan.get("metric") or {}
    return (metric.get("phase_scope") == "objective" and metric.get("direction", "lower") == "lower"
            and enabled(plan) and not kernel_mode(state))


def find(plan, run, state, snapshot, *, after=None):
    """One actionable source hypothesis, priced against the unprofiled objective."""
    if not _active(plan, state):
        return {}
    sample = sample_for(run, state, snapshot)
    phases = [row for row in application_phases(run, plan, sample, limit=None) if row.get("marker")]
    if not phases:
        return {}
    if after is not None:
        phase = phases[0]["phase"]
        # Repeat the startup lead only when its consumer becomes the dominant
        # timer. Do not re-emit it at every new incumbent of that phase.
        for name in state["candidates"]:
            if name == after:
                break
            packet = load(candidate_dir(run, name) / "evidence.json", {}).get("agent", {})
            choice = packet.get("decision", {}).get("scope_choice") or {}
            if choice.get("phase") == phase and choice.get("generated_inputs"):
                return {}
    hurdle = threshold(plan)
    eligible = [row for row in (phases[:1] if after is not None else phases)
                if row["share"] >= max(MIN_PHASE_SHARE, hurdle)]
    if not eligible:
        return {}
    try:
        workspace = workspace_for(run, state, snapshot)
        docs = documents(run, workspace, phases, plan.get("cuda_binding"))
        generated_records = list(producers(workspace, docs))
        if not generated_records:
            return {}
        phase_reads = {row["phase"]: consumer_reads(workspace, docs, row) for row in phases}
        for phase in eligible:
            reads = phase_reads[phase["phase"]]
            options = [(len(keys & reads.keys()), symbol, offset, at, bound, sorted(keys))
                       for symbol, offset, at, bound, keys in generated_records if keys & reads.keys()]
            if not options:
                continue
            _, symbol, offset, at, bound, keys = max(options)
            relevant = [key for key in keys if key in reads]
            generated = {"repeat_loop": at, "bound": bound, "reads": {k: reads[k][0] for k in relevant[:2]}}
            for name, other in phase_reads.items():
                if name != phase["phase"] and (key := next((k for k in keys if k in other), None)):
                    generated["other_read"] = {"phase": name, "field": key, "at": other[key][0]}
                    break
            check = ("Verify equal inputs, boundaries and weights in the active generator branch. "
                     "Carry representatives through consumers and expand only at the first full-width use.")
            if loop := next((reads[k][1] for k in relevant if reads[k][1]), None):
                generated["dispatch_loop"] = loop
                check += " If dispatch iterations are independent, compare batching them in one launch."
            inspect = source_command("definition", symbol, snapshot) + f" --offset {offset}"
            return {"parent": snapshot, "phase": phase["phase"], "phase_s": round(phase["seconds"], 6),
                    "cut_pct_to_clear_margin": round(100 * hurdle / phase["share"], 1),
                    "generated_inputs": generated, "inspect": inspect, "check": check}
    except (OSError, ValueError):
        return {}
    return {}


def startup_comparison(plan, run, state, snapshot, *, initial=False):
    from edit_direction import compare

    comparison = compare(plan, run, state, snapshot, initial=initial)
    if scope := find(plan, run, state, snapshot):
        comparison["scope_choice"] = scope
    elif not (plan.get("metric") or {}).get("phase_scope"):
        from jit_tile_work import find as jit_choice
        if tile := jit_choice(plan, run, state, snapshot):
            source = (comparison.get("lexical_paths") or {}).get("kernel") or {}
            if source.get("jit_build") and source.get("contraction") and source.get("writer"):
                layout = tile.get("cuda_tile") or {}
                if layout.get("shared_tile_rank") == 2 and layout.get("loop_trips_and_barrier_sites"):
                    tile["check"] = ("Verify fixed, separable coefficients in the linked writer. In one candidate, "
                                     "compose the contractions and stage the reusable input tile once. Keep the "
                                     "output loop rolled and the inner contraction unrolled. Check shared bytes.")
                else:
                    tile["check"] = ("Verify the fixed-coefficient premise in the linked writer and test the composed "
                                     "contraction first. Reprice staging and lane layout on that candidate.")
            comparison["scope_choice"] = tile
    return comparison
