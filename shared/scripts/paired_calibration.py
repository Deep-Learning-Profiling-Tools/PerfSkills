"""Credit a profiler with the measured difference between paired edit decisions."""

import math
from statistics import mean, stdev

from action_value import number
from brief_facts import resolve_artifact
from capture_history import fingerprint, records
from edit_leverage import threshold
from experiment_support import load, sha256, source_state
from screen_outcome import ratio
from skill_binding import digest
from source_definition import workspace_for


def _pending(state, parent, candidates):
    rows = state.get("candidates", {})
    for name in candidates:
        row = rows.get(name) or {}
        if row.get("parent") != parent or row.get("result"):
            raise ValueError("audit choices must be unevaluated siblings on the measured parent")


def begin(plan, state, parent, candidates, before, capability, provider, stamp):
    if (not ratio(state, parent) or len(candidates) != 2 or len(set(candidates)) != 2
            or before not in candidates or not all(isinstance(v, str) and v for v in (capability, provider, stamp))):
        raise ValueError("paired audit needs a measured parent, two choices, a provider and a fingerprint")
    _pending(state, parent, candidates)
    best = (state.get("best") or {}).get("id") or "baseline"
    model = {"parent": parent, "candidates": list(candidates), "before": before, "capability": capability,
             "provider": provider, "fingerprint": stamp, "incumbent_ratio": max(1., ratio(state, best) or 1.),
             "margin": threshold(plan)}
    return model | {"id": digest(model)[:16]}


def _sources(plan, run, state, candidates):
    patterns = plan["source"]["fingerprint_globs"]
    return {cid: digest(source_state(workspace_for(run, state, cid), patterns)) for cid in candidates}


def _parent_stamp(plan, run, state, parent):
    if parent == "baseline":
        from experiment_state import context, contract_hash

        _, variables = context(plan)
        measured = state.get("contract_sha256")
        if not measured or contract_hash(plan, workspace_for(run, state, parent), variables) != measured:
            raise ValueError("baseline no longer matches the measured contract")
        return measured
    from evidence_acquisition import validate_snapshot

    return fingerprint(run, validate_snapshot(run, state, parent))


def register(plan, run, state, parent, candidates, before, capability, provider):
    stamp = _parent_stamp(plan, run, state, parent)
    audit = begin(plan, state, parent, candidates, before, capability, provider, stamp)
    sources = _sources(plan, run, state, candidates)
    return audit | {"frozen_sources": sources, "id": digest([audit["id"], sources])[:16]}


def after_probe(audit, state, after, probe):
    _pending(state, audit["parent"], audit["candidates"])
    expected = {k: audit[k] for k in ("parent", "provider", "capability", "fingerprint")}
    if not all(probe.get(k) == v for k, v in expected.items()) or not probe.get("artifact"):
        raise ValueError("capture does not belong to the registered observation")
    if after not in audit["candidates"] or (not probe.get("usable") and after != audit["before"]):
        raise ValueError("an unusable observation must keep the original choice")
    cost = {key: number(probe.get(key), key) for key in ("wall_s", "packet_tokens")}
    return audit | {"after": after, "probe": probe | cost}


def observation(run, audit, started_ns, wall_s):
    """Use the saved controller packet and the corresponding new capture index."""
    parent = audit["parent"]
    receipt = run / "candidates" / parent / "evidence.json"
    packet = load(receipt, {})
    detail = packet.get("detail") or {}
    acquired = detail.get("acquisition") or {}
    needs = acquired.get("needs") or []
    if (not packet or receipt.stat().st_mtime_ns < started_ns or detail.get("id") != parent
            or audit["provider"] != acquired.get("provider") or audit["capability"] not in needs
            or acquired.get("reason") == "snapshot-evidence-reused"):
        raise ValueError("the current evidence packet does not match the registered question")
    context = packet.get("context") or {}
    base = {k: audit[k] for k in ("parent", "provider", "capability", "fingerprint")} | {
        "wall_s": wall_s, "packet_tokens": context.get("tokens")}
    if detail.get("status") in {"partial", "blocked", "failed"}:
        return base | {"artifact": str(receipt), "usable": False}
    artifact = resolve_artifact(run, packet.get("profile_artifact"))
    if (not artifact or not artifact.is_file() or not artifact.resolve().is_relative_to(run.resolve())):
        raise ValueError("paired audit requires a run-local capture artifact")
    checksum = sha256(artifact)
    found = any(path.name.startswith(f"{checksum}.") and entry.get("provider") == audit["provider"]
                and audit["capability"] in (entry.get("capabilities") or [])
                for entry, path in records(run, parent, audit["fingerprint"]))
    folder = run / "candidates" / parent / "observations" / "index"
    fresh = any(path.name.split("-", 1)[0].isdecimal()
                and int(path.name.split("-", 1)[0]) >= started_ns
                for path in folder.glob(f"*-{checksum[:12]}.json"))
    if not found or not fresh:
        raise ValueError("paired audit requires a fresh fingerprinted capture with the requested capability")
    return base | {"artifact": str(artifact), "usable": True}


