"""Prepare and stage an executable bound to one baseline source and toolchain."""

import argparse
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from bounded_process import run as run_command
from experiment_support import REPO, expand, expanded_env, load, resolve, sha256, write
from skill_binding import digest
from startup_provenance import inventory


def _binding(plan, workspace, values):
    execution, source = plan["execution"], plan["source"]
    spec = execution["prebuilt_baseline"]
    output = resolve(spec["destination"], values).resolve()
    if not output.is_relative_to(Path(values["run_dir"]).resolve()):
        raise ValueError("prebuilt baseline destination must be inside the run directory")
    cache = resolve(spec["cache_dir"], values)
    inputs = [resolve(path, values).resolve() for path in spec.get("fingerprint_inputs", [])]
    environment = plan.get("env")
    if plan.get("cuda_binding") and (environment or {}).get("CUDA_VISIBLE_DEVICES") == plan["cuda_binding"]["uuid"]:
        # A scheduler-selected runtime device does not change the compiled artifact.
        environment = {key: value for key, value in environment.items() if key != "CUDA_VISIBLE_DEVICES"}
    key = digest({
        "version": 1,
        "source": inventory(workspace, source["fingerprint_globs"], source.get("copy_ignore", [])),
        "execution": execution,
        "environment": environment,
        "toolchain": [(str(path), sha256(path)) for path in inputs],
    })
    return cache / (key + ".json"), output


def _stage(receipt, output):
    record = load(receipt, {})
    checksum = record.get("binary_sha256", "")
    if (not isinstance(checksum, str) or len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum)
            or not os.access(receipt.parent / (checksum + ".exe"), os.X_OK)):
        raise RuntimeError("matching baseline executable is unavailable; run prepare-baseline before starting")
    binary = receipt.parent / (checksum + ".exe")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".baseline-", dir=output.parent) as temporary:
        staged = Path(temporary) / output.name
        shutil.copy2(binary, staged)
        if sha256(staged) != checksum:
            raise RuntimeError("cached baseline executable failed its checksum; refresh it with prepare-baseline")
        staged.replace(output)
    return {"source": str(binary), "binary": str(output), "binary_sha256": checksum}


def stage(plan, workspace, values):
    return _stage(*_binding(plan, workspace, values))


def prepare(argv):
    """Refresh the reusable artifact without running the application or profiler."""
    from experiment_start import gpu_facts
    from metric_output import configure as configure_output
    from start_contract import experiment, substitute, tools
    from start_manifest import load_manifest
    from workspace_snapshot import run_root, snapshot

    parser = argparse.ArgumentParser(prog="experiment.py prepare-baseline")
    parser.add_argument("--workload", required=True, type=Path)
    args = parser.parse_args(argv)
    manifest, _, source = load_manifest(args.workload)
    if not manifest["execution"].get("prebuilt_baseline"):
        raise ValueError("workload has no prebuilt baseline contract")
    found = tools((manifest.get("profiling") or {}).get("tool_paths"))
    facts = gpu_facts(found, manifest.get("env", {}).get("CUDAHOSTCXX"))
    manifest = substitute(manifest, facts | {"nvcc": found["nvcc"]})
    with TemporaryDirectory(prefix=".prepare-baseline-", dir=run_root(None, manifest, REPO)) as temporary:
        run = Path(temporary)
        workspace = run / "baseline-source"
        snapshot(source, workspace, manifest.get("copy_ignore", []))
        plan = experiment(manifest, run.name, run, workspace, found, 1, 0, policy="adaptive")
        plan["env"]["PATH"] = str(Path(found["nvcc"]).parent) + os.pathsep + plan["env"].get("PATH", os.environ.get("PATH", ""))
        plan = configure_output(plan, run)
        values = {"run_dir": str(run), "run_id": run.name, "workspace": str(workspace),
                  "repo": str(REPO), "id": "baseline"}
        receipt, output = _binding(plan, workspace, values)
        try:
            artifact = _stage(receipt, output)
            return {"status": "ready", "build_invoked": False, "source": artifact["source"],
                    "binary_sha256": artifact["binary_sha256"], "receipt": str(receipt)}
        except RuntimeError:
            pass
        execution = plan["execution"]
        command = [expand(value, values) for value in execution["build"]]
        cwd = resolve(execution.get("build_cwd", "{workspace}"), values)
        env = os.environ | expanded_env(plan["env"], values) | expanded_env(execution.get("env", {}), values)
        proc = run_command(command, cwd, env, run / "build.stdout.txt", run / "build.stderr.txt",
                           execution.get("build_timeout_s"))
        if proc.returncode or not os.access(output, os.X_OK):
            raise RuntimeError(f"preparing baseline failed: {proc.stderr.decode(errors='replace')[-1000:]}")
        if _binding(plan, workspace, values)[0] != receipt:
            raise RuntimeError("baseline source or toolchain changed during preparation")
        checksum = sha256(output)
        binary = receipt.parent / (checksum + ".exe")
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".publish-", dir=receipt.parent) as publishing:
            staged = Path(publishing) / binary.name
            shutil.copy2(output, staged)
            staged.replace(binary)
            record = Path(publishing) / receipt.name
            write(record, {"binary_sha256": checksum})
            record.replace(receipt)
        return {"status": "ready", "build_invoked": True, "source": str(binary),
                "binary_sha256": checksum, "receipt": str(receipt)}
