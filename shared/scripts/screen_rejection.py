"""Return the failed check from an unranked screen without rerunning the workload."""

from pathlib import Path
import re


class ScreenRejected(RuntimeError):
    def __init__(self, result_path, receipt, retained, jit=None):
        error = "candidate failed the screening oracle"
        if receipt.get("stage") == "measurement":
            error = ("candidate execution failed before timing" if receipt.get("returncode")
                     else "candidate produced no usable timing")
        super().__init__(error)
        self.response = receipt | {"retained": retained, "speedup": None,
                                   "artifact": str(result_path), "next_action": "repair-and-evaluate"}
        if jit:
            self.response["cached_jit"] = jit


class MetricFailure(ValueError):
    def __init__(self, candidate, cause, returncode, wall_s, stderr):
        from inspection_summary import failure

        diagnostic = failure(stderr, head=8192)[:400]
        super().__init__(f"{cause}; application exited {returncode}; {diagnostic or 'see ' + str(stderr)}"
                         if diagnostic or returncode else str(cause))
        self.receipt = {"candidate": candidate, "stage": "measurement", "returncode": returncode,
                        "metric_error": str(cause)[:190], "diagnostic": diagnostic or None,
                        "stderr": str(stderr), "correctness": {
                            "passed": False if returncode else None,
                            "reason": f"command-returncode-{returncode}" if returncode else "timing-unavailable"}}
        self.samples = [{"wall_s": wall_s}]


def failure_response(exc):
    response = {"status": "failed", "error": str(exc)}
    if isinstance(exc, ScreenRejected):
        response.update(exc.response)
    return response


def receipt(plan, run, rows):
    for row in rows:
        for sample in (row.get("samples") or {}).get("candidate", []):
            oracle = sample.get("oracle") or {}
            if oracle.get("passed") is False:
                result = {"candidate": row["id"], "correctness": oracle}
                excerpt = _excerpt(plan["metric"], run, sample)
                if excerpt:
                    result["output_excerpt"] = excerpt
                return result
    return {}


def _excerpt(metric, run, sample):
    source = metric.get("source")
    if source not in {"stdout", "stderr"} or not metric.get("regex") or not sample.get(source):
        return []
    path = Path(sample[source]).resolve()
    if not path.is_relative_to(run.resolve()) or not path.is_file():
        return []
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 8192))
            lines = stream.read(8192).decode(errors="replace").splitlines()
    except OSError:
        return []
    for index in range(len(lines) - 1, -1, -1):
        if re.search(metric["regex"], lines[index]):
            return [line.strip()[:190] for line in lines[max(0, index - 1):index + 1] if line.strip()]
    return []


def _inactive_edit(parent_file, definitions, active, symbol):
    from source_definition import _definitions

    def body(row):
        return row[2][row[4]:row[5] + 1]

    try:
        before = {body(row) for row in _definitions(parent_file, symbol)}
    except OSError:
        return None
    alternatives = [row for row in definitions if row[3] != active[3] and body(row) not in before]
    if len(alternatives) != 1:
        return None
    _, text, code, start, _, _ = alternatives[0]
    guard = re.search(r"(?m)^[ \t]*#\s*((?:if|elif)\b[^\n]*)\n\s*\Z", code[:start])
    if guard:
        return text.count("\n", 0, start) + 1, guard[1].strip()[:110]


def cached_jit(plan, run, state, cid):
    """Find a source-matched candidate cache entry for the parent's observed kernel."""
    from edit_direction import activity_profiles
    from experiment_support import REPO, load
    from source_definition import _definitions, workspace_for
    from source_inspect import index_path
    from source_jit import select

    meta = state["candidates"][cid]
    parent = meta["parent"]
    env = (plan.get("env") or {}) | ((plan.get("execution") or {}).get("env") or {})
    if not env.get("OCCA_CACHE_DIR"):
        return {}
    profile = next(activity_profiles(plan, run, state, parent), {})
    symbol = (meta.get("trial") or {}).get("source_kernel") or next(
        (h.get("name") for h in profile.get("hotspots") or [] if h.get("kind") == "gpu-kernel"), None)
    if not symbol or not symbol.startswith("_occa_"):
        return {}
    targets = load(index_path(run, parent), {}).get("targets", [])
    target = next((t for t in targets if t.get("hotspot") == symbol and not t.get("dependency")), {})
    path = (target.get("source") or {}).get("path")
    if not path or not target.get("symbol") or not path.endswith(".okl"):
        return {}
    try:
        old = workspace_for(run, state, parent)
        current = workspace_for(run, state, cid)
        relative = (REPO / path).resolve().relative_to(old)
        file = (current / relative).resolve()
        if not file.is_relative_to(current) or not file.is_file():
            return {}
        definitions = list(_definitions(file, target["symbol"]))
        rows, guard = select(plan, run, current, cid, symbol, definitions)
    except (OSError, ValueError):
        return {}
    if len(rows) != 1 or not guard:
        return {}
    _, text, _, start, _, _ = rows[0]
    context = {"basis": "candidate cache matched to source", "parent_hotspot": symbol,
               "definition": f"{relative}:{text.count(chr(10), 0, start)+1}", "defines": guard}
    if edit := _inactive_edit(old / relative, definitions, rows[0], target["symbol"]):
        context["inactive_edit"] = {"definition": f"{relative}:{edit[0]}", "guard": edit[1]}
    return context