def _gain(state, audit, choice):
    meta = state.get("candidates", {}).get(choice) or {}
    result = meta.get("result") or {}
    correctness = result.get("correctness") or {}
    ranking = result.get("ranking") or {}
    if meta.get("parent") != audit["parent"] or type(correctness.get("passed")) is not bool:
        raise ValueError("each changed choice needs a completed sibling correctness screen")
    if not correctness["passed"]:
        return 0.
    if ranking.get("status") in {"invalid", "unstable", "resolution-limited"}:
        raise ValueError("cannot credit a probe using an unreliable ranking sample")
    measurement = ratio(state, choice)
    if not measurement:
        raise ValueError("a passing choice needs a measured objective")
    return max(0., 1. - audit["incumbent_ratio"] / measurement - audit["margin"])


def score(state, audit, stamp):
    if stamp != audit["fingerprint"] or "after" not in audit:
        raise ValueError("audit requires the same measured parent and a frozen post-probe choice")
    before, after = audit["before"], audit["after"]
    switched = before != after
    gains = {}
    if switched:
        gains = {choice: _gain(state, audit, choice) for choice in audit["candidates"]}
    elif all(((state.get("candidates") or {}).get(cid) or {}).get("result") for cid in audit["candidates"]):
        # A deliberate double screen can expose missed opportunities even when
        # a probe kept the original choice. It earns no profiler credit.
        try:
            gains = {choice: _gain(state, audit, choice) for choice in audit["candidates"]}
        except ValueError:
            pass
    return {"id": audit["id"], "provider": audit["provider"], "capability": audit["capability"],
            "parent": audit["parent"], "changed_choice": switched, "before": before, "after": after,
            "before_gain": gains.get(before), "after_gain": gains.get(after),
            "gain": gains[after] - gains[before] if switched else 0.,
            "missed_sibling_gain": max(gains.values()) - gains[after] if gains else None,
            "usable": audit["probe"]["usable"],
            "wall_s": audit["probe"]["wall_s"], "packet_tokens": audit["probe"]["packet_tokens"]}


def finish(plan, run, state, audit):
    stamp = _parent_stamp(plan, run, state, audit["parent"])
    if _sources(plan, run, state, audit["candidates"]) != audit["frozen_sources"]:
        raise ValueError("a sibling workspace changed after audit registration")
    return score(state, audit, stamp)


def summarize(rows, prices, minimum=5):
    if not rows:
        return {"samples": 0, "status": "unpriced"}
    if (len({row["id"] for row in rows}) != len(rows)
            or len({(row["provider"], row["capability"]) for row in rows}) != 1):
        raise ValueError("use unique audits for one provider and one capability")
    seconds = number(prices.get("wall_s"), "seconds price")
    tokens = number(prices.get("packet_tokens"), "packet-token price")
    gains = [row["gain"] for row in rows]
    net = [row["gain"] - seconds * row["wall_s"] - tokens * row["packet_tokens"] for row in rows]
    switched = [row["gain"] for row in rows if row["changed_choice"]]
    count = len(rows)
    se = stdev(net) / math.sqrt(count) if count > 1 else None
    return {"samples": count, "usable": sum(row["usable"] for row in rows),
            "switches": len(switched), "switch_rate": len(switched) / count,
            "mean_gain_given_switch": mean(switched) if switched else None,
            "mean_gain": mean(gains), "mean_net_gain": mean(net), "net_standard_error": se,
            "status": "estimate" if count >= minimum else "insufficient-audits"}
