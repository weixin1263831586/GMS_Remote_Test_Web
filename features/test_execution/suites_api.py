from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import posixpath
import re
import shlex
import shutil
import threading
import urllib.parse
import uuid
from pathlib import PurePosixPath
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from features.auth import (
    CurrentUser,
    require_identity_context,
    require_permission_when_auth_required,
)
from features.devices import ssh_connection_failed_response
from foundation.config.runtime_env import env_get
from foundation.ssh_runtime.connection import acquire_ssh_async, open_bulk_sftp_channel, sftp_session
from foundation.storage.cache import TTLCache
from foundation.task_runtime.tasks import run_owned_thread
from foundation.web.error_model import ApiError
from foundation.web.errors import TaskCapacityError, handle_api_errors
from foundation.web.responses import ApiResponse

from . import runtime
from .models import SuiteApkAnalyzeRequest, SuiteDiagnosisTargetRequest
from .suite_helpers import (
    get_available_test_suites,
    resolve_suite_diagnosis_target,
)
from .suite_local_files import (
    list_suite_files_local,
    local_suite_directory_response,
    local_suite_file_info,
    local_suite_file_response,
    run_folder_suffix,
    search_suite_files_local,
)
from .suite_modules import _pick_suite_module_artifact, search_latest_suite_modules
from .suites import get_default_suites_path, is_config_host_local


_SUITE_SCRIPT_PREAMBLE = r"""
import json, os, sys
root = os.path.realpath(sys.argv[1])
target = os.path.realpath(sys.argv[2])
def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
if target != root and not target.startswith(root + os.sep):
    emit({"success": False, "error": "Illegal path"})
    sys.exit(0)
"""

SUITE_FILE_LIST_SCRIPT = _SUITE_SCRIPT_PREAMBLE + r"""
if not os.path.isdir(target):
    emit({"success": False, "error": "Directory not found"})
    sys.exit(0)
items = []
for name in sorted(os.listdir(target), key=lambda n: n.lower()):
    full_path = os.path.join(target, name)
    try:
        real_path = os.path.realpath(full_path)
        if real_path != root and not real_path.startswith(root + os.sep):
            continue
        st = os.stat(full_path)
        is_dir = os.path.isdir(full_path)
        rel = os.path.relpath(full_path, root)
        items.append({"name": name, "path": "" if rel == "." else rel, "type": "directory" if is_dir else "file", "size": 0 if is_dir else st.st_size, "modified": int(st.st_mtime), "is_apk": (not is_dir) and name.lower().endswith(".apk"), "is_jar": (not is_dir) and name.lower().endswith(".jar")})
    except OSError:
        continue
items.sort(key=lambda item: (item["type"] != "directory", item["name"].lower()))
emit({"success": True, "path": "" if target == root else os.path.relpath(target, root), "root": root, "items": items})
"""

SUITE_FILE_INFO_SCRIPT = _SUITE_SCRIPT_PREAMBLE + r"""
if not os.path.isfile(target):
    emit({"success": False, "error": "File not found"})
    sys.exit(0)
st = os.stat(target)
name_lower = target.lower()
emit({"success": True, "real_path": target, "name": os.path.basename(target), "size": st.st_size, "modified": int(st.st_mtime), "is_apk": name_lower.endswith(".apk"), "is_jar": name_lower.endswith(".jar")})
"""

