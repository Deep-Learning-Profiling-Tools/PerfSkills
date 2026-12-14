"""Trace a matched JIT source through a literal or locally selected build path."""

import re
from pathlib import Path

from experiment_support import load
from source_definition import document
from source_jit import host_build_site


_NAME = r"[A-Za-z_]\w*"
_ASSIGNED_BUILD = rf"\b({_NAME})\s*=\s*(?:{_NAME}\.)?buildKernel\s*\("
_FILE = r'"([^"\\\n]{1,200})"'


def _selects_file(text, code, first, call, variable, relative):
    # Only follow a single preceding assignment and a literal or two literal
    # branches. The recorded JIT source identifies the selected file.
    prefix = code[first:call]
    pattern = re.compile(rf"(?<![\w.>:]){re.escape(variable)}\s*=(?!=)([^;{{}}]{{1,360}});")
    assignments = list(pattern.finditer(prefix))
    if len(assignments) != 1:
        return False
    match = assignments[0]
    if re.search(rf"\b{re.escape(variable)}\b|[{{}}]", prefix[match.end():]):
        return False
    value = text[first + match.start(1):first + match.end(1)].strip()
    direct = re.fullmatch(_FILE, value)
    choice = re.fullmatch(rf'[^?;{{}}"]{{1,120}}\?\s*{_FILE}\s*:\s*{_FILE}', value)
    paths = direct.groups() if direct else choice.groups() if choice else ()
    return any(path.removeprefix("./") == relative for path in paths)


def build_binding(run, workspace, source, symbol):
    """Return a unique assigned kernel handle and the host build location."""
    if site := host_build_site(run, workspace, source, symbol).get("host_build_site"):
        relative, _, line = site.rpartition(":")
        path = workspace / relative
        text, _ = document(path)
        match = re.search(_ASSIGNED_BUILD, text.splitlines()[int(line) - 1])
        if match:
            return path, match[1]
    inventory = load(run / "startup-provenance.json", {}).get("source_inventory") or []
    files = [row for row in inventory if Path(row["path"]).suffix in {".c", ".cc", ".cpp", ".cxx"}]
    if sum(row["bytes"] for row in files) > 2 ** 21:
        return None, None
    pattern = re.compile(_ASSIGNED_BUILD + rf'\s*({_NAME})\s*,\s*"{re.escape(symbol)}"\s*[,)]')
    relative = source.relative_to(workspace).as_posix()
    bindings = set()
    for row in files:
        path = (workspace / row["path"]).resolve()
        if not path.is_relative_to(workspace) or not path.is_file() or path.stat().st_size > 2 ** 18:
            continue
        text, code = document(path)
        for call in pattern.finditer(text):
            if code[call.start(1):call.end(1)] != call[1]:
                continue
            first = max(0, call.start() - 2048)
            if _selects_file(text, code, first, call.start(), call[2], relative):
                bindings.add((path, call[1]))
    return next(iter(bindings)) if len(bindings) == 1 else (None, None)
