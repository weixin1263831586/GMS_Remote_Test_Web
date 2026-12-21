"""Durable, owner-scoped firmware chunk staging."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from fastapi.responses import JSONResponse

from foundation.private_config import atomic_write_json
from foundation.process_sync import release_sync_lock, try_acquire_sync_lock
from foundation.responses import error_response
from foundation.runtime_env import env_get
from foundation.uploads import (
    merge_files_to_path,
    safe_upload_target_path,
    safe_upload_token,
    save_upload_to_path,
    upload_temp_root,
)


logger = logging.getLogger(__name__)

MAX_FIRMWARE_UPLOAD_BYTES = 32 * 1024 * 1024 * 1024
MAX_FIRMWARE_CHUNK_BYTES = 128 * 1024 * 1024
MAX_FIRMWARE_CHUNKS = 10_000
MERGE_LOCK_STALE_SECONDS = 60 * 60
# 暂存会话的回收窗口：与 firmware_api.UPLOAD_PROGRESS_EXPIRATION（24h）同源，
# 即上传进度过期后再宽限一轮；可用环境变量调宽，不允许小于 1 小时。
DEFAULT_STAGING_SESSION_MAX_AGE_HOURS = 24

# 浏览器声明的 content_fingerprint 是"文件身份摘要"：文件名/大小/修改时间
# 加上首、中、尾三段抽样字节，用来识别同一个文件并复用上传会话，并非整
# 文件摘要（5GB 镜像在浏览器里无法流式 SHA-256）。服务端只能按同一公式
# 回算才能核对声明值，客户端实现在
# web/static/js/pages/chunk-upload.js::getFirmwareUploadFingerprint。
SAMPLED_FINGERPRINT_SCHEME = "sampled-sha256-v1"
SAMPLED_FINGERPRINT_SAMPLE_BYTES = 64 * 1024
FINGERPRINT_MISMATCH_ERROR = "Firmware content fingerprint mismatch"
FINGERPRINT_UNVERIFIABLE_ERROR = (
    "Firmware upload session declares a content fingerprint without a supported scheme"
)
# 旧会话可以补写的元数据键：会话身份（名称/大小/分块/摘要）一致时，后续
# 分片补齐这两个键即可升级，其余键仍逐一比对。
_UPGRADABLE_METADATA_KEYS = frozenset({"fingerprint_scheme", "file_last_modified"})


def _sample_offsets(file_size: int) -> tuple[int, int, int]:
    """首/中/尾抽样起点，与浏览器端的 offsets 计算保持一致。"""
    sample = SAMPLED_FINGERPRINT_SAMPLE_BYTES
    return (
        0,
        max(0, (file_size - sample) // 2),
        max(0, file_size - sample),
    )


def sampled_content_fingerprint(
    path: str,
    file_name: str,
    file_size: int,
    last_modified: int,
) -> str:
    """按浏览器公式回算暂存文件的身份摘要。

    只读取至多 3×64KB，与整文件哈希（5GB 约半分钟）相比可以放在合并锁内
    同步执行。
    """
    digest = hashlib.sha256()
    digest.update(
        f"{os.path.basename(file_name)}\0{file_size}\0{int(last_modified)}\0".encode()
    )
    with open(path, "rb") as handle:
        for offset in _sample_offsets(file_size):
            handle.seek(offset)
            digest.update(handle.read(min(SAMPLED_FINGERPRINT_SAMPLE_BYTES, file_size - offset)))
    return digest.hexdigest()


def staging_session_max_age() -> int:
    """回收窗口（秒）；周期 janitor 与测试统一从这里取值。"""
    raw = env_get('GMS_FIRMWARE_STAGING_MAX_AGE_HOURS', str(DEFAULT_STAGING_SESSION_MAX_AGE_HOURS))
    try:
        hours = int(str(raw).strip())
    except (TypeError, ValueError):
        hours = DEFAULT_STAGING_SESSION_MAX_AGE_HOURS
    return max(1, hours) * 3600


def upload_session_dir(root: str, client_id: str, upload_id: str) -> str:
    return os.path.join(root, safe_upload_token(client_id), safe_upload_token(upload_id))


def cleanup_expired_upload_sessions(root: str, client_id: str, max_age: int) -> None:
    client_dir = os.path.join(root, safe_upload_token(client_id))
    if not os.path.isdir(client_dir):
        return
    cutoff = time.time() - max_age
    with contextlib.suppress(OSError), os.scandir(client_dir) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                _remove_expired_session(entry, cutoff)
            except OSError:
                logger.debug("Failed to clean expired firmware upload %s", entry.path)


def _burn_lock_holds_live_process(session_dir: str) -> bool:
    """会话的 .burn.lock 仍被存活进程持有时返回 True。

    finalize 烧写可长达 RESULT_TIMEOUT_SECONDS（90 分钟），期间 staged
    文件不再增长、目录 mtime 冻结——仅靠 mtime 判定会把进行中的烧写
    会话误删。锁持有者 PID 存活即视为进行中；无锁或旧格式空锁不算。
    """
    lock_path = os.path.join(session_dir, ".burn.lock")
    try:
        if not os.path.exists(lock_path):
            return False
    except OSError:
        return True  # 探测失败保守处理：宁可不回收
    holder = _read_lock_holder(lock_path)
    if holder is None:
        return False
    return _pid_alive(holder)


def _remove_expired_session(entry: os.DirEntry, cutoff: float) -> bool:
    if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
        return False
    lock = try_acquire_sync_lock(Path(entry.path) / ".merge.lock")
    if lock is None:
        return False
    try:
        if _burn_lock_holds_live_process(entry.path):
            return False
        shutil.rmtree(entry.path)
        return True
    finally:
        release_sync_lock(lock)


def _session_bytes(session_dir: str) -> int:
    """Size of one staging session, ignoring unreadable entries."""
    total = 0
    try:
        for item in Path(session_dir).rglob('*'):
            try:
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


# 回收判定只看上传进度，不看 janitor 自己的锁文件：.merge.lock 刚被创建、
# .burn.lock 被持有者续期都不代表会话仍在上传，烧写存活由锁持有者 PID 单独判定。
# 同理，锁文件创建会刷新会话目录 mtime，加锁后的二次校验必须忽略目录 mtime。
_STAGING_LOCK_NAMES = frozenset({'.merge.lock', '.burn.lock'})


def _session_last_activity(session_dir: str, *, include_dir_mtime: bool = True) -> float:
    """Newest upload-progress mtime inside a session.

    A resumable upload keeps writing chunks and a merge rewrites the staged
    image, so the newest non-lock mtime is what tells an abandoned session
    from a live one. ``include_dir_mtime=False`` ignores the directory's own
    mtime: creating the janitor's ``.merge.lock`` refreshes it, so the
    post-lock re-check must judge only by files the session itself wrote.
    """
    latest = 0.0
    if include_dir_mtime:
        try:
            latest = os.stat(session_dir, follow_symlinks=False).st_mtime
        except OSError:
            return 0.0
    try:
        for item in Path(session_dir).rglob('*'):
            if item.name in _STAGING_LOCK_NAMES:
                continue
            try:
                latest = max(latest, item.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
    except OSError:
        return latest
    return latest


def _reclaimable_session(
    session_dir: str, cutoff: float, *, include_dir_mtime: bool = True
) -> bool:
    """A session is reclaimable only when idle past the cutoff and not burning."""
    try:
        if _session_last_activity(session_dir, include_dir_mtime=include_dir_mtime) >= cutoff:
            return False
    except OSError:
        return False
    return not _burn_lock_holds_live_process(session_dir)


def sweep_staging_sessions(
    root: str | None = None,
    *,
    max_age: int | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """周期回收烧写结束后未清理的固件暂存会话。

    请求内的 ``cleanup.defer("staged upload", ...)`` 只在单次烧写正常结束
    时删除会话；烧写失败、被中断或服务重启时该清理不会执行，多 GB 的
    merged 镜像会一直占着磁盘（实测单次 5 GB）。``gms_firmware_uploads``
    不在 ``foundation.uploads.upload_temp_root()`` 的默认命名空间内，
    所以 ``disk_hygiene`` 的无人值守清扫覆盖不到它 —— 本函数是它的周期
    回收入口。

    跳过规则（与请求内 janitor 一致，保护进行中的上传与烧写）：
    - 会话目录及内部任意文件仍在 ``max_age`` 窗口内被修改 → 跳过
      （分片续传和 merge 都会持续刷新 mtime）；
    - ``.burn.lock`` 仍被存活进程持有 → 跳过（烧写可长达 90 分钟）。

    ``dry_run=True`` 只统计，不创建或删除任何文件。
    """
    staging_root = root or upload_temp_root('gms_firmware_uploads')
    cutoff = time.time() - (staging_session_max_age() if max_age is None else max_age)
    removed = freed = 0
    try:
        client_entries = list(os.scandir(staging_root))
    except FileNotFoundError:
        return {'removed_sessions': 0, 'freed_bytes': 0}
    except OSError:
        logger.debug('Firmware staging sweep could not scan %s', staging_root)
        return {'removed_sessions': 0, 'freed_bytes': 0}
    for client_entry in client_entries:
        try:
            if not client_entry.is_dir(follow_symlinks=False):
                continue
            session_entries = list(os.scandir(client_entry.path))
        except OSError:
            continue
        for entry in session_entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if not _reclaimable_session(entry.path, cutoff):
                    continue
                if dry_run:
                    freed += _session_bytes(entry.path)
                    removed += 1
                    continue
                # The merge lock serialises a concurrent merge of the same
                # session; acquiring it before deletion keeps a resume from
                # writing into a directory that is being removed.
                lock = try_acquire_sync_lock(Path(entry.path) / '.merge.lock')
                if lock is None:
                    continue
                try:
                    if not _reclaimable_session(entry.path, cutoff, include_dir_mtime=False):
                        continue
                    size = _session_bytes(entry.path)
                    shutil.rmtree(entry.path)
                    freed += size
                    removed += 1
                finally:
                    release_sync_lock(lock)
            except OSError:
                logger.debug('Failed to reclaim firmware staging session %s', entry.path)
        if not dry_run:
            # 回收后清掉空的 client 目录，避免 staging root 被空壳撑大。
            with contextlib.suppress(OSError):
                os.rmdir(client_entry.path)
    if removed and not dry_run:
        logger.info(
            'Firmware staging janitor removed %d session(s), freed %.2f GB',
            removed, freed / 1024 ** 3,
        )
    return {'removed_sessions': removed, 'freed_bytes': freed}


def cleanup_orphan_upload_sessions(root: str, max_age: int) -> int:
    """全租户孤儿暂存会话回收，返回回收的会话数。

    ``cleanup_expired_upload_sessions`` 只清理发起上传的当前 client 目录，
    且仅在该 client 再次上传分片时触发——烧写失败/中断/服务重启后该
    client 不再有新分片，多 GB 的 staged 会话会永久残留（实测单次 5 GB）。
    本函数遍历整个 staging root 兜底。

    跳过规则（保护进行中的烧写与续传）：
    - ``.burn.lock`` 仍被存活进程持有 → 跳过；
    - 目录 mtime 未超过 max_age → 跳过（分片续传会持续刷新 mtime）。
    """
    removed = 0
    cutoff = time.time() - max_age
    try:
        client_entries = list(os.scandir(root))
    except OSError:
        return 0
    for client_entry in client_entries:
        try:
            if not client_entry.is_dir(follow_symlinks=False):
                continue
            session_entries = list(os.scandir(client_entry.path))
        except OSError:
            continue
        for entry in session_entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                removed += _remove_expired_session(entry, cutoff)
            except OSError:
                logger.debug("Failed to clean orphan firmware upload %s", entry.path)
    return removed


GLOBAL_SWEEP_MIN_INTERVAL_SECONDS = 10 * 60
_global_sweep_lock = threading.Lock()
_last_global_sweep = 0.0


def maybe_cleanup_orphan_upload_sessions(
    root: str,
    max_age: int,
    *,
    min_interval: int = GLOBAL_SWEEP_MIN_INTERVAL_SECONDS,
) -> int:
    """限频的全局 janitor 入口。

    每次分片上传都全量扫描 staging root 会在大目录下放大 IO；进程内
    限频（默认 10 分钟一次）。返回本次实际回收的会话数，未到间隔返回 0。
    """
    global _last_global_sweep
    now = time.time()
    with _global_sweep_lock:
        if now - _last_global_sweep < min_interval:
            return 0
        _last_global_sweep = now
    removed = cleanup_orphan_upload_sessions(root, max_age)
    if removed:
        logger.info(
            "Firmware staging janitor removed %d orphan upload sessions", removed
        )
    return removed


def _metadata_path(session_dir: str) -> str:
    return os.path.join(session_dir, "upload_metadata.json")


def _read_metadata(session_dir: str) -> dict | None:
    try:
        with open(_metadata_path(session_dir), encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, TypeError, json.JSONDecodeError):
        return None


def _write_uploaded_chunks(session_dir: str, uploaded_chunks: set[int]) -> None:
    atomic_write_json(Path(session_dir) / "uploaded_chunks.json", sorted(uploaded_chunks))


def _validate_metadata(
    session_dir: str,
    *,
    file_name: str,
    total_chunks: int,
    file_size: int,
    chunk_size: int,
    content_fingerprint: str = "",
    fingerprint_scheme: str = "",
    file_last_modified: int | None = None,
) -> str | None:
    if total_chunks <= 0 or total_chunks > MAX_FIRMWARE_CHUNKS:
        return f"total_chunks must be between 1 and {MAX_FIRMWARE_CHUNKS}"
    if file_size <= 0 or file_size > MAX_FIRMWARE_UPLOAD_BYTES:
        return f"file_size must be between 1 and {MAX_FIRMWARE_UPLOAD_BYTES}"
    metadata = {
        "file_name": os.path.basename(file_name),
        "total_chunks": total_chunks,
        "file_size": file_size,
        "chunk_size": chunk_size,
    }
    if content_fingerprint:
        metadata["content_fingerprint"] = content_fingerprint
        if fingerprint_scheme:
            metadata["fingerprint_scheme"] = fingerprint_scheme
            metadata["file_last_modified"] = file_last_modified
    def matches(existing: dict | None) -> bool:
        return existing is not None and {"chunk_size": chunk_size, **existing} == metadata

    def upgradable(existing: dict | None) -> dict | None:
        """旧会话补写缺失的可升级键（摘要方案/修改时间），会话身份键必须一致。"""
        if existing is None:
            return None
        extra = {key: value for key, value in metadata.items() if key not in existing}
        if not extra or any(key not in _UPGRADABLE_METADATA_KEYS for key in extra):
            return None
        if any(existing[key] != value for key, value in metadata.items() if key in existing):
            return None
        return {**existing, **extra}

    path = _metadata_path(session_dir)
    try:
        existing = _read_metadata(session_dir) if os.path.exists(path) else None
        if existing is not None:
            if matches(existing):
                return None
            upgraded = upgradable(existing)
            if upgraded is None:
                return "Chunk metadata does not match the existing upload session"
            try:
                atomic_write_json(Path(path), upgraded)
            except OSError:
                return "Upload session metadata is invalid"
            return None
        if os.path.exists(path):
            return "Upload session metadata is invalid"
        temporary = f"{path}.{uuid.uuid4().hex}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(metadata, handle)
        try:
            os.link(temporary, path)
        except FileExistsError:
            if not matches(_read_metadata(session_dir)):
                return "Chunk metadata does not match the existing upload session"
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(temporary)
    except OSError:
        return "Upload session metadata is invalid"
    return None


def _chunk_paths(session_dir: str, total_chunks: int) -> list[str]:
    return [os.path.join(session_dir, f"chunk_{idx:05d}") for idx in range(total_chunks)]


def _staged_path(session_dir: str, file_name: str) -> str:
    # Rockchip upgrade_tool uses the filename extension to distinguish a
    # complete update image from a standalone Loader. Keep the source
    # extension instead of publishing every merged upload as a .bin file.
    staged_name = f"staged-{os.path.basename(file_name)}"
    return safe_upload_target_path(session_dir, staged_name, allow_nested=False)


def _verify_staged_fingerprint(
    staged_path: str,
    metadata: dict,
    file_name: str,
    expected_size: int,
) -> str | None:
    """核对声明的内容摘要；返回错误文案，None 表示通过。

    浏览器只能提供抽样身份摘要（见 SAMPLED_FINGERPRINT_SCHEME），因此只有
    声明了该方案的会话才可核对。没有方案标记的旧会话可能声明的是整文件
    SHA-256（早期客户端），无法与任何算法安全对齐，必须显式拒绝，避免把
    一条永远不可能相等的校验留在烧写入口。
    """
    fingerprint = str(metadata.get("content_fingerprint") or "").strip().lower()
    if not fingerprint:
        return None
    scheme = str(metadata.get("fingerprint_scheme") or "").strip()
    if scheme != SAMPLED_FINGERPRINT_SCHEME:
        return FINGERPRINT_UNVERIFIABLE_ERROR
    try:
        last_modified = int(metadata.get("file_last_modified"))
    except (TypeError, ValueError):
        return FINGERPRINT_UNVERIFIABLE_ERROR
    try:
        digest = sampled_content_fingerprint(
            staged_path, file_name, expected_size, last_modified,
        )
    except OSError:
        return "Staged firmware could not be read"
    if digest != fingerprint:
        return FINGERPRINT_MISMATCH_ERROR
    return None


def load_staged_upload(root: str, client_id: str, upload_id: str) -> tuple[dict | None, str | None]:
    if not str(upload_id or "").strip():
        return None, "upload_id is required"
    session_dir = upload_session_dir(root, client_id, upload_id)
    metadata = _read_metadata(session_dir)
    if not metadata:
        return None, "Firmware upload session was not found"
    try:
        expected_size = int(metadata["file_size"])
        file_name = os.path.basename(str(metadata["file_name"]))
        staged_path = _staged_path(session_dir, file_name)
    except (KeyError, TypeError, ValueError):
        return None, "Firmware upload session metadata is invalid"
    if not file_name or not os.path.isfile(staged_path):
        return None, "Firmware upload is not staged"
    if os.path.getsize(staged_path) != expected_size:
        return None, "Staged firmware size mismatch"
    fingerprint_error = _verify_staged_fingerprint(
        staged_path, metadata, file_name, expected_size,
    )
    if fingerprint_error:
        return None, fingerprint_error
    return {
        "path": staged_path,
        "name": file_name,
        "size": expected_size,
        "upload_id": str(upload_id),
        "session_dir": session_dir,
    }, None


def clear_upload_progress(global_state, client_id: str, upload_id: str) -> None:
    with global_state.firmware_upload_progress_lock:
        current = global_state.firmware_upload_progress.get(client_id) or {}
        if not upload_id or current.get("upload_id") == upload_id:
            global_state.firmware_upload_progress.pop(client_id, None)


def remove_staged_upload(staged: dict) -> None:
    session_dir = str(staged.get("session_dir") or "")
    if session_dir:
        with contextlib.suppress(OSError):
            shutil.rmtree(session_dir)


def _pid_alive(pid: int) -> bool:
    """POSIX 进程存活探测；权限拒绝视为存活（保守），其他错误同。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _read_lock_holder(lock_path: str) -> int | None:
    try:
        with open(lock_path, encoding="ascii") as handle:
            pid = int(handle.read().strip() or 0)
            return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def acquire_burn_lock(staged: dict) -> str | None:
    lock_path = os.path.join(staged["session_dir"], ".burn.lock")
    # 过期接管规则（崩溃/重启不锁死后续重试）：
    # - 持有者 PID 已死（如烧写中服务被重启）→ 立即接管；
    # - 旧格式空锁（无 PID）→ 沿用 mtime TTL 兜底；
    # - PID 存活且 mtime 新鲜 → 拒绝并发 finalize。
    # 注意：真实烧写可长达 RESULT_TIMEOUT_SECONDS(5400s)，超过
    # MERGE_LOCK_STALE_SECONDS(1h)，存活持有者的锁**不能**仅凭
    # mtime 过期被抢占，由 refresh_burn_lock 在烧写轮询中续期。
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(lock_path) > MERGE_LOCK_STALE_SECONDS:
            holder = _read_lock_holder(lock_path)
            if holder is None or not _pid_alive(holder):
                os.remove(lock_path)
    for _ in range(3):
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = _read_lock_holder(lock_path)
            if holder is not None and not _pid_alive(holder):
                # 死进程孤儿锁：立即抢占，避免等满 1 小时 TTL。
                try:
                    os.remove(lock_path)
                except OSError:
                    return None
                continue
            return None
        with os.fdopen(descriptor, "w") as handle:
            handle.write(str(os.getpid()))
        return lock_path
    return None