# 把一个目录打包成远程临时 zip，返回 zip 路径与文件夹名。供「下载文件夹」用：
# 浏览器无法在一次响应里下载保持目录结构的多个文件，统一打包成 zip 流式回传，
# 解压后顶层即为被下载的文件夹名。
_ZIP_OPERATION_HELPERS = r"""
import contextlib, fcntl, re, shutil, signal, stat, tempfile, time
base = os.environ.get("GMS_SUITE_DOWNLOAD_DIR") or os.path.join(tempfile.gettempdir(), "gms-suite-downloads-" + str(os.getuid()))
os.makedirs(base, mode=0o700, exist_ok=True)
base_stat = os.lstat(base)
if not stat.S_ISDIR(base_stat.st_mode) or base_stat.st_uid != os.getuid():
    raise RuntimeError("Unsafe archive temporary directory")
os.chmod(base, 0o700)
operation = sys.argv[3]
if not re.fullmatch(r"[0-9a-f]{32}", operation):
    raise ValueError("Invalid archive operation")
work = os.path.join(base, operation)

def lock_file(directory):
    return os.fdopen(os.open(os.path.join(directory, "owner.lock"),
                            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a+b")

def reap_stale(age):
    cutoff = time.time() - age
    for entry in os.scandir(base):
        if not re.fullmatch(r"[0-9a-f]{32}", entry.name) or not entry.is_dir(follow_symlinks=False):
            continue
        if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
            continue
        try:
            with lock_file(entry.path) as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(entry.path)
        except (OSError, BlockingIOError):
            pass

def cancel_operation():
    os.makedirs(work, mode=0o700, exist_ok=True)
    with open(os.path.join(work, "cancelled"), "w"):
        pass
    with lock_file(work) as owner:
        pidfd = None
        try:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A pidfd binds cancellation to this process, avoiding PID
                # reuse. Older kernels rely on the script's own alarm and
                # cancellation marker instead of signalling an ambiguous PID.
                try:
                    with open(os.path.join(work, "pid.json")) as metadata:
                        info = json.load(metadata)
                    pidfd = os.pidfd_open(info["pid"])
                    with open("/proc/" + str(info["pid"]) + "/stat") as proc:
                        start = proc.read().rsplit(")", 1)[1].split()[19]
                    if start != info["start"]:
                        os.close(pidfd)
                        pidfd = None
                    else:
                        signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                except (OSError, AttributeError, ValueError, KeyError):
                    if pidfd is not None:
                        os.close(pidfd)
                        pidfd = None
                deadline = time.monotonic() + 5
                killed = False
                while True:
                    try:
                        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            if pidfd is not None and not killed:
                                with contextlib.suppress(OSError):
                                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                                killed = True
                                deadline = time.monotonic() + 1
                            else:
                                return False
                        time.sleep(0.05)
            # Keep an early cancellation tombstone until stale collection if
            # the SSH command has not started yet. A delayed command sees it.
            if os.path.isfile(os.path.join(work, "pid.json")):
                shutil.rmtree(work, ignore_errors=True)
            return True
        finally:
            if pidfd is not None:
                os.close(pidfd)
"""

SUITE_DIR_CLEANUP_SCRIPT = "import json, os, sys\n" + _ZIP_OPERATION_HELPERS + r"""
try:
    success = cancel_operation()
except FileNotFoundError:
    success = True
sys.stdout.write(json.dumps({"success": success}))
"""

SUITE_DIR_ZIP_SCRIPT = _SUITE_SCRIPT_PREAMBLE + _ZIP_OPERATION_HELPERS + r"""
import zipfile
if not os.path.isdir(target):
    emit({"success": False, "error": "Directory not found"})
    sys.exit(0)
max_bytes, max_files, min_free, stale_age, timeout = map(int, sys.argv[4:9])
reap_stale(stale_age)
os.makedirs(work, mode=0o700, exist_ok=True)
owner = lock_file(work)
fcntl.flock(owner, fcntl.LOCK_EX)
with open("/proc/self/stat") as proc:
    start = proc.read().rsplit(")", 1)[1].split()[19]
with open(os.path.join(work, "pid.json"), "w") as metadata:
    json.dump({"pid": os.getpid(), "start": start}, metadata)
zip_path = os.path.join(work, "archive.zip")
completed = False

class LimitExceeded(Exception):
    pass

class DiskUnavailable(Exception):
    pass

def abort(_signal, _frame):
    raise TimeoutError("Remote archive operation interrupted or timed out")

def check_cancelled():
    if os.path.exists(os.path.join(work, "cancelled")):
        raise TimeoutError("Remote archive operation cancelled")

def ensure_disk(extra=0):
    if shutil.disk_usage(base).free < min_free + extra:
        raise DiskUnavailable("Insufficient temporary disk space for directory archive")

def files_inside():
    for current, dirs, files in os.walk(target):
        dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(current, name))]
        for name in files:
            check_cancelled()
            full_path = os.path.join(current, name)
            real_full = os.path.realpath(full_path)
            if real_full != root and not real_full.startswith(root + os.sep):
                continue
            if os.path.isfile(real_full):
                yield full_path, os.path.relpath(full_path, target)

signal.signal(signal.SIGALRM, abort)
signal.signal(signal.SIGTERM, abort)
signal.signal(signal.SIGHUP, abort)
signal.alarm(max(1, timeout))
try:
    count = total = 0
    for full_path, arc in files_inside():
        count += 1
        total += os.path.getsize(full_path)
        if count > max_files or total > max_bytes:
            raise LimitExceeded("Directory exceeds archive file-count or byte limit")
    ensure_disk()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        count = total = central_size = 0
        for full_path, arc in files_inside():
            count += 1
            if count > max_files:
                raise LimitExceeded("Directory exceeds archive file-count limit")
            entry = zipfile.ZipInfo.from_file(full_path, arc)
            entry.compress_type = zipfile.ZIP_DEFLATED
            central_size += 100 + len(arc.encode("utf-8"))
            with open(full_path, "rb") as source, zipf.open(entry, "w", force_zip64=True) as dest:
                while True:
                    check_cancelled()
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise LimitExceeded("Directory exceeds archive byte limit")
                    ensure_disk(len(chunk))
                    dest.write(chunk)
                    if zipf.fp.tell() > max_bytes:
                        raise LimitExceeded("Archive exceeds output byte limit")
            ensure_disk(central_size)
    st = os.stat(zip_path)
    if st.st_size > max_bytes:
        raise LimitExceeded("Archive exceeds output byte limit")
    emit({"success": True, "zip_path": zip_path, "name": os.path.basename(target), "size": st.st_size})
    completed = True
except Exception as e:
    code = ("DEPENDENCY_TIMEOUT" if isinstance(e, TimeoutError) else
            "INVALID_SEMANTICS" if isinstance(e, LimitExceeded) else
            "DEPENDENCY_UNAVAILABLE" if isinstance(e, DiskUnavailable) else "UPSTREAM_FAILURE")
    emit({"success": False, "error": str(e), "code": code})
finally:
    signal.alarm(0)
    if not completed:
        shutil.rmtree(work, ignore_errors=True)
    owner.close()
"""

