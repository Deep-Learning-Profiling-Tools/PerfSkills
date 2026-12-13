"""Join replay counters only to timing for the same candidate and kernel.

An older timeline can supply workload context, never current application time.
Replay duration remains in ncu.duration and is not an ROI measurement.
"""

from copy import deepcopy
import hashlib


def join(timeline: dict, kernels: list[dict], phase: str, variant: str | None, run_id=None,
         *, demangled_spacing=False, exact_target=None):
    same_scope = (bool(timeline) and timeline.get("phase") == phase and timeline.get("variant") == variant
                  and (run_id is None or timeline.get("run_id") == run_id))
    def identity(name):
        # CUPTI and NCU spell the same anonymous namespace differently.
        return "".join(name.replace("<unnamed>", "(anonymous namespace)").split()) if demangled_spacing and name else name

    names = [identity(h.get("name")) for h in timeline.get("hotspots", [])]
    alias = identity(exact_target) if exact_target and len(kernels) == 1 else None
    identities = [identity(k["name"]) for k in kernels]
    if alias and names.count(alias) == 1:
        identities = [alias]
    names_match = bool(identities) and all(names.count(name) == 1 for name in identities)
    fresh = same_scope and names_match
    totals = (deepcopy(timeline["totals"]) if fresh and timeline.get("totals") else
              {"wall_time_s": None, "gpu_busy_s": None, "attributed_s": None})
    # Preserve the timeline ranking when it is genuinely current; otherwise expose
    # only the captured symbols, ranked by replay duration, with unknown ROI cost.
    hotspots = deepcopy(timeline.get("hotspots", [])) if fresh else []
    for rank, (kernel, measured_name) in enumerate(zip(kernels, identities, strict=True), 1):
        hotspot = next((h for h in hotspots if identity(h["name"]) == measured_name), None)
        if hotspot is None:
            hotspot = {"rank": rank, "name": kernel["name"], "kind": "gpu-kernel",
                       "file": None, "line": None, "module": None,
                       "self_time_s": None, "total_time_s": None, "pct_of_wall": None,
                       "calls": None, "samples": None, "callpath": None,
                       "metrics": {}, "amdahl_ceiling": None}
            hotspots.append(hotspot)
        hotspot["name"] = kernel["name"]
        hotspot["metrics"] = (hotspot.get("metrics") or {}) | {"ncu": kernel}
        share_pct = hotspot.get("pct_of_wall")
        if demangled_spacing and fresh and isinstance(share_pct, (int, float)) and 0 < share_pct < 100:
            hotspot["amdahl_ceiling"] = 1 / (1 - share_pct / 100)
    provenance = deepcopy(timeline.get("scope") or {}) if fresh and demangled_spacing else {}
    provenance.update({"timing_join": "same-candidate-and-symbol" if fresh else "context-only",
                  "timeline_phase": timeline.get("phase"), "timeline_variant": timeline.get("variant"),
                  "counter_phase": phase, "counter_variant": variant,
                  "ranking": "timeline-time" if fresh else "replay-duration-not-roi"})
    if fresh and alias and identities == [alias]:
        provenance["timing_target_sha256"] = hashlib.sha256(alias.encode()).hexdigest()
    return totals, hotspots, provenance
