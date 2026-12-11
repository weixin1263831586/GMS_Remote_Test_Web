from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import tempfile
import time
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from features.auth import (
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
    require_identity_context,
)
from features.devices import ssh_connection_failed_response
from foundation.archives import (
    derive_suite_dir_name_from_archive,
    is_complete_archive_file,
    sanitize_suite_dir_name,
    sanitize_suite_filename_from_url,
)
from foundation.artifact_commit import backup_path, pending_path
from foundation.error_model import ApiError, record_internal_error
from foundation.errors import handle_api_errors
from foundation.responses import error_response

from . import runtime
from .models import (
    TestSuiteAddLocalRequest,
    TestSuiteDownloadRequest,
    TestSuiteExtractRequest,
    TradefedListResultsRequest,
)
from .suite_archives import (
    extract_archive_local_with_progress as _extract_archive_local_with_progress,
)
from .suite_download_security import (
    curl_resolve_arguments as _curl_resolve_arguments,
)
from .suite_download_security import (
    resolve_suite_download_target as _resolve_suite_download_target,
)
from .suite_download_security import (
    validate_suite_download_url as _validate_suite_download_url,
)
from .suite_helpers import resolve_suite_reference
from .suite_tasks import (
    MAX_SUITE_ARCHIVE_BYTES,
)
from .suite_tasks import (
    cleanup_old_suite_tasks as _cleanup_old_suite_tasks,
)
from .suite_tasks import (
    publish_extracted_suite as _publish_extracted_suite,
)
from .suite_tasks import (
    reconcile_downloaded_archive as _reconcile_downloaded_archive,
)
from .suite_tasks import (
    restore_interrupted_extract as _restore_interrupted_extract,
)
from .suite_tasks import (
    run_suite_download_task as _run_suite_download_task,
)
from .suite_tasks import (
    run_suite_extract_task as _run_suite_extract_task,
)
from .suite_tasks import (
    schedule_suite_task as _schedule_suite_task,
)
from .suites import (
    get_default_suites_path,
    is_config_host_local,
)
from .tradefed_results import collect_tradefed_results


logger = logging.getLogger(__name__)
router = APIRouter()

# 下载/解压是日常操作，只需登录；添加本地路径修改主机配置，需要管理员提权。
# 套件下载/解压会占用磁盘/CPU/带宽且可写主机路径——Agent Token
# 一律拒绝（human-only）；agent 需要套件信息时走只读的 suites 列表接口。
_WRITE_AUTH = [Depends(require_human_principal_when_auth_required)]
_ADD_LOCAL_ELEVATION = [Depends(require_elevated_admin_when_auth_required)]


_REMOTE_STAGE_PREFIX = ".suite-stage-"


def _disposable_remote_stage(extract_dir: str, stage_parent: str) -> bool:
    """A remote stage may be removed only when this call generated it."""
    parent, name = os.path.split(stage_parent)
    token = name[len(_REMOTE_STAGE_PREFIX):] if name.startswith(_REMOTE_STAGE_PREFIX) else ""
    return (
        parent == extract_dir
        and len(token) == 16
        and all(char in "0123456789abcdef" for char in token)
    )


def _remote_stage_parent(extract_dir: str) -> str:
    return os.path.join(extract_dir, f"{_REMOTE_STAGE_PREFIX}{uuid.uuid4().hex[:16]}")


def _remote_extract_failure():
    return ApiError.upstream_failure(
        "套件压缩包解压失败（Worker 远端错误）", service="ssh",
    ).to_response()


async def _ssh_exec(ssh, command: str, timeout: int):
    return await asyncio.to_thread(
        runtime.ssh_manager.execute_command, ssh, command, timeout=timeout,
    )


async def _remove_remote_stage(ssh, extract_dir: str, stage_parent: str) -> None:
    if not _disposable_remote_stage(extract_dir, stage_parent):
        logger.error("refusing to remove a suite stage outside the extract root")
        return
    await _ssh_exec(ssh, f"rm -rf {shlex.quote(stage_parent)}", 60)


def _remote_extract_command(archive_path: str, staged: str) -> str | None:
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


def _remote_publish_paths(extract_dir: str, stage_parent: str, resolved_name: str):
    if not _disposable_remote_stage(extract_dir, stage_parent):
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


