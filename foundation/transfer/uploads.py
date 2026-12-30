from __future__ import annotations

import hashlib
import os
import posixpath
import re
from collections.abc import Sequence
from pathlib import Path

from fastapi import UploadFile

from foundation.config.private import atomic_binary_output
from foundation.config.runtime_env import env_get
from foundation.task_runtime.tasks import run_owned_task, run_owned_thread


# Unified chunking & parallel transfer policy shared across browser uploads
# and Controller/SSH/HTTP binary staging (32 MiB slices, 4-way concurrency).
DEFAULT_FIRMWARE_CHUNK_BYTES = 32 * 1024 * 1024
DEFAULT_FIRMWARE_CONCURRENCY = 4
DEFAULT_PARALLEL_TRANSFER_THRESHOLD_BYTES = 64 * 1024 * 1024
DEFAULT_SSH_TRANSFER_WINDOW_BYTES = 32 * 1024 * 1024
DEFAULT_SSH_TRANSFER_PACKET_BYTES = 32 * 1024
DEFAULT_SSH_TRANSFER_READ_BYTES = 1024 * 1024


def extract_report_name_from_upload(files: list[UploadFile]) -> str:
    if not files or not files[0].filename:
        return 'Unknown Report'
    if len(files) == 1:
        return files[0].filename
    first_file = files[0].filename
    return os.path.dirname(first_file) or os.path.basename(first_file)


def normalize_upload_relative_path(
    filename: str | None,
    allow_nested: bool = True,
) -> str:
    raw_name = (filename or '').replace('\\', '/').strip()
    if not raw_name or '\x00' in raw_name:
        raise ValueError('文件名无效')
    normalized = os.path.normpath(raw_name).replace('\\', '/')
    if (
        normalized in {'.', '..'}
        or normalized.startswith('../')
        or os.path.isabs(normalized)
    ):
        raise ValueError('非法文件路径')
    return normalized if allow_nested else os.path.basename(normalized)


def safe_upload_target_path(
    base_dir: str,
    filename: str | None,
    allow_nested: bool = True,
) -> str:
    relative_path = normalize_upload_relative_path(filename, allow_nested)
    base_abs = os.path.abspath(base_dir)
    target_abs = os.path.abspath(os.path.join(base_abs, relative_path))
    if os.path.commonpath([base_abs, target_abs]) != base_abs:
        raise ValueError('非法文件路径')
    # Lexical containment alone does not catch a symlinked directory under
    # the upload root pointing elsewhere. Resolve existing path components.
    base_real = os.path.realpath(base_abs)
    target_real = os.path.realpath(target_abs)
    if os.path.commonpath([base_real, target_real]) != base_real:
        raise ValueError('非法文件路径')
    return target_abs


def upload_temp_root(namespace: str = "gms_uploads") -> str:
    """Return the local temp root used for transient upload state.

    Prefers GMS_UPLOAD_DIR, then data_root/uploads, then OS temp dir.
    """
    safe_namespace = os.path.basename(str(namespace or "gms_uploads").replace("\\", "/").strip())
    if safe_namespace in {"", ".", ".."}:
        safe_namespace = "gms_uploads"
    override = env_get("GMS_UPLOAD_DIR", "").strip()
    if override:
        base = Path(override)
    else:
        try:
            from foundation.config.paths import runtime_data_root

            base = runtime_data_root() / "uploads"
        except Exception:
            # 无法解析运行根时仍留在 data 树内，避免把上传写到系统临时区。
            base = Path(__file__).resolve().parents[2] / "data" / "uploads"
    return str(base / safe_namespace)


def safe_upload_token(value: str) -> str:
    """Sanitize an untrusted upload/session id into a path-safe token.

    Upload ids flow from multipart form data straight into
    os.path.join() staging paths; without this whitelist an id like
    ``../../x`` escapes the upload root. Untrusted shapes are rewritten to a
    deterministic safe token (both firmware and terminal chunk pipelines
    share this defense). Moved here from features/firmware so
    features/system can reuse it without a cross-feature import.
    """
    raw = str(value or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)[:96] or "default"
    if cleaned != raw or cleaned in {'.', '..'}:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return f"{cleaned}_{digest}"
    return cleaned