SUITE_FILE_SEARCH_SCRIPT = _SUITE_SCRIPT_PREAMBLE + r"""
query = sys.argv[3].lower()
limit = int(sys.argv[4])
if not os.path.isdir(target):
    emit({"success": False, "error": "Directory not found"})
    sys.exit(0)
items = []
for current, dirs, files in os.walk(target):
    safe_dirs = []
    for d in dirs:
        if d.startswith('.'):
            continue
        candidate = os.path.join(current, d)
        try:
            if os.path.commonpath([root, os.path.realpath(candidate)]) == root:
                safe_dirs.append(d)
        except ValueError:
            continue
    dirs[:] = safe_dirs
    for name in sorted(dirs, key=str.lower):
        if query and query not in name.lower():
            continue
        full_path = os.path.join(current, name)
        try:
            modified = int(os.path.getmtime(full_path))
        except OSError:
            continue
        rel = os.path.relpath(full_path, root)
        items.append({"name": name, "path": "" if rel == "." else rel, "type": "directory", "size": 0, "modified": modified})
        if len(items) >= limit:
            emit({"success": True, "items": items})
            sys.exit(0)
    for name in sorted(files, key=str.lower):
        if query and query not in name.lower():
            continue
        full_path = os.path.join(current, name)
        try:
            st = os.stat(full_path)
        except OSError:
            continue
        rel = os.path.relpath(full_path, root)
        lower = name.lower()
        items.append({"name": name, "path": rel, "type": "file", "size": st.st_size, "modified": int(st.st_mtime), "is_apk": lower.endswith(".apk"), "is_jar": lower.endswith(".jar")})
        if len(items) >= limit:
            emit({"success": True, "items": items})
            sys.exit(0)
emit({"success": True, "items": items})
"""


logger = logging.getLogger(__name__)
router = APIRouter()

_SUITES_CACHE = TTLCache[tuple, dict[str, Any]](300, max_entries=128)


# ==================== List Suites ====================

@router.get("/api/test/suites")
@handle_api_errors
async def list_suites(base_path: str = None, force_refresh: bool = Query(False)):
    """List all available test suites."""
    config = runtime.config_manager.load_config()
    base_path = base_path or config.get("suites_path") or get_default_suites_path(config)

    source = "local" if is_config_host_local(config) else "ssh"
    source_key = ("local",) if source == "local" else runtime.ssh_manager.connection_cache_key(config)

    async def load():
        suites = await asyncio.to_thread(get_available_test_suites, config, base_path)
        return {
            "success": True, "suites": suites, "count": len(suites),
            "base_path": base_path, "source": source, "cached": False,
        }

    try:
        if source_key is None:
            payload = await load()
        else:
            payload = await _SUITES_CACHE.get_or_load_async(
                (source_key, base_path), load, refresh=force_refresh,
                on_hit=lambda cached: {**cached, "cached": True},
            )
    except RuntimeError as exc:
        if "SSH connection failed" in str(exc):
            logger.warning("[TestSuites] SSH unavailable while listing suites: %s", exc)
            return JSONResponse(content={
                "success": False,
                "suites": [],
                "count": 0,
                "base_path": base_path,
                "source": "ssh",
                "error": "SSH connection failed",
                "warning": "测试套件主机 SSH 连接失败，请检查主机、账号、密码或密钥配置。",
                "cached": False,
            })
        raise
    return JSONResponse(content=payload)


@router.get("/api/test/suites/modules")
@handle_api_errors
async def search_suite_modules(
    query: str = Query(..., description="模块关键词，例如 Camera"),
    suite_types: str = Query("cts,vts,gts,sts", description="逗号分隔套件类型，例如 cts,vts,gts,sts"),
    per_suite_limit: int = Query(30, ge=1, le=200),
):
    """Search latest CTS/VTS/GTS/STS testcases for modules matching a keyword."""
    config = runtime.config_manager.load_config()
    types = [item.strip() for item in suite_types.split(",") if item.strip()]
    payload = await asyncio.to_thread(
        search_latest_suite_modules,
        config,
        query,
        types,
        per_suite_limit,
    )
    return ApiResponse.success(payload)