def _open_suite_transfer(identity, **fields) -> tuple[str, int]:
    """Record one suite transfer before its publication starts."""
    store = runtime.suite_task_store
    if store is None:
        raise RuntimeError("suite task store is not configured")
    task_id = str(uuid.uuid4())
    now = time.time()
    generation = store.create({
        "task_id": task_id,
        "owner_id": identity.owner_id,
        "actor_id": identity.actor_id,
        "status": "queued",
        "progress": 0,
        "created_at": now,
        "updated_at": now,
        **fields,
    })
    return task_id, int(generation)


def _close_suite_transfer(task_id: str, generation: int, status: str, **fields) -> None:
    store = runtime.suite_task_store
    if store is None or not task_id:
        return
    store.update(task_id, expected_generation=generation, status=status, **fields)


def _finish_suite_transfer(task_id: str, generation: int, **fields) -> bool:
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


def _ssh_sync(ssh, command: str, timeout: int):
    return runtime.ssh_manager.execute_command(ssh, command, timeout=timeout)


def _remote_path_exists(ssh, path: str) -> bool | None:
    probe = _ssh_sync(ssh, f"test -e {shlex.quote(path)}", 20)
    if probe.timed_out or not probe.remote_exit_confirmed or probe.code not in (0, 1):
        return None
    return probe.code == 0


