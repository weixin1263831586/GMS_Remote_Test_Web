from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import shutil
import stat
import zipfile
from math import ceil
from pathlib import Path
from typing import Any, BinaryIO

from foundation.storage.cache import TTLCache


logger = logging.getLogger(__name__)
_evidence_digests = TTLCache(ttl_seconds=300, max_entries=512)


class EvidenceFileChangedError(OSError):
    """The selected evidence changed during an authorized read."""


class EvidenceDigestMismatchError(EvidenceFileChangedError):
    """The selected evidence no longer matches the digest it was bound to."""

    def __init__(self, expected: str, actual: str):
        super().__init__("Evidence digest does not match the digest it was bound to")
        self.expected_sha256 = expected
        self.actual_sha256 = actual

    @property
    def details(self) -> dict[str, str]:
        return {"expected_sha256": self.expected_sha256, "actual_sha256": self.actual_sha256}


def sha256_stream(source: BinaryIO) -> str:
    """Digest from the current position without loading an entire file into memory."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    with open(path, "rb") as source:
        return sha256_stream(source)


def controller_artifact_roots() -> list[Path]:
    """Controller-local roots a firmware artifact may be served or hardlinked from.

    Fail-closed: without ``firmware_shares.allowed_prefixes`` configured,
    only the Controller's artifact staging area is accepted.
    """
    from foundation.config import config_manager, settings

    config = config_manager.load_config()
    configured = (
        (config.get("firmware_shares") or {}).get("allowed_prefixes")
        or config.get("firmware_share_allowed_prefixes")
        or []
    )
    roots = [(settings.data_root / "automation" / "artifact-stage").resolve()]
    roots.extend(
        Path(str(root)).expanduser().resolve()
        for root in configured
        if str(root).strip()
    )
    return roots


def evidence_download_headers(sha256: str | None) -> dict[str, str]:
    """Keep an authenticated artifact private and bind HTTP ranges to known content."""
    checksum = (sha256 or "").strip().lower()
    headers = {"Cache-Control": "private, no-store", "X-Evidence-SHA256": ""}
    if re.fullmatch(r"[a-f0-9]{64}", checksum):
        headers.update({"ETag": f'"{checksum}"', "X-Evidence-SHA256": checksum})
    return headers


def open_regular_file(path: str | os.PathLike[str]) -> BinaryIO:
    """Open one resolved path as a regular file for an authorized read.

    The caller has already resolved containment. ``O_NOFOLLOW``/``O_NONBLOCK``
    keep a member swapped for a link or a FIFO between resolution and open from
    redirecting or stalling the read. The caller owns and closes the handle.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    source = os.fdopen(os.open(path, flags), "rb")
    try:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise IsADirectoryError(path)
        # The member is a regular file: blocking reads are safe from here on.
        os.set_blocking(source.fileno(), True)
    except BaseException:
        source.close()
        raise
    return source


def evidence_file_version(source: BinaryIO) -> tuple[int, int, int, int, int]:
    info = os.fstat(source.fileno())
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def evidence_file_sha256(source: BinaryIO, *, owner_id: str) -> str:
    """Reuse a checksum for the same file version within the authorized owner."""
    version = evidence_file_version(source)

    def load() -> str:
        source.seek(0)
        digest = sha256_stream(source)
        if evidence_file_version(source) != version:
            raise EvidenceFileChangedError("Evidence file changed while hashing")
        return digest

    digest = _evidence_digests.get_or_load((owner_id, version), load)
    if evidence_file_version(source) != version:
        raise EvidenceFileChangedError("Evidence file changed while retrieving its checksum")
    return digest


def evidence_byte_page(
    source: BinaryIO, *, offset: int, limit: int, sha256: str | None,
    source_complete: bool = True,
) -> dict[str, Any]:
    """Read a byte range from an authorized seekable file."""
    source.seek(0, os.SEEK_END)
    total = source.tell()
    start = min(max(0, offset), total)
    source.seek(start)
    size = min(max(0, limit), total - start)
    content = source.read(size)
    if len(content) != size:
        raise OSError("Evidence file changed while reading")
    end = start + len(content)
    next_offset = end if end < total or not source_complete else None
    return {
        "sha256": sha256,
        "encoding": "base64",
        "content": base64.b64encode(content).decode("ascii"),
        "coverage": {
            "unit": "bytes",
            "start": start,
            "end": end,
            "total": total,
            "source_complete": source_complete,
            "response_complete": source_complete and start == 0 and end == total,
            "next_offset": next_offset,
        },
    }


