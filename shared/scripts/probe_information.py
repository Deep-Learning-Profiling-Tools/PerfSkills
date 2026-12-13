"""Information in a diagnostic and in the decision it can actually change."""

import math

from action_cost_model import runtime
from experiment_support import load

POLICY = "decision-information-v1"


def enabled(plan):
    settings = runtime(plan)
    return (settings.get("enabled", True) and settings.get("decision_value") is not False
            and settings.get("information_policy") == POLICY)


def channel(coverage, reliability):
    """P(signal | premise): support, contradiction, or no usable observation."""
    return [[coverage * reliability, coverage * (1 - reliability)],
            [coverage * (1 - reliability), coverage * reliability],
            [1 - coverage, 1 - coverage]]


def bits(prior, likelihood, choices=None):
    """Mutual information in bits after optionally merging signals with the same action."""
    groups = {}
    for i, row in enumerate(likelihood):
        key = choices[i] if choices is not None else i
        masses = groups.setdefault(key, [0.] * len(prior))
        for j, value in enumerate(row):
            masses[j] += value
    total = 0.
    for row in groups.values():
        marginal = sum(p*q for p, q in zip(prior, row, strict=True))
        for p, q in zip(prior, row, strict=True):
            if p*q:
                total += p*q * math.log2(q / marginal)
    return max(total, 0.)


def diagnostics(branch):
    p = branch["support_prior"]
    prior = [p, 1 - p]
    likelihood = channel(branch["coverage_probability"], branch["reliability_prior"])
    actions = [branch[k] for k in ("if_supported", "if_contradicted", "if_empty")]
    current = branch["edit_without_capture"]
    switch = sum(prob * weight for action, row in zip(actions, likelihood) if action != current
                 for prob, weight in zip(prior, row))
    return {"signal_bits": bits(prior, likelihood), "choice_bits": bits(prior, likelihood, actions),
            "switch_probability": switch}


def gate(plan, item, value):
    """Only an optional, already-priced diagnostic competes with an edit.

    Preserve the ability to discover a previously unavailable action. If no
    possible answer changes the next action, do not spend an optional replay.
    """
    if not enabled(plan):
        return value
    info = diagnostics(item["contingency"])
    item["information"] = info
    if not info["switch_probability"] or (item["contingency"]["concrete_before_capture"]
                                          and info["choice_bits"] <= 1e-12):
        item["disposition"] = "no-informative-edit-switch"
        return min(0., value)
    return value


def distilled(option):
    result = {k: option[k] for k in ("provider", "needs", "disposition", "cost_basis", "token_basis")
              if k in option}
    for k in ("wall_s", "reserve_s", "ordinary_trial_s", "packet_tokens", "net_value"):
        if option.get(k) is not None:
            result[k] = round(option[k], 5 if k == "net_value" else 2)
    contingency = option.get("contingency")
    if contingency:
        info = option.get("information") or diagnostics(contingency)
        result.update({k: round(v, 4) for k, v in info.items()})
        result["if_support_oppose_empty"] = [contingency[k] for k in
                                            ("if_supported", "if_contradicted", "if_empty")]
    if option.get("unavailable"):
        result["unavailable"] = [row.get("skill") for row in option["unavailable"]]
    return result


def inspect(run, candidate):
    """Read-only projection of the original menu, without reprobing the machine."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", candidate or ""):
        raise ValueError("inspect --section decision --group options requires --candidate ID")
    saved = load(run / "candidates" / candidate / "acquisition-decision.json", {})
    if not saved:
        return {"candidate": candidate, "status": "no-optional-comparison-recorded"}
    rows = saved.get("options") or []
    selected = saved.get("selected") or {}
    if saved.get("score_role") == "measured-roi-refresh-cost-vs-one-screen":
        return {"candidate": candidate, "snapshot": saved["snapshot"],
                "action": selected.get("action"), "provider": selected.get("provider"),
                "basis": "ROI refresh cost versus one measured screen",
                "options": [distilled(item) for item in rows]}
    return {"candidate": candidate, "snapshot": saved.get("snapshot"),
            "action": selected.get("action"), "provider": selected.get("provider"),
            "basis": "modeled, net value in log-gain units, packet tokens exclude reasoning",
            "information": "recorded" if any("information" in o for o in rows) else "derived from saved assumptions",
            "options": [distilled(item) for item in rows]}


def note(plan, run, cid, acquisition):
    """Keep the best optional quote inline only where the source decision is still current."""
    if not enabled(plan) or not acquisition.get("action"):
        return {}
    report = load(run / "candidates" / cid / "acquisition-decision.json", {})
    selected = report.get("selected") or {}
    if acquisition.get("action") != selected.get("action") or (
            selected.get("provider") and (selected["provider"] != acquisition.get("provider")
            or set(selected.get("needs", ())) != set(acquisition.get("needs", ())))):
        return {}
    options = report.get("options") or []
    if selected.get("action") == "review-retained-roi-quote":
        best = min((o for o in options if o.get("disposition") == "retained-roi-refresh-available-on-request"),
                   key=lambda o: o["wall_s"], default=None)
    else:
        best = max((o for o in options if o.get("net_value") is not None),
                   key=lambda o: o["net_value"], default=None)
    if best is None:
        return {}
    return {"probe_quote": {"snapshot": report["snapshot"], "provider": best["provider"],
                            "needs": best["needs"], "s": round(best["wall_s"], 2),
                            "packet_tokens": round(best["packet_tokens"]),
                            **({"ordinary_trial_s": round(best["ordinary_trial_s"], 2)}
                               if "ordinary_trial_s" in best else {}),
                            **({"prior": [k for k, field in (("s", "cost_basis"), ("tokens", "token_basis"))
                                          if best.get(field) == "cold-prior"]}
                               if "cold-prior" in (best.get("cost_basis"), best.get("token_basis")) else {})}}
