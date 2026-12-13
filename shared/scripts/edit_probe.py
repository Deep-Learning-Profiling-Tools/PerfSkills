"""Test whether resolving one uncertain premise is worth delaying a concrete edit."""

import math

from copy import deepcopy
from action_value import choose
from edit_leverage import _number
from experiment_support import write
from probe_information import bits, channel
from probe_quotes import quotes
from rewrite_evidence import identity
from skill_binding import digest

ZERO = {"wall_s": 0., "packet_tokens": 0.}


def evaluate(comparison, spec, menu):
    """One uncertain proposal. Other offers keep their utility in both worlds.

    Correctness is conditional on the premise. Its probability and the
    probability that the premise holds are deliberately kept separate.
    """
    index, need, raw_prior, raw_reliability = spec
    if not str(index).isdigit() or int(index) - 1 not in comparison["order"]:
        raise ValueError("--probe needs an eligible option number starting at 1")
    which = int(index) - 1
    prior, reliability = _number(raw_prior, True), _number(raw_reliability, True)
    if reliability < .5:
        raise ValueError("use 50 to 100 percent for symmetric diagnostic reliability")
    rows = comparison["options"]
    uncertain = rows[which]
    # Convert score units to [0,1] for the same decision engine as plan-edit.
    scale = max(1., *(rows[i]["score"] for i in comparison["order"]))
    edits = []
    for i in comparison["order"]:
        benefit = rows[i]["score"] / scale
        edits.append({"name": str(i + 1), "cost": ZERO, "gain": [benefit, 0. if i == which else benefit]})
    for field in ("expected_cut", "score"):
        uncertain[field] *= prior
    uncertain["premise_probability"] = prior
    comparison["order"].sort(key=lambda i: (rows[i]["score"], rows[i]["expected_cut"]), reverse=True)
    now = rows[comparison["order"][0]]["score"]
    report = {"option": which + 1, "need": need, "prior": prior, "reliability": reliability,
              "action": "edit", "snapshot": comparison["parent"], "offers": []}
    if menu.get("status") == "already-observed":
        # Check whether even a perfect answer could change the next edit.
        best_other = max((rows[i]["score"] for i in comparison["order"] if i != which), default=0.)
        if 0 < prior < 1 and uncertain["score"] > prior * best_other and best_other:
            return report | {"action": "reuse", "reason": "already-observed"}
        return report | {"reason": "same-preferred-edit"}
    ordinary = menu.get("ordinary_trial_reserve") or {}
    best = 0.
    for quote in menu.get("offers", ()):
        record = dict(quote)
        report["offers"].append(record)
        if quote.get("disposition"):
            continue
        likelihood = channel(quote["coverage_prior"], reliability)
        probe = {"name": quote["provider"], "cost": ZERO, "likelihood": likelihood}
        result = choose([prior, 1-prior], edits, [probe], ZERO, ZERO)
        outcome = result["probes"][0]
        picks = outcome["edit_by_outcome"]
        choice_bits = bits([prior, 1-prior], likelihood, picks)
        # Observing the optimal action gives the same expected utility as
        # observing the signal. Apply Pinsker to this coarser channel, with
        # keep=0 and nonnegative offer scores.
        spread = max(max(e["gain"]) for e in edits)
        bound = min(outcome["upper_bound"], spread * math.sqrt(choice_bits * math.log(2) / 2))
        record.update(signal_bits=outcome["information_nats"] / math.log(2), choice_bits=choice_bits,
                      upper_bound=scale * bound, evsi=scale * outcome["evsi"], picks=picks)
        if record["evsi"] <= 1e-12:
            record["disposition"] = "no-improvement-in-choice"
            continue
        if not all(ordinary.get(k, 0) > 0 for k in ZERO):
            record["disposition"] = "unknown-trial-cost"
            continue
        # Evidence consumes the tighter fraction of an ordinary trial's two
        # resources. Price that delay at the expected value of acting now.
        overhead = max(quote["reserve_s"]/ordinary["wall_s"],
                       quote["packet_tokens"]/ordinary["packet_tokens"])
        charge = now * (overhead + quote.get("resource_charge", 0.))
        record.update(charge=charge, net=record["evsi"] - charge)
        if record["upper_bound"] <= charge + 1e-12:
            record["disposition"] = "information-bound-below-cost"
            continue
        if record["net"] > best + 1e-12:
            best = record["net"]
            report.update(action="observe", provider=quote["provider"])
    if not report["offers"]:
        report["reason"] = menu.get("status", "no-capable-provider")
    if ordinary:
        report["ordinary_trial_reserve"] = ordinary
    return report