@router.post("/api/test/suites/diagnose-target")
@handle_api_errors
async def diagnose_suite_target(
    req: SuiteDiagnosisTargetRequest,
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("reports.read")
    ),
):
    """Locate the most likely suite artifact and source path for a report failure."""
    try:
        target = await asyncio.to_thread(
            resolve_suite_diagnosis_target,
            runtime.config_manager.load_config(),
            test_type=req.test_type, suite_version=req.suite_version,
            module=req.module, test_name=req.test_name,
            class_names=req.class_names, suite_path=req.suite_path,
        )
        return ApiResponse.success(target)
    except Exception as e:
        logger.error("[TestSuites] Diagnosis target failed: %s", e, exc_info=True)
        # 不回显 str(e):异常文本可能含路径/命令,详见 foundation/web/errors.py。
        return ApiError.internal("Internal server error").to_response()


def _normalize_suite_relative_path(path: str | None) -> str:
    rel_path = (path or "").replace("\\", "/").strip().strip("/")
    if not rel_path:
        return ""
    parts = [part for part in rel_path.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise ValueError("Illegal path")
    return "/".join(parts)


def _get_suite_root_from_path(suite_path: str, config: dict[str, Any]) -> str:
    raw_path = (suite_path or "").replace("\\", "/").strip().rstrip("/")
    if not raw_path or not raw_path.startswith("/") or ".." in raw_path.split("/"):
        raise ValueError("Invalid test suite path")
    raw_path = posixpath.normpath(raw_path)
    suite_root = raw_path[:-len("/tools")] if raw_path.endswith("/tools") else raw_path
    suite_root = suite_root.rstrip("/")
    if not suite_root:
        raise ValueError("Invalid test suite path")
    base_path = (config.get("suites_path") or "").replace("\\", "/").strip().rstrip("/")
    if not base_path.startswith("/"):
        # fail-closed：套件根未配置时不得放行任意绝对路径（与
        # reports/analysis_api._resolve_suite_log_dir 同一策略）。
        raise ValueError("测试套件根目录未配置，无法访问套件路径")
    base_path = posixpath.normpath(base_path).rstrip("/") or "/"
    if not (suite_root == base_path or suite_root.startswith(base_path + "/")):
        raise ValueError("Test suite not in configured suites directory")
    return suite_root


def _build_suite_remote_path(suite_path: str, path: str | None, config: dict[str, Any]) -> tuple:
    suite_root = _get_suite_root_from_path(suite_path, config)
    rel_path = _normalize_suite_relative_path(path)
    remote_path = suite_root if not rel_path else f"{suite_root}/{rel_path}"
    return suite_root, rel_path, remote_path


def _run_suite_file_script(
    ssh, script: str, suite_root: str, remote_path: str, timeout: int = 20,
    *, extra_args: tuple[str, ...] = (), ssh_manager=None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    argv = ["python3", "-c", script, suite_root, remote_path, *extra_args]
    if env:
        # Only Controller-chosen scratch locations travel this way; the values
        # are shlex-quoted with the rest of the command so no shell parsing
        # applies to them.
        argv = ["env", *(f"{key}={value}" for key, value in sorted(env.items())), *argv]
    cmd = shlex.join(argv)
    manager = runtime.ssh_manager if ssh_manager is None else ssh_manager
    result = manager.execute_command(ssh, cmd, timeout=timeout)
    if not result.ok:
        message = (
            result.stderr.strip() or result.stdout.strip()
            or "Remote file operation failed"
        )
        if result.timed_out:
            raise TimeoutError(message)
        raise RuntimeError(message)
    try:
        return json.loads(result.stdout.strip())
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"Remote file response parse failed: {e}"
        ) from e


def suite_dir_zip_timeout() -> int:
    """远端结果目录打包超时（秒）。

    Tradefed 结果目录可达数 GB，远端 zipfile 压缩耗时远超普通 stat/list
    脚本；默认 600s，可用 GMS_SUITE_ZIP_TIMEOUT_SECONDS 按主机磁盘速度调整。
    """
    try:
        return max(60, int(env_get("GMS_SUITE_ZIP_TIMEOUT_SECONDS", "600")))
    except ValueError:
        return 600


def _zip_setting(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


class _SuiteStreamingResponse(StreamingResponse):
    """Close remote resources even before iteration or after disconnect."""

    def __init__(self, *args, cleanup, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self.cleanup)




# ==================== Suite File Browsing ====================

@router.get("/api/test/suites/files")
@handle_api_errors
async def list_suite_files(suite_path: str = Query(...), path: str = Query("")):
    """Browse test suite directory files."""
    config = runtime.config_manager.load_config()
    try:
        suite_root, rel_path, remote_path = _build_suite_remote_path(suite_path, path, config)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    if is_config_host_local(config):
        payload = await asyncio.to_thread(
            list_suite_files_local, suite_root, remote_path
        )
        if not payload.get("success"):
            return ApiResponse.error(payload.get("error", "Directory read failed"), status_code=400)
        return ApiResponse.success({"suite_path": suite_path, "suite_root": suite_root, "path": payload.get("path", rel_path), "items": payload.get("items", [])})

    async with runtime.ssh_manager.async_optional_connection(config) as ssh:
        if not ssh:
            return ssh_connection_failed_response()

        # 同步 SSH 脚本（默认 20s 超时）必须在 worker 线程执行，
        # 否则慢主机会阻塞事件循环、拖垮同进程其他请求。
        payload = await run_in_threadpool(
            _run_suite_file_script, ssh, SUITE_FILE_LIST_SCRIPT, suite_root, remote_path
        )
        if not payload.get("success"):
            return ApiResponse.error(payload.get("error", "Directory read failed"), status_code=400)
        return ApiResponse.success({"suite_path": suite_path, "suite_root": suite_root, "path": payload.get("path", rel_path), "items": payload.get("items", [])})


@router.get("/api/test/suites/search")
@handle_api_errors
async def search_suite_files(
    suite_path: str = Query(...),
    query: str = Query(..., min_length=1),
    limit: int = Query(30, ge=1, le=200),
):
    """Search files/directories by name inside a test suite."""
    config = runtime.config_manager.load_config()
    try:
        suite_root, _, _ = _build_suite_remote_path(suite_path, "", config)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    trimmed_query = query.strip()
    if not trimmed_query:
        return ApiResponse.error("Search query cannot be empty", status_code=400)

    if await asyncio.to_thread(os.path.isdir, suite_root):
        items = await asyncio.to_thread(search_suite_files_local, suite_root, trimmed_query, limit)
        return ApiResponse.success({"suite_path": suite_path, "suite_root": suite_root, "query": query, "items": items, "count": len(items)})

    async with runtime.ssh_manager.async_optional_connection(config) as ssh:
        if not ssh:
            return ssh_connection_failed_response()

        script = f"{SUITE_FILE_SEARCH_SCRIPT}"
        cmd = (
            f"python3 -c {shlex.quote(script)} {shlex.quote(suite_root)} {shlex.quote(suite_root)} "
            f"{shlex.quote(trimmed_query.lower())} {shlex.quote(str(limit))}"
        )
        search_result = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh, cmd, timeout=60
        )
        if not search_result.ok:
            raise RuntimeError(
                search_result.stderr.strip() or search_result.stdout.strip()
                or "Remote search failed"
            )
        try:
            payload = json.loads(search_result.stdout.strip() or "{}")
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Remote search response parse failed: {e}") from e
        if not payload.get("success"):
            return ApiResponse.error(payload.get("error", "Search failed"), status_code=400)
        items = payload.get("items") or []
        return ApiResponse.success({"suite_path": suite_path, "suite_root": suite_root, "query": query, "items": items, "count": len(items)})


@router.get("/api/test/suites/download")
@handle_api_errors
async def download_suite_file(suite_path: str = Query(...), path: str = Query(...), inline: bool = Query(False)):
    """Download a specified file from test suite directory.

    inline=True 时返回 Content-Disposition: inline，让浏览器内联显示（用于双击
    预览 HTML 报告等），而非强制下载。
    """
    config = runtime.config_manager.load_config()
    try:
        suite_root, _, remote_path = _build_suite_remote_path(suite_path, path, config)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    if is_config_host_local(config):
        try:
            return await asyncio.to_thread(
                local_suite_file_response, suite_root, remote_path, inline
            )
        except (ValueError, FileNotFoundError) as exc:
            status = 400 if isinstance(exc, ValueError) else 404
            return ApiResponse.error(str(exc), status_code=status)

    # 远程分支：连接获取、info 脚本（同步 SSH，默认 20s 超时）和 SFTP 打开
    # 全部放入 worker 线程执行——慢主机会阻塞事件循环，拖垮同进程其他请求。
    # 下载流改用 _SuiteStreamingResponse：客户端中途断开/迭代异常时由
    # shield 清理路径归还连接，与目录下载（download_suite_directory）同一套
    # 资源保护机制。
    manager = runtime.ssh_manager
    ssh = None
    sftp = remote_file = None
    info: dict[str, Any] = {}
    closed = False
    preparing = False
    cleanup_lock = threading.Lock()

    def cleanup():
        nonlocal closed
        with cleanup_lock:
            if closed:
                return
            closed = True
            if preparing:
                return
        if remote_file is not None:
            with contextlib.suppress(Exception):
                remote_file.close()
        if sftp is not None:
            with contextlib.suppress(Exception):
                sftp.close()
        if ssh is not None:
            manager.return_connection(ssh)

    def prepare():
        nonlocal ssh, sftp, remote_file, info, preparing
        acquired_ssh = manager.get_connection(config)
        if not acquired_ssh:
            raise RuntimeError("SSH connection failed")
        with cleanup_lock:
            if closed:
                manager.return_connection(acquired_ssh)
                raise TimeoutError("File download cancelled")
            ssh = acquired_ssh
            preparing = True
        try:
            info = _run_suite_file_script(
                ssh, SUITE_FILE_INFO_SCRIPT, suite_root, remote_path,
                ssh_manager=manager,
            )
        except BaseException:
            with cleanup_lock:
                preparing = False
                cancelled = closed
            if cancelled:
                manager.return_connection(ssh)
            raise
        if not info.get("success"):
            with cleanup_lock:
                preparing = False
            raise FileNotFoundError(info.get("error", "File not found"))
        # Cancellation may return the SSH connection while the synchronous
        # info command is still unwinding. Publish SFTP resources under the
        # same lock as cleanup so they can never be opened after that return.
        with cleanup_lock:
            preparing = False
            if closed:
                cancelled = True
            else:
                cancelled = False
                sftp = open_bulk_sftp_channel(ssh)
                remote_file = sftp.open(info["real_path"], "rb")
        if cancelled:
            manager.return_connection(ssh)
            raise TimeoutError("File download cancelled")

    try:
        await run_in_threadpool(prepare)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(cleanup)
        raise
    except TimeoutError as exc:
        await run_in_threadpool(cleanup)
        raise ApiError.dependency_timeout(
            "远程文件信息获取超时，请重试",
            next_actions=[{"action": "Retry the download"}],
        ) from exc
    except FileNotFoundError as exc:
        await run_in_threadpool(cleanup)
        raise ApiError.not_found(str(exc)) from exc
    except Exception as exc:
        await run_in_threadpool(cleanup)
        if "SSH connection failed" in str(exc):
            raise ApiError.upstream_failure(
                "SSH connection failed",
                service="ssh",
                next_actions=[
                    {"action": "verify host sshd", "command": "ping <host>"},
                    {"action": "retry after fixing SSH access"},
                ],
            ) from exc
        raise ApiError.upstream_failure(
            "远程文件下载准备失败", service="ssh",
            next_actions=[{"action": "Check Worker SSH/SFTP and retry the download"}],
        ) from exc

    filename = info.get("name") or os.path.basename(remote_path) or "download"
    ascii_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download"
    quoted_filename = urllib.parse.quote(filename)
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    def iter_remote_file():
        try:
            while True:
                chunk = remote_file.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            cleanup()

    if inline:
        disposition = "inline"
    else:
        disposition = f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quoted_filename}'

    try:
        return _SuiteStreamingResponse(
            iter_remote_file(),
            cleanup=cleanup,
            media_type=media_type,
            headers={
                "Content-Disposition": disposition,
                "Content-Length": str(info.get("size", 0)),
            },
        )
    except BaseException:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(cleanup)
        raise


