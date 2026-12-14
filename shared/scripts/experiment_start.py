"""Snapshot one workload and return its controller and bounded initial evidence."""

from __future__ import annotations

import argparse
import math
import os
import time
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from experiment_state import ensure_initialized, read_plan
from experiment_support import REPO, display, load, write
from start_contract import experiment, preflight, substitute, tools
from start_manifest import load_manifest
from startup_provenance import record, slurm_cuda_binding, source_comparison
from workspace_snapshot import run_root


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:48] or "workload"


def gpu_facts(found: dict[str, str], host_command=None, device=None) -> dict[str, str]:
    import subprocess
    proc = subprocess.run([found["nvidia-smi"], *(["-i", device] if device else []), "--query-gpu=compute_cap",
                           "--format=csv,noheader"], capture_output=True, text=True)
    arch = (proc.stdout.splitlines() or [""])[0].strip().replace(".", "")
    if proc.returncode or not arch.isdigit():
        raise ValueError("could not determine CUDA compute capability")
    host_command = host_command or os.environ.get("CUDAHOSTCXX") or "g++"
    host = shutil.which(host_command)
    if not host:
        raise ValueError(f"required host compiler is unavailable: {host_command}")
    return {"cuda_arch": arch, "host_cxx": str(Path(host).resolve()), "repo": str(REPO)}


def run(argv: list[str]) -> dict:
    """Execute ``experiment.py start`` and return its compact JSON response."""
    started = time.perf_counter()
    wall_start = time.time()
    parser = argparse.ArgumentParser(prog="experiment.py start")
    parser.add_argument("--workload", required=True, type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--run-root", type=Path,
                        help="directory for all run artifacts; use node-local storage for fast CoW snapshots")
    parser.add_argument("--baseline-reference", type=Path,
                        help="require declared source (including headers) to match this baseline directory")
    budget_args = parser.add_mutually_exclusive_group()
    budget_args.add_argument("--iterations", type=int, default=10)
    budget_args.add_argument("--up-to-iterations", type=int, help="allow a budget-based early finish")
    parser.add_argument("--objective", choices=["application", "kernel"], help="primary metric for source selection")
    parser.add_argument("--kernel", help="kernel objective selector, including any transformed names")
    parser.add_argument("--timing-provider", help="consistent provider for kernel objective measurements")
    parser.add_argument("--optimizer-id", help="bind evidence delivery learning to the optimizer/model version")
    parser.add_argument("--repairs", type=int, default=7)
    parser.add_argument("--policy", choices=["adaptive", "legacy"],
                        help="adaptive: one or two unprofiled executions and evidence on demand; legacy: manifest policy")
    args = parser.parse_args(argv)
    if args.objective == "kernel" and not args.kernel:
        raise ValueError("--objective kernel requires --kernel REGEX")
    if args.up_to_iterations is not None:
        args.iterations = args.up_to_iterations
    if args.iterations < 1 or args.repairs < 1:
        raise ValueError("iterations and repairs must be positive")
    manifest, manifest_path, source = load_manifest(args.workload)
    if args.baseline_reference:
        reference = args.baseline_reference.resolve()
        if not reference.is_dir():
            raise ValueError("baseline reference must be an existing source directory")
        comparison = source_comparison(source, reference, manifest["fingerprint_globs"], manifest.get("copy_ignore"))
        if not comparison["same"]:
            raise ValueError(f"baseline source differs from reference: missing={comparison['missing'][:8]}, "
                             f"added={comparison['added'][:8]}, changed={comparison['changed'][:8]}")
    run_id = args.run_id or (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") +
                             slug(manifest["name"]))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", run_id):
        raise ValueError("run ID must be a safe single directory name")
    # An explicit run root takes precedence. Existing shared runs can still be
    # resumed by ID after a workload switches its storage preference.
    shared_run = REPO / "runs" / run_id
    reuse_shared = args.run_root is None and args.run_id and (shared_run / "start-contract.json").is_file()
    run_dir = shared_run if reuse_shared else run_root(args.run_root, manifest, REPO) / run_id
    prior_contract = load(run_dir / "start-contract.json", {})
    policy = args.policy or (prior_contract.get("policy", "legacy") if prior_contract else "adaptive")
    if args.up_to_iterations is not None and policy != "adaptive":
        raise ValueError("a flexible iteration budget requires the adaptive policy")
    baseline = run_dir / "baseline-source"
    if args.baseline_reference and baseline.exists():
        if not source_comparison(baseline, reference, manifest["fingerprint_globs"], manifest.get("copy_ignore"))["same"]:
            raise ValueError("existing baseline snapshot differs from the requested reference")
    if run_dir.exists() and not (run_dir / "start-contract.json").is_file():
        raise ValueError(f"run directory already exists and is not resumable: {display(run_dir)}")
    if not baseline.exists():
        run_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, baseline, ignore=shutil.ignore_patterns(
            *manifest.get("copy_ignore", [])), dirs_exist_ok=True)
    if prior_contract and (run_dir / "experiment-plan.json").is_file():
        # A new policy default/output adapter must never rewrite a resumed plan.
        if args.policy and args.policy != prior_contract.get("policy", "legacy"):
            raise ValueError("an existing run retains its original policy; use a new run id")
        plan, run_dir, variables = read_plan(run_dir / "experiment-plan.json", execute=True)
        from acquisition_cost import event
        try:
            from resource_meter import measure
            with measure(plan, run_dir, "command", "resume"):
                state, _ = ensure_initialized(plan, run_dir, variables)
        finally:
            event(run_dir, "initialize", time.perf_counter() - started, resumed=True)
        from objective_acquisition import initialize
        initialize(plan, run_dir, state, args)
        return initialized_response(plan, state, run_id, run_dir)
    found = tools((manifest.get("profiling") or {}).get("tool_paths"))
    binding = slurm_cuda_binding(manifest, found["nvidia-smi"]) if policy == "adaptive" else None
    facts = gpu_facts(found, (manifest.get("env") or {}).get("CUDAHOSTCXX"), (binding or {}).get("uuid"))
    resolved = substitute(manifest, facts | {"nvcc": found["nvcc"]})
    preflight_plan = preflight(run_id, run_dir, source, found)
    plan = experiment(resolved, run_id, run_dir, baseline, found,
                      args.iterations, args.repairs, policy=policy)
    if binding:
        plan["cuda_binding"] = binding
        plan["env"]["CUDA_VISIBLE_DEVICES"] = binding["uuid"]
    if args.objective:
        plan["selection_objective"] = (plan.get("selection_objective") or {}) | {"scope":args.objective}
    if policy == "adaptive":
        from resource_meter import validate
        validate(plan)
        if args.up_to_iterations is not None:
            from rewrite_evidence import enabled as lookahead
            if not lookahead(plan):
                raise ValueError("a flexible budget requires the lookahead decision policy")
        if args.up_to_iterations is not None:
            plan["budget"]["flexible"] = True
        settings = plan["profiling"]["skill_runtime"]
        if args.optimizer_id or os.environ.get("PROFILEWEAVER_OPTIMIZER_ID"):
            settings["optimizer_id"] = args.optimizer_id or os.environ["PROFILEWEAVER_OPTIMIZER_ID"]
        wall_budget = settings.get("campaign_wall_budget_s")
        if wall_budget is not None:
            if (isinstance(wall_budget, bool) or not isinstance(wall_budget, (int, float))
                    or not math.isfinite(wall_budget) or wall_budget <= 0):
                raise ValueError("campaign_wall_budget_s must be positive and finite")
            settings["campaign_deadline"] = wall_start + wall_budget
        # Bind compiler discovery and child build/capture commands to the same tool.
        plan["profiling"]["tool_paths"]["nvcc"] = found["nvcc"]
        plan["env"]["PATH"] = str(Path(found["nvcc"]).parent) + os.pathsep + plan["env"].get("PATH", os.environ.get("PATH", ""))
        from metric_output import configure as configure_output
        plan = configure_output(plan, run_dir)
        record(run_dir, baseline, plan, found, facts)
    write(run_dir / "preflight-plan.json", preflight_plan)
    write(run_dir / "experiment-plan.json", plan)
    write(run_dir / "start-contract.json", {"protocol": "profileweaver.start/v1",
          "manifest": str(manifest_path) if manifest_path else None,
          "source": str(source), "iterations": args.iterations,
          "repairs": args.repairs, "policy": policy})
    plan, run_dir, variables = read_plan(run_dir / "experiment-plan.json", execute=True)
    from acquisition_cost import event
    try:
        from resource_meter import measure
        with measure(plan, run_dir, "command", "initialize"):
            state, _ = ensure_initialized(plan, run_dir, variables)
    finally:
        event(run_dir, "initialize", time.perf_counter() - started)
    from objective_acquisition import initialize
    initialize(plan, run_dir, state, args)
    return initialized_response(plan, state, run_id, run_dir)


