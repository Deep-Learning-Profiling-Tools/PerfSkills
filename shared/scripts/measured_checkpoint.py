"""Publish completed measurements before optional diagnostics can fail or be cancelled."""

import math

from experiment_state import save_state


def select_best(plan, state):
    """Recompute the application incumbent when a repair replaces a result."""
    from selection_objective import kernel_mode
    if kernel_mode(state):
        return
    candidates = state.get("candidates") or {}
    incumbent = (state.get("best") or {}).get("id")
    direction = 1 if plan["metric"].get("direction", "lower") == "lower" else -1
    eligible = []
    for cid, meta in candidates.items():
        row = meta.get("result") or {}
        value = (row.get("metric") or {}).get("median")
        point = (row.get("improvement") or {}).get("point")
        if ((row.get("correctness") or {}).get("passed") and
                type(value) in (int, float) and math.isfinite(value) and
                type(point) in (int, float) and math.isfinite(point) and point > 0):
            eligible.append((direction * value, cid != incumbent, cid, point))
    winner = min(eligible, key=lambda item: item[:2], default=None)
    state["best"] = ({"id": winner[2], "improvement": winner[3],
                      "workspace": candidates[winner[2]]["workspace"]} if winner else None)


def pending(plan, run, state, batch, ids, incumbent):
    select_best(plan, state)
    state["batches"].append({"id": batch.name, "phase": "screen-pending-evidence", "candidates": ids,
         "incumbent_before": incumbent, "profiles": [], "artifact": str(batch / "campaign-result.json")})
    save_state(run, state)


def recover(plan, run, state, entry):
    select_best(plan, state)
    known = next((b for b in state.get("batches", []) if b["id"] == entry["id"]), None)
    if known is None:
        known = dict(entry);state.setdefault("batches", []).append(known)
    if known.get("phase") in {None, "screen-pending-evidence"}:
        known.update({"phase": "screen", "profiles": [], "evidence_status": "not-completed"})
    save_state(run, state)