@router.get("/api/test/suites/download-dir")
@handle_api_errors
async def download_suite_directory(suite_path: str = Query(...), path: str = Query(...)):
    """Download a directory from the test suite as a zip archive (folder tree preserved)."""
    config = runtime.config_manager.load_config()
    try:
        suite_root, rel_path, remote_path = _build_suite_remote_path(suite_path, path, config)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    if is_config_host_local(config):
        try:
            return await asyncio.to_thread(
                local_suite_directory_response, suite_root, remote_path, rel_path
            )
        except (ValueError, FileNotFoundError) as exc:
            status = 400 if isinstance(exc, ValueError) else 404
            return ApiResponse.error(str(exc), status_code=status)

    # 同步 SSH 连接获取（默认 20s 超时）同样可能阻塞事件循环；与上方
    # 文件下载分支的 prepare 一致，移入 worker 线程执行。
    ssh = await acquire_ssh_async(runtime.ssh_manager.get_connection, config)
    if not ssh:
        return ssh_connection_failed_response()

    manager = runtime.ssh_manager
    operation = uuid.uuid4().hex
    # 与 Controller 同机时 zip 暂存必须落在 data 树内；远端主机保持其自身
    # 临时区，避免把 Controller 的路径写死在别人的文件系统上。
    staging_env = None
    if is_config_host_local(config):
        from foundation.config.paths import runtime_tmp_root

        staging = runtime_tmp_root() / "suite-downloads"
        staging.mkdir(parents=True, exist_ok=True)
        staging_env = {"GMS_SUITE_DOWNLOAD_DIR": str(staging)}
    sftp = remote_file = None
    info = {}
    started = closed = False
    cleanup_lock = threading.Lock()

    def cleanup():
        nonlocal closed
        with cleanup_lock:
            if closed:
                return
            closed = True
        if remote_file is not None:
            with contextlib.suppress(Exception):
                remote_file.close()
        if sftp is not None:
            if info.get("zip_path"):
                with contextlib.suppress(Exception):
                    sftp.remove(info["zip_path"])
            with contextlib.suppress(Exception):
                sftp.close()
        if started:
            try:
                result = _run_suite_file_script(
                    ssh, SUITE_DIR_CLEANUP_SCRIPT, suite_root, remote_path,
                    timeout=10, extra_args=(operation,), ssh_manager=manager,
                    env=staging_env,
                )
                if not result.get("success"):
                    logger.warning("Remote archive cancellation is pending its timeout/stale cleanup")
            except Exception:
                logger.warning("Remote suite archive cleanup could not complete", exc_info=True)
        manager.return_connection(ssh)

    def prepare():
        nonlocal info, sftp, remote_file, started
        timeout = suite_dir_zip_timeout()
        with cleanup_lock:
            if closed:
                raise TimeoutError("Archive download cancelled")
            started = True
        info = _run_suite_file_script(
            ssh, SUITE_DIR_ZIP_SCRIPT, suite_root, remote_path,
            timeout=timeout, ssh_manager=manager,
            env=staging_env,
            extra_args=(operation,
                        str(_zip_setting("GMS_SUITE_ZIP_MAX_BYTES", 8 * 1024 ** 3)),
                        str(_zip_setting("GMS_SUITE_ZIP_MAX_FILES", 100000)),
                        str(_zip_setting("GMS_SUITE_ZIP_MIN_FREE_BYTES", 256 * 1024 ** 2)),
                        str(_zip_setting("GMS_SUITE_ZIP_STALE_SECONDS", 86400)),
                        str(max(1, timeout - 5))),
        )
        if not info.get("success"):
            started = False  # The script cleans failed builds before exiting.
            errors = {
                "DEPENDENCY_TIMEOUT": ApiError.dependency_timeout,
                "DEPENDENCY_UNAVAILABLE": ApiError.dependency_unavailable,
                "INVALID_SEMANTICS": ApiError.invalid_semantics,
                "UPSTREAM_FAILURE": ApiError.upstream_failure,
            }
            raise errors.get(info.get("code"), ApiError.not_found)(
                info.get("error", "Directory not found"),
                next_actions=[{"action": "Retry with a smaller directory or check Worker temporary disk space"}],
            )

        with cleanup_lock:
            if closed:
                raise TimeoutError("Archive download cancelled")
            archive_path = info.get("zip_path")
            if not isinstance(archive_path, str):
                raise RuntimeError("Invalid remote archive path")
            parts = PurePosixPath(archive_path).parts
            if (len(parts) < 5 or parts[0] != "/" or ".." in parts
                    or parts[-1] != "archive.zip" or parts[-2] != operation
                    or not re.fullmatch(r"gms-suite-downloads-[0-9]+", parts[-3])):
                raise RuntimeError("Remote archive does not belong to this download")
            sftp = open_bulk_sftp_channel(ssh)
            sftp.get_channel().settimeout(30)
            remote_file = sftp.open(info["zip_path"], "rb")

    try:
        await run_in_threadpool(prepare)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(cleanup)
        raise
    except TimeoutError as exc:
        await run_in_threadpool(cleanup)
        raise ApiError.dependency_timeout(
            "远端目录打包超时或失败，请重试或分批下载较小目录",
            next_actions=[{"action": "Retry the download"}],
        ) from exc
    except ApiError:
        await run_in_threadpool(cleanup)
        raise
    except Exception as exc:
        await run_in_threadpool(cleanup)
        raise ApiError.upstream_failure(
            "远端目录打包或文件传输失败", service="ssh",
            next_actions=[{"action": "Check Worker SSH/SFTP and retry the download"}],
        ) from exc

    def iter_remote_dir():
        try:
            while True:
                chunk = remote_file.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            cleanup()

    try:
        folder_name = info.get("name") or os.path.basename(remote_path) or "download"
        filename = f"{folder_name}{run_folder_suffix(rel_path)}.zip"
        ascii_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download.zip"
        quoted_filename = urllib.parse.quote(filename)
        return _SuiteStreamingResponse(
            iter_remote_dir(),
            cleanup=cleanup,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quoted_filename}',
                "Content-Length": str(info.get("size", 0)),
            },
        )
    except BaseException:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(cleanup)
        raise