def refresh_burn_lock(lock_path: str | None) -> None:
    """长烧写期间刷新锁 mtime，防止 TTL 兜底误抢存活持有者的锁。"""
    if not lock_path:
        return
    with contextlib.suppress(OSError):
        os.utime(lock_path, None)


def release_burn_lock(lock_path: str | None) -> None:
    if lock_path:
        with contextlib.suppress(FileNotFoundError):
            os.remove(lock_path)


def _merging_response(upload_id: str, total_chunks: int) -> JSONResponse:
    return JSONResponse(content={
        "success": True,
        "upload_complete": False,
        "merging": True,
        "chunks_uploaded": total_chunks,
        "total_chunks": total_chunks,
        "progress": 100,
        "upload_id": upload_id,
    })


def _parse_chunk_shape(form) -> tuple[int, int, int, str | None]:
    try:
        total_chunks = int(form.get("total_chunks") or 0)
        file_size = int(form.get("file_size") or 0)
        chunk_size = int(form.get("chunk_size") or 0)
    except (TypeError, ValueError):
        return 0, 0, 0, "Invalid chunk metadata"
    if chunk_size <= 0 or chunk_size > MAX_FIRMWARE_CHUNK_BYTES:
        return total_chunks, file_size, chunk_size, "Invalid chunk_size"
    if (file_size + chunk_size - 1) // chunk_size != total_chunks:
        return total_chunks, file_size, chunk_size, "Chunk size does not match total_chunks"
    return total_chunks, file_size, chunk_size, None


