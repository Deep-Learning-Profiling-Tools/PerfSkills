"""One-step decision value under separate wall-time and context budgets."""

import math

RESOURCES = ("wall_s", "packet_tokens")


def number(value, label, upper=None):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or (upper is not None and value > upper)):
        raise ValueError(f"{label} requires a finite nonnegative number"
                         + (f" ≤ {upper}" if upper is not None else ""))
    return value


def vector(values, label):
    if not isinstance(values, dict) or set(values) != set(RESOURCES):
        raise ValueError(f"{label} requires wall_s and packet_tokens")
    return tuple(number(values[key], f"{label}.{key}") for key in RESOURCES)


def dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def fits(cost, budget):
    return all(c <= b for c, b in zip(cost, budget, strict=True))


def _probabilities(prior, probes):
    if not isinstance(prior, list) or not 1 <= len(prior) <= 8:
        raise ValueError("prior requires 1–8 probabilities")
    prior = [number(p, "prior", 1) for p in prior]
    if not math.isclose(sum(prior), 1, rel_tol=0, abs_tol=1e-8):
        raise ValueError("prior must sum to 1")
    for probe in probes:
        likelihood = probe["likelihood"]
        if (not isinstance(likelihood, list) or not 1 <= len(likelihood) <= 8
                or any(not isinstance(row, list) or len(row) != len(prior) for row in likelihood)):
            raise ValueError("likelihood requires 1–8 outcome rows over the supplied worlds")
        for column in zip(*likelihood, strict=True):
            if not math.isclose(sum(number(p, "likelihood", 1) for p in column),
                                1, rel_tol=0, abs_tol=1e-8):
                raise ValueError("outcome likelihoods must sum to 1 in each world")
    return prior


def _best(weights, edits):
    # Keep the incumbent on an exact tie, including zero-probability outcomes.
    return max(((dot(weights, utility), name) for name, _, utility in edits),
               key=lambda pair: pair[0])


def choose(prior, edits, probes, budget, prices):
    """Keep, edit now, or acquire one observation and condition the next edit on it.

    Gains are modeled reductions of the same parent objective, in fractions of
    its runtime. A failed candidate leaves the incumbent in place. Its cost
    still enters the net utility. Each probe's likelihood includes its failures.
    """
    prior = _probabilities(prior, probes)
    budget, prices = vector(budget, "budget"), vector(prices, "prices")
    actions = [("keep", (0, 0), [0] * len(prior))]
    for edit in edits:
        name, gain = edit["name"], edit["gain"]
        if name == "keep" or any(name == key for key, _, _ in actions) or len(gain) != len(prior):
            raise ValueError("edits need distinct names and one gain per world")
        cost = vector(edit["cost"], name)
        gains = [number(value, f"{name}.gain", 1) for value in gain]
        if fits(cost, budget):
            actions.append((name, cost, [value - dot(cost, prices) for value in gains]))
    current, edit = _best(prior, actions)
    perfect = sum(p * max(utility[i] for _, _, utility in actions) for i, p in enumerate(prior))
    spread = max(max(u) for _, _, u in actions) - min(min(u) for _, _, u in actions)
    result = {"choice": "edit" if edit != "keep" else "keep", "edit": edit,
              "edit_value": current, "evpi": max(0, perfect - current), "probes": []}
    best = current
    for probe in probes:
        name, cost = probe["name"], vector(probe["cost"], probe["name"])
        if not fits(cost, budget):
            result["probes"].append({"name": name, "status": "over-budget"})
            continue
        residual = tuple(b - c for b, c in zip(budget, cost, strict=True))
        remaining = [item for item in actions if fits(item[1], residual)]
        gross = feasible = information = 0.
        recommendations = []
        for likelihood in probe["likelihood"]:
            joint = [p * q for p, q in zip(prior, likelihood, strict=True)]
            probability = sum(joint)
            value, choice = _best(joint, remaining)
            gross += _best(joint, actions)[0]
            feasible += value
            information += sum(p * math.log(q / probability)
                               for p, q in zip(joint, likelihood, strict=True) if p > 0)
            recommendations.append(choice if probability else None)
        price = dot(cost, prices)
        value = feasible - price
        result["probes"].append({
            "name": name, "evsi": max(0, gross - current), "information_nats": max(0, information),
            "upper_bound": min(result["evpi"], spread * math.sqrt(max(0, information) / 2)),
            "value_after_cost_and_budget": value, "edit_by_outcome": recommendations,
        })
        if value > best + 1e-12:
            best = value
            result.update(choice="observe", probe=name)
    return result
