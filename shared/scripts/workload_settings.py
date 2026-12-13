"""Read selected setting names from the passing unprofiled sample."""

import re
from pathlib import Path

from application_phases import sample_for


_LABEL = re.compile(r"\s*([A-Za-z_]\w{0,47})\s*[:=]\s*([\w.+-]{1,48})\s*")
_NUMBER = re.compile(r"[+-]?\d{1,12}")
_NAME = re.compile(r"[A-Za-z_]\w{0,39}")
_SECTION = re.compile(r"([A-Za-z_]\w{0,39}):\s*")
_MAX_STDOUT = 32768


def _named_blocks(lines):
    blocks = {}
    block = None
    for line, raw in enumerate(lines, 1):
        if header := _SECTION.fullmatch(raw):
            block = {"section": header[1], "stdout_line": line, "integers": {}}
        elif block and (match := _LABEL.fullmatch(raw)):
            key, value = match.groups()
            if key == "name" and _NAME.fullmatch(value):
                blocks[value] = block if value not in blocks else None
            elif len(block["integers"]) < 8 and _NUMBER.fullmatch(value):
                block["integers"][key] = int(value)
        else:
            block = None
    return {name: block for name, block in blocks.items() if block and block["integers"]}


def reported_settings(run, state, snapshot):
    """Use the sample that supplies timing. Conflicting repeated keys are ambiguous."""
    sample = sample_for(run, state, snapshot)
    path = Path(sample.get("stdout") or "").resolve()
    if (sample.get("profiled") or not (sample.get("oracle") or {}).get("passed")
            or not path.is_relative_to(run.resolve()) or not path.is_file()):
        return {}
    try:
        with path.open(errors="replace") as stream:
            body = stream.read(_MAX_STDOUT)
    except OSError:
        return {}
    rows = {}
    lines = body.splitlines()
    if len(body) == _MAX_STDOUT and not body.endswith("\n"):
        lines.pop()
    for line, value in enumerate(lines, 1):
        match = _LABEL.fullmatch(value)
        if not match:
            continue
        key, literal = match.groups()
        if _NUMBER.fullmatch(literal):
            literal = int(literal)
        elif not _NAME.fullmatch(literal):
            continue
        if key not in rows:
            rows[key] = {"value": literal, "stdout_line": line}
        elif rows[key] and rows[key]["value"] != literal:
            rows[key] = None
    return {"values": {key: row for key, row in rows.items() if row}, "named_blocks": _named_blocks(lines)}
