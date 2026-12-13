"""Return a compact frontier or one bounded, already-emitted source slice."""

from pathlib import Path

import hashlib
import json
import os
import re
from brief_facts import token_counter
from experiment_support import REPO, load


def index_path(run, candidate):
    if candidate is None:
        return run / "source-targets.json"
    directory = run / "final-profile" if candidate == "final" else run / "candidates" / candidate / "profile"
    path = directory / "source-targets.json"
    return run / "source-targets.json" if candidate == "baseline" and not path.is_file() else path


def _header(rows, row):
    relation = row.get("dependency") or {}
    if relation.get("relation") != "existing-variant":
        return {}
    parent = next((r for r in rows if r.get("id") == relation.get("parent")), {})
    source = row.get("source") or {}
    host = (parent.get("source") or {}).get("path")
    header, line = source.get("path"), source.get("match_line")
    if not host or not header or not line or Path(header).suffix.lower() not in {
            ".h", ".hpp", ".hh", ".hxx", ".cuh", ".inl"}:
        return {}
    return {"definition_header": {"path": os.path.relpath(header, Path(host).parent),
                                  "line": line, "relative_to": Path(host).name}}


def missing_definition(run, candidate, diagnostic):
    """Only suggest an unambiguous header from the actual parent index."""
    parent = load(run / "candidates" / candidate / "candidate.json", {}).get("parent")
    if not parent:
        return None
    names = set(re.findall(r"""(?:undefined reference to|identifier)\s+[^\w]?([\w:]+)""", diagnostic))
    if not names:
        return None
    rows = load(index_path(run, parent), {}).get("targets") or []
    hits = [r for r in rows if r.get("symbol") in names]
    if len(hits) == 1 and (h := _header(rows, hits[0]).get("definition_header")):
        return (f"{h['path']}:{h['line']} relative to {h['relative_to']}, "
                f'check whether #include "{h["path"]}" applies')
    return None


def inspect(run, candidate=None, target=None, offset=0, limit=6, known=None, group=None):
    if offset < 0:
        raise ValueError("negative source offset")
    path = index_path(run, candidate)
    doc = load(path, {})
    rows = doc.get("targets", [])
    if target:
        row = next((x for x in rows if x["id"] == target), None)
        if not row:
            named = [r for r in rows if r.get("symbol") == target and (r.get("slice") or {}).get("path")]
            if len(named) > 1:
                raise ValueError("ambiguous source symbol, choose " + ", ".join(r["id"] for r in named[:6]))
            row = named[0] if named else None
        if not row or group == "calls":
            from source_links import connected
            return connected(run, doc, candidate or "baseline", row["id"] if row else target, group, offset, known)
        if ((row.get("hotspot") or "").startswith("_occa_") and not row.get("dependency") and
                ((row.get("source") or {}).get("path") or "").endswith(".okl")):
            from source_definition import inspect as definition
            return definition(run, load(run / "experiment-plan.json", {}), candidate, row["id"], offset, known, anchor=row)
        target = row["id"]
        source = Path(row["slice"]["path"])
        source = source if source.is_absolute() else REPO / source
        if not source.resolve().is_relative_to(run.resolve()):
            raise ValueError("source slice must belong to the requested run")
        lines = source.read_text().splitlines()
        end = min(len(lines), offset + 80)
        legacy = hashlib.sha256("\\n".join(lines).encode()).hexdigest()[:16]
        start = next((i for i, line in enumerate(lines) if re.match(r"^\s*\d+\s*\|", line)), 0)
        body = lines[start:] if all(line.startswith("#") for line in lines[:start]) else lines
        body_hash = hashlib.sha256("\n".join(body).encode()).hexdigest()[:16]
        if body is not lines:
            lines = body
            end = min(len(lines), offset + 80)
        count, _ = token_counter()
        while end > offset+1 and count(json.dumps(lines[offset:end])) > 1000:
            end -= 1
        if offset == 0 and known in {body_hash, legacy}:
            return {"target": target, "snapshot": candidate or "baseline", "content_id": body_hash,
                    "next_offset": end if end < len(lines) else None, "unchanged": True}
        return {**_header(rows, row), "content_id": body_hash, "target": target,
                "snapshot": candidate or "baseline", "slice": str(source),
                "text": "\n".join(lines[offset:end]), "next_offset": end if end < len(lines) else None}
    chosen = rows[offset:offset + min(limit, 6)]
    return {"snapshot": candidate or "baseline", "total": len(rows), "artifact": str(path),
            "targets": [{"id": x["id"], "symbol": x.get("symbol"),
                         "relation": x.get("dependency", {}).get("relation", "hotspot"),
                         "parent": x.get("dependency", {}).get("parent"),
                         "same_source_as": next((y["id"] for y in rows[:rows.index(x)] if y.get("source") == x.get("source")), None),
                         "file": Path(x.get("source", {}).get("path", "")).name,
                         "lines": [x.get("source", {}).get(k) for k in ("start_line", "end_line")]}
                        for x in chosen],
            "next_offset": offset + len(chosen) if offset + len(chosen) < len(rows) else None}