def _reconcile_remote_suite_publication(ssh, root: str, stage_parent: str, name: str) -> str:
    """Roll back an uncommitted remote swap. Never removes the suite root.

    Returns ``restored`` when a sidecar was undone, ``cleared`` when only an
    unfinished stage was removed, and ``kept`` when the path was unsafe or
    both the new tree and the stage were still present.
    """
    paths = _remote_publish_paths(root, stage_parent, name)
    if paths is None:
        return "kept"
    staged, target, backup, pending = paths
    present = {
        label: _remote_path_exists(ssh, path)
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
        moved = _ssh_sync(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
        if not moved.ok:
            return "kept"
    if present["backup"]:
        restored = _ssh_sync(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
        if not restored.ok:
            return "kept"
    elif present["pending"]:
        removed = _ssh_sync(ssh, f"rmdir {shlex.quote(pending)}", 20)
        if not removed.ok:
            return "kept"
    if not _disposable_remote_stage(root, stage_parent):
        return "kept"
    removed_stage = _ssh_sync(ssh, f"rm -rf {shlex.quote(stage_parent)}", 60)
    if not removed_stage.ok:
        return "kept"
    return "restored" if sidecar else "cleared"


def _recover_ssh_suite_task(task: dict, generation: int) -> None:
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

    if not _disposable_remote_stage(root, stage_parent) or not name:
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
            outcome = _reconcile_remote_suite_publication(ssh, root, stage_parent, name)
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


async def _publish_remote_extract(ssh, extract_dir: str, stage_parent: str, resolved_name: str, *, commit) -> bool:
    """Swap a remote stage into the visible directory.

    ``commit`` records the publication before the backup is removed. A crash
    during the swap still has the backup. A crash while removing that backup
    leaves the committed task and the new artifact. A failed swap, or a
    rejected commit, moves the backup back and then removes the stage. If
    that restore fails, the stage stays: it holds the only remaining copy.
    """
    paths = _remote_publish_paths(extract_dir, stage_parent, resolved_name)
    if paths is None:
        return False
    staged, target, backup, pending = paths
    probe = await _ssh_exec(ssh, f"test -e {shlex.quote(target)}", 20)
    if probe.timed_out or not probe.remote_exit_confirmed or probe.code not in (0, 1):
        await _remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    previous = probe.code == 0
    if previous:
        moved = await _ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(backup)}", 60)
        if not moved.ok:
            await _remove_remote_stage(ssh, extract_dir, stage_parent)
            return False
    else:
        made = await _ssh_exec(ssh, f"mkdir -m 700 {shlex.quote(pending)}", 20)
        if not made.ok:
            await _remove_remote_stage(ssh, extract_dir, stage_parent)
            return False
    swapped = await _ssh_exec(ssh, f"mv {shlex.quote(staged)} {shlex.quote(target)}", 60)
    if not swapped.ok:
        if previous:
            restored = await _ssh_exec(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
            if not restored.ok:
                logger.error("remote suite restore failed; keeping stage %s", stage_parent)
                return False
        else:
            await _ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
        await _remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    if not commit():
        if previous:
            parked = await _ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
            if not parked.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
            restored = await _ssh_exec(ssh, f"mv {shlex.quote(backup)} {shlex.quote(target)}", 60)
            if not restored.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
        else:
            parked = await _ssh_exec(ssh, f"mv {shlex.quote(target)} {shlex.quote(staged)}", 60)
            if not parked.ok:
                logger.error("remote suite commit rollback failed; keeping stage %s", stage_parent)
                return False
            await _ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
        await _remove_remote_stage(ssh, extract_dir, stage_parent)
        return False
    if previous:
        await _ssh_exec(ssh, f"rm -rf {shlex.quote(backup)}", 60)
    else:
        await _ssh_exec(ssh, f"rmdir {shlex.quote(pending)}", 20)
    await _ssh_exec(ssh, f"rmdir {shlex.quote(stage_parent)}", 20)
    return True


def _path_within_suite_root(path: str, suite_root: str, label: str) -> str:
    root = os.path.realpath(os.path.expanduser(str(suite_root or '')))
    target = os.path.realpath(os.path.expanduser(str(path or '')))
    if not root or not target or os.path.commonpath([root, target]) != root:
        raise ValueError(f'{label} must stay inside suites_path')
    return target

@router.post("/api/test/suites/add-local", dependencies=_ADD_LOCAL_ELEVATION)
@handle_api_errors
async def add_local_test_suite(req: TestSuiteAddLocalRequest):
    """Add a local test suite path to config."""
    config = runtime.config_manager.load_config()
    if not req.path:
        return error_response("Path cannot be empty", 400)

    if is_config_host_local(config):
        if not os.path.exists(req.path):
            return error_response(f"Path not found: {req.path}", 404)
        if not os.path.isdir(req.path):
            return error_response(f"Not a directory: {req.path}", 400)
    else:
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ssh_connection_failed_response()
            check_cmd = (
                f"[ -d {shlex.quote(req.path)} ] "
                "&& echo exists || echo not_exists"
            )
            check_result = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh, check_cmd, timeout=10,
            )
            if check_result.stdout.strip() != "exists":
                return error_response(f"Path not found: {req.path}", 404)

    return JSONResponse(content={"success": True, "message": f"Added local path: {os.path.basename(req.path.rstrip('/'))}", "path": req.path})


@router.post(
    "/api/test/suites/result",
    dependencies=_ADD_LOCAL_ELEVATION,
)
async def list_tradefed_results(
    h: str | None = Query(None),
    help: bool = Query(False),
    req: TradefedListResultsRequest = Body(None),
    force_refresh: bool = Query(False),
):
    """Execute tradefed list results and return test results."""
    resp = runtime.generate_help_or_continue(help, "POST", "/api/test/suites/result")
    if resp:
        return resp

    if req is None:
        return error_response("Missing request body", 400)

    try:
        config = runtime.config_manager.load_config()
        suite_path = req.suite_path
        # Accept short suite names (e.g. android-cts-17_r1) by resolving them
        # against the suite inventory before path validation runs.
        try:
            suite, message = resolve_suite_reference(config, suite_path)
        except RuntimeError:
            suite, message = None, ""
        if suite:
            suite_path = str(suite.get("tools_path") or suite_path)
        elif message:
            return error_response(message, 404)
        tradefed_bin = req.tradefed_bin
        logger.info(f"Querying test suite results for {suite_path}")
        result = await collect_tradefed_results(
            config, suite_path, tradefed_bin, force_refresh=force_refresh,
        )
        if not result.get("success"):
            return error_response(
                result.get("error", "Failed to list Tradefed results"),
                status_code=int(result.get("status_code") or 500),
                raw_output=result.get("raw_output", ""),
            )
        return JSONResponse(content=result)
    except Exception as e:
        logger.exception("Error listing tradefed results: %s", e)
        return error_response("Internal server error", 500)


@router.post("/api/test/suites/download-url", dependencies=_WRITE_AUTH)
@handle_api_errors
async def download_test_suite_from_url(
    request: Request,
    req: TestSuiteDownloadRequest,
):
    """Download test suite from URL."""
    config = runtime.config_manager.load_config()
    if not req.url:
        return error_response("Download URL cannot be empty", 400)

    try:
        download_url = _validate_suite_download_url(req.url)
        resolved_target = await asyncio.to_thread(
            _resolve_suite_download_target,
            download_url,
        )
        download_url = resolved_target.url
    except ValueError as exc:
        return error_response(str(exc), 400)

    suites_root = get_default_suites_path(config)
    try:
        save_dir = _path_within_suite_root(
            req.save_dir or suites_root,
            suites_root,
            'save_dir',
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    filename = sanitize_suite_filename_from_url(download_url)
    archive_path = os.path.join(save_dir, filename)
    identity = require_identity_context(request, development_resolver=runtime.get_client_id_from_request)
    owner_id = identity.owner_id

    if is_config_host_local(config):
        # 本地主机才落盘：远端套件目录不该在 Controller 本机被创建
        # （历史行为曾把远端模式下的 save_dir 提前 mkdir 到本机）。
        os.makedirs(save_dir, exist_ok=True)
        existing_task = runtime.suite_task_store.find_active_download(archive_path)
        if existing_task:
            if existing_task.get("owner_id") != owner_id:
                return error_response(
                    "Another administrator is already downloading this archive",
                    409,
                )
            return JSONResponse(content={"success": True, "message": f"Download task exists: {filename}", "task_id": existing_task.get("task_id"), "archive_path": archive_path, "file_size": 0, "download_method": "local_async_existing"})

        if is_complete_archive_file(archive_path):
            file_size = os.path.getsize(archive_path)
            return JSONResponse(content={"success": True, "message": f"File already exists: {filename}", "archive_path": archive_path, "file_size": file_size, "download_method": "local_existing"})
        if os.path.exists(archive_path):
            return error_response(f"Incomplete or corrupt archive exists: {archive_path}", 409)

        task_id = str(uuid.uuid4())
        generation = runtime.suite_task_store.create({
            "task_id": task_id, "owner_id": owner_id, "actor_id": identity.actor_id, "kind": "download",
            "status": "queued", "progress": 0,
            "url": download_url, "filename": filename, "archive_path": archive_path,
            "downloaded_size": 0, "total_size": 0, "message": f"Preparing download: {filename}",
            "created_at": time.time(), "updated_at": time.time(),
        })
        _schedule_suite_task(
            _run_suite_download_task(task_id, download_url, archive_path, generation=generation)
        )
        return JSONResponse(content={"success": True, "message": f"Download started: {filename}", "task_id": task_id, "archive_path": archive_path, "file_size": 0, "download_method": "local_async"})
    else:
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ssh_connection_failed_response()
            if (
                not filename
                or filename in {".", ".."}
                or os.path.basename(filename) != filename
            ):
                return error_response("Suite archive name is not available", 400)
            # curl writes a stage file. The visible archive changes only after
            # curl exits 0, using the same backup swap as a remote extract.
            # The task row is the durable record of that stage: a controller
            # exit during the swap is reconciled from it, not resumed locally.
            stage_parent = _remote_stage_parent(save_dir)
            staged = os.path.join(stage_parent, filename)
            task_id, generation = _open_suite_transfer(
                identity,
                kind="download",
                transport="ssh",
                stage_dir=stage_parent,
                suite_root=save_dir,
                published_name=filename,
                url=download_url,
                filename=filename,
                archive_path=archive_path,
                message=f"Preparing download: {filename}",
            )
            mkdir_result = await _ssh_exec(ssh, f"mkdir -p {shlex.quote(stage_parent)}", 20)
            if not mkdir_result.ok:
                await _remove_remote_stage(ssh, save_dir, stage_parent)
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包下载失败（Worker 远端错误）",
                    retryable=False,
                )
                return ApiError.upstream_failure(
                    "套件压缩包下载失败（Worker 远端错误）", service="ssh"
                ).to_response()
            command_parts = [
                "curl",
                "--proto",
                "=http,https",
                # --fail：HTTP 4xx/5xx 以退出码 22 结束，错误页 body 不会
                # 被当成成功下载的归档；超时与本地任务保持一致。
                "--fail",
                "--max-redirs",
                "0",
                *_curl_resolve_arguments(resolved_target),
                "--max-filesize",
                str(MAX_SUITE_ARCHIVE_BYTES),
                "--connect-timeout",
                "30",
                "--max-time",
                "7200",
                "-o",
                staged,
                download_url,
            ]
            cmd = f"{shlex.join(command_parts)} 2>&1"
            # 统一 CommandResult 后属性访问消除位置错用——
            # 历史解包成 (output, exit_code, _) 曾把 stderr 当退出码，
            # curl 成功也被判 Download failed。
            # 同步 execute_command 最长阻塞 600s，放入线程池，
            # 否则整个 FastAPI 事件循环被冻结（loop_watchdog 只能检测、
            # 不能消除卡顿）。
            download_result = await _ssh_exec(ssh, cmd, 600)
            if not download_result.ok:
                # 远端 curl 的 stdout/stderr 属于不可信输出且可能含内网细节：
                # 全量进日志，客户端只收策划文案 + 502（远端基础设施失败）。
                detail = (
                    download_result.stdout or download_result.stderr or ""
                ).strip()
                logger.error(
                    "suite archive download failed on worker: %s", detail[:2000]
                )
                await _remove_remote_stage(ssh, save_dir, stage_parent)
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包下载失败（Worker 远端错误）",
                    retryable=False,
                )
                return ApiError.upstream_failure(
                    "套件压缩包下载失败（Worker 远端错误）", service="ssh"
                ).to_response()
            if not await _publish_remote_extract(
                ssh, save_dir, stage_parent, filename,
                commit=lambda: _finish_suite_transfer(
                    task_id, generation, message=f"Download complete: {filename}",
                ),
            ):
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包下载失败（Worker 远端错误）",
                    retryable=False,
                )
                return ApiError.upstream_failure(
                    "套件压缩包下载失败（Worker 远端错误）", service="ssh"
                ).to_response()
            size_cmd = (
                f"{shlex.join(['stat', '-c%s', archive_path])} 2>/dev/null || "
                f"{shlex.join(['stat', '-f%z', archive_path])} 2>/dev/null || echo 0"
            )
            size_result = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh, size_cmd, timeout=10,
            )
            file_size = int(size_result.stdout.strip())
            return JSONResponse(content={"success": True, "message": f"Download complete: {filename}", "archive_path": archive_path, "file_size": file_size, "download_method": "ssh"})


