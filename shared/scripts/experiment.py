#!/usr/bin/env python3
"""Public controller for starting, measuring and reviewing optimization campaigns."""

import json
import sys
import time

from candidate_workspace import prepare, prepare_batch
from experiment_campaign import run_campaign
from experiment_finalize import promote_existing
from experiment_inspect import inspect
from experiment_state import ensure_initialized, read_plan, status
from kernel_evidence import compact_ncu as compact_ncu
from terminal_view import compact_response, terminal_ncu
from adaptive_policy import enabled


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in {"start", "prepare-baseline"}:
        try:
            if sys.argv[1] == "start":
                from experiment_start import run as initialize
            else:
                from prebuilt_baseline import prepare as initialize
            from action_cost_model import initialize_cost
            print(initialize_cost(initialize, sys.argv))
            return 0
        except Exception as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, separators=(",", ":")))
            return 1
    from experiment_arguments import parse
    started_command = time.monotonic()
    args = parse()
    from contextlib import ExitStack
    from resource_meter import measure, token_usage
    from action_cost_model import record
    meter = ExitStack()
    run = None
    try:
        execute = (args.command in {"init", "objective", "evaluate", "evidence", "confirm"} or
                   (args.command == "check" and not args.build_only))
        plan, run, variables = read_plan(args.plan, execute=execute)
        if args.command not in {"usage", "inspect", "status"}:
            meter.enter_context(measure(plan, run, "command", args.command))
        if args.command == "usage":
            result = token_usage(run, args.session_tokens)
        elif args.command == "plan-edit":
            from edit_decision import after_audit, run_decision
            result = (after_audit(plan, run, args.resume, args.audit) if args.resume
                      else run_decision(plan, run, args.candidate, args.model))
        elif args.command == "objective":
            from objective_acquisition import select
            state, baseline = ensure_initialized(plan, run, variables)
            result = select(plan, run, state, scope=args.scope, pattern=args.kernel,
                            provider=args.provider, candidate=args.candidate, comparison_provider=args.comparison_provider)
        elif args.command == "report":
            from campaign_report import existing
            result = existing(plan, run)
        elif args.command == "init":
            state, _ = ensure_initialized(plan, run, variables)
            result = {"status": "initialized", "run_id": plan["run_id"],
                      "contract": state["contract_sha256"][:12],
                      **({"ncu": terminal_ncu((state.get("kernel_profiles") or {}).get("baseline"))}
                         if (state.get("kernel_profiles") or {}).get("baseline") else {})}
        elif args.command == "prepare":
            result = prepare(plan, run, variables, args)
        elif args.command == "prepare-batch":
            result = prepare_batch(plan, run, variables, args.candidate, because=args.because,
                                   consider=args.consider, target_kernel=args.target_kernel, trial=args.trial,
                                   options=args.option, probe=args.probe)
        elif args.command == "evaluate":
            state, baseline = ensure_initialized(plan, run, variables)
            if (args.evidence != "auto" or args.need or args.provider) and not enabled(plan):
                raise ValueError("--evidence requires the adaptive policy; legacy --ncu is unchanged")
            if args.provider and not args.need:
                raise ValueError("--provider requires an explicit --need capability")
            if args.ncu and (args.need or args.provider or args.evidence != "auto"):
                raise ValueError("--ncu cannot be combined with --need, --provider, or --evidence")
            result = run_campaign(plan, args.plan.resolve(), run, state, baseline, args.ids,
                                  "screen", diagnose_ids=args.ncu, evidence=args.evidence, needs=args.need or None,
                                  provider=args.provider)
        elif args.command == "evidence" and args.phase:
            if args.need or args.provider or args.evidence or args.recipe:
                raise ValueError("--phase is a standalone evidence question")
            from phase_capture import capture
            result = capture(plan, run, args.id, args.phase)
        elif args.command == "evidence":
            from evidence_acquisition import acquire
            if args.recipe:
                if args.need or args.provider or args.evidence:
                    raise ValueError("--recipe cannot be combined with --need, --provider or --evidence")
                from skill_runtime import reuse_recipe
                parameters = reuse_recipe(plan, run)
                args.need, args.provider = parameters["needs"], parameters["provider"]
            if not args.need and not args.evidence:
                raise ValueError("evidence requires --need CAPABILITY or --evidence timeline|kernel")
            if args.provider and not args.need:
                raise ValueError("--provider requires an explicit --need capability")
            state, baseline = ensure_initialized(plan, run, variables)
            capsule = acquire(plan, run, state, baseline, args.id, args.need or None, args.provider,
                              surface=args.evidence or "kernel")
            result = {"status": capsule["status"], "new_benchmark_runs": 0,
                      "evidence": capsule.get("agent_packet") or capsule.get("acquisition")}
            if capsule["status"] == "blocked":
                result.update({k: capsule[k] for k in ("reason", "unanswered") if capsule.get(k)})
        elif args.command == "check":
            from candidate_check import check
            from acquisition_cost import event
            state, baseline = ensure_initialized(plan, run, variables)
            started = time.perf_counter()
            try:
                result = check(plan, run, state, baseline, args.id, args.build_only, args.observe)
            finally:
                event(run, "candidate-check", time.perf_counter() - started, candidate=args.id)
        elif args.command == "confirm":
            state, baseline = ensure_initialized(plan, run, variables)
            if args.ncu and not args.fresh:
                raise ValueError("--ncu requires --fresh; default confirmation reuses evidence")
            if args.retry_evidence and args.fresh:
                raise ValueError("--retry-evidence and --fresh are mutually exclusive")
            result = (run_campaign(plan, args.plan.resolve(), run, state, baseline, args.ids,
                                   "confirm", diagnose_ids=args.ncu, retry_evidence=args.retry_evidence)
                      if args.fresh or args.retry_evidence or (enabled(plan) and not state.get("confirmed"))
                      else promote_existing(plan, run, state, args.ids))
        elif args.command == "inspect":
            if args.offset < 0:
                raise ValueError("offset must be nonnegative")
            if args.section == "decision" and args.group == "options":
                from probe_information import inspect as inspect_options
                result = inspect_options(run, args.candidate)
            elif args.section == "decision" and args.group == "prices":
                from probe_quotes import inspect as inspect_prices
                result = inspect_prices(plan, run, args.candidate, args.target)
            elif args.section == "decision" and args.group == "comparison":
                from edit_probe import inspect as inspect_comparison
                result = inspect_comparison(run, args.target)
            elif args.section in {"decision", "fact"}:
                from rewrite_evidence import inspect_decision
                result = inspect_decision(run, args.section, args.candidate, args.target)
            elif args.section == "source" and args.group == "phase":
                from phase_source import inspect as inspect_phase
                result = inspect_phase(run, plan, args.candidate, args.target, args.known)
            elif args.section == "source" and args.group == "definition":
                from source_definition import inspect as inspect_definition
                result = inspect_definition(run, plan, args.candidate, args.target, args.offset, args.known)
            elif args.section == "evidence" and args.group == "phase":
                from phase_breakdown import inspect as inspect_breakdown
                result = inspect_breakdown(run, plan, args.candidate, args.target)
            elif args.section == "evidence" and args.group == "assembly":
                from assembly_evidence import inspect as inspect_assembly
                result = inspect_assembly(plan, run, args.candidate, args.target, args.arch,
                                          args.against, args.claim, args.offset, args.instructions,
                                          args.against_target, args.opcode)
            elif args.section == "costs" and args.group == "actions":
                from action_cost_model import client_intervals, estimate, samples
                history = samples(run)
                keys = [args.target] if args.target else sorted(history)[:min(args.limit, 20)]
                observed = client_intervals(run)
                result = {"actions": {key: estimate(history, key, intervals=observed) for key in keys}}
            elif args.section == "harness" and args.group == "link":
                from link_inspect import inspect as inspect_link
                result = inspect_link(run, plan, args.candidate, args.target, args.limit)
            elif args.section == "harness" and args.group == "build-fanout":
                from build_fanout import inspect as inspect_fanout
                result = inspect_fanout(plan, run, variables, args.target, args.candidate, args.limit)
            elif args.section == "source":
                from source_inspect import inspect as source_inspect
                result = source_inspect(run, args.candidate, args.target, args.offset, args.limit, args.known, args.group)
            else:
                result = inspect(run, args.section, args.limit, args.candidate, args.group, args.offset, args.target)
        else:
            result = status(plan, run, variables)
            from selection_objective import notice
            from experiment_support import load
            result.update(notice(load(run / "experiment-state.json", {})))
        if result.get("campaign_complete") and (plan.get("sampling") or {}).get("measurement_policy") == "single-or-two-v3" and args.command in {"evaluate", "confirm"}:
            from campaign_report import compact
            from experiment_support import load
            result = compact(plan, run, load(run / "experiment-state.json", {}),
                             load(run / "measurement-verdict.json", {}) or result)
        result = compact_response(plan, args.command, result)
        response = json.dumps(result, separators=(",", ":"))
        record(plan, run, args, time.monotonic() - started_command, " ".join(sys.argv[1:]),
               response, result.get("status", "complete"))
        print(response)
        return 0
    except Exception as exc:
        from screen_rejection import failure_response
        response = json.dumps(failure_response(exc), separators=(",", ":"))
        if run is not None:
            record(plan, run, args, time.monotonic() - started_command, " ".join(sys.argv[1:]),
                   response, "failed")
        print(response)
        return 1
    finally:
        meter.close()


if __name__ == "__main__":
    raise SystemExit(main())
