"""Expose measured compiler dependencies from the latest configured Ninja build."""

import fcntl
from collections import defaultdict
from os.path import normpath
from pathlib import Path
import subprocess

from experiment_support import resolve

HEADERS = {".h", ".hh", ".hpp", ".hxx", ".cuh"}
SNAPSHOT = ".profileweaver-build-snapshot"


def dependencies(text, build):
    """Index retained object dependencies under the staged workload source tree."""
    edges = defaultdict(set)
    source = build / "source"
    target = None
    for line in text.splitlines():
        if not line.startswith((" ", "\t")):
            name, sep, status = line.partition(": #deps ")
            target = name if sep and name.endswith(".o") and status.endswith("(VALID)") else None
        elif target:
            path = Path(normpath(build / line.strip()))
            if path.is_relative_to(source) and path.suffix in HEADERS:
                edges[str(path.relative_to(source))].add(target)
    return edges


def inspect(plan, run, variables, target, candidate=None, limit=6):
    cache = (plan.get("env") or {}).get("HPCPERF_KRIPKE_CMAKE_CACHE")
    if not cache:
        return {"status": "unavailable", "reason": "no run-local Ninja cache"}
    cache = resolve(cache, variables).resolve()
    shared = cache == run.resolve().parent / "_kripke_cmake"
    if not shared and not cache.is_relative_to(run.resolve()):
        raise ValueError("build dependency cache must be inside the run directory or its shared build cache")
    markers = sorted(cache.glob(f"*/{SNAPSHOT}"), key=lambda path: path.stat().st_mtime_ns, reverse=True)
    if not markers:
        return {"status": "unavailable", "reason": "no completed build graph"}
    marker = markers[0]
    build = marker.parent.resolve()
    if not build.is_relative_to(cache):
        raise ValueError("build graph must be inside the dependency cache")
    with (build / ".build-lock").open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "reason": "build graph is being updated"}
        if (build / ".needs-configure").exists():
            return {"status": "unavailable", "reason": "build has not completed"}
        receipt = marker.read_text().splitlines()
        if not receipt:
            return {"status": "unavailable", "reason": "missing build snapshot receipt"}
        if shared and (len(receipt) != 2 or receipt[0] != plan.get("run_id")):
            return {"status": "unavailable", "reason": "latest build belongs to another run"}
        snapshot = receipt[-1].removeprefix("build-")
        if candidate and candidate != snapshot:
            return {"status": "unavailable", "snapshot": snapshot, "requested_snapshot": candidate}
        cache_lines = (build / "CMakeCache.txt").read_text(errors="replace").splitlines()
        ninja = next((line.split("=", 1)[1] for line in cache_lines
                      if line.startswith("CMAKE_MAKE_PROGRAM:FILEPATH=")), "ninja")
        result = subprocess.run([ninja, "-C", str(build), "-t", "deps"],
                                capture_output=True, text=True, timeout=8, check=True)
        edges = dependencies(result.stdout, build)
    limit = max(1, min(limit, 6))
    info = {"snapshot": snapshot, "basis": "recorded Ninja object dependencies"}
    if target:
        path = Path(target)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("use a header path relative to the workload")
        names = [str(path)] if str(path) in edges else [name for name in edges if Path(name).name == str(path)]
        if len(names) != 1:
            return info | {"status": "ambiguous" if names else "unobserved", "matches": sorted(names)[:limit]}
        name = names[0]
        return info | {"header": name, "dependent_objects": len(edges[name]),
                       "examples": sorted(Path(obj).name for obj in edges[name])[:limit]}
    application_headers = (name for name in edges if name.startswith("src/"))
    names = sorted(application_headers, key=lambda name: (-len(edges[name]), name))[:limit]
    return info | {"headers": [{"path": name, "dependent_objects": len(edges[name])} for name in names]}
