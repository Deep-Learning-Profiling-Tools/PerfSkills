"""Record reproducibility facts and optionally compare complete declared source.

This records optimizer-visible headers as well as compiled translation units. It
does not delete, restore, select, or modify any application source.
"""

import os
from fnmatch import fnmatch
import re
import shutil
import socket
import subprocess
from pathlib import Path

from experiment_support import load, source_files, sha256, write


def _node():
    return socket.gethostname().split(".", 1)[0]


def slurm_cuda_binding(manifest, smi):
    """Resolve one assigned physical GPU when the controller is outside its job step."""
    mask = "CUDA_VISIBLE_DEVICES"
    if any(mask in env for env in (os.environ, manifest.get("env") or {},
                                   (manifest.get("execution") or {}).get("env") or {})):
        return None
    job_id = os.environ.get("SLURM_JOB_ID", "")
    if not re.fullmatch(r"[0-9]+", job_id):
        return None
    scontrol, srun = shutil.which("scontrol"), shutil.which("srun")
    if not scontrol or not srun:
        return None
    job = probe([scontrol, "show", "job", "-o", job_id])
    if job["returncode"] != 0:
        return None
    fields = dict(re.findall(r"(?:^|\s)(\w+)=([^\s]+)", job["output"]))
    if (fields.get("JobState") != "RUNNING" or fields.get("NumNodes") != "1"
            or fields.get("NodeList") != _node()
            or "gres/gpu=1" not in fields.get("AllocTRES", "").split(",")):
        return None
    # Slurm's GRES indices need not match the indices reported by NVML.
    # Query within an allocated step and accept exactly one non-MIG device.
    device = probe([srun, "--input=none", "--mpi=none", "--jobid=" + job_id,
                    "--overlap", "--nodes=1", "--ntasks=1", "--cpus-per-task=1",
                    "--gpus-per-task=1", smi, "--query-gpu=uuid,mig.mode.current",
                    "--format=csv,noheader"])
    match = re.fullmatch(r"(GPU-[0-9a-fA-F-]{36}),\s*(?:Disabled|\[N/A\])", device["output"] or "")
    if device["returncode"] == 0 and match:
        return {"uuid": match[1], "slurm_job_id": job_id, "node": _node()}
    return None


def require_cuda_allocation(plan):
    binding = plan.get("cuda_binding")
    if binding and (binding["slurm_job_id"] != os.environ.get("SLURM_JOB_ID") or binding["node"] != _node()):
        raise ValueError(f"run is bound to Slurm job {binding['slurm_job_id']} on {binding['node']}; "
                         "run it from that allocation or start a fresh baseline")


def visibility(run):
    """Report the original visibility mask. Inventory size is not a CUDA rank count."""
    provenance = load(run / "startup-provenance.json", {})
    if not provenance:
        return None
    declared = provenance.get("declared_environment") or {}
    inventory = provenance.get("gpu_inventory") or {}
    mask = next((source["CUDA_VISIBLE_DEVICES"] for source in (
        declared.get("execution") or {}, declared.get("plan") or {},
        provenance.get("inherited_environment") or {}) if "CUDA_VISIBLE_DEVICES" in source), None)
    devices = (inventory.get("output") or "").splitlines() if inventory.get("returncode") == 0 else []
    result = {"CUDA_VISIBLE_DEVICES": mask, "inventory_count": len(devices) or None}
    if binding := provenance.get("cuda_binding"):
        result.update({"source": "slurm-allocation", **binding})
    if mask is None and len(devices) > 1:
        result["check"] = "No CUDA mask recorded. Check allocation and launch binding before comparing process wall time."
    return result


def inventory(root: Path, patterns: list[str], ignored: list[str]) -> list[dict]:
    rows = []
    for path in source_files(root, patterns):
        relative = path.relative_to(root)
        if any(fnmatch(part, pattern) for part in relative.parts for pattern in ignored):
            continue
        rows.append({"path": str(relative), "bytes": path.stat().st_size, "sha256": sha256(path)})
    return rows


def source_comparison(source: Path, reference: Path, patterns: list[str], ignored=None) -> dict:
    before = {r["path"]: r["sha256"] for r in inventory(reference, patterns, ignored or [])}
    after = {r["path"]: r["sha256"] for r in inventory(source, patterns, ignored or [])}
    return {"reference": str(reference), "same": before == after,
            "missing": sorted(before.keys() - after.keys()),
            "added": sorted(after.keys() - before.keys()),
            "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k])}


def probe(argv: list[str]) -> dict:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        return {"command": argv, "returncode": result.returncode,
                "output": (result.stdout or result.stderr).strip()[:1600]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"command": argv, "returncode": None, "output": None,
                "unavailable": type(exc).__name__}


def record(run: Path, baseline: Path, plan: dict, found: dict, facts: dict) -> None:
    env = plan.get("env") or {}
    cache = env.get("CMAKE_CUDA_COMPILER_LAUNCHER") if env.get("CCACHE_DIR") == "{run_dir}/compiler-cache" else None
    document = {"protocol": "profileweaver.startup-provenance/v1",
                "scope": "observed-startup-not-proof-of-identical-runtime-conditions",
                "source_inventory": inventory(baseline, plan["source"]["fingerprint_globs"],
                                              plan["source"].get("copy_ignore", [])),
                "host_cxx_substitution": probe([facts["host_cxx"], "--version"]),
                "tools": found | ({"ccache": cache} if cache else {}),
                "gpu_inventory": probe([found["nvidia-smi"],
                    "--query-gpu=uuid,name,driver_version,compute_cap", "--format=csv,noheader"]),
                "inherited_environment": {key: os.environ.get(key) for key in (
                    "CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "CUDAHOSTCXX", "CUDACXX",
                    "CC", "CXX", "OMP_NUM_THREADS", "PW_OPTIMIZER_MODEL", "PW_OPTIMIZER_EFFORT")},
                "declared_environment": {"plan": plan.get("env", {}),
                                          "execution": (plan.get("execution") or {}).get("env", {})},
                **({"cuda_binding": plan["cuda_binding"]} if plan.get("cuda_binding") else {}),
                "resolved_build": (plan.get("execution") or {}).get("build") or plan.get("build"),
                "unknowns": ["GPU clock and competing workload identity", "optimizer identity unless supplied"]}
    path = run / "startup-provenance.json"
    # Preserve the first observation if a resumed start uses a different shell.
    write(path.with_name("startup-provenance.latest.json") if path.exists() else path, document)
