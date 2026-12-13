"""Keep the ranked objective separate from application and mechanism diagnostics."""

from selection_objective import kernel_mode
from terminal_view import terminal_ncu


def measured(state, request):
    state_iterations = []
    kernel = kernel_mode(state)
    for index, item in enumerate((state.get("candidates") or {}).values(), 1):
        result = item.get("result") or {}
        if (result.get("correctness") or {}).get("passed") is not True:
            continue
        objective = item.get("objective_result") or {}
        if kernel and objective.get("status") != "measured":
            continue
        metric = result.get("metric") or {}
        value = objective.get("seconds") if kernel else metric.get("median")
        speedup = objective.get("speedup") if kernel else (result.get("improvement") or {}).get("point")
        state_iterations.append({
            "iteration": index, "optimization": item.get("description") or item.get("id"),
            "mechanism": item.get("mechanism"),
            "result": {"primary": {"median": value, "improvement": speedup,
                                    "unit": "s" if kernel else (request.get("metric") or {}).get("unit")}},
        })
    return state_iterations


def last_screen(state, request):
    latest = []
    last_batch = (state.get("batches") or [{}])[-1]
    baseline_ns = (((state.get("kernel_profiles") or {}).get("baseline") or {})
                   .get("duration_ns"))
    for candidate_id in (last_batch.get("candidates") or [])[:3]:
        item = (state.get("candidates") or {}).get(candidate_id) or {}
        result = item.get("result") or {}
        kernel = (item.get("profile") or {}).get("ncu") or {}
        objective = item.get("objective_result") or {}
        duration = kernel.get("duration_ns")
        latest.append({
            "id": candidate_id,
            "metric": (request.get("metric") or {}).get("name") or "application",
            "kernel_provider": (state["selection_objective"].get("provider") or "profiled")
                               if kernel_mode(state) else None,
            "kernel_speedup": objective.get("speedup") if objective.get("status") == "measured" else None,
            "roi_speedup": (result.get("improvement") or {}).get("point"),
            "roi_ci95": (result.get("improvement") or {}).get("ci95"),
            "correct": (result.get("correctness") or {}).get("passed"),
            "mechanism_kernel_speedup": (baseline_ns / duration
                                         if baseline_ns and duration else None),
            "ncu": terminal_ncu(kernel),
        })
    return latest, last_batch


def compact_latest(latest, limit):
    if not latest or limit <= 0:
        return ""
    rows = []
    for item in latest[:limit]:
        value = item["roi_speedup"]
        label = item.get("metric") or "application"
        objective = item.get("kernel_provider")
        suffix = "PASS" if item["correct"] else "FAIL"
        roi = f"{value:.3f}x" if value else "unresolved"
        prefix = ""
        if objective:
            ratio = item.get("kernel_speedup")
            measured = f"{ratio:.3f}x" if ratio else "unresolved"
            prefix = f"kernel ({objective})={measured} collateral "
        rows.append(f"{item['id']} {prefix}{label}={roi} {suffix}")
    basis = "profiled kernel" if latest[0].get("kernel_provider") else "unprofiled application metric"
    return ", ".join(rows) + f", rank by {basis}."
