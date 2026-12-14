"""Price tile-staging and lane-layout alternatives from a matched CUDA JIT build."""

import re

from device_images import occa_records
from edit_leverage import enabled, threshold
from experiment_support import REPO, candidate_dir, load
from jit_reanchor import changed_target
from jit_vector_flow import measured_reuse
from jit_work_boundaries import indexed_assembly, nested_unroll, read_only_wait, shared_tile_rank
from region_leverage import measured_targets
from selection_objective import kernel_mode
from source_definition import _definitions, document, workspace_for
from source_focus import source_command
from source_inspect import index_path
from source_work import _loops


_WARP = 32
_IDENT = r"[A-Za-z_]\w*"
_DIM = re.compile(r"\binner\[([01])\]\s*=\s*(\d+)\s*-\s*0\s*;")
_CTA = re.compile(r"\b__syncthreads\s*\(\s*\)")
_LANE_X = re.compile(rf"\b({_IDENT})\s*=\s*0\s*\+\s*threadIdx\.x\s*;")
_SHARED = re.compile(rf"\b__shared__\s+{_IDENT}\s+({_IDENT})\s*\[[^;]+?\]\s*\[")
_STRIDED = re.compile(rf"\+=\s*({_IDENT})\[({_IDENT})\]\[({_IDENT})\]\s*\*")


def _body(path, symbol):
    if path.stat().st_size > 2 ** 20 or path.resolve().parent != path.parent:
        return ""
    rows = list(_definitions(path, symbol, document(path)))
    if len(rows) != 1:
        return ""
    _, _, code, _, start, end = rows[0]
    return code[start + 1:end]


def _build(plan, run, workspace, snapshot, target, path):
    source = path.read_bytes()
    matches = []
    for image, _ in occa_records(plan, run, workspace, snapshot, target["hotspot"]):
        raw = image.parent / f"{path.stem}.raw_source.cpp"
        if (raw.is_file() and raw.resolve().parent == image.parent and raw.stat().st_size <= 2 ** 20
                and raw.read_bytes().endswith(source)):
            matches.append(image.parent)
    if len(matches) != 1:
        return (), ""
    cache, = matches
    launcher = _body(cache / "launcher_source.cpp", target["symbol"])
    dimensions = _DIM.findall(launcher)
    if len(dimensions) != 2 or {axis for axis, _ in dimensions} != {"0", "1"} or "inner[2]" in launcher:
        return (), ""
    dims = tuple(int(value) for _, value in sorted(dimensions))
    body = _body(cache / f"{path.stem}.source.cpp", target["hotspot"])
    return dims, body


def _barrier_loop(body):
    """Count lexical barrier sites in a literal serial loop, without timing them."""
    choices = []
    for start, end, index, header in _loops(body):
        _, _, clauses = header.partition(";")
        test, _, step = clauses.partition(";")
        bound = re.fullmatch(rf"\s*{index}\s*<\s*(\d{{1,3}})\s*", test)
        if (not bound or not re.search(r"=\s*0\s*$", header.partition(";")[0])
                or step.replace(" ", "") not in {index + "++", "++" + index}):
            continue
        count = len(_CTA.findall(body[start:end]))
        if count and int(bound[1]) > 1:
            choices.append((int(bound[1]) * count, int(bound[1]), count))
    return max(choices)[1:] if choices else ()


def _lane_stride(body):
    lane_names = set(_LANE_X.findall(body))
    shared = set(_SHARED.findall(body))
    return next((f"{array}[{lane}][{tap}]" for array, lane, tap in _STRIDED.findall(body)
                 if array in shared and lane in lane_names and tap not in lane_names), None)


