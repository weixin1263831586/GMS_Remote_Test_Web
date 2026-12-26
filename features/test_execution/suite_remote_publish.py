"""Remote suite publication and its crash recovery.

Extracting or publishing a suite on a Worker writes host paths through SSH, so
the protocol lives here rather than in the HTTP layer: stage under a
single-use directory inside the suite root, swap with a backup sidecar, commit
through the caller, then drop the sidecar. Every step is reversible, and a
Controller restart leaves either the committed tree or a reconcilable stage.

``commit`` is supplied by the caller because the durable transfer row belongs
to the suite task store, not to this protocol.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import uuid

from foundation.transfer.artifact_commit import backup_path, pending_path
from foundation.web.error_model import ApiError

from . import runtime


logger = logging.getLogger(__name__)


REMOTE_STAGE_PREFIX = ".suite-stage-"


def disposable_remote_stage(extract_dir: str, stage_parent: str) -> bool:
    """A remote stage may be removed only when this call generated it."""
    parent, name = os.path.split(stage_parent)
    token = name[len(REMOTE_STAGE_PREFIX):] if name.startswith(REMOTE_STAGE_PREFIX) else ""
    return (
        parent == extract_dir
        and len(token) == 16
        and all(char in "0123456789abcdef" for char in token)
    )


def remote_stage_parent(extract_dir: str) -> str:
    return os.path.join(extract_dir, f"{REMOTE_STAGE_PREFIX}{uuid.uuid4().hex[:16]}")


def remote_extract_failure():
    return ApiError.upstream_failure(
        "套件压缩包解压失败（Worker 远端错误）", service="ssh",
    ).to_response()


async def ssh_exec(ssh, command: str, timeout: int):
    return await asyncio.to_thread(
        runtime.ssh_manager.execute_command, ssh, command, timeout=timeout,
    )


async def remove_remote_stage(ssh, extract_dir: str, stage_parent: str) -> None:
    if not disposable_remote_stage(extract_dir, stage_parent):
        logger.error("refusing to remove a suite stage outside the extract root")
        return
    await ssh_exec(ssh, f"rm -rf {shlex.quote(stage_parent)}", 60)


def remote_extract_command(archive_path: str, staged: str) -> str | None:
    lower = os.path.basename(archive_path).lower()
    if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2")):
        extractor = ["tar", "-xf", archive_path, "-C", staged]
    elif lower.endswith(".zip"):
        extractor = ["unzip", "-o", archive_path, "-d", staged]
    elif lower.endswith((".rar", ".7z")):
        extractor = ["7z", "x", "-y", f"-o{staged}", archive_path]
    else:
        return None
    quoted = " ".join(shlex.quote(part) for part in extractor)
    return f"{quoted} 2>&1"


def remote_publish_paths(extract_dir: str, stage_parent: str, resolved_name: str):
    if not disposable_remote_stage(extract_dir, stage_parent):
        return None
    if not resolved_name or resolved_name in {".", ".."} or os.path.basename(resolved_name) != resolved_name:
        return None
    staged = os.path.join(stage_parent, resolved_name)
    target = os.path.join(extract_dir, resolved_name)
    backup = backup_path(staged)
    pending = pending_path(staged)
    if os.path.dirname(staged) != stage_parent or os.path.dirname(target) != extract_dir:
        return None
    if os.path.dirname(backup) != stage_parent or os.path.dirname(pending) != stage_parent:
        return None
    return staged, target, backup, pending



def ssh_sync(ssh, command: str, timeout: int):
    return runtime.ssh_manager.execute_command(ssh, command, timeout=timeout)


def remote_path_exists(ssh, path: str) -> bool | None:
    probe = ssh_sync(ssh, f"test -e {shlex.quote(path)}", 20)
    if probe.timed_out or not probe.remote_exit_confirmed or probe.code not in (0, 1):
        return None
    return probe.code == 0


def reconcile_remote_suite_publication(ssh, root: str, stage_parent: str, name: str) -> str:
    """Roll back an uncommitted remote swap. Never removes the suite root.

    Returns ``restored`` when a sidecar was undone, ``cleared`` when only an
    unfinished stage was removed, and ``kept`` when the path was unsafe or
    both the new tree and the stage were still present.
    """
    paths = remote_publish_paths(root, stage_parent, name)
    if paths is None:
        return "kept"
    staged, target, backup, pending = paths
    present = {
        label: remote_path_exists(ssh, path)
        for label, path in (
            ("target", target),
            ("staged", staged),
            ("backup", backup),
            ("pending", pending),
        )
    }
    if any(value is None for value in present.values()):
        return "kept"
    sidecar = bool(present["backup"] or present["pending"])
    if sidecar and present["target"] and present["staged"]:
        return "kept"
    if sidecar and present["target"]:
        moved = ssh_sync(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
        if not moved.ok:
            return "kept"
    if present["backup"]:
        restored = ssh_sync(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
        if not restored.ok:
            return "kept"
    elif present["pending"]:
        removed = ssh_sync(ssh, f"rmdir {shlex.quote(pending)}", 20)
        if not removed.ok:
            return "kept"
    if not disposable_remote_stage(root, stage_parent):
        return "kept"
    removed_stage = ssh_sync(ssh, f"rm -rf {shlex.quote(stage_parent)}", 60)
    if not removed_stage.ok:
        return "kept"
    return "restored" if sidecar else "cleared"


def recover_ssh_suite_task(task: dict, generation: int) -> None:
    """Reconcile one remote publication and leave it interrupted.

    A controller exit during the swap is not a download to resume. Local
    curl and local directory restore must not run against the recorded path.
    """
    store = runtime.suite_task_store
    task_id = str(task.get("task_id") or "")
    stage_parent = str(task.get("stage_dir") or "")
    root = str(task.get("suite_root") or "")
    name = str(task.get("published_name") or "")

    def interrupt(error: str) -> None:
        if store is None:
            return
        store.update(
            task_id,
            expected_generation=generation,
            status="interrupted",
            error=error,
            retryable=True,
        )

    if not disposable_remote_stage(root, stage_parent) or not name:
        interrupt(
            "Controller restarted during a remote suite publication. "
            "The recorded stage was not safe to reconcile."
        )
        return
    config = runtime.config_manager.load_config()
    try:
        with runtime.ssh_manager.optional_connection(config) as ssh:
            if not ssh:
                interrupt(
                    "Controller restarted during a remote suite publication. "
                    "The host could not be reached; the stage was left in place."
                )
                return
            outcome = reconcile_remote_suite_publication(ssh, root, stage_parent, name)
    except Exception:
        logger.exception("remote suite publication could not be reconciled")
        interrupt(
            "Controller restarted during a remote suite publication. "
            "Reconciliation failed; the stage was left in place."
        )
        return
    if outcome == "restored":
        error = (
            "Controller restarted during a remote suite publication. "
            "The unfinished publication was rolled back; start it again."
        )
    elif outcome == "cleared":
        error = (
            "Controller restarted during a remote suite publication. "
            "The unfinished stage was discarded; start it again."
        )
    else:
        error = (
            "Controller restarted during a remote suite publication. "
            "The partial publication was preserved; inspect it and start again."
        )
    interrupt(error)


async def publish_remote_extract(ssh, extract_dir: str, stage_parent: str, resolved_name: str, *, commit) -> bool:
    """Swap a remote stage into the visible directory.

    ``commit`` records the publication before the backup is removed. A crash
    during the swap still has the backup. A crash while removing that backup
    leaves the committed task and the new artifact. A failed swap, or a
    rejected commit, moves the backup back and then removes the stage. If
    that restore fails, the stage stays: it holds the only remaining copy.
    """
    paths = remote_publish_paths(extract_dir, stage_parent, resolved_name)
    if paths is None:
        return False
    staged, target, backup, pending = paths
    probe = await ssh_exec(ssh, f"test -e {shlex.quote(target)}", 20)
    if probe.timed_out or not probe.remote_exit_confirmed or probe.code not in (0, 1):
        await remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    previous = probe.code == 0
    if previous:
        moved = await ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(backup)}", 60)
        if not moved.ok:
            await remove_remote_stage(ssh, extract_dir, stage_parent)
            return False
    else:
        made = await ssh_exec(ssh, f"mkdir -m 700 {shlex.quote(pending)}", 20)
        if not made.ok:
            await remove_remote_stage(ssh, extract_dir, stage_parent)
            return False
    swapped = await ssh_exec(ssh, f"mv {shlex.quote(staged)} {shlex.quote(target)}", 60)
    if not swapped.ok:
        if previous:
            restored = await ssh_exec(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
            if not restored.ok:
                logger.error("remote suite restore failed; keeping stage %s", stage_parent)
                return False
        else:
            await ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
        await remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    if not commit():
        if previous:
            parked = await ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
            if not parked.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
            restored = await ssh_exec(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
            if not restored.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
        else:
            parked = await ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
            if not parked.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
            await ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
        await remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    if previous:
        await ssh_exec(ssh, f"rm -rf {shlex.quote(backup)}", 60)
    else:
        await ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
    await ssh_exec(ssh, f"rmdir {shlex.quote(stage_parent)}", 20)
    return True


