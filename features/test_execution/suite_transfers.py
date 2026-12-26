"""Suite transfer bookkeeping and the shared remote stage/publication protocol.

A remote suite transfer publishes through the same steps regardless of whether
the stage holds a downloaded archive or an extracted tree: record the transfer,
prepare the stage, run the remote command, then swap the stage into the visible
path with the task committed before the backup is removed. Keeping that order in
one place means an interruption is reconciled identically for every caller.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from typing import Any

from foundation.storage.archives import (
    derive_suite_dir_name_from_archive,
    is_complete_archive_file,
    sanitize_suite_dir_name,
)
from foundation.task_runtime.mirror import bound_task_registry
from foundation.web.error_model import ApiError

from . import runtime, suite_remote_publish, suite_tasks
from .suites import get_default_suites_path, is_config_host_local


logger = logging.getLogger(__name__)


def path_within_suite_root(path: str, suite_root: str, label: str) -> str:
    """Resolve one path and require it to stay inside the configured root.

    Every suite path that the Controller later reads, writes or deletes goes
    through this one rule: both sides are realpaths, so a symlink cannot move
    the target out of the root, and an escaping path is rejected instead of
    being clamped. Callers turn the rejection into a 400.
    """
    root = os.path.realpath(os.path.expanduser(str(suite_root or '')))
    target = os.path.realpath(os.path.expanduser(str(path or '')))
    if not root or not target or os.path.commonpath([root, target]) != root:
        raise ValueError(f'{label} must stay inside suites_path')
    return target


# `_path_within_suite_root` stays the name the transfer routes and their tests
# import; the rule itself lives in exactly one place.
_path_within_suite_root = path_within_suite_root


def start_local_extract(
    identity,
    *,
    config: dict,
    archive_path: str,
    extract_dir: str = "",
    target_dir_name: str = "",
) -> dict[str, Any]:
    """Validate a requested local archive and start its extraction.

    Everything that decides whether the work may run happens before the
    transfer row exists: the archive and destination must resolve inside the
    suites root, the archive must exist and look like a complete supported
    archive, and only local-host deployments may extract in the background.
    The row is then opened with the caller's owner/actor identity and its exact
    execution generation, so the scheduled task is the only holder allowed to
    publish or settle the directory. A caller whose row the shared registry
    cannot address gets no task at all (``open_transfer`` raises).

    Returns the fields the route reports; the route owns the HTTP envelope.
    """
    if not archive_path:
        raise ApiError.malformed_request("Archive path cannot be empty")

    requested_archive = archive_path
    destination = extract_dir or get_default_suites_path(config)
    target_name = sanitize_suite_dir_name(
        target_dir_name, derive_suite_dir_name_from_archive(requested_archive)
    )

    if not is_config_host_local(config):
        raise ApiError.malformed_request(
            "Background extraction only supports local host mode"
        )

    suites_root = get_default_suites_path(config)
    try:
        resolved_archive = path_within_suite_root(
            requested_archive, suites_root, 'archive_path'
        )
        resolved_dir = path_within_suite_root(destination, suites_root, 'extract_dir')
    except ValueError as exc:
        raise ApiError.malformed_request(str(exc)) from None

    if not os.path.exists(resolved_archive):
        raise ApiError.not_found(f"Archive not found: {requested_archive}")
    if not is_complete_archive_file(resolved_archive):
        raise ApiError.malformed_request(
            f"Incomplete or unsupported archive: {requested_archive}"
        )

    task_id, generation = open_transfer(
        identity,
        kind="extract",
        archive_path=resolved_archive,
        extract_dir=resolved_dir,
        target_dir_name=target_name,
        extracted_count=0,
        total_count=0,
        message=f"Preparing extraction: {os.path.basename(requested_archive)}",
    )

    suite_tasks.schedule_suite_task(
        suite_tasks.run_suite_extract_task(
            task_id,
            resolved_archive,
            resolved_dir,
            target_name,
            generation=generation,
        )
    )
    return {
        "task_id": task_id,
        "archive_path": requested_archive,
        "target_dir_name": target_name,
    }


def open_transfer(identity, **fields: Any) -> tuple[str, int]:
    """Record one suite transfer, accepted only when the registry can address it.

    A row the shared registry cannot verify is never handed back as a running
    task: the caller would start side effects that no fence can govern, and
    the row would sit silently until a later recovery pass executed it. The
    rejection is committed instead — the untouched generation-1 row closes as
    terminal with its mirror receipt in the same transaction — so a delivery
    recovery after the outage cannot resume the refused transfer.
    """
    store = runtime.suite_task_store
    if store is None:
        raise RuntimeError("suite task store is not configured")
    if bound_task_registry() is None:
        raise ApiError.dependency_unavailable("套件传输注册表未接入，任务不能启动")
    task_id = str(uuid.uuid4())
    now = time.time()
    generation = int(store.create({
        "task_id": task_id,
        "owner_id": identity.owner_id,
        "actor_id": identity.actor_id,
        "status": "queued",
        "progress": 0,
        "created_at": now,
        "updated_at": now,
        **fields,
    }))
    if not store.holds(task_id, generation):
        if store.reject_created(task_id, error="套件传输未被共享注册表接受，任务未启动"):
            raise ApiError.dependency_unavailable("套件传输注册表暂不可用，任务未启动")
        # Rejection could not CAS: another lifecycle already took the row, so
        # this caller must not claim that nothing will run.
        raise ApiError.conflict("套件传输已被其他执行者接管，不能重复启动")
    return task_id, generation


def close_transfer(task_id: str, generation: int, status: str, **fields: Any) -> None:
    """Write one terminal-or-intermediate state for a fenced transfer task."""
    store = runtime.suite_task_store
    if store is None or not task_id:
        return
    store.update(task_id, expected_generation=generation, status=status, **fields)


def finish_transfer(task_id: str, generation: int, **fields: Any) -> bool:
    """Commit one publication before its backup is discarded."""
    store = runtime.suite_task_store
    if store is None or not task_id:
        return False
    updated = store.update(
        task_id,
        expected_generation=generation,
        status="completed",
        progress=100,
        **fields,
    )
    return bool(
        updated
        and updated.get("status") == "completed"
        and int(updated.get("execution_generation") or 0) == int(generation)
    )


async def publish_remote_stage(
    ssh,
    *,
    identity,
    suite_root: str,
    stage_parent: str,
    stage_path: str,
    prepare_command: str,
    command: str,
    timeout: int,
    task_fields: dict[str, Any],
    completion_message: str,
    failure_error: str,
    log_label: str,
) -> bool:
    """Stage remote content, run it, then publish it over the visible path.

    The transfer row is created before the stage exists, so a Controller exit
    during the swap is reconciled from the record instead of resumed locally.
    Every failure discards the stage and closes the row with ``failure_error``;
    the caller only chooses the response envelope for its own route.
    """
    task_id, generation = open_transfer(identity, **task_fields)

    prepared = await suite_remote_publish.ssh_exec(ssh, prepare_command, 20)
    if not prepared.ok:
        await suite_remote_publish.remove_remote_stage(ssh, suite_root, stage_parent)
        close_transfer(task_id, generation, "error", error=failure_error, retryable=False)
        return False

    staged_run = await suite_remote_publish.ssh_exec(ssh, command, timeout)
    if not staged_run.ok:
        # Remote tool output is untrusted and may expose internal paths: it goes
        # to the log, never back to the client.
        logger.error(
            "%s failed on worker: %s",
            log_label,
            (staged_run.stdout or staged_run.stderr or "").strip()[:2000],
        )
        await suite_remote_publish.remove_remote_stage(ssh, suite_root, stage_parent)
        close_transfer(task_id, generation, "error", error=failure_error, retryable=False)
        return False

    published = await suite_remote_publish.publish_remote_extract(
        ssh, suite_root, stage_parent, stage_path,
        commit=lambda: finish_transfer(task_id, generation, message=completion_message),
    )
    if not published:
        close_transfer(task_id, generation, "error", error=failure_error, retryable=False)
    return published
