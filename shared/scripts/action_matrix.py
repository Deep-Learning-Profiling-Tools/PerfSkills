"""Price profiler capabilities and ordinary controller actions on the same snapshot."""

from statistics import mean

from acquisition_value import forecast
from action_cost_model import client_intervals, edit_estimate, estimate, runtime, samples
from decision_learning import memory_path, objective
from evidence_scope import requires_roi, roi_scope
from experiment_support import REPO, load
from profiler_registry import registered_skills
from skill_binding import binding, context, digest, recipe_key, store_path


def history_for(plan, run, state):
    bound = binding(plan)
    same = (state.get("skill_runtime") or {}).get("binding") in {None, bound["key"]}
    independent = state if same else state | {"acquisition_costs": {}}
    records = load(store_path(plan, bound), {}).get("recipes", {}) if bound["observed"] else {}
    memory = load(memory_path(plan, bound["key"]), {}) if bound["observed"] else {}
    wall = (load(run / "baseline-timing.json", {}).get("sample") or {}).get("wall_s")
    return independent, (context(plan, state), objective(plan), records, memory, wall)


def price_offer(history, candidate, needs):
    nature, goal, records, memory, wall = history
    key = recipe_key(candidate, needs, nature)
    record = records.get(key) or {}
    experience = memory.get(digest([key, goal])) or {}
    cost = forecast(candidate, record, experience, wall)
    deliveries = experience.get("deliveries") or []
    usable = (1 + record.get("coverage_sum", 0)) / (2 + record.get("attempts", 0))
    usable *= (1 + sum(d["visible"] for d in deliveries)) / (1 + len(deliveries))
    return cost | {"coverage_prior": min(1., max(0., usable))}, record


def known_capabilities(run, state, parent):
    """The first capture precedes state creation. Verify its provenance before quoting reuse."""
    from capture_history import known_capabilities as archived
    from profile_observations import timeline_observations
    observed = archived(run, state, parent)
    identity = state.get("contract_sha256")
    if parent != "baseline" or not identity or not state.get("run_id"):
        return observed
    if load(run / "baseline-fingerprint.json", {}).get("contract_sha256") != identity:
        return observed
    profile = load(run / "profile.baseline.json", {})
    if profile.get("run_id") != state["run_id"] or profile.get("phase") != "baseline":
        return observed
    source = load(run / "baseline-acquisition.json", {})
    tool = (profile.get("tool") or {}).get("name")
    if source.get("provider") == "pw-nsight-systems" and tool == "nsight-systems":
        observed.update(timeline_observations(profile, load(run / "roi-metrics.json", {})))
    for attempt in source.get("attempts", []):
        if (attempt.get("surface") != source.get("provider") or attempt.get("status") != "complete"
                or attempt.get("scope") != profile.get("scope")):
            continue
        observed.update(attempt.get("observed_capabilities") or [])
        if tool == "cupti-activity" and attempt.get("surface") == "pw-cupti" and profile.get("hotspots"):
            observed.add("gpu-hotspot")
            if roi_scope(profile.get("scope")):
                observed.add("roi-attribution")
    return observed


def providers(plan, run, state, *, short=False, target=None):
    """Advertised matrix only. No capability probe or compilation just to list costs."""
    routing, history = history_for(plan, run, state)
    costs = routing.get("acquisition_costs") or {}
    activity = ["gpu-hotspot"] + (["roi-attribution"] if requires_roi(plan) else [])
    registry = {r["skill"]: r for r in registered_skills(load(REPO / "shared/config/registry.json", {}))}
    entries = [("pw-cupti", "activity", activity), ("pw-nsight-systems", "timeline", ["sync"]),
               ("pw-nsight-compute", "kernel", ["gpu-occupancy"])]
    if not short:
        entries.extend([("pw-cupti", "pc-sampling", ["gpu-pc", "instruction-stalls"]),
                        ("pw-hpctoolkit", "context", ["call-context"]),
                        ("pw-gpa", "pc", ["causal-stall-attribution"])])
        for key in costs:
            fields = key.split(":", 2)
            if len(fields) == 3 and fields[0] in registry:
                entries.append((*fields[:2], fields[2].split(",")))
    seen = set()
    for provider, mode, needs in entries:
        skill = registry.get(provider)
        if not skill or not set(needs) <= set(skill["answers"]):
            continue
        signals = skill["answers"]
        if provider == "pw-cupti":
            signals = [x for x in signals if (x in {"gpu-pc", "instruction-stalls"}) == (mode == "pc-sampling")]
        if target in signals:
            needs = activity if target == "gpu-hotspot" and requires_roi(plan) else [target]
            if not set(needs) <= set(signals):
                continue
            if mode in {"pc", "context"}:
                mode = "pc" if target in {"gpu-source-line", "instruction-stalls", "memory-latency",
                                           "causal-stall-attribution"} else "context"
        key = provider + ":" + mode + ":" + ",".join(sorted(needs))
        if key in seen:
            continue
        seen.add(key)
        recent = costs.get(key) or []
        item = {"skill": provider, "tool": "native" if mode in {"pc", "context"} else mode, "cost_rank": skill["cost_rank"],
                "measured_s": mean(recent) if recent else None}
        cost, _ = price_offer(history, item, needs)
        yield key, signals, cost


