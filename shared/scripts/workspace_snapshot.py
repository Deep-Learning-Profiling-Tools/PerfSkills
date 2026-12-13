"""Create isolated editable snapshots with copy-on-write where supported."""

import errno
import fcntl
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
import time

from experiment_support import load, resolve, write
from skill_binding import digest


# Linux FICLONE copies extents, creating a distinct inode. Hard links would
# let ordinary in-place edits change the measured parent.
FICLONE = 0x40049409
_UNSUPPORTED = {errno.EINVAL, errno.ENOTTY, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS}


def run_root(requested, manifest, repo):
    if requested is not None:
        return requested.expanduser().resolve()
    if manifest.get("workspace_storage") != "node-local":
        return repo / "runs"
    # Keep builds and candidate snapshots on the same filesystem. Separate
    # checkouts and users even when they share a cluster scratch directory.
    scratch = Path(os.environ.get("SLURM_TMPDIR") or "/tmp").resolve()
    root = scratch / f"profileweaver-{os.getuid()}-{digest(str(repo))[:12]}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"node-local run root must be a private directory owned by this user: {root}")
    return root


def read_prepared_context(plan, run, variables):
    """Reuse a ready contract for staging. Evaluation still revalidates it."""
    runtime = (plan.get("profiling") or {}).get("skill_runtime") or {}
    if not runtime.get("reuse_prepared_context", runtime.get("edit_policy") in {"phase-tier-v2", "phase-tier-v3", "phase-tier-v4"}):
        return None
    state = load(run / "experiment-state.json", {})
    baseline = resolve(plan["source"]["baseline_dir"], variables)
    profile = resolve(plan["iteration_profile"]["baseline_profile"], variables)
    if (state.get("contract_sha256") and state.get("run_id") == plan["run_id"]
            and state.get("baseline", {}).get("workspace") == str(baseline)
            and baseline.is_dir() and profile.is_file()
            and plan == load(run / "experiment-plan.json", {})):
        return state, baseline
    return None


def snapshot(source, destination, patterns=()):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    sources_without_clone = set()
    counts = {"reflinked_files": 0, "copied_files": 0}
    target_device = destination.parent.stat().st_dev

    def materialize(src, dst):
        device = os.stat(src).st_dev
        if device == target_device and device not in sources_without_clone:
            try:
                with open(src, "rb") as before, open(dst, "wb") as after:
                    fcntl.ioctl(after, FICLONE, before.fileno())
            except OSError as exc:
                if exc.errno not in _UNSUPPORTED:
                    raise
                sources_without_clone.add(device)
            else:
                shutil.copystat(src, dst)
                counts["reflinked_files"] += 1
                return dst
        counts["copied_files"] += 1
        return shutil.copy2(src, dst)

    with TemporaryDirectory(prefix=".source-staging-", dir=destination.parent) as staging:
        tree = Path(staging) / "source"
        shutil.copytree(source, tree, ignore=shutil.ignore_patterns(*patterns), copy_function=materialize)
        # rename fails if another caller already published a nonempty snapshot.
        tree.rename(destination)
    return counts | {"wall_s": time.monotonic() - start}


def publish_candidate(parent, root, metadata, patterns):
    """Publish a new editable tree together with its retry receipt."""
    root.parent.mkdir(parents=True, exist_ok=True)
    if root.exists():
        metadata["materialization"] = snapshot(parent, root / "source", patterns)
        write(root / "candidate.json", metadata)
        return
    with TemporaryDirectory(prefix=".candidate-stage-", dir=root.parent) as directory:
        staged = Path(directory) / "candidate"
        metadata["materialization"] = snapshot(parent, staged / "source", patterns)
        write(staged / "candidate.json", metadata)
        staged.rename(root)