# 终端拖拽上传的默认落点（相对 SSH 用户 home）。保持单个按约定命名、
# 可整体清理的目录，而不是把每个上传都丢在 home 根目录下。
TERMINAL_UPLOAD_SUBDIR = "GMS-Suite/tmp"


def remote_home_file_path(username: str, filename: str) -> str:
    """Build a remote SFTP path under an SSH user's home directory.

    Uploads land in :data:`TERMINAL_UPLOAD_SUBDIR` so an operator can reclaim
    them by deleting one directory instead of hunting loose files in ``$HOME``.
    """
    safe_username = str(username or "").strip()
    if (
        not safe_username
        or "/" in safe_username
        or "\\" in safe_username
        or "\x00" in safe_username
        or safe_username in {".", ".."}
    ):
        raise ValueError("Invalid remote username")
    safe_filename = os.path.basename(str(filename or "").replace("\\", "/"))
    if not safe_filename or "\x00" in safe_filename or safe_filename in {".", ".."}:
        raise ValueError("Invalid remote filename")
    return posixpath.join("/home", safe_username, TERMINAL_UPLOAD_SUBDIR, safe_filename)


def copy_fileobj_to_path(
    source,
    destination: str,
    max_size: int | None = None,
    chunk_size: int = 1024 * 1024,
) -> int:
    if chunk_size <= 0:
        raise ValueError('chunk_size must be positive')
    bytes_written = 0
    with atomic_binary_output(Path(destination), sync_file=False) as target:
        while chunk := source.read(chunk_size):
            bytes_written += len(chunk)
            if max_size is not None and bytes_written > max_size:
                raise ValueError(f'文件过大，最大支持 {max_size // (1024 * 1024)}MB')
            target.write(chunk)
    return bytes_written


async def save_upload_to_path(
    upload_file: UploadFile,
    destination: str,
    max_size: int | None = None,
) -> int:
    # Do not let a cancelled request close the uploaded file or remove its
    # destination directory while the blocking worker is still using them.
    await run_owned_task(upload_file.seek(0))
    return await run_owned_thread(
        copy_fileobj_to_path,
        upload_file.file,
        destination,
        max_size,
    )


class UploadSizeLimitError(ValueError):
    """Raised when merged or uploaded bytes exceed the configured ceiling."""


def stream_merge_chunks(
    source_paths: Sequence[str | os.PathLike[str]],
    output,
    *,
    chunk_size: int = 1024 * 1024,
    max_bytes: int | None = None,
    compute_sha256: bool = True,
) -> tuple[int, str]:
    """Stream ordered chunk files into an open binary handle, returning `(bytes, sha256)`."""
    if chunk_size <= 0:
        raise ValueError('chunk_size must be positive')
    digest = hashlib.sha256() if compute_sha256 else None
    bytes_written = 0
    for source_path in source_paths:
        with open(source_path, 'rb') as source:
            while chunk := source.read(chunk_size):
                bytes_written += len(chunk)
                if max_bytes is not None and bytes_written > max_bytes:
                    raise UploadSizeLimitError(
                        f'merged upload exceeds limit ({max_bytes} bytes)'
                    )
                if digest is not None:
                    digest.update(chunk)
                output.write(chunk)
    return bytes_written, (digest.hexdigest() if digest is not None else '')


def merge_files_to_path(
    source_paths: list[str],
    destination: str,
    chunk_size: int = 1024 * 1024,
) -> int:
    """Atomically publish a complete chunk merge.

    A missing/unreadable chunk or disk write error must not expose a
    truncated APK, firmware image or terminal-upload artifact as complete.
    """
    with atomic_binary_output(Path(destination), sync_file=False) as output:
        bytes_written, _ = stream_merge_chunks(
            source_paths,
            output,
            chunk_size=chunk_size,
            compute_sha256=False,
        )
    return bytes_written
