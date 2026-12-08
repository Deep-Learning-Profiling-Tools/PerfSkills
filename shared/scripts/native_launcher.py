"""Resolve a native application and preserve its MPI or scheduler launcher."""

import os
from pathlib import Path
from experiment_support import expand, resolve

_LAUNCHERS = {"mpirun", "mpiexec", "orterun", "srun", "jsrun", "aprun", "env"}


def executable(plan: dict, workspace: Path, variables: dict, configured=None) -> Path | None:
    execution = plan["execution"]
    cwd = resolve(execution.get("cwd", "{workspace}"), variables)
    def path_for(raw):
        path = Path(expand(raw, variables))
        return path if path.is_absolute() else cwd / path

    def is_application(path):
        if (path.name in _LAUNCHERS or path.resolve().name in _LAUNCHERS
                or not path.is_file() or not os.access(path, os.X_OK)):
            return False
        with path.open("rb") as stream:
            return stream.read(4) == b"\x7fELF"

    command = [path_for(token) for token in execution["command"]]
    if configured:
        path = path_for(configured)
        return path if is_application(path) else None
    arguments = {path.resolve() for path in command}
    for raw in (plan.get("kernel_profile") or {}).get("fingerprint_inputs") or []:
        path = path_for(raw)
        if path.resolve() in arguments and is_application(path):
            return path
    roots = [workspace.resolve(), cwd.resolve()]
    if variables.get("run_dir"):
        roots.append(Path(variables["run_dir"]).resolve())
    applications = {path.resolve(): path for path in command
                    if any(path.resolve().is_relative_to(root) for root in roots) and is_application(path)}
    return next(iter(applications.values())) if len(applications) == 1 else None


def instrument(command: list[str], binary: Path, prefix: list[str], cwd: Path) -> list[str]:
    """Keep MPI/scheduler arguments and place hpcrun around the application."""
    for index, token in enumerate(command):
        path = Path(token)
        path = path if path.is_absolute() else cwd / path
        if path.is_file() and path.resolve() == binary.resolve():
            return command[:index] + prefix + command[index:]
    raise ValueError("cannot place profiler around the declared application inside its launcher")