def verified_evidence_file_page(
    source: BinaryIO, *, owner_id: str, offset: int, limit: int,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Page an authorized local file, binding the bytes to its verified digest.

    The caller owns path containment and authorization. Digest reuse requires
    the exact open-descriptor identity within the owner's cache namespace.
    A rewrite during hashing or paging must not label bytes with a stale hash.
    Remote streams without a reliable local file identity must instead page
    their own immutable or single-pass hashed snapshot.
    """
    before = evidence_file_version(source)
    digest = evidence_file_sha256(source, owner_id=owner_id)
    if expected_sha256 is not None and digest != expected_sha256:
        raise EvidenceDigestMismatchError(expected_sha256, digest)
    page = evidence_byte_page(source, offset=offset, limit=limit, sha256=digest)
    if evidence_file_version(source) != before:
        raise EvidenceFileChangedError("Evidence file changed while paging")
    return page


def disk_metrics(path: os.PathLike[str]) -> dict[str, float | None]:
    usage = shutil.disk_usage(path)
    # Match df: filesystem blocks reserved from ordinary users are neither used nor available.
    capacity = usage.used + usage.free
    return {
        "disk_total_gb": round(usage.total / 1024 ** 3, 2),
        "disk_free_gb": round(usage.free / 1024 ** 3, 2),
        "disk_percent": ceil(100 * usage.used / capacity) if capacity > 0 else None,
    }


def _safe_zip_arcname(path: str, arcname_base: str, path_prefix: str = '') -> str:
    path_real = os.path.realpath(path)
    base_real = os.path.realpath(arcname_base)
    if path_real != base_real and not path_real.startswith(base_real + os.sep):
        raise ValueError(f'ZIP source path escapes base: {path}')

    rel_path = os.path.relpath(path_real, base_real)
    arcname = os.path.normpath(os.path.join(path_prefix, rel_path) if path_prefix else rel_path)
    if arcname in {'.', '..'} or arcname.startswith('..' + os.sep) or os.path.isabs(arcname):
        raise ValueError(f'Unsafe ZIP archive path: {arcname}')
    return arcname.replace(os.sep, '/')


def _write_entries_to_zip(
    zip_file: zipfile.ZipFile,
    source_dir: str,
    arcname_base: str,
    path_prefix: str = '',
) -> int:
    count = 0
    for root, _directories, filenames in os.walk(source_dir):
        for filename in filenames:
            path = os.path.join(root, filename)
            try:
                if os.path.islink(path):
                    logger.warning("Skipping symlink while creating ZIP: %s", path)
                    continue
                arcname = _safe_zip_arcname(path, arcname_base, path_prefix)
                zip_file.write(path, arcname)
                count += 1
            except Exception as exc:
                logger.warning("Cannot add file to ZIP: %s, error: %s", path, exc)
    return count


def _finalize_zip_buffer(
    buffer: io.BytesIO,
    file_count: int,
    zip_filename: str,
    empty_warning: str,
) -> tuple[bytes, int] | None:
    if file_count == 0:
        logger.warning(empty_warning)
        return None
    logger.info("Created ZIP: %s, %s files", zip_filename, file_count)
    return buffer.getvalue(), file_count


def create_zip_from_directory(
    source_dir: str,
    zip_filename: str = 'archive.zip',
    base_dir_for_arcnames: str | None = None,
) -> tuple[bytes, int] | None:
    buffer = io.BytesIO()
    base = base_dir_for_arcnames or os.path.dirname(source_dir)
    try:
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            count = _write_entries_to_zip(archive, source_dir, base)
        return _finalize_zip_buffer(
            buffer,
            count,
            zip_filename,
            f"No files found in directory: {source_dir}",
        )
    except Exception as exc:
        logger.error("Failed to create ZIP: %s", exc)
        return None


def create_zip_from_multiple_directories(
    dir_mapping: dict[str, str],
    zip_filename: str = 'archive.zip',
) -> tuple[bytes, int] | None:
    buffer = io.BytesIO()
    try:
        total = 0
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            for source_dir, path_prefix in dir_mapping.items():
                if not os.path.exists(source_dir):
                    logger.warning("Directory does not exist, skipping: %s", source_dir)
                    continue
                total += _write_entries_to_zip(archive, source_dir, source_dir, path_prefix)
        return _finalize_zip_buffer(
            buffer,
            total,
            zip_filename,
            f"No files found in directories: {list(dir_mapping.keys())}",
        )
    except Exception as exc:
        logger.error("Failed to create ZIP: %s", exc)
        return None


def list_directory_files(
    directory: str,
    max_files: int | None = 100,
    relative_to: str | None = None,
) -> list[dict]:
    if not os.path.exists(directory):
        return []
    base = relative_to or directory
    result = []
    for root, _directories, filenames in os.walk(directory):
        for filename in filenames:
            path = os.path.join(root, filename)
            if os.path.islink(path):
                continue
            try:
                file_size = os.path.getsize(path)
            except OSError:
                continue
            result.append(
                {
                    'name': filename,
                    'path': path,
                    'relative_path': os.path.relpath(path, base),
                    'size': file_size,
                }
            )
            if max_files is not None and len(result) >= max_files:
                return result
    return result


class FileUtils:
    create_zip_from_directory = staticmethod(create_zip_from_directory)
    create_zip_from_multiple_directories = staticmethod(create_zip_from_multiple_directories)

    @staticmethod
    def list_directory_files(
        directory: str,
        max_files: int | None = 100,
        relative_to: str | None = None,
    ) -> list[dict[str, Any]]:
        return list_directory_files(directory, max_files=max_files, relative_to=relative_to)
