"""Connect measured work to a few source locations without attaching source text."""

from functools import lru_cache
import re
from shlex import join

from experiment_support import REPO, load
from source_definition import _definitions, _structure, call_sites, document, workspace_for
from source_inspect import index_path
from source_jit import host_build_site, select
from source_phase_links import calls, location, source_paths
from workload_settings import reported_settings


def _file(workspace, target):
    source = target.get("source") or {}
    path = (REPO / source.get("path", "")).resolve()
    if path.is_relative_to(workspace) and path.is_file() and path.stat().st_size <= 2 ** 20:
        return path


def _body(workspace, targets, root, definition):
    """Follow at most two actual call edges through straight-line wrappers."""
    documents = lru_cache(maxsize=8)(document)
    found = []

    def visit(target, row, names):
        body = row[2][row[4]:row[5]+1]
        if len(body) > 65536:
            return
        shape = _structure(body)
        found.append((shape, names, row))
        if len(names) == 3 or shape["loops"]:
            return
        children = {t["symbol"]: t for t in targets if t.get("symbol") and
                    (t.get("dependency") or {}).get("parent") == target.get("id") and
                    t["dependency"].get("relation") == "callee"}
        for name in calls(body)[:12]:
            if name in names:
                continue
            child = children.get(name, {})
            path = _file(workspace, child) if child else row[0]
            if path:
                matches = list(_definitions(path, name, documents(path)))
                if len(matches) == 1:
                    visit(child, matches[0], names + [name])

    visit(root, definition, [root["symbol"]])
    if not found:
        return {}
    # These are navigation cues, not an estimate of dynamic execution counts.
    shape, names, row = max(found, key=lambda item: (
        item[0]["loop_nesting"], item[0]["loops"], item[0]["branches"], -len(item[1])))
    _, text, code, _, opening, end = row
    direct = [name for name, (member, _) in call_sites(text, code, opening + 1, end).items()
              if not member and re.fullmatch(r"[A-Za-z_]\w*", name)]
    return {"path": names, "body": location(workspace, row),
            "callee_names": direct[:16],
            **{key: shape[key] for key in ("loops", "loop_nesting", "branches") if shape[key]}}


def _kernel(plan, run, workspace, profile, targets, phases):
    top = next((h for h in profile.get("hotspots", []) if h.get("kind") == "gpu-kernel"
                and h.get("self_time_s")), {})
    root = next((t for t in targets if top.get("name") and t.get("hotspot") == top["name"]
                 and not t.get("dependency")), {})
    path = _file(workspace, root)
    symbol = root.get("symbol")
    if not path or not symbol or not re.fullmatch(r"[\w:]{1,96}", symbol):
        return {}
    rows = list(_definitions(path, symbol))
    rows, guard = select(plan, run, workspace, "baseline", top["name"], rows)
    if len(rows) != 1:
        return {}
    focus = _body(workspace, targets, root, rows[0])
    if not focus or (phases and not (guard or focus.get("loops") or len(focus["path"]) > 1)):
        return {}
    if guard:
        focus["jit_build"] = guard
        focus.update(host_build_site(run, workspace, path, symbol))
    if len(focus["path"]) == 1 and focus.get("loop_nesting", 0) > 1:
        from source_contractions import contraction
        if pair := contraction(workspace, rows[0]):
            focus["contraction"] = pair
    for t in targets:
        dep = t.get("dependency") or {}
        if dep.get("parent") == root.get("id") and dep.get("relation") == "writer":
            file = _file(workspace, t)
            line = (t.get("source") or {}).get("match_line")
            if file and line and t.get("symbol") and (not guard or
                    rows[0][1].count("\n", 0, rows[0][3])+1 == root["source"].get("match_line")):
                focus["writer"] = f"{t['symbol']} {file.relative_to(workspace)}:{line}"
                break
    return focus


def baseline_paths(plan, run, state, profile, phases):
    """Only at initialization. A missing, ambiguous or historical index adds no path."""
    result, callees = {}, []
    try:
        workspace = workspace_for(run, state, "baseline")
        targets = load(index_path(run, "baseline"), {}).get("targets") or []
        kernel = _kernel(plan, run, workspace, profile, targets, phases)
        if kernel:
            result["kernel"] = kernel
        paths, callees = source_paths(run, workspace, profile, phases, kernel.pop("callee_names", []),
                                     focus=(kernel.get("path") or [None])[-1],
                                     settings=reported_settings(run, state, "baseline") if kernel else None)
        result.update(paths)
    except (OSError, ValueError):
        pass
    # Keep the measured path and the first source command together so the agent
    # can open the implementing code without rediscovering the call chain.
    work = result.pop("repeated_work", None)
    bounded = {}
    for key, path in result.items():
        pair = path.pop("contraction", None)
        defines = path.pop("host_defines", None)
        if len(key) + len(str(path)) > 340:
            continue
        symbol = path["path"][-1] if path.get("path") else path.get("shared_loop")
        path["inspect"] = source_command("definition" if symbol else "phase", symbol or key)
        if key == "kernel" and path.get("path"):
            if defines:
                path["host_defines"] = defines
            if path.get("jit_build") and path.get("host_build_site"):
                path["dispatch_check"] = "Pair the selected kernel with its buffers. For a changed layout, consider a separate source selected in the host build call."
            if work:
                for key_to_replace in ("loops", "loop_nesting", "branches"):
                    path.pop(key_to_replace, None)
                path["repeated_work"] = work
                path["inspect"] = source_command("definition", work["within"])
            elif pair:
                for statistic in ("loops", "loop_nesting", "branches"):
                    path.pop(statistic, None)
                path["contraction"] = pair
            elif callees:
                path["callees"] = callees
        bounded[key] = path
    return bounded


def source_command(group, target, snapshot=None):
    arguments = ["inspect", "--section", "source", "--group", group, "--target", target]
    if snapshot and snapshot != "baseline":
        arguments.extend(("--candidate", snapshot))
    return join(arguments)
