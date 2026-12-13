"""Conservative joins across profiler spellings of the same compiled kernel."""

import re


def simple_base(name):
    base = (name or "").split("(", 1)[0].strip()
    return base if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9:]*", base) else None


def inventory_base(row):
    """Compare static kernel inventories without NVCC's per-build linkage hashes."""
    symbol, name = row.get("symbol", ""), row.get("name") or ""
    namespace, _, internal = name.partition("::(anonymous namespace)::")
    if internal and symbol.startswith(f"_ZN{len(namespace)}{namespace}"):
        module = re.fullmatch(r"_INTERNAL_[0-9a-f]+_(\d+)_(\w+)_[0-9a-f]+", namespace)
        if module and len(module[2]) == int(module[1]):
            base = simple_base(internal)
            return f"{module[2]}::{base}" if base else None
    if not symbol.startswith("__nv_static_"):
        return simple_base(name)
    module = re.match(r"^__nv_static_\d+__[0-9a-f]+_(\d+)_", symbol)
    if not module or name.startswith(("__nv_static_", "_Z")):
        return None
    base = simple_base(name.removeprefix("(anonymous namespace)::"))
    if not base:
        return None
    unit = symbol[module.end():module.end() + int(module[1])]
    return f"{unit}::{base}" if unit else None


def matching(resources, name):
    rows = resources.get("all_kernels", resources.get("kernels", []))
    compact = re.sub(r"\s+", "", name or "")
    exact = [r for r in rows if compact in {re.sub(r"\s+", "", r.get("name", "")), r.get("symbol")}]
    if exact:
        return exact, "exact"
    base = simple_base(name)
    family = [r for r in rows if base and simple_base(r.get("name")) == base]
    unique = {r.get("symbol"): r for r in family}
    return (list(unique.values()), "unique-compiled-kernel-name") if len(unique) == 1 else ([], None)


def same_target(resources, left, right):
    if left and left == right:
        return True
    before, _ = matching(resources,left)
    after, _ = matching(resources,right)
    return len(before) == len(after) == 1 and bool(before[0].get("symbol")) and before[0]["symbol"] == after[0].get("symbol")


def capture_regex(name, resources):
    rows, method = matching(resources, name)
    base = simple_base(name)
    # Qualifier spelling differs (const double* / double const*). A basename
    # filter is safe only when this binary contains exactly one such kernel.
    family = {r.get("symbol") for r in resources.get("all_kernels", resources.get("kernels", []))
              if base and simple_base(r.get("name")) == base}
    if rows and base and len(family) == 1:
        return "^" + re.escape(base) + r"\s*\("
    # Profilers print different spacing around demangled signature punctuation.
    # Match the same tokens and keep the full signature when overloads are possible.
    tokens = re.split(r"\s*([(),<>*&\[\]])\s*", name.strip())
    return "^" + r"\s*".join(re.escape(token) for token in tokens if token) + "$"


def capture_selector(name, resources, tool):
    if not name:
        return {"target_regex": None}
    if tool == "kernel":
        rows, method = matching(resources, name)
        symbols = {row.get("symbol") for row in rows}
        if method == "exact" and len(symbols) == 1:
            symbol = next(iter(symbols)) or ""
            if re.fullmatch(r"(?:_Z|__nv_static_)[A-Za-z0-9_]+", symbol):
                return {"target_regex": "^" + symbol + "$", "target_name_base": "mangled"}
    return {"target_regex": capture_regex(name, resources)}