@router.post("/api/test/suites/apk/analyze")
@handle_api_errors
async def create_suite_apk_analysis_task(req: SuiteApkAnalyzeRequest, request: Request):
    """Copy an APK from test suite for APK analysis."""
    require_permission_when_auth_required("apk.analyze_own")(request)
    identity = require_identity_context(request)
    config = runtime.config_manager.load_config()
    try:
        suite_root, _, remote_path = _build_suite_remote_path(req.suite_path, req.path, config)
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)

    if is_config_host_local(config):
        try:
            info = await asyncio.to_thread(
                local_suite_file_info, suite_root, remote_path
            )
        except (ValueError, FileNotFoundError) as exc:
            status = 400 if isinstance(exc, ValueError) else 404
            return ApiResponse.error(str(exc), status_code=status)
        if not (info["is_apk"] or info["is_jar"]):
            return ApiResponse.error(
                "Only APK/JAR files supported for decompilation", status_code=400
            )
        if int(info["size"]) > runtime.apk_max_file_size:
            return ApiResponse.error(
                f"File too large, max {runtime.apk_max_file_size // (1024*1024)}MB",
                status_code=400,
            )

        return await run_owned_thread(
            _copy_suite_apk,
            info["name"],
            req.path,
            identity.owner_id,
            identity.actor_id,
            lambda destination: shutil.copyfile(info["real_path"], destination),
        )

    # 同步 SSH 连接获取与 info 脚本（默认 20s 超时）必须在 worker 线程执行，
    # 否则慢主机会阻塞事件循环（与 download_suite_directory 同一规则）。
    ssh = await acquire_ssh_async(runtime.ssh_manager.get_connection, config)
    if not ssh:
        return ssh_connection_failed_response()

    try:
        info = await run_owned_thread(
            _run_suite_file_script, ssh, SUITE_FILE_INFO_SCRIPT, suite_root, remote_path
        )
        if not info.get("success"):
            return ApiResponse.error(info.get("error", "File not found"), status_code=404)
        if not (info.get("is_apk") or info.get("is_jar")):
            return ApiResponse.error("Only APK/JAR files supported for decompilation", status_code=400)
        if int(info.get("size", 0)) > runtime.apk_max_file_size:
            return ApiResponse.error(f"File too large, max {runtime.apk_max_file_size // (1024*1024)}MB", status_code=400)

        def download(destination):
            with sftp_session(ssh, timeout=30, bulk=True) as sftp:
                sftp.get(info["real_path"], destination)

        return await run_owned_thread(
            _copy_suite_apk,
            info.get("name") or os.path.basename(remote_path),
            req.path,
            identity.owner_id,
            identity.actor_id,
            download,
        )
    except ValueError as e:
        return ApiResponse.error(str(e), status_code=400)
    finally:
        runtime.ssh_manager.return_connection(ssh)