@router.get("/api/test/suites/download-status/{task_id}")
async def get_test_suite_download_status(request: Request, task_id: str):
    _cleanup_old_suite_tasks()
    task = runtime.suite_task_store.get(
        task_id,
        require_identity_context(request, development_resolver=runtime.get_client_id_from_request).owner_id,
    )
    if not task:
        return error_response("Download task not found", 404)
    return JSONResponse(content={"success": True, "task": task})


@router.get("/api/test/suites/archives")
async def list_test_suite_archives():
    config = runtime.config_manager.load_config()
    base_path = get_default_suites_path(config)
    archive_exts = (".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tar")

    if is_config_host_local(config):
        archives = []
        if os.path.isdir(base_path):
            for name in sorted(os.listdir(base_path), reverse=True):
                path = os.path.join(base_path, name)
                if os.path.isfile(path) and name.endswith(archive_exts):
                    stat = os.stat(path)
                    archives.append({"name": name, "path": path, "size": stat.st_size, "mtime": stat.st_mtime, "default_dir_name": derive_suite_dir_name_from_archive(path)})
        return JSONResponse(content={"success": True, "archives": archives, "base_path": base_path})

    async with runtime.ssh_manager.async_optional_connection(config) as ssh:
        if not ssh:
            return ssh_connection_failed_response()
        find_cmd = f"find {shlex.quote(base_path)} -maxdepth 1 -type f \\( -name '*.zip' -o -name '*.tar.gz' -o -name '*.tgz' -o -name '*.tar.bz2' -o -name '*.tar' \\) -printf '%T@\\t%s\\t%f\\t%p\\n' 2>/dev/null | sort -nr"
        find_result = await asyncio.to_thread(runtime.ssh_manager.execute_command, ssh, find_cmd, timeout=20)
        archives = []
        for line in find_result.stdout.splitlines():
            parts = line.split("\t", 3)
            if len(parts) == 4:
                mtime, size, name, path = parts
                archives.append({"name": name, "path": path, "size": int(float(size)) if size else 0, "mtime": float(mtime) if mtime else 0, "default_dir_name": derive_suite_dir_name_from_archive(path)})
        return JSONResponse(content={"success": True, "archives": archives, "base_path": base_path})