def _tile(plan, run, state, snapshot, seen, aligned_staging):
    rows = measured_targets(plan, run, state, snapshot)
    workspace = workspace_for(run, state, snapshot)
    targets, timing, ancestor = [], {}, None
    if rows:
        handle = max(rows, key=lambda key: rows[key]["share"])
        timing = rows[handle]
        if timing["share"] < .25:
            return {}
        targets = load(index_path(run, snapshot), {}).get("targets") or []
        target = next((t for t in targets if t.get("id") == handle), {})
    else:
        target, ancestor = changed_target(plan, run, state, snapshot, workspace)
    source = (target.get("source") or {}).get("path")
    if not source or not target.get("symbol"):
        return {}
    handle = target["id"]
    path = (REPO / source).resolve()
    if path.suffix != ".okl" or not path.is_relative_to(workspace) or path.stat().st_size > 2 ** 20:
        return {}
    dims, body = _build(plan, run, workspace, snapshot, target, path)
    if not dims or not body or not _SHARED.search(body):
        return {}
    width, rows_per_block = dims
    if not (1 < width < _WARP and rows_per_block > 1):
        return {}
    rank = shared_tile_rank(body)
    tile = {"target": handle, "threads": dims, "shared_tile_rank": rank}
    advice = []
    if "read_only_wait" not in seen and (wait := read_only_wait(body)):
        tile["read_only_wait"] = wait
        advice.append("Move the output loop inside the @inner loops. Keep the barrier after loading the tile and check the generated loop.")
    elif "loop_trips_and_barrier_sites" not in seen and (cut := _barrier_loop(body)):
        tile["loop_trips_and_barrier_sites"] = cut
        advice.append("Compare staging once with staging each plane. For a read-only tile, put the serial output loop inside @inner.")
    aligned = next((w for w in (_WARP // 4, _WARP // 2, _WARP) if w >= width), _WARP)
    if (snapshot not in aligned_staging and rank not in aligned_staging
            and width < aligned <= width + 2 and aligned * rows_per_block <= 1024):
        tile["aligned_x"] = aligned
        if aligned_staging:
            advice.append("Recheck row alignment on this staging layout.")
        advice.append(f"Compare x extent and shared pitch {aligned}, masking padded lanes.")
        if stride := _lane_stride(body):
            tile["lane_strided_read"] = stride
            advice.append("Transpose shared coefficients for contiguous lane reads.")
    if "nested_unroll" not in seen and (unroll := nested_unroll(body)):
        tile["nested_unroll"] = unroll
        if unroll.get("staged_value"):
            advice.insert(0, "Roll the output loop with plane-local indices and read the staged tile. Keep the inner contraction unrolled.")
        elif unroll.get("private_plane_state"):
            advice.append("If rolling the output loop, check local memory from runtime-indexed private arrays. Keep the inner contraction unrolled.")
        else:
            advice.append("Try unroll 1 on the output loop, keeping the inner contraction unrolled.")
    if rows and snapshot != "baseline" and "assembly" not in seen:
        if assembly := indexed_assembly(run, workspace, path, body, target["symbol"], rows):
            tile["assembly"] = assembly
            advice.append("Keep the element contractions. Direct-write singleton rows and precompute gather contributors for shared rows.")
    if rows and snapshot != "baseline" and "vector_reuse" not in seen and "assembly" not in tile:
        if reuse := measured_reuse(run, workspace, targets, rows):
            tile["vector_reuse"] = reuse
            advice.append("Compare carrying the later read into the next vector update to share one load. Check intervening uses and flush the final update.")
    if not advice:
        return {}
    result = {"parent": snapshot, "cuda_tile": tile, "check": " ".join(advice)}
    if ancestor:
        return result | {"basis": "current JIT source", "hotspot_reference": ancestor,
                         "inspect": f"inspect --section source --target {handle} --candidate {snapshot}"}
    return result | {"cut_pct_to_clear_margin": round(100 * threshold(plan) / timing["share"], 1),
                     "inspect": source_command("definition", handle, snapshot)}


def find(plan, run, state, snapshot, *, after=None):
    metric = plan.get("metric") or {}
    env = (plan.get("env") or {}) | ((plan.get("execution") or {}).get("env") or {})
    if (metric.get("source") != "stdout" or metric.get("phase_scope") or not env.get("OCCA_CACHE_DIR")
            or metric.get("direction", "lower") != "lower" or not enabled(plan) or kernel_mode(state)):
        return {}
    if snapshot == "baseline" and after is not None:
        return {}
    seen = set()
    aligned_staging = set()
    if after is not None:
        for cid in state["candidates"]:
            if cid == after:
                break
            agent = load(candidate_dir(run, cid) / "evidence.json", {}).get("agent") or {}
            scope = agent.get("decision", {}).get("scope_choice") or {}
            tile = scope.get("cuda_tile") or {}
            seen.update(tile)
            if "aligned_x" in tile:
                aligned_staging.add(tile.get("shared_tile_rank") or scope.get("parent"))
    try:
        return _tile(plan, run, state, snapshot, seen, aligned_staging)
    except (OSError, ValueError, KeyError):
        return {}
