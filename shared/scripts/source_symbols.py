#!/usr/bin/env python3
"""Extract source-search symbols from ordinary and templated GPU names."""

from __future__ import annotations

import re
import subprocess


LIBRARY_MARKERS = ("cub::", "cuda::", "std::", "CUDA memcpy", "CUDA memset")
_IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
_CALL = re.compile(r"(?<![\w:])([A-Za-z_]\w*)\s*\(")
_OCCA_ENTRY = re.compile(r"^_occa_([A-Za-z_]\w*)_[0-9]+$")
_NON_SYMBOLS = {"lambda", "instance", "operator"}


def static_link(name):
    """Decode NVCC's length-prefixed translation-unit label without guessing a function."""
    match = re.fullmatch(r"__nv_static_(\d{1,6})_(\w+)", name or "", re.ASCII)
    if not match:
        return name, None
    size = int(match[1])
    label, suffix = match[2][:size], match[2][size:]
    unit = re.fullmatch(r"_[0-9a-fA-F]+_(\d{1,5})_(\w+)", label)
    if not unit or not suffix.startswith("__Z"):
        return name, None
    length = int(unit[1])
    if not 0 < length <= len(unit[2]) or unit[2][length:length+1] not in ("", "_"):
        return name, None
    return suffix[1:], unit[2][:length]


def authored_names(names):
    """Preserve the original profiler key. Demangle static aliases in one local call."""
    unique = {name: static_link(name) for name in names if name.startswith("__nv_static_")}
    entries = [(name, raw) for name, (raw, unit) in unique.items() if unit]
    if not entries:
        return {}
    try:
        proc = subprocess.run(["c++filt"], input="\n".join(raw for _, raw in entries) + "\n",
                              text=True, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    lines = proc.stdout.splitlines()
    if proc.returncode or len(lines) != len(entries):
        return {}
    return {key: line for (key, raw), line in zip(entries, lines)
            if line and line != raw and not line.startswith("_Z")}


def static_sources(name, files):
    """Never join a file-local symbol to the same name in a different compilation unit."""
    _, unit = static_link(name)
    if not unit:
        return files
    selected = [p for p in files if re.sub(r"[^a-zA-Z0-9_]", "_", p.name) == unit]
    return selected if len(selected) == 1 else []


def _head(name: str) -> str | None:
    # Template arguments may contain spaces, casts and names from other namespaces.
    head = re.split(r"[<(]", name, maxsplit=1)[0].strip()
    if any(marker in head for marker in LIBRARY_MARKERS):
        return None
    head = re.sub(
        r"^(?:void|int|float|double|long|unsigned|static|__global__|__device__)\s+",
        "",
        head,
    )
    token = re.split(r"\s+", head)[-1].rsplit("::", 1)[-1]
    return token if _IDENTIFIER.match(token) else None


def _template_body(name: str) -> str:
    start = name.find("<")
    if start < 0:
        return ""
    depth = 0
    for index in range(start, len(name)):
        char = name[index]
        if char == "<":
            depth += 1
        elif char == ">":
            depth -= 1
            if depth == 0:
                return name[start + 1:index]
    return name[start + 1:]


def symbol_candidates(name: str) -> list[str]:
    """Return authored symbols before their generated launch names.

    Nsight often reports ``wrapper<functor(args...)>(...)``.  Searching the
    functor first keeps source attribution on the implementation rather than
    stopping at a generic launch helper.  The parser is lexical and remains
    independent of any benchmark or algorithm vocabulary.
    """
    name = name.replace("(anonymous namespace)::", "")
    outer = _head(name)
    if outer is None:
        return []
    occa = _OCCA_ENTRY.fullmatch(outer)
    if occa:
        return [occa[1], outer]
    nested = [item for item in _CALL.findall(_template_body(name))
              if item not in _NON_SYMBOLS and _IDENTIFIER.match(item)]
    result = []
    for item in nested + [outer]:
        if item not in result:
            result.append(item)
    return result