def _copy_suite_apk(name, source_path, owner_id, actor_id, copy):
    task_id = str(uuid.uuid4())
    filename = runtime.normalize_apk_filename(name)
    task_dir = runtime.safe_join(runtime.apk_upload_dir, task_id)
    apk_path = runtime.safe_join(task_dir, filename)
    os.makedirs(task_dir)
    registered = False
    try:
        copy(apk_path)
        size = os.path.getsize(apk_path)
        if size > runtime.apk_max_file_size:
            return ApiResponse.error(f"File too large, max {runtime.apk_max_file_size // (1024*1024)}MB", status_code=400)
        runtime.create_apk_task(task_id, apk_path, filename, owner_id, actor_id=actor_id)
        registered = True
        return ApiResponse.success({
            "task_id": task_id, "filename": filename, "size": size, "source_path": source_path,
        })
    except TaskCapacityError as exc:
        raise ApiError.dependency_unavailable(
            "当前账号的 APK 分析任务容量已满，请稍后重试，或删除不再需要的分析任务",
            next_actions=({"action": "在 APK 分析页面检查并删除当前账号不再需要的任务；无可清理任务时联系管理员"},),
        ) from exc
    finally:
        if not registered:
            with contextlib.suppress(OSError):
                os.unlink(apk_path)
            with contextlib.suppress(OSError):
                os.rmdir(task_dir)


@router.get("/api/test/suites/modules/apk")
@handle_api_errors
async def resolve_suite_module_apk_artifact(
    query: str = Query(..., description="模块关键词，例如 CtsCamera"),
    suite_types: str = Query("cts,cts-v,vts,gts,sts", description="逗号分隔套件类型，例如 cts,cts-v,vts,gts,sts"),
    prefer: str = Query("apk", description="优先产物类型：apk 或 jar"),
    suite_path: str = Query("", description="可选：显式套件根目录（含 testcases/ 的目录，绝对路径），指定后只搜索该套件"),
):
    """Resolve a test module keyword to its APK/JAR artifact for decompilation."""
    config = runtime.config_manager.load_config()
    types = [item.strip() for item in suite_types.split(",") if item.strip()]
    payload = await asyncio.to_thread(
        search_latest_suite_modules, config, query, types, 30, suite_path,
    )
    resolved = _pick_suite_module_artifact(payload, prefer)
    if not resolved:
        return ApiResponse.error(
            f"No APK/JAR artifact found for module query: {query}",
            status_code=404,
            data={
                "query": query,
                "modules": (payload.get("modules") or [])[:10],
                "searched_suites": payload.get("searched_suites") or [],
            },
        )
    return ApiResponse.success(resolved)
