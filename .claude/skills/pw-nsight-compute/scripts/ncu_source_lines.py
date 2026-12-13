"""Correlate sampled addresses using the matching Nsight Compute report."""

from importlib import import_module
from pathlib import Path
import re
import shutil
import sys


def _report_module(tool):
    binary = shutil.which(tool.get("executable") or "ncu")
    paths = []
    if binary:
        directory = Path(binary).resolve().parent
        paths.extend([directory / "extras/python", directory.parent / "extras/python"])
        if directory.parent.name == "compilers":
            sdk = list((directory.parent.parent / "profilers").glob("*/Nsight_Compute/extras/python/ncu_report.py"))
            if len(sdk) == 1:
                paths.append(sdk[0].parent)
    version = re.search(r"\b(\d{4}\.\d+\.\d+)\b", tool.get("version") or "")
    if version:
        paths.append(Path("/opt/nvidia/nsight-compute", version[1], "extras/python"))
        if binary:
            paths.append(directory.parent / ("nsight-compute-" + version[1]) / "extras/python")
    path = next((str(path) for path in paths if (path / "ncu_report.py").is_file()), None)
    if path is None:
        return import_module("ncu_report")
    sys.path.insert(0, path)
    try:
        return import_module("ncu_report")
    finally:
        sys.path.pop(0)


def correlate(rows, capture):
    """Use addresses only when the report identifies a single profiled action."""
    report = (capture.get("capture") or {}).get("report")
    if not rows or not report or not Path(report).is_file():
        return
    try:
        context = _report_module(capture.get("tool") or {}).load_report(report)
        if context.num_ranges() != 1:
            return
        scope = context.range_by_idx(0)
        if scope.num_actions() != 1:
            return
        action = scope.action_by_idx(0)
        for row in rows:
            address = row.get("address") or ""
            if not re.fullmatch(r"0[xX][0-9A-Fa-f]+", address):
                continue
            info = action.source_info(int(address, 16))
            if info and (file := info.file_name()) and (line := info.line()) > 0:
                row.update(file=file, line=line)
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
        return