def decide(plan, run, state, comparison, spec):
    parent = comparison["parent"]
    tests = spec if isinstance(spec[0], (list, tuple)) else [spec]
    if len(tests) > 5 or len({str(test[1]) for test in tests}) != len(tests):
        raise ValueError("specify up to five distinct ways to check one premise")
    if len({(str(test[0]), _number(test[2], True)) for test in tests}) != 1:
        raise ValueError("all probes must refer to the same option and premise probability")
    proposals = deepcopy(comparison)
    audits = []
    for test in tests:
        menu = quotes(plan, run, state, parent, test[1])
        ranking = deepcopy(proposals)
        audit = evaluate(ranking, test, menu)
        audits.append({"information": audit, "quote": menu})
        comparison.update(ranking)
    def priority(item):
        info = item["information"]
        best = max((o["net"] for o in info["offers"] if "net" in o), default=-math.inf)
        return info["action"] == "reuse", info["action"] == "observe", best
    selected = max(audits, key=priority)
    report = selected["information"]
    document = {"comparison": comparison, "information": report, "alternatives": audits,
                "fingerprint": identity(state, parent)}
    token = digest(document)[:16]
    write(run / "decisions" / (token + ".json"), document)
    output = {k: report[k] for k in ("action", "option", "need", "snapshot", "reason") if k in report}
    output["decision_id"] = token
    if len(audits) > 1:
        output["compared"] = len(audits)
    offers = report["offers"]
    if offers:
        row = max(offers, key=lambda x: x.get("net", -math.inf))
        output.update(provider=row["provider"], reserve_s=round(row["reserve_s"], 2),
                      packet_tokens=round(row["packet_tokens"]), cost_basis=row["cost_basis"],
                      token_basis=row["token_basis"])
        for field in ("signal_bits", "evsi", "charge"):
            if field in row:
                output[field] = round(row[field], 5)
        if row.get("disposition"):
            output["reason"] = row["disposition"]
        elif report["action"] == "observe":
            output["if_support_oppose_empty"] = row["picks"]
        else:
            output["reason"] = "cost-exceeds-decision-value"
    return output


def inspect(run, token):
    import re
    from experiment_support import load
    if not re.fullmatch(r"[0-9a-f]{16}", token or ""):
        raise ValueError("use --target DECISION_ID for a priced comparison")
    doc = load(run / "decisions" / (token + ".json"), {})
    if not doc.get("alternatives") or digest(doc)[:16] != token:
        raise ValueError("no matching proposal comparison")
    rows = []
    for audit in doc["alternatives"]:
        report = audit["information"]
        for offer in report["offers"]:
            rows.append({"need": report["need"], **{k: v for k, v in offer.items()
                         if k in ("provider", "reserve_s", "cost_basis", "token_basis", "packet_tokens",
                                  "signal_bits", "choice_bits", "evsi", "upper_bound", "charge", "net", "picks", "disposition")}})
        if not report["offers"]:
            rows.append({"need": report["need"], "reason": report.get("reason")})
    return {"snapshot": doc["comparison"]["parent"], "action": doc["information"]["action"],
            "units": "normalized edit score, seconds, packet tokens", "offers": rows}
