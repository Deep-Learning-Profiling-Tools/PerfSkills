"""Join lexical work to bounded, workload-specific evidence."""

from collections import defaultdict
from math import prod
import re


_IDENT = r"[A-Za-z_]\w*"
_MEMBER = rf"(?:{_IDENT}(?:\.|->))*{_IDENT}"
_SIZE = re.compile(rf"\b({_IDENT})\s*(?:\.|->)\s*size\s*\(")
_LOOKUP = re.compile(rf"\.at\s*\(\s*(?:{_IDENT}(?:\.|->))+({_IDENT})\s*\)")
_RETURN = re.compile(r"\breturn\s+([^;{}]{1,240});")


def _location(workspace, path, code, pos):
    return f"{path.relative_to(workspace)}:{code.count(chr(10), 0, pos) + 1}"


def _bound(index, header):
    init, _, tail = header.partition(";")
    test, _, advance = tail.partition(";")
    if not re.search(rf"\b{index}\s*=\s*0\s*$", init) or re.sub(r"\s+", "", advance) not in {
            index + "++", "++" + index}:
        return None
    match = re.fullmatch(rf"\s*{index}\s*<\s*({_MEMBER})(?:\s*&&[^|?:,]+)?\s*", test)
    return match[1] if match else None


def _size_field(name, code, resolve):
    assignments = re.findall(rf"(?<![.>:\w]){name}\s*=(?!=)\s*([^;{{}}]{{1,240}});", code)
    if len(assignments) != 1:
        return None
    expression = assignments[0]
    fields = _SIZE.findall(expression)
    if not fields:
        match = re.fullmatch(rf"\s*{_MEMBER}(?:\.|->)({_IDENT})\s*\([^();]*\)\s*", expression)
        getter = resolve([match[1]]).get(match[1]) if match else None
        if getter:
            _, _, body, _, start, end = getter
            returned = _RETURN.findall(body[start:end])
            if len(returned) == 1:
                fields = _SIZE.findall(returned[0])
    return fields[0] if len(fields) == 1 else None


def _count(key, settings):
    value = settings.get(key, {}).get("value")
    return type(value) is int and 0 < value <= 10**9


def _capacity(field, docs, settings):
    if not field:
        return None
    # Capacity can suggest which parameter to verify. It does not prove size.
    pattern = re.compile(rf"\b{field}\s*(?:\.|->)\s*(reserve|resize)\s*\(\s*({_MEMBER})\s*[,)]")
    sites = defaultdict(list)
    for path, (_, code) in docs.items():
        for match in pattern.finditer(code):
            key = re.split(r"\.|->", match[2])[-1]
            if _count(key, settings):
                sites[key].append((path, code, match.start(), match[1]))
    if len(sites) == 1:
        key, positions = next(iter(sites.items()))
        return key, positions[0]
    return None


def _loop_context(workspace, work, row, headers, docs, resolve, settings):
    _, _, code, _, start, _ = row
    before_site = code[start:work["position"]]
    loops, producers = [], []
    for index, header in headers[:3]:
        name = _bound(index, header)
        if not name:
            continue
        item = {"index": index, "bound": name}
        leaf = re.split(r"\.|->", name)[-1]
        if _count(leaf, settings):
            item.update(setting=leaf, **settings[leaf], link="bound name")
        elif name == leaf and (capacity := _capacity(_size_field(leaf, before_site, resolve), docs, settings)):
            key, (producer, body, position, operation) = capacity
            item.update(setting=key, **settings[key], link=operation,
                        source=_location(workspace, producer, body, position))
            producers.append((producer, body, position))
        loops.append(item)
    return loops, producers


def _parts(name):
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).replace("_", " ").lower().split()
    return [word.removesuffix("s") for word in words]


def _setup_settings(workspace, arguments, producers, settings, used):
    """Show a related size axis and referenced settings from the linked setup."""
    files = {path: code for path, code, _ in producers}
    leaves = {_parts(arg)[-1] for arg in arguments if _parts(arg)}
    dimensions = []
    for name, setting in settings.items():
        words = _parts(name)
        if (name in used or not _count(name, settings) or len(words) < 2 or words[-1] not in leaves
                or words[0] not in {"n", "num", "number", "count"}):
            continue
        for path, code in files.items():
            if match := re.search(rf"(?:\.|->){name}\b", code):
                dimensions.append({"setting": name, **setting,
                                   "source": _location(workspace, path, code, match.start())})
                break
    references = defaultdict(list)
    for _, code, position in producers:
        neighborhood = "\n".join(code[position:].splitlines()[:18])
        for key in _LOOKUP.findall(neighborhood):
            value = settings.get(key, {}).get("value")
            if isinstance(value, str) and key not in references[value]:
                references[value].append(key)
    related = [{"value": value, "settings": names[:4]} for value, names in references.items()][:2]
    return dimensions[:1], related


def _literal_writes(workspace, fields, docs):
    if not fields:
        return []
    field_names = "|".join(map(re.escape, fields))
    pattern = re.compile(rf"(?:\.|->)({field_names})\s*(?:(=)(?!=)|[+*/-]=|\+\+|--)\s*([^;\n]*)")
    writes = defaultdict(list)
    for path, (_, code) in docs.items():
        for match in pattern.finditer(code):
            writes[match[1]].append((path, code, match))
    result = []
    for field, sites in writes.items():
        if len(sites) == 1:
            path, code, match = sites[0]
            literal = match[3].strip()
            if match[2] == "=" and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", literal):
                result.append({"write": f"{field} = {literal}",
                               "source": _location(workspace, path, code, match.start())})
    return result[:2]


def context(workspace, work, row, docs, resolve, reported):
    settings = reported.get("values", {})
    headers, arguments = work.pop("headers"), work.pop("other_args")
    loops, producers = _loop_context(workspace, work, row, headers, docs, resolve, settings)
    work.pop("position")
    linked = [item for item in loops if "setting" in item]
    writes = _literal_writes(workspace, work.get("callee_field_reads", []), docs)
    dimensions, references = _setup_settings(workspace, arguments, producers, settings,
                                             {item["setting"] for item in linked})
    result = {}
    if linked:
        result["basis"] = "unprofiled stdout and lexical source links"
        result["reported_bounds"] = linked
        if len(linked) == len(headers):
            result["max_terms_if_bounds_match"] = prod(item["value"] for item in linked)
    if dimensions:
        result["related_dimension_by_name"] = dimensions
    if references:
        blocks = reported.get("named_blocks", {})
        for entry in references:
            if block := blocks.get(entry["value"]):
                entry["reported_definition"] = block
        result["setup_references"] = references
    if writes:
        result["lexical_literal_writes"] = writes
    return result
