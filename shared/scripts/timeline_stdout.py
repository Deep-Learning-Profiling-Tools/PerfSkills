"""Extract an application metric from a validated timeline capture."""

import math

from campaign_io import check_oracle, extract


def diagnostic_metric(plan, profile_raw):
    """Keep the application's clock separate from the NVTX range duration."""
    metric = plan.get("metric") or {}
    oracle = plan.get("oracle") or {}
    if (metric.get("source") != "stdout" or metric.get("phase_scope") or
            oracle.get("type") != "stdout_regex"):
        return {}
    try:
        stdout = (profile_raw / "nsys-capture.stdout.txt").read_text(errors="replace")
        check = check_oracle(oracle, 0, stdout, "", None, {}, {}, profile_raw)
        if not check["passed"]:
            return {}
        value = extract(metric, stdout, "", None, {})
        if math.isfinite(value) and value > 0:
            return {"diagnostic_metric": value, "diagnostic_metric_role": "instrumented-not-for-ranking"}
    except (OSError, ValueError, KeyError):
        pass
    return {}