def initialized_response(plan: dict, state: dict, run_id: str, run_dir: Path) -> dict:
    from action_matrix import startup
    from cupti_evidence import baseline as event_baseline
    from evidence_presentation import baseline_packet
    from selection_objective import notice
    from edit_direction import compare
    from startup_provenance import visibility
    ranking = notice(state)
    metric = plan.get("metric")
    if not ranking and metric:
        sample = load(run_dir / "baseline-timing.json", {}).get("sample") or {}
        ranking = {"objective": {"scope": "application", "measurement": "unprofiled",
                                 "metric": metric.get("name"), "unit": metric.get("unit"),
                                 "direction": metric.get("direction"), "baseline": sample.get("metric")}}
    if (metric or {}).get("phase_scope") == "objective" or (metric or {}).get("source") == "stdout":
        from objective_source_work import startup_comparison as compare
    return {"status": "initialized", "run_id": run_id, **ranking,
            **startup(plan, run_dir, state),
            **({"gpu_visibility": binding} if (binding := visibility(run_dir)) else {}),
            **event_baseline(plan, run_dir, baseline_packet(run_dir, state)),
            **({"edit_comparison": comparison} if (comparison := compare(plan, run_dir, state, "baseline", initial=True)) else {}),
            **({"build_guidance": plan["question"]}
               if "--group build-fanout" in (plan.get("question") or "") else {}),
            "controller": display(run_dir / "experiment-plan.json"),
            "profile": display(run_dir / "agent-brief.txt"),
            "source": display(run_dir / "source-targets.json"),
            "read_only": [display(run_dir / "agent-brief.txt"),
                          display(run_dir / "baseline-source")],
            "edit_only": display(run_dir / "candidates/<id>/source"),
            "kernel": (((state.get("kernel_profiles") or {}).get("baseline") or state.get("baseline_activity") or {}).get("kernel"))}
