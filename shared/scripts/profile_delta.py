#!/usr/bin/env python3
"""Build and cache compact per-candidate profile deltas."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from experiment_support import (REPO, candidate_dir, compact_number, display, load,
                                resolve, sha256, source_state)
from kernel_evidence import compact_ncu, ncu_delta


def profile_variables(plan: dict, run: Path, candidate_id: str, workspace: Path) -> dict[str, str]:
    profile_dir = candidate_dir(run, candidate_id) / "profile"
    values = {"repo": str(REPO), "run_id": plan["run_id"], "run_dir": str(run),
              "id": candidate_id, "workspace": str(workspace),
              "profile_phase": "baseline" if candidate_id == "baseline" else "variant",
              "profile_dir": str(profile_dir),
              "profile_raw": str(run / "raw/iteration" / candidate_id)}
    profile = plan["iteration_profile"]
    values["baseline_profile"] = str(resolve(profile["baseline_profile"], values))
    values["profile_output"] = str(resolve(profile["profile_output"], values))
    values["diff_output"] = str(profile_dir / "profile-diff.json")
    return values


def profile_signature(plan: dict, workspace: Path, values: dict[str, str], *, timeline=False) -> str:
    dependencies = []
    for stage in plan["iteration_profile"]["stages"]:
        for value in stage.get("fingerprint_inputs", []):
            path = resolve(value, values)
            dependencies.append({"path": str(path),
                                 "sha256": sha256(path) if path.is_file() else None})
    kernel_config = plan.get("kernel_profile") or {}
    needs = kernel_config.get("evidence_needs") or []
    material = {
        "normalization_revision": 3 if "gpu-source-line" in needs else 2,
        "contract": plan["iteration_profile"],
        "kernel_contract": plan.get("kernel_profile"),
        "source": source_state(workspace, plan["source"]["fingerprint_globs"]),
        "baseline_profile_sha256": sha256(Path(values["baseline_profile"])),
        "dependencies": dependencies,
    }
    if timing_profile := kernel_config.get("timing_profile"):
        material["joined_timing_sha256"] = sha256(Path(timing_profile))
        material["normalization_revision"] = 5
    if timeline:
        # Asking a different question of the same timeline does not change
        # which application, streams, or activities the capture records.
        material.pop("kernel_contract")
        material["timeline_environment"] = plan.get("env"), plan.get("execution", {}).get("env")
    return hashlib.sha256(json.dumps(material, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


TIMELINE_STAGES = {"nsys-capture", "nsys-export", "nsys-reduce"}


def timeline_checkpoint(plan, run, workspace, candidate, signature, profile, details):
    """Bind an already reduced trace to the exact application image and plan."""
    from device_images import paths

    images = paths(plan, run, workspace, candidate)
    if len(images) != 1 or not profile.is_file() or not details.is_file():
        return None
    return {"signature": signature, "binary_sha256": sha256(images[0]),
            "profile_sha256": sha256(profile), "details_sha256": sha256(details)}


def _metric(item: dict, name: str):
    value = item.get(name)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        value = (item.get("metrics") or {}).get(name)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def target_delta(plan: dict, baseline: dict, variant: dict) -> dict | None:
    attribution = plan.get("attribution") or {}
    if not attribution:
        return None
    metric = attribution.get("metric", "self_time_s")

    def total(profile: dict, pattern: str):
        expression = re.compile(pattern)
        values = [_metric(item, metric) for item in profile.get("hotspots", [])
                  if expression.search(item.get("name", ""))]
        values = [value for value in values if value is not None]
        return sum(values) if values else None

    before = total(baseline, attribution["baseline_target_regex"])
    after = total(variant, attribution["variant_target_regex"])
    change = ((after / before - 1) * 100 if before and after is not None else None)
    return {"metric": metric, "base": compact_number(before), "opt": compact_number(after),
            "pct": compact_number(change)}


def kernel_work_shift(parent, candidate, name):
    """Find opposing changes in one kernel and the rest of its measured region."""
    def scope(profile):
        tool = profile.get("tool") or {}
        region = profile.get("scope") or {}
        if region.get("policy") == "nvtx-roi" and region.get("name") and tool.get("name") in {
            "cupti-activity", "nsight-systems"
        }:
            return (tool["name"], tool.get("version"), region["name"], region.get("exclusions"))
        return None

    basis = scope(candidate)
    if basis is None or scope(parent) != basis:
        return None

    def times(profile):
        rows = [row for row in profile.get("hotspots", []) if row.get("kind") == "gpu-kernel"]
        if not rows or any(row.get("self_time_s") is None for row in rows):
            return None, 0
        return (sum(row["self_time_s"] for row in rows if row.get("name") == name)
                if any(row.get("name") == name for row in rows) else None,
                sum(row["self_time_s"] for row in rows))

    before, before_sum = times(parent)
    after, after_sum = times(candidate)
    if before is None or after is None:
        return None
    kernel = after - before
    others = after_sum - before_sum - kernel
    if kernel * others < 0 and min(abs(kernel), abs(others)) >= .01 * before_sum:
        return {"kernel_delta_ms": round(kernel * 1000, 3), "other_kernels_delta_ms": round(others * 1000, 3)}
    return None


def _movement(diff: dict, direction: str) -> dict | None:
    preferred = [item for item in diff.get("metric_deltas", [])
                 if item.get("metric") == "self_time_s"]
    groups = preferred or diff.get("metric_deltas", [])
    rows = [(group.get("metric"), row) for group in groups
            for row in group.get(direction, [])]
    if not rows:
        return None
    metric, row = max(rows, key=lambda pair: abs(pair[1].get("wall_impact_pct")
                                                  or pair[1].get("delta") or 0))
    result = {"name": row.get("name"), "file": row.get("file"), "line": row.get("line"),
              "metric": metric, "pct": compact_number(row.get("change_pct")),
              "wall_pct": compact_number(row.get("wall_impact_pct"))}
    return {key: value for key, value in result.items() if value is not None}


def profile_capsule(plan: dict, candidate_id: str, baseline: dict, variant: dict,
                    diff: dict, sources: dict, artifact: Path, cache: str,
                    kernel_profile: dict | None = None,
                    baseline_kernel_profile: dict | None = None,
                    parent_kernel_profile: dict | None = None) -> dict:
    remaining = diff.get("remaining_leverage") or {}
    # A counter-only profile identifies a real captured symbol, but carries no
    # current application timing with which to rank remaining time leverage.
    if not remaining.get("name"):
        captured = ((variant.get("kernel_diagnostics") or {}).get("kernels") or [{}])[0]
        remaining = {"name": captured.get("name"), "pct_of_variant_wall": None}
    source_target = next((item for item in sources.get("targets", [])
                          if item.get("hotspot") == remaining.get("name")), None)
    source = (source_target or {}).get("source") or {}
    source_slice = (source_target or {}).get("slice") or {}
    resolution = (source_target or {}).get("resolution") or {}
    next_target = {"name": remaining.get("name"),
                   "file": source.get("path") or remaining.get("file"),
                   "line": source.get("match_line") or remaining.get("line"),
                   "lines": ([source.get("start_line"), source.get("end_line")]
                             if source.get("start_line") and source.get("end_line") else None),
                   "slice": source_slice.get("path"), "confidence": resolution.get("confidence"),
                   "wall_pct": remaining.get("pct_of_variant_wall")}
    next_target = {key: value for key, value in next_target.items() if value is not None}
    ncu = kernel_profile or compact_ncu(variant)
    if ncu and baseline_kernel_profile:
        ncu = dict(ncu)
        ncu["delta_baseline"] = ncu_delta(baseline_kernel_profile, ncu)
        ncu["delta"] = ncu["delta_baseline"]
        ncu["delta_parent"] = ncu_delta(parent_kernel_profile or baseline_kernel_profile, ncu)
    changed_symbol = (ncu and baseline_kernel_profile and ncu.get("kernel") and
                      baseline_kernel_profile.get("kernel") and ncu["kernel"] != baseline_kernel_profile["kernel"])
    if ncu and (plan.get("adaptive_target_changed") or changed_symbol):
        ncu = dict(ncu) | {"target_changed": True, "delta_baseline": None, "delta": None,
                          "delta_parent": None, "comparison_scope": "different-symbol-counters-not-diffed"}
    result = {
        "id": candidate_id, "status": "complete", "cache": cache,
        "scope": variant.get("scope"),
        "wall_pct": ((diff.get("headline") or {}).get("wall_s") or {}).get("change_pct"),
        "gpu_pct": ((diff.get("headline") or {}).get("gpu_busy_s") or {}).get("change_pct"),
        "target": target_delta(plan, baseline, variant), "gain": _movement(diff, "decreases"),
        "regression": _movement(diff, "increases"), "ncu": ncu,
        "next": next_target or None, "artifact": display(artifact),
    }
    if plan.get("adaptive_target_changed"):
        result["target"] = {"comparison_scope": "different-kernel-symbols", "delta": None}
    return {key: value for key, value in result.items() if value is not None}
