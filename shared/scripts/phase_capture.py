"""Collect one explicitly requested diagnostic trace for a measured snapshot."""

import fcntl
import os
from pathlib import Path

from acquisition_cost import event
from acquisition_limits import remaining, scope
from application_phases import sample_for
from bounded_process import run as run_process
from campaign_io import check_oracle
from experiment_support import expand, expanded_env, load, resolve, source_state, write
from phase_breakdown import inspect, settings
from profile_delta import profile_variables
from skill_binding import digest
from source_definition import workspace_for


def _measured_identity(plan, run, state, cid, workspace):
    if cid != "baseline":
        meta = state["candidates"][cid]
        if not ((meta.get("result") or {}).get("correctness") or {}).get("passed"):
            raise ValueError("phase evidence requires a correct measured candidate")
        from capture_history import fingerprint
        from evidence_acquisition import validate_snapshot
        identity = fingerprint(run, validate_snapshot(run, state, cid))
        if not identity:
            raise ValueError("phase evidence requires a measured candidate fingerprint")
        return identity
    sample = sample_for(run, state, cid)
    record = load(run / "baseline-fingerprint.json", {})
    if (not (sample.get("oracle") or {}).get("passed") or not record.get("contract_sha256")
            or source_state(workspace, plan["source"]["fingerprint_globs"]) != record.get("source")):
        raise ValueError("phase evidence requires the unchanged correct baseline")
    return record["contract_sha256"]


def _run(raw, name, argv, cwd, env, timeout):
    result = run_process(argv, cwd, env, raw / (name + ".stdout.txt"),
                         raw / (name + ".stderr.txt"), timeout)
    if result.returncode:
        raise RuntimeError(f"{name} failed ({result.returncode}); see {raw / (name + '.stderr.txt')}")
    return result


def capture(plan, run, cid, phase):
    state = load(run / "experiment-state.json", {})
    if cid == "current":
        cid = (state.get("best") or {}).get("id") or "baseline"
    workspace = workspace_for(run, state, cid)
    identity = _measured_identity(plan, run, state, cid, workspace)
    config, _ = settings(plan, phase)
    mpi = config.get("mpi_impl")
    saved = inspect(run, plan, cid, phase)
    if saved["status"] == "complete" and (not mpi or any(row["mpi"] is not None for row in saved["ranges"])):
        return saved | {"new_benchmark_runs": 0, "new_profiler_runs": 0}
    ranges = config.get("ranges") or {}
    native_timers = (plan.get("metric") or {}).get("phase_timers") or {}
    if saved["status"] == "unavailable" and phase in native_timers and phase not in ranges:
        return saved | {"reason": "native-timer-needs-nvtx-range-mapping",
                        "configured_phases": sorted(ranges),
                        "new_benchmark_runs": 0, "new_profiler_runs": 0}
    nsys = (plan.get("profiling", {}).get("tool_paths") or {}).get("nsys")
    if not nsys:
        raise ValueError("Nsight Systems is required for a new phase trace")
    key = digest([identity, nsys, config])[:20]
    raw = run / "raw" / "phase-breakdown" / cid / key
    raw.mkdir(parents=True, exist_ok=True)
    with (raw / "capture.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _collect(plan, run, cid, phase, workspace, identity, raw, nsys, config)


def _collect(plan, run, cid, phase, workspace, identity, raw, nsys, config):
    build_env = config.get("build_env") or {}
    mpi = config.get("mpi_impl")
    trace = raw / "capture.sqlite"
    if load(raw / "validated.json", {}).get("fingerprint") == identity and trace.is_file():
        return inspect(run, plan, cid, phase, extra_trace=trace) | {
            "new_benchmark_runs": 0, "new_profiler_runs": 0, "diagnostic_build": bool(build_env)}

    execution = plan["execution"]
    values = profile_variables(plan, run, cid, workspace) | {"sample": "0", "label": "phase-breakdown"}
    cwd = resolve(execution.get("cwd", "{workspace}"), values)
    if build_env:
        values["id"] = "pwphase-" + raw.name
        output = resolve(execution.get("cwd", "{workspace}"), values)
        if not execution.get("build") or output == cwd or not output.resolve().is_relative_to(run.resolve()):
            raise ValueError("phase build requires its own run-local execution directory")
        cwd = output
    env = os.environ.copy() | expanded_env(plan.get("env", {}), values)
    env |= expanded_env(execution.get("env", {}), values)
    if build_env:
        build = _run(raw, "build", [expand(arg, values) for arg in execution["build"]],
                     resolve(execution.get("build_cwd", "{workspace}"), values),
                     env | expanded_env(build_env, values), execution.get("build_timeout_s"))
        event(run, "phase-diagnostic-build", build.elapsed_s, candidate=cid)

    command = [expand(arg, values) for arg in execution["command"]]
    flags = ["--trace=cuda,nvtx", "--sample=none", "--cpuctxsw=none", "--stats=false", "--force-overwrite=true"]
    if mpi:
        flags[0] += ",mpi"
        flags.append("--mpi-impl=" + mpi)
    with scope(plan, run):
        profile = _run(raw, "capture", [nsys, "profile", *flags, "-o", str(raw / "capture"), *command],
                       cwd, env, remaining(execution.get("timeout_s")))
        oracle = check_oracle(plan.get("oracle"), profile.returncode, profile.stdout.decode(errors="replace"),
                              profile.stderr.decode(errors="replace"), cwd, env, values, raw / "oracle")
        if not oracle["passed"]:
            raise ValueError("phase trace failed the workload correctness oracle")
        export = _run(raw, "export", [nsys, "export", "--type", "sqlite", "--force-overwrite=true",
                                    "-o", str(trace), str(raw / "capture.nsys-rep")],
                      cwd, env, remaining(execution.get("timeout_s")))
    event(run, "profile-only", profile.elapsed_s + export.elapsed_s,
          candidate=cid, provider="pw-nsight-systems", phase=phase)
    write(raw / "validated.json", {"fingerprint": identity, "oracle": oracle, "diagnostic_build": bool(build_env)})
    return inspect(run, plan, cid, phase, extra_trace=trace) | {
        "new_benchmark_runs": 0, "new_profiler_runs": 1, "diagnostic_build": bool(build_env)}
