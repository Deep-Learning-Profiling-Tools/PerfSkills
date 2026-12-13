"""Resolve simple guarded source variants from a matching run-local JIT build."""

from pathlib import Path
import re

from device_images import matching_builds, occa_records


_DIRECTIVE = re.compile(r"(?m)^[ \t]*#[ \t]*(if|ifdef|ifndef|else|elif|endif)\b([^\n]*)")
_TEST = re.compile(r"(!)?\s*([A-Za-z_]\w*)(?:\s*(==|!=)\s*(-?(?:0|[1-9][0-9]*)))?")


def _conjunction(condition):
    tests = [_TEST.fullmatch(part.strip()) for part in condition.split("&&")]
    if all(test and not (test[1] and test[3]) for test in tests):
        return [test.groups() for test in tests]
    return None


def _requirements(code, start):
    """Return the predicates every enclosing branch needs to be active."""
    stack = []
    for directive in _DIRECTIVE.finditer(code, 0, start):
        kind, condition = directive.groups()
        if kind in ("else", "elif", "endif"):
            if not stack:
                return None
            if kind == "endif":
                stack.pop()
                continue
            branch = stack[-1]
            if not branch or not branch[-1][1]:
                return None
            branch[-1] = (branch[-1][0], False)
        else:
            branch = []
            stack.append(branch)
        if kind != "else":
            tests = _conjunction(condition) if kind in {"if", "elif"} else None
            branch.append((tests, True))
    return [term for branch in stack for term in branch]


def _evaluate(terms, values):
    unknown = False
    for tests, expected in terms:
        truth = _all_true(tests, values)
        if truth is None:
            unknown = True
        elif truth != expected:
            return False
    return None if unknown else True


def _all_true(tests, values):
    if tests is None:
        return None
    unknown = False
    for negated, name, operator, constant in tests:
        if name not in values:
            unknown = True
            continue
        value = values[name]
        outcome = bool(value) if not operator else (value == int(constant)) == (operator == "==")
        if outcome == bool(negated):
            return False
    return None if unknown else True


def select(plan, run, workspace, snapshot, hotspot, matches):
    """The result describes a cached build, never an independent timing observation."""
    if len(matches) < 2 or not hotspot or len({m[0] for m in matches}) != 1:
        return matches, None
    path, text, code = matches[0][:3]
    if path.suffix != ".okl" or not path.resolve().is_relative_to(workspace):
        return matches, None
    guards = [_requirements(code, row[3]) for row in matches]
    if any(terms is None for terms in guards):
        return matches, None
    keys = sorted({test[1] for terms in guards for tests, _ in terms for test in (tests or [])})
    if not keys:
        return matches, None
    try:
        records = list(occa_records(plan, run, workspace, snapshot, hotspot))
        if len(records) > 1:
            records = matching_builds(records, path.read_bytes())
        if len(records) != 1:
            return matches, None
        image, record = records[0]
        defines = record["kernel"]["props"]["defines"]
        raw = list(image.parent.glob("*.raw_source.cpp"))
        if len(raw) != 1 or raw[0].resolve().parent != image.parent:
            return matches, None
        generated = raw[0].read_text()
        if not generated.endswith(text):
            return matches, None
        prefix = generated[:-len(text)]
        values = {}
        for key in keys:
            if (re.search(rf"(?m)^[ \t]*#\s*(?:undef|define)\s+{key}\b", code) or
                    re.search(rf"(?m)^[ \t]*#\s*undef\s+{key}\b", prefix)):
                continue
            value = str(defines.get(key))
            settings = re.findall(rf"(?m)^[ \t]*#define[ \t]+{key}[ \t]+(\S+)[ \t]*$", prefix)
            if settings == [value] and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
                values[key] = int(value)
    except (KeyError, ValueError, TypeError, OSError):
        return matches, None
    choices = [(row, terms, _evaluate(terms, values)) for row, terms in zip(matches, guards)]
    remaining = [(row, terms) for row, terms, active in choices if active is True]
    if len(remaining) != 1 or any(active is None for _, _, active in choices):
        return matches, None
    row, terms = remaining[0]
    used = dict.fromkeys(test[1] for tests, _ in terms for test in (tests or []) if test[1] in values)
    return [row], ", ".join(f"{key}={values[key]}" for key in used)


def host_build_site(run, workspace, source, symbol):
    """Locate the literal build call and the nearby define merge on its properties object."""
    from experiment_support import load
    from source_definition import document

    inventory = load(run / "startup-provenance.json", {}).get("source_inventory") or []
    files = [item for item in inventory if Path(item["path"]).suffix in {".c", ".cc", ".cpp", ".cxx"}]
    if sum(item["bytes"] for item in files) > 2**21:
        return {}
    relative = source.relative_to(workspace).as_posix()
    pattern = re.compile(r'\bbuildKernel\s*\(\s*"(?:\./)?' + re.escape(relative) +
                         r'"\s*,\s*"' + re.escape(symbol) + r'"(?:\s*,\s*([A-Za-z_]\w*)\s*\))?')
    site = {}
    for item in files:
        path = (workspace / item["path"]).resolve()
        if not path.is_relative_to(workspace) or not path.is_file():
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return {}
        matches = list(pattern.finditer(text))
        if not matches:
            continue
        try:
            _, code = document(path)
        except OSError:
            return {}
        for match in matches:
            if not code.startswith("buildKernel", match.start()):
                continue
            if site:
                return {}
            line = text.count("\n", 0, match.start()) + 1
            site = {"host_build_site": f"{item['path']}:{line}"}
            if props := match[1]:
                nearby = list(zip(text.splitlines(), code.splitlines()))[max(0, line - 9):line - 1]
                for at, (source, masked) in reversed(list(enumerate(nearby, max(1, line - 8)))):
                    if (re.match(rf"^\s*{re.escape(props)}\b", masked) and
                            re.match(rf'^\s*{re.escape(props)}\s*\[\s*"defines"\s*\]\s*(?:\+=|=)', source)):
                        site["host_defines"] = [f"{item['path']}:{at}", source.strip()[:130]]
                        break
    return site


def locate(plan, run, workspace, snapshot, hotspot, symbol, found, max_lines):
    """Replace a ranked lexical location with the verified JIT definition."""
    from experiment_support import load
    from source_definition import _definitions, workspace_for

    rows = list(_definitions(found["path"], symbol))
    if len(rows) <= 1:
        return found
    try:
        if workspace_for(run, load(run / "experiment-state.json", {}), snapshot) != workspace:
            return None
    except ValueError:
        return None
    chosen, guard = select(plan, run, workspace, snapshot, hotspot, rows)
    if not guard:
        return None
    _, text, _, start, _, end = chosen[0]
    start_line, end_line = (text.count("\n", 0, point) for point in (start, end))
    return found | {"match": start_line, "start": start_line, "end": min(end_line + 1, start_line + max_lines),
                    "method": "jit-build-definition", "confidence": "high", "jit_build": guard}