@router.post("/api/test/suites/extract-start", dependencies=_WRITE_AUTH)
@handle_api_errors
async def start_test_suite_extract(
    request: Request,
    req: TestSuiteExtractRequest,
):
    config = runtime.config_manager.load_config()
    if not req.archive_path:
        return error_response("Archive path cannot be empty", 400)

    extract_dir = req.extract_dir or get_default_suites_path(config)
    target_dir_name = sanitize_suite_dir_name(req.target_dir_name, derive_suite_dir_name_from_archive(req.archive_path))

    if not is_config_host_local(config):
        return error_response("Background extraction only supports local host mode", 400)

    suites_root = get_default_suites_path(config)
    try:
        archive_path = _path_within_suite_root(
            req.archive_path, suites_root, 'archive_path'
        )
        extract_dir = _path_within_suite_root(
            extract_dir, suites_root, 'extract_dir'
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    if not os.path.exists(archive_path):
        return error_response(f"Archive not found: {req.archive_path}", 404)
    if not is_complete_archive_file(archive_path):
        return error_response(f"Incomplete or unsupported archive: {req.archive_path}", 400)

    os.makedirs(extract_dir, exist_ok=True)
    task_id = str(uuid.uuid4())
    identity = require_identity_context(request, development_resolver=runtime.get_client_id_from_request)
    generation = runtime.suite_task_store.create({
        "task_id": task_id,
        "owner_id": identity.owner_id,
        "actor_id": identity.actor_id,
        "kind": "extract", "status": "queued", "progress": 0,
        "archive_path": archive_path, "extract_dir": extract_dir,
        "target_dir_name": target_dir_name, "extracted_count": 0, "total_count": 0,
        "message": f"Preparing extraction: {os.path.basename(req.archive_path)}",
        "created_at": time.time(), "updated_at": time.time(),
    })

    _schedule_suite_task(
        _run_suite_extract_task(
            task_id,
            archive_path,
            extract_dir,
            target_dir_name,
            generation=generation,
        )
    )
    return JSONResponse(content={"success": True, "task_id": task_id, "message": "Extraction started", "archive_path": req.archive_path, "target_dir_name": target_dir_name})


@router.get("/api/test/suites/extract-status/{task_id}")
async def get_test_suite_extract_status(request: Request, task_id: str):
    _cleanup_old_suite_tasks()
    task = runtime.suite_task_store.get(
        task_id,
        require_identity_context(request, development_resolver=runtime.get_client_id_from_request).owner_id,
    )
    if not task:
        return error_response("Extract task not found", 404)
    return JSONResponse(content={"success": True, "task": task})


def recover_suite_tasks() -> list[asyncio.Task]:
    """Resume safe local downloads and reconcile interrupted publications.

    A remote SSH transfer is not resumed. Its recorded stage is rolled back
    on the host and the task is marked interrupted. Local extraction is also
    not resumed: the recorded stage is restored, then the task is interrupted.
    """
    recovered: list[asyncio.Task] = []
    if runtime.suite_task_store is None:
        return recovered
    config = runtime.config_manager.load_config()
    suites_root = get_default_suites_path(config)
    for task in runtime.suite_task_store.list_active():
        task_id = str(task.get("task_id") or "")
        if not task_id:
            continue
        reclaimed = runtime.suite_task_store.reclaim(task_id)
        if reclaimed is None:
            continue
        generation = int(reclaimed["execution_generation"])
        if str(reclaimed.get("transport") or "") == "ssh":
            _recover_ssh_suite_task(reclaimed, generation)
            continue
        if task.get("kind") == "extract":
            outcome = _restore_interrupted_extract(
                str(reclaimed.get("stage_dir") or ""),
                str(reclaimed.get("extract_dir") or ""),
                str(reclaimed.get("target_dir_name") or ""),
            )
            if outcome == "restored":
                error = (
                    "Controller restarted during extraction. The unfinished "
                    "publication was rolled back; start extraction again."
                )
            elif outcome == "cleared":
                error = (
                    "Controller restarted during extraction. The unfinished "
                    "stage was discarded; start extraction again."
                )
            else:
                error = (
                    "Controller restarted during extraction. The partial target "
                    "was preserved; inspect it and start extraction again."
                )
            runtime.suite_task_store.update(
                task_id,
                expected_generation=generation,
                status="interrupted",
                error=error,
                retryable=True,
            )
            continue
        try:
            download_url = _validate_suite_download_url(str(task.get("url") or ""))
            archive_path = _path_within_suite_root(
                str(task.get("archive_path") or ""),
                suites_root,
                "archive_path",
            )
        except ValueError as exc:
            runtime.suite_task_store.update(
                task_id,
                expected_generation=generation,
                status="error",
                error=f"Download recovery rejected: {exc}",
                retryable=False,
            )
            continue
        rolled_back = _reconcile_downloaded_archive(archive_path)
        if not rolled_back and is_complete_archive_file(archive_path):
            runtime.suite_task_store.update(
                task_id,
                expected_generation=generation,
                status="completed",
                progress=100,
                downloaded_size=os.path.getsize(archive_path),
                message=f"Download complete: {os.path.basename(archive_path)}",
            )
            continue
        runtime.suite_task_store.update(
            task_id,
            expected_generation=generation,
            status="recovering",
            message=f"Resuming download: {os.path.basename(archive_path)}",
        )
        recovered.append(
            _schedule_suite_task(
                _run_suite_download_task(
                    task_id, download_url, archive_path, generation=generation,
                )
            )
        )
    return recovered


@router.post("/api/test/suites/extract", dependencies=_WRITE_AUTH)
@handle_api_errors
async def extract_test_suite_archive(request: Request, req: TestSuiteExtractRequest):
    """Extract test suite archive."""
    config = runtime.config_manager.load_config()
    if not req.archive_path:
        return error_response("Archive path cannot be empty", 400)

    extract_dir = req.extract_dir or get_default_suites_path(config)
    target_dir_name = sanitize_suite_dir_name(req.target_dir_name, derive_suite_dir_name_from_archive(req.archive_path)) if req.target_dir_name else ""

    suites_root = get_default_suites_path(config)
    try:
        archive_path = _path_within_suite_root(
            req.archive_path, suites_root, 'archive_path'
        )
        extract_dir = _path_within_suite_root(
            extract_dir, suites_root, 'extract_dir'
        )
    except ValueError as exc:
        return error_response(str(exc), 400)

    if is_config_host_local(config) and not os.path.exists(archive_path):
        return error_response(f"Archive not found: {req.archive_path}", 404)

    if is_config_host_local(config):
        task_id = ""
        generation = 0
        try:
            os.makedirs(extract_dir, exist_ok=True)
            # Named and omitted directories share one publication. A failed
            # extract stays in the stage, so the visible tree is unchanged.
            # The stage path is on the task before the swap, so a controller
            # exit can roll that swap back instead of keeping the new tree.
            resolved_name = target_dir_name or sanitize_suite_dir_name(
                "", derive_suite_dir_name_from_archive(archive_path),
            )
            if (
                not resolved_name
                or resolved_name in {".", ".."}
                or os.path.basename(resolved_name) != resolved_name
            ):
                return error_response("Suite extract directory is not available", 400)
            identity = require_identity_context(
                request, development_resolver=runtime.get_client_id_from_request,
            )
            task_id, generation = _open_suite_transfer(
                identity,
                kind="extract",
                archive_path=archive_path,
                extract_dir=extract_dir,
                target_dir_name=resolved_name,
                message=f"Preparing extraction: {os.path.basename(archive_path)}",
            )
            staged_parent = tempfile.mkdtemp(prefix=".suite-stage-", dir=extract_dir)
            try:
                recorded = runtime.suite_task_store.update(
                    task_id,
                    expected_generation=generation,
                    status="extracting",
                    progress=0,
                    stage_dir=staged_parent,
                    target_dir_name=resolved_name,
                )
                if not recorded or recorded.get("stage_dir") != staged_parent:
                    _close_suite_transfer(
                        task_id, generation, "error",
                        error="Suite extract stage was not recorded",
                        retryable=False,
                    )
                    return error_response("Archive extraction failed", 500)
                result = await asyncio.to_thread(
                    _extract_archive_local_with_progress,
                    archive_path, staged_parent, resolved_name,
                )
                target = os.path.join(extract_dir, resolved_name)
                published = _publish_extracted_suite(
                    task_id,
                    os.path.join(staged_parent, resolved_name),
                    target,
                    generation=generation,
                    result=result,
                )
                if not published:
                    _close_suite_transfer(
                        task_id, generation, "error",
                        error="Suite extract publication was not committed",
                        retryable=False,
                    )
                    return error_response("Archive extraction failed", 500)
                result = {**result, "extracted_path": target}
            finally:
                shutil.rmtree(staged_parent, ignore_errors=True)
            return JSONResponse(content={"success": True, **result})
        except HTTPException:
            raise
        except Exception:
            _close_suite_transfer(
                task_id, generation, "error",
                error="Archive extraction failed",
                retryable=False,
            )
            message = record_internal_error(logger, "解压归档", "Archive extraction failed")
            return error_response(message, 500)
    else:
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ssh_connection_failed_response()
            # Members land in a generated stage. The visible directory changes
            # only after the extractor exits 0. The task records that stage
            # before the swap. A failed extract deletes that stage only.
            resolved_name = target_dir_name or sanitize_suite_dir_name(
                "", derive_suite_dir_name_from_archive(archive_path),
            )
            if (
                not resolved_name
                or resolved_name in {".", ".."}
                or os.path.basename(resolved_name) != resolved_name
            ):
                return error_response("Suite extract directory is not available", 400)
            stage_parent = _remote_stage_parent(extract_dir)
            staged = os.path.join(stage_parent, resolved_name)
            # 远端无法做内容嗅探，按扩展名选择对应的系统解压工具；
            # 不再对一切后缀统一 `tar -xf`（tar 恰好也能解开改名文件，
            # 会让伪装扩展名的载荷绕过本地策略的分派预期）。
            command = _remote_extract_command(archive_path, staged)
            if command is None:
                return error_response(
                    f"不支持的压缩包格式: {os.path.basename(archive_path)}", 400
                )
            identity = require_identity_context(
                request, development_resolver=runtime.get_client_id_from_request,
            )
            task_id, generation = _open_suite_transfer(
                identity,
                kind="extract",
                transport="ssh",
                stage_dir=stage_parent,
                suite_root=extract_dir,
                published_name=resolved_name,
                archive_path=archive_path,
                extract_dir=extract_dir,
                target_dir_name=resolved_name,
                message=f"Preparing extraction: {os.path.basename(archive_path)}",
            )
            mkdir_result = await _ssh_exec(ssh, f"mkdir -p {shlex.quote(staged)}", 20)
            if not mkdir_result.ok:
                await _remove_remote_stage(ssh, extract_dir, stage_parent)
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包解压失败（Worker 远端错误）",
                    retryable=False,
                )
                return _remote_extract_failure()
            extract_result = await _ssh_exec(ssh, command, 300)
            if not extract_result.ok:
                # 解压器输出不可信且可能暴露远端目录结构：进日志，不回显。
                logger.error(
                    "suite archive extraction failed on worker: %s",
                    (extract_result.stdout or "").strip()[:2000],
                )
                await _remove_remote_stage(ssh, extract_dir, stage_parent)
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包解压失败（Worker 远端错误）",
                    retryable=False,
                )
                return _remote_extract_failure()
            if not await _publish_remote_extract(
                ssh, extract_dir, stage_parent, resolved_name,
                commit=lambda: _finish_suite_transfer(
                    task_id, generation, message=f"Extraction complete: {resolved_name}",
                ),
            ):
                _close_suite_transfer(
                    task_id, generation, "error",
                    error="套件压缩包解压失败（Worker 远端错误）",
                    retryable=False,
                )
                return _remote_extract_failure()
            extracted_path = os.path.join(extract_dir, resolved_name)
            return JSONResponse(content={
                "success": True,
                "message": f"Extraction complete: {resolved_name}",
                "extracted_path": extracted_path,
                "extract_method": "ssh",
            })