def _staged_response(staged: dict, total_chunks: int) -> JSONResponse:
    return JSONResponse(content={
        "success": True,
        "upload_complete": True,
        "staged": True,
        "uploaded_chunks": list(range(total_chunks)),
        "chunks_uploaded": total_chunks,
        "total_chunks": total_chunks,
        "progress": 100,
        "uploaded_size": staged["size"],
        "total_size": staged["size"],
        "upload_id": staged["upload_id"],
        "file_name": staged["name"],
    })


async def handle_chunk_upload(form, client_id: str, root: str, global_state, max_age: int):
    upload_id = str(form.get("upload_id") or "").strip()
    file_name = str(form.get("file_name") or "").strip()
    if not upload_id or not file_name:
        return error_response("upload_id and file_name are required for chunk upload", 400), None

    await asyncio.to_thread(cleanup_expired_upload_sessions, root, client_id, max_age)
    # 全租户兜底：清理其他 client 因烧写失败/中断遗留的孤儿暂存会话
    # （限频，默认 10 分钟一次）。
    await asyncio.to_thread(maybe_cleanup_orphan_upload_sessions, root, max_age)
    session_dir = upload_session_dir(root, client_id, upload_id)
    os.makedirs(session_dir, exist_ok=True)
    total_chunks, file_size, chunk_size, shape_error = _parse_chunk_shape(form)
    if shape_error:
        return error_response(shape_error, 400), None
    content_fingerprint = str(form.get("content_fingerprint") or "").strip().lower()
    if content_fingerprint and not re.fullmatch(r"[0-9a-f]{64}", content_fingerprint):
        return error_response("Invalid content_fingerprint", 400), None
    fingerprint_scheme = str(form.get("fingerprint_scheme") or "").strip()
    if fingerprint_scheme and fingerprint_scheme != SAMPLED_FINGERPRINT_SCHEME:
        return error_response(
            f"Unsupported fingerprint_scheme, expected '{SAMPLED_FINGERPRINT_SCHEME}'", 400,
        ), None
    if content_fingerprint and fingerprint_scheme:
        try:
            file_last_modified = int(str(form.get("file_last_modified") or "").strip())
        except ValueError:
            return error_response(
                "file_last_modified is required with fingerprint_scheme", 400,
            ), None
    else:
        file_last_modified = None
    metadata_error = _validate_metadata(
        session_dir,
        file_name=file_name,
        total_chunks=total_chunks,
        file_size=file_size,
        chunk_size=chunk_size,
        content_fingerprint=content_fingerprint,
        fingerprint_scheme=fingerprint_scheme,
        file_last_modified=file_last_modified,
    )
    if metadata_error:
        return error_response(metadata_error, 400), None

    staged, _staged_error = load_staged_upload(root, client_id, upload_id)
    if staged:
        return _staged_response(staged, total_chunks), None

    if str(form.get("check_chunks") or "").strip().lower() in {"1", "true", "yes"}:
        paths = _chunk_paths(session_dir, total_chunks)
        uploaded_chunks: set[int] = set()
        uploaded_size = 0
        for index, path in enumerate(paths):
            try:
                size = os.path.getsize(path)
            except FileNotFoundError:
                continue
            if size == min(chunk_size, file_size - index * chunk_size):
                uploaded_size += size
                uploaded_chunks.add(index)
        staged, _ = load_staged_upload(root, client_id, upload_id)
        if staged:
            return _staged_response(staged, total_chunks), None
        return JSONResponse(content={
            "success": True,
            "uploaded_chunks": sorted(uploaded_chunks),
            "chunks_uploaded": len(uploaded_chunks),
            "total_chunks": total_chunks,
            "progress": round((len(uploaded_chunks) / total_chunks) * 100, 2),
            "uploaded_size": uploaded_size,
            "total_size": file_size,
            "upload_id": upload_id,
        }), None

    try:
        chunk_index = int(form.get("chunk_index"))
    except (TypeError, ValueError):
        return error_response("Invalid chunk metadata", 400), None
    if chunk_index < 0 or chunk_index >= total_chunks:
        return error_response("Invalid chunk index", 400), None
    upload_file = form.get("file") or form.get("firmware_file")
    if upload_file is None:
        return error_response("No chunk file provided", 400), None

    chunk_path = os.path.join(session_dir, f"chunk_{chunk_index:05d}")
    temporary = f"{chunk_path}.{uuid.uuid4().hex}.upload"
    expected_size = min(chunk_size, file_size - chunk_index * chunk_size)
    merge_lock_path = Path(session_dir) / ".merge.lock"
    chunk_paths = _chunk_paths(session_dir, total_chunks)
    stage_only = str(form.get("stage_only") or "").strip().lower() in {"1", "true", "yes"}

    def publish_chunk():
        lock = try_acquire_sync_lock(merge_lock_path)
        if lock is None:
            if all(os.path.isfile(path) for path in chunk_paths):
                return _merging_response(upload_id, total_chunks), None
            return None
        try:
            # The image may have been published while this request uploaded a part.
            staged, _ = load_staged_upload(root, client_id, upload_id)
            if staged:
                return _staged_response(staged, total_chunks), None

            os.replace(temporary, chunk_path)
            present = {idx for idx, path in enumerate(chunk_paths) if os.path.isfile(path)}
            uploaded_size = sum(os.path.getsize(chunk_paths[idx]) for idx in present)
            progress = round(len(present) * 100 / total_chunks, 2)
            with global_state.firmware_upload_progress_lock:
                global_state.firmware_upload_progress[client_id] = {
                    "progress": progress,
                    "filename": file_name,
                    "uploaded_size": uploaded_size,
                    "total_size": file_size,
                    "timestamp": time.time(),
                    "stage": "uploading_to_server",
                    "upload_id": upload_id,
                }
            if len(present) < total_chunks:
                _write_uploaded_chunks(session_dir, present)
                return JSONResponse(content={
                    "success": True,
                    "upload_complete": False,
                    "chunk_index": chunk_index,
                    "chunks_uploaded": len(present),
                    "total_chunks": total_chunks,
                    "progress": progress,
                    "upload_id": upload_id,
                }), None

            if any(
                os.path.getsize(path) != min(chunk_size, file_size - index * chunk_size)
                for index, path in enumerate(chunk_paths)
            ):
                return error_response("Firmware chunk size mismatch", 400), None
            merged_path = _staged_path(session_dir, file_name)
            merge_temp = f"{merged_path}.{uuid.uuid4().hex}.merge"
            try:
                merge_files_to_path(chunk_paths, merge_temp)
                if os.path.getsize(merge_temp) != file_size:
                    return error_response("Merged firmware size mismatch", 400), None
                # 校验必须在发布暂存文件和删除分片之前完成：一旦发现内容
                # 与声明摘要不符，保留全部分片，客户端重传少量分片即可恢复，
                # 而不是把 5GB 上传整体作废。
                verify_metadata = {"content_fingerprint": content_fingerprint}
                if fingerprint_scheme:
                    verify_metadata.update({
                        "fingerprint_scheme": fingerprint_scheme,
                        "file_last_modified": file_last_modified,
                    })
                fingerprint_error = _verify_staged_fingerprint(
                    merge_temp,
                    verify_metadata,
                    os.path.basename(file_name),
                    file_size,
                )
                if fingerprint_error:
                    return error_response(fingerprint_error, 400), None
                os.replace(merge_temp, merged_path)
                for path in [*chunk_paths, os.path.join(session_dir, "uploaded_chunks.json")]:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(path)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(merge_temp)
            staged, staged_error = load_staged_upload(root, client_id, upload_id)
            if not staged:
                if staged_error in {FINGERPRINT_MISMATCH_ERROR, FINGERPRINT_UNVERIFIABLE_ERROR}:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(merged_path)
                    return error_response(staged_error, 400), None
                return error_response(staged_error or "Firmware staging failed", 500), None
            if stage_only:
                clear_upload_progress(global_state, client_id, upload_id)
                return _staged_response(staged, total_chunks), None
            return None, staged
        finally:
            release_sync_lock(lock)

    try:
        try:
            written = await save_upload_to_path(upload_file, temporary, expected_size)
        except ValueError as exc:
            return error_response(str(exc), 413), None
        if expected_size and written != expected_size:
            return error_response("Firmware chunk size mismatch", 400), None
        while True:
            result = await asyncio.to_thread(publish_chunk)
            if result is not None:
                return result
            await asyncio.sleep(0.05)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(temporary)
