"""Find a snapshot executable behind an optional launch wrapper."""

from pathlib import Path

from experiment_support import REPO, expand, load, resolve, sha256


def paths(plan, run, workspace, snapshot):
    values = {"workspace": str(workspace), "repo": str(REPO), "run_dir": str(run),
              "run_id": plan["run_id"], "id": snapshot}
    execution = plan["execution"]
    cwd = resolve(execution.get("cwd", "{workspace}"), values)
    command = execution.get("command") or []
    inputs = (plan.get("kernel_profile") or {}).get("fingerprint_inputs") or []

    def images(arguments):
        found = {}
        for value in arguments:
            path = (cwd / expand(value, values)).resolve()
            if (path.is_relative_to(run.resolve()) or path.is_relative_to(workspace.resolve())) and path.is_file():
                with path.open("rb") as stream:
                    if stream.read(4) == b"\x7fELF":
                        found[path] = None
        return list(found)

    # The actual command usually names the application even under mpirun.
    # Fingerprint inputs can also include preload libraries and data artifacts.
    return images(command) or images(inputs)


def occa_records(plan, run, workspace, snapshot, symbol):
    """Keep distinct builds separate even when their final machine code agrees."""
    execution = plan.get("execution") or {}
    env = (plan.get("env") or {}) | (execution.get("env") or {})
    if not env.get("OCCA_CACHE_DIR"):
        return
    values = {"workspace": str(workspace), "repo": str(REPO), "run_dir": str(run),
              "run_id": plan["run_id"], "id": snapshot}
    cache = resolve(env["OCCA_CACHE_DIR"], values).resolve()
    if not cache.is_relative_to(run.resolve()):
        return
    for metadata in (cache / "cache").glob("*/build.json"):
        if not metadata.resolve().is_relative_to(cache):
            continue
        try:
            record = load(metadata, {})
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or (record.get("device") or {}).get("mode") != "CUDA":
            continue
        names = (record.get("kernel") or {}).get("metadata") or []
        if not any(isinstance(row, dict) and row.get("name") == symbol for row in names):
            continue
        image = (metadata.parent / "binary").resolve()
        if image.is_relative_to(cache) and image.is_file():
            with image.open("rb") as stream:
                if stream.read(4) == b"\x7fELF":
                    yield image, record


def matching_builds(records, source):
    """Disambiguate inherited builds only if every raw source can be checked."""
    if not source or not source.strip():
        return records
    matched = []
    for image, record in records:
        raw = list(image.parent.glob("*.raw_source.cpp"))
        if len(raw) != 1 or raw[0].resolve().parent != image.parent:
            return records
        generated = raw[0].read_bytes()
        if generated.endswith(source):
            matched.append((image, record))
    return matched or records


def occa_images(plan, run, workspace, snapshot, symbol):
    from source_inspect import index_path
    records = list(occa_records(plan, run, workspace, snapshot, symbol))
    if len(records) > 1:
        # This is the candidate's measured source index. Never use a parent's
        # path or infer the current binary from cache entry timestamps.
        targets = load(index_path(run, snapshot), {}).get("targets", [])
        paths = {(REPO / row["source"]["path"]).resolve() for row in targets
                 if row.get("hotspot") == symbol and not row.get("dependency")
                 and (row.get("source") or {}).get("path")}
        if len(paths) == 1:
            path, = paths
            if path.suffix == ".okl" and path.is_relative_to(workspace.resolve()) and path.is_file():
                records = matching_builds(records, path.read_bytes())
    return list({sha256(path): path for path, _ in records}.values())


def legacy_launcher_digest(plan, run, workspace, snapshot, record):
    """Recognize older empty resource scans of the launcher, not an application edit."""
    if record.get("status") != "unavailable" or not record.get("binary_sha256"):
        return False
    command = plan["execution"]["command"]
    values = {"workspace": str(workspace), "repo": str(REPO), "run_dir": str(run),
              "run_id": plan["run_id"], "id": snapshot}
    first = Path(expand(command[0], values)).resolve()
    return (first.name in {"mpirun", "mpiexec", "orterun", "srun"}
            and not first.is_relative_to(run.resolve()) and first.is_file()
            and sha256(first) == record["binary_sha256"])