def startup(plan, run, state):
    from probe_information import enabled
    if not enabled(plan):
        return {}
    rows = []
    for key, _, cost in providers(plan, run, state, short=True):
        provider, _, need = key.split(":", 2)
        rows.append([provider, need, round(cost["wall_s"], 2), round(cost["packet_tokens"]),
                     cost["cost_basis"], cost["token_basis"]])
    return {"profile_estimates_s_packet_tokens": rows, "costs": "inspect --section costs --group matrix"}


# The catalogue includes cold choices so a missing observation never looks free.
ACTIONS = ("inspect:source:summary", "inspect:source:slice", "inspect:source:calls", "inspect:source:definition",
           "inspect:source:phase", "inspect:evidence:resources", "inspect:evidence:timing",
           "inspect:evidence:assembly", "inspect:evidence:assembly:compare", "inspect:harness:build-fanout",
           "prepare", "prepare-batch", "check:build", "check", "evaluate", "edit", "confirm", "report")


def useful(row):
    """Empty lookups must not make a future source or binary answer seem cheap."""
    return row.get("status") not in {"failed", "blocked", "unavailable", "unresolved", "ambiguous",
                                     "definition-unresolved", "unknown-target", "missing"}


def controller_price(plan, history, intervals, key, prior=None):
    if key.startswith("inspect:evidence:assembly") and runtime(plan).get("binary_audit") is False:
        return None
    if key == "edit":
        return edit_estimate(history, prior, intervals=intervals)
    if key.startswith("inspect:") and runtime(plan).get("information_policy"):
        history = {key: [row for row in history.get(key, []) if useful(row)]}
    return estimate(history, key, prior, intervals=intervals)


def inspect(plan, run, state, parent, target=None):
    if parent in {None, "current"}:
        parent = (state.get("confirmed") or state.get("best") or {}).get("id") or "baseline"
    if parent != "baseline" and parent not in state.get("candidates", {}):
        raise ValueError("unknown action-cost snapshot")
    history, intervals = samples(run), client_intervals(run)
    observed = sorted(known_capabilities(run, state, parent))
    result = {"snapshot": parent, "observed": observed,
              "profile_columns": ["provider:mode:priced-capabilities", "advertised", "seconds",
                                  "packet_tokens", "time_basis", "token_basis"],
              "profiles": [], "controller_columns": ["key", "p80_s", "p80_packet_tokens", "samples"],
              "actions": [], "unpriced": [],
              "scope": "Controller requests and responses. Client intervals raise reserves when available. "
                       "Check provider eligibility for the specific request before capture."}
    if parent == "baseline":
        baseline = load(run / "baseline-acquisition.json", {})
        if baseline.get("provider") and baseline.get("adapter_wall_s") is not None:
            result["baseline_capture"] = [baseline.get("provider"), baseline["adapter_wall_s"]]
    recorded = {key: [round(mean(values), 3), len(values)]
                for key, values in (state.get("acquisition_costs") or {}).items()
                if key.count(":") == 2 and values and (not target or target in key)}
    if recorded:
        result["recorded_this_run_mean_s_and_count"] = recorded
    for key, answers, cost in providers(plan, run, state, target=target):
        if not target or target in answers or target in key.split(":") or target == key:
            result["profiles"].append([key, answers, round(cost["wall_s"], 3), round(cost["packet_tokens"]),
                                       cost["cost_basis"], cost["token_basis"]])
    for key in dict.fromkeys((*ACTIONS, *sorted(history))):
        if target and key != target:
            continue
        if key.startswith("inspect:evidence:assembly") and runtime(plan).get("binary_audit") is False:
            continue
        price = controller_price(plan, history, intervals, key)
        if price:
            budget = price["reserve"]
            result["actions"].append([key, round(budget["wall_s"], 4), round(budget["packet_tokens"]), price["samples"]])
        else:
            result["unpriced"].append(key)
    return result
