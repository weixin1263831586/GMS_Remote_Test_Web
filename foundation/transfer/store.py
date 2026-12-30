"""Unified TransferStore + Content-Addressed Blob Pool (CAS).

Single bottom-layer storage & staging kernel shared by browser uploads,
Worker cluster transfers, and external SSH/HTTP artifact ingestion:
- Pre-allocated sparse `data.part` written directly via `os.pwrite(offset)`
  (eliminates chunk_00000 secondary merge copies and halves temporary disk I/O).
- Content-addressed read-only `blobs/<sha[:2]>/<sha>` with instant dedup
  and zero-copy hardlink materialization (`os.link`) on the same filesystem.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundation.config.private import atomic_write_json
from foundation.storage.files import sha256_file
from foundation.storage.store_registry import process_store_registry
from foundation.transfer.uploads import DEFAULT_FIRMWARE_CHUNK_BYTES, upload_temp_root


MAX_TRANSFER_BYTES = 32 * 1024 * 1024 * 1024  # 32 GiB
MAX_TRANSFER_PART_BYTES = 128 * 1024 * 1024  # 128 MiB
DEFAULT_TRANSFER_TTL_SECONDS = 24 * 3600
DEFAULT_MIN_FREE_DISK_BYTES = 64 * 1024 * 1024  # 64 MiB safety headroom
DEFAULT_MAX_ACTIVE_SESSIONS_PER_OWNER = 32
_TRANSFER_ID_RE = re.compile(r"^tr-[a-f0-9]{32}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class TransferInsufficientStorageError(OSError):
    """Raised when disk free space is below the required transfer watermark."""


class TransferQuotaExceededError(RuntimeError):
    """Raised when an owner exceeds the concurrent uploading session quota."""


@dataclass(frozen=True)
class TransferSession:
    """Snapshot of one unified transfer session."""

    transfer_id: str
    owner_id: str
    filename: str
    size_bytes: int
    chunk_size: int
    status: str  # "uploading" | "completed" | "cancelled"
    completed_ranges: tuple[tuple[int, int], ...]
    uploaded_bytes: int
    sha256: str
    fingerprint: str
    created_at: float
    updated_at: float
    grants: tuple[str, ...] = ()

    def can_read(self, principal_id: str) -> bool:
        return principal_id == self.owner_id or principal_id in self.grants

    def to_dict(self) -> dict[str, Any]:
        return {
            "transfer_id": self.transfer_id,
            "owner_id": self.owner_id,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "chunk_size": self.chunk_size,
            "status": self.status,
            "completed_ranges": [list(r) for r in self.completed_ranges],
            "uploaded_bytes": self.uploaded_bytes,
            "sha256": self.sha256,
            "fingerprint": self.fingerprint,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "grants": list(self.grants),
        }


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _covered_bytes(ranges: list[tuple[int, int]]) -> int:
    return sum(max(0, end - start) for start, end in _merge_ranges(ranges))


def _safe_filename(name: str) -> str:
    cleaned = os.path.basename(str(name or "").replace("\\", "/").strip())
    if not cleaned or cleaned in {".", ".."} or "\x00" in cleaned:
        raise ValueError("Invalid transfer filename")
    return cleaned


def _validate_transfer_id(transfer_id: str) -> str:
    value = str(transfer_id or "").strip()
    if not _TRANSFER_ID_RE.fullmatch(value):
        raise ValueError("Invalid transfer_id")
    return value


def _validate_sha256(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise ValueError("Invalid SHA-256 digest")
    return normalized


class TransferStore:
    """Single bottom-layer transfer session store and CAS blob pool."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        min_free_bytes: int = DEFAULT_MIN_FREE_DISK_BYTES,
        max_active_sessions_per_owner: int = DEFAULT_MAX_ACTIVE_SESSIONS_PER_OWNER,
    ) -> None:
        base = Path(root) if root is not None else Path(upload_temp_root("gms_transfers"))
        self.root = base.resolve()
        self.sessions_dir = self.root / "sessions"
        self.blobs_dir = self.root / "blobs"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self._min_free_bytes = max(0, int(min_free_bytes))
        self._max_active_sessions_per_owner = max(1, int(max_active_sessions_per_owner))
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, transfer_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._session_locks.get(transfer_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[transfer_id] = lock
            return lock

    def _session_dir(self, transfer_id: str) -> Path:
        return self.sessions_dir / _validate_transfer_id(transfer_id)

    def _meta_path(self, transfer_id: str) -> Path:
        return self._session_dir(transfer_id) / "meta.json"

    def _part_path(self, transfer_id: str) -> Path:
        return self._session_dir(transfer_id) / "data.part"

    def blob_path(self, sha256: str) -> Path:
        digest = _validate_sha256(sha256)
        return self.blobs_dir / digest[:2] / digest

    def has_blob(self, sha256: str) -> bool:
        try:
            return self.blob_path(sha256).is_file()
        except ValueError:
            return False

    def _read_meta(self, transfer_id: str) -> dict[str, Any] | None:
        path = self._meta_path(transfer_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_meta(self, transfer_id: str, meta: dict[str, Any]) -> None:
        atomic_write_json(self._meta_path(transfer_id), meta)

    def _to_session(self, meta: dict[str, Any]) -> TransferSession:
        raw_ranges = meta.get("completed_ranges") or []
        ranges = tuple(
            (int(item[0]), int(item[1]))
            for item in raw_ranges
            if isinstance(item, (list, tuple)) and len(item) == 2
        )
        return TransferSession(
            transfer_id=str(meta["transfer_id"]),
            owner_id=str(meta.get("owner_id") or ""),
            filename=str(meta.get("filename") or ""),
            size_bytes=int(meta.get("size_bytes") or 0),
            chunk_size=int(meta.get("chunk_size") or DEFAULT_FIRMWARE_CHUNK_BYTES),
            status=str(meta.get("status") or "uploading"),
            completed_ranges=ranges,
            uploaded_bytes=_covered_bytes(list(ranges)),
            sha256=str(meta.get("sha256") or ""),
            fingerprint=str(meta.get("fingerprint") or ""),
            created_at=float(meta.get("created_at") or 0.0),
            updated_at=float(meta.get("updated_at") or 0.0),
            grants=tuple(str(g) for g in (meta.get("grants") or []) if g),
        )

    def get_session(self, transfer_id: str) -> TransferSession | None:
        meta = self._read_meta(transfer_id)
        return self._to_session(meta) if meta is not None else None

    def _owner_has_completed_blob(
        self,
        owner_id: str,
        sha256: str,
        *,
        max_age_seconds: int = DEFAULT_TRANSFER_TTL_SECONDS,
    ) -> bool:
        """True iff ``owner_id`` can already read a non-expired completed session for ``sha256``."""
        if not owner_id or not sha256 or not self.sessions_dir.is_dir():
            return False
        cutoff = time.time() - max(60, int(max_age_seconds))
        for entry in self.sessions_dir.iterdir():
            if not entry.is_dir():
                continue
            meta = self._read_meta(entry.name)
            if meta is None or meta.get("status") != "completed":
                continue
            if float(meta.get("updated_at") or 0.0) < cutoff:
                continue
            if str(meta.get("sha256") or "") != sha256:
                continue
            if self._to_session(meta).can_read(owner_id):
                return True
        return False

    def _count_active_uploading_sessions(
        self,
        owner_id: str,
        *,
        max_age_seconds: int = DEFAULT_TRANSFER_TTL_SECONDS,
    ) -> int:
        """Count non-expired uploading sessions currently held by ``owner_id``."""
        if not owner_id or not self.sessions_dir.is_dir():
            return 0
        cutoff = time.time() - max(60, int(max_age_seconds))
        active = 0
        for entry in self.sessions_dir.iterdir():
            if not entry.is_dir():
                continue
            meta = self._read_meta(entry.name)
            if meta is None or meta.get("status") != "uploading":
                continue
            if meta.get("owner_id") != owner_id:
                continue
            if float(meta.get("updated_at") or 0.0) < cutoff:
                continue
            active += 1
        return active

    def _check_disk_watermark(self, required_bytes: int) -> None:
        """Reject new upload allocations when available disk space is below watermark."""
        needed = max(0, int(required_bytes)) + self._min_free_bytes
        if needed <= 0:
            return
        free = shutil.disk_usage(self.root).free
        if free < needed:
            raise TransferInsufficientStorageError(
                errno.ENOSPC,
                f"Insufficient disk space for transfer ({free} bytes free, need {needed} bytes)",
            )

    def create_or_resume(
        self,
        *,
        owner_id: str,
        filename: str,
        size_bytes: int,
        chunk_size: int = DEFAULT_FIRMWARE_CHUNK_BYTES,
        sha256: str = "",
        fingerprint: str = "",
        transfer_id: str | None = None,
        max_bytes: int = MAX_TRANSFER_BYTES,
    ) -> TransferSession:
        """Create a transfer session, resume an existing one, or instant-dedup via CAS."""
        safe_name = _safe_filename(filename)
        total = int(size_bytes)
        if total <= 0 or total > max_bytes:
            raise ValueError(f"Transfer size must be between 1 and {max_bytes} bytes")
        part_size = max(64 * 1024, min(int(chunk_size), MAX_TRANSFER_PART_BYTES))
        declared_sha = _validate_sha256(sha256) if sha256 else ""
        now = time.time()

        # Resume existing session if transfer_id provided and matches shape & owner.
        if transfer_id:
            tid = _validate_transfer_id(transfer_id)
            with self._lock_for(tid):
                existing = self._read_meta(tid)
                if existing is not None:
                    if (
                        existing.get("owner_id") != owner_id
                        or int(existing.get("size_bytes") or 0) != total
                        or existing.get("filename") != safe_name
                    ):
                        raise ValueError("Transfer session metadata mismatch")
                    if fingerprint and existing.get("fingerprint") and existing["fingerprint"] != fingerprint:
                        raise ValueError("Transfer session fingerprint mismatch")
                    return self._to_session(existing)
        else:
            tid = f"tr-{uuid.uuid4().hex}"

        session_dir = self._session_dir(tid)
        with self._lock_for(tid):
            session_dir.mkdir(parents=True, exist_ok=True)
            # Instant CAS dedup (秒传) only when this owner already holds or has
            # been granted read access to a non-expired completed session for the
            # same digest, preventing cross-account blob exfiltration/oracles.
            if (
                declared_sha
                and self.has_blob(declared_sha)
                and self._owner_has_completed_blob(owner_id, declared_sha)
            ):
                blob = self.blob_path(declared_sha)
                try:
                    blob_size = blob.stat().st_size
                except OSError:
                    blob_size = -1
                if blob_size == total:
                    with contextlib.suppress(OSError):
                        os.utime(blob, None)
                    meta = {
                        "transfer_id": tid,
                        "owner_id": owner_id,
                        "filename": safe_name,
                        "size_bytes": total,
                        "chunk_size": part_size,
                        "status": "completed",
                        "completed_ranges": [[0, total]],
                        "sha256": declared_sha,
                        "fingerprint": fingerprint,
                        "created_at": now,
                        "updated_at": now,
                    }
                    self._write_meta(tid, meta)
                    return self._to_session(meta)

            active = self._count_active_uploading_sessions(owner_id)
            if active >= self._max_active_sessions_per_owner:
                with contextlib.suppress(OSError):
                    session_dir.rmdir()
                raise TransferQuotaExceededError(
                    f"Too many concurrent upload sessions for owner (limit={self._max_active_sessions_per_owner})"
                )
            try:
                self._check_disk_watermark(total)
            except TransferInsufficientStorageError:
                with contextlib.suppress(OSError):
                    session_dir.rmdir()
                raise

            part_path = self._part_path(tid)
            fd = os.open(part_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.ftruncate(fd, total)
            finally:
                os.close(fd)

            meta = {
                "transfer_id": tid,
                "owner_id": owner_id,
                "filename": safe_name,
                "size_bytes": total,
                "chunk_size": part_size,
                "status": "uploading",
                "completed_ranges": [],
                "sha256": declared_sha,
                "fingerprint": fingerprint,
                "created_at": now,
                "updated_at": now,
            }
            self._write_meta(tid, meta)
            return self._to_session(meta)

    def open_part_for_streaming(
        self,
        transfer_id: str,
        offset: int,
        *,
        owner_id: str | None = None,
    ) -> tuple[int, int]:
        """Validate session & return `(fd, max_allowed_bytes)` for zero-buffer streaming pwrite."""
        tid = _validate_transfer_id(transfer_id)
        if offset < 0:
            raise ValueError("Invalid part offset")
        meta = self._read_meta(tid)
        if meta is None:
            raise FileNotFoundError(f"Transfer session not found: {tid}")
        if owner_id is not None and meta.get("owner_id") != owner_id:
            raise PermissionError("Transfer session owner mismatch")
        if meta.get("status") != "uploading":
            raise ValueError(f"Transfer session is not writable (status={meta.get('status')})")
        total = int(meta["size_bytes"])
        if offset >= total:
            raise ValueError(f"Part offset out of bounds ({offset} >= {total})")
        part_path = self._part_path(tid)
        fd = os.open(part_path, os.O_RDWR)
        return fd, min(MAX_TRANSFER_PART_BYTES, total - offset)

    def record_part_written(
        self,
        transfer_id: str,
        offset: int,
        length: int,
    ) -> TransferSession:
        """Record a streamed `[offset, offset + length)` range in `meta.json` atomically."""
        tid = _validate_transfer_id(transfer_id)
        end = offset + length
        with self._lock_for(tid):
            fresh = self._read_meta(tid)
            if fresh is None:
                raise FileNotFoundError(f"Transfer session disappeared: {tid}")
            if fresh.get("status") == "completed":
                return self._to_session(fresh)
            ranges = [
                (int(item[0]), int(item[1]))
                for item in (fresh.get("completed_ranges") or [])
            ]
            ranges.append((offset, end))
            merged = _merge_ranges(ranges)
            fresh["completed_ranges"] = [[s, e] for s, e in merged]
            fresh["updated_at"] = time.time()
            self._write_meta(tid, fresh)
            return self._to_session(fresh)

    def grant_read(
        self,
        transfer_id: str,
        grantee_id: str,
        *,
        owner_id: str | None = None,
    ) -> TransferSession:
        """Grant another principal (e.g. `worker:<id>`) read access to a transfer."""
        tid = _validate_transfer_id(transfer_id)
        target = str(grantee_id or "").strip()
        if not target:
            raise ValueError("grantee_id is required")
        with self._lock_for(tid):
            meta = self._read_meta(tid)
            if meta is None:
                raise FileNotFoundError(f"Transfer session not found: {tid}")
            if owner_id is not None and meta.get("owner_id") != owner_id:
                raise PermissionError("Transfer session owner mismatch")
            grants = list(meta.get("grants") or [])
            if target not in grants:
                grants.append(target)
                meta["grants"] = grants
                meta["updated_at"] = time.time()
                self._write_meta(tid, meta)
            return self._to_session(meta)

    def write_part(
        self,
        transfer_id: str,
        offset: int,
        data: bytes | memoryview,
        *,
        owner_id: str | None = None,
        expected_sha256: str = "",
    ) -> TransferSession:
        """Write one byte range directly into `data.part` via `os.pwrite`."""
        tid = _validate_transfer_id(transfer_id)
        view = memoryview(data)
        length = len(view)
        if offset < 0 or length <= 0 or length > MAX_TRANSFER_PART_BYTES:
            raise ValueError("Invalid part offset or length")
        if expected_sha256:
            expected = _validate_sha256(expected_sha256)
            actual = hashlib.sha256(view).hexdigest()
            if actual != expected:
                raise ValueError("Part SHA-256 mismatch")

        meta = self._read_meta(tid)
        if meta is None:
            raise FileNotFoundError(f"Transfer session not found: {tid}")
        if owner_id is not None and meta.get("owner_id") != owner_id:
            raise PermissionError("Transfer session owner mismatch")
        if meta.get("status") == "completed":
            return self._to_session(meta)
        if meta.get("status") != "uploading":
            raise ValueError(f"Transfer session is not writable (status={meta.get('status')})")
        total = int(meta["size_bytes"])
        end = offset + length
        if end > total:
            raise ValueError(f"Part exceeds declared transfer size ({end} > {total})")

        # pwrite outside metadata lock so concurrent parts write in parallel!
        part_path = self._part_path(tid)
        fd = os.open(part_path, os.O_RDWR)
        try:
            written = 0
            while written < length:
                n = os.pwrite(fd, view[written:], offset + written)
                if n <= 0:
                    raise OSError("pwrite wrote zero bytes")
                written += n
        finally:
            os.close(fd)

        with self._lock_for(tid):
            fresh = self._read_meta(tid)
            if fresh is None:
                raise FileNotFoundError(f"Transfer session disappeared: {tid}")
            if fresh.get("status") == "completed":
                return self._to_session(fresh)
            ranges = [
                (int(item[0]), int(item[1]))
                for item in (fresh.get("completed_ranges") or [])
            ]
            ranges.append((offset, end))
            merged = _merge_ranges(ranges)
            fresh["completed_ranges"] = [[s, e] for s, e in merged]
            fresh["updated_at"] = time.time()
            self._write_meta(tid, fresh)
            return self._to_session(fresh)

    def complete(
        self,
        transfer_id: str,
        *,
        owner_id: str | None = None,
        expected_sha256: str = "",
    ) -> TransferSession:
        """Verify completeness & SHA-256, then atomically promote `data.part` into CAS."""
        tid = _validate_transfer_id(transfer_id)
        with self._lock_for(tid):
            meta = self._read_meta(tid)
            if meta is None:
                raise FileNotFoundError(f"Transfer session not found: {tid}")
            if owner_id is not None and meta.get("owner_id") != owner_id:
                raise PermissionError("Transfer session owner mismatch")
            if meta.get("status") == "completed":
                return self._to_session(meta)
            total = int(meta["size_bytes"])
            ranges = [
                (int(item[0]), int(item[1]))
                for item in (meta.get("completed_ranges") or [])
            ]
            merged = _merge_ranges(ranges)
            if merged != [(0, total)]:
                raise ValueError(
                    f"Transfer incomplete: uploaded {_covered_bytes(merged)} of {total} bytes"
                )
            part_path = self._part_path(tid)
            if not part_path.is_file() or part_path.stat().st_size != total:
                raise ValueError("Transfer part file size mismatch")

            # fsync before hashing & atomic promotion
            fd = os.open(part_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

            actual_sha = sha256_file(part_path)
            declared = expected_sha256 or str(meta.get("sha256") or "")
            if declared and _validate_sha256(declared) != actual_sha:
                raise ValueError("Transfer SHA-256 mismatch")

            target_blob = self.blob_path(actual_sha)
            target_blob.parent.mkdir(parents=True, exist_ok=True)
            if target_blob.is_file():
                # Identical blob already present — refresh mtime so concurrent GC
                # does not sweep it, then drop duplicate part file.
                with contextlib.suppress(OSError):
                    os.utime(target_blob, None)
                    part_path.unlink(missing_ok=True)
            else:
                os.replace(part_path, target_blob)
                with contextlib.suppress(OSError):
                    os.chmod(target_blob, 0o444)

            meta["status"] = "completed"
            meta["sha256"] = actual_sha
            meta["updated_at"] = time.time()
            self._write_meta(tid, meta)
            return self._to_session(meta)

    def ingest_bytes_stream(
        self,
        chunks: Iterator[bytes],
        *,
        owner_id: str,
        filename: str,
        size_bytes: int | None = None,
        max_bytes: int = MAX_TRANSFER_BYTES,
        expected_sha256: str = "",
        on_progress=None,
    ) -> TransferSession:
        """Ingest any byte iterator directly into the CAS blob pool in a single pass."""
        safe_name = _safe_filename(filename)
        declared_sha = _validate_sha256(expected_sha256) if expected_sha256 else ""
        if declared_sha and size_bytes and self.has_blob(declared_sha):
            blob = self.blob_path(declared_sha)
            if blob.stat().st_size == int(size_bytes):
                return self.create_or_resume(
                    owner_id=owner_id,
                    filename=safe_name,
                    size_bytes=int(size_bytes),
                    sha256=declared_sha,
                    max_bytes=max_bytes,
                )

        tid = f"tr-{uuid.uuid4().hex}"
        session_dir = self._session_dir(tid)
        session_dir.mkdir(parents=True, exist_ok=True)
        part_path = self._part_path(tid)
        digest = hashlib.sha256()
        written = 0
        started = time.monotonic()
        last_report = started

        try:
            with part_path.open("wb") as out:
                for chunk in chunks:
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError(f"Stream exceeds transfer limit ({max_bytes} bytes)")
                    if size_bytes is not None and written > size_bytes:
                        raise ValueError(
                            f"Stream exceeded declared size ({written} > {size_bytes})"
                        )
                    digest.update(chunk)
                    out.write(chunk)
                    if on_progress is not None:
                        now = time.monotonic()
                        if now - last_report >= 0.5 or (size_bytes and written == size_bytes):
                            last_report = now
                            elapsed = max(now - started, 1e-3)
                            on_progress({
                                "downloaded_bytes": written,
                                "total_bytes": size_bytes or written,
                                "bytes_per_second": written / elapsed,
                                "elapsed_seconds": elapsed,
                            })
                out.flush()
                os.fsync(out.fileno())
            if size_bytes is not None and written != size_bytes:
                raise ValueError(f"Incomplete stream: expected {size_bytes}, got {written}")
            if written <= 0:
                raise ValueError("Empty transfer stream")
            actual_sha = digest.hexdigest()
            if declared_sha and declared_sha != actual_sha:
                raise ValueError("Stream SHA-256 mismatch")

            target_blob = self.blob_path(actual_sha)
            target_blob.parent.mkdir(parents=True, exist_ok=True)
            if target_blob.is_file():
                with contextlib.suppress(OSError):
                    part_path.unlink(missing_ok=True)
            else:
                os.replace(part_path, target_blob)
                with contextlib.suppress(OSError):
                    os.chmod(target_blob, 0o444)

            now = time.time()
            meta = {
                "transfer_id": tid,
                "owner_id": owner_id,
                "filename": safe_name,
                "size_bytes": written,
                "chunk_size": DEFAULT_FIRMWARE_CHUNK_BYTES,
                "status": "completed",
                "completed_ranges": [[0, written]],
                "sha256": actual_sha,
                "fingerprint": "",
                "created_at": now,
                "updated_at": now,
            }
            self._write_meta(tid, meta)
            return self._to_session(meta)
        except BaseException:
            with contextlib.suppress(OSError):
                shutil.rmtree(session_dir, ignore_errors=True)
            raise

    def resolve_blob_path(self, transfer_id: str) -> Path:
        """Return the immutable CAS blob path for a completed transfer."""
        session = self.get_session(transfer_id)
        if session is None or session.status != "completed" or not session.sha256:
            raise FileNotFoundError(f"Completed transfer not found: {transfer_id}")
        path = self.blob_path(session.sha256)
        if not path.is_file():
            raise FileNotFoundError(f"Blob missing for transfer: {transfer_id}")
        return path

    def materialize_to(self, transfer_id_or_sha256: str, target_path: Path) -> Path:
        """Expose a CAS blob at `target_path` via zero-copy hardlink (or copy fallback)."""
        if _SHA256_RE.fullmatch(str(transfer_id_or_sha256 or "").strip().lower()):
            source = self.blob_path(transfer_id_or_sha256)
        else:
            source = self.resolve_blob_path(transfer_id_or_sha256)
        if not source.is_file():
            raise FileNotFoundError(f"Source blob not found: {transfer_id_or_sha256}")
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_target = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            os.link(source, temp_target)
            os.replace(temp_target, target)
            return target
        except OSError:
            with contextlib.suppress(OSError):
                temp_target.unlink(missing_ok=True)
            shutil.copy2(source, temp_target)
            os.replace(temp_target, target)
            return target

    def iter_blob_range(
        self,
        transfer_id: str,
        start: int,
        end_inclusive: int,
        *,
        chunk_size: int = 1024 * 1024,
    ) -> Iterator[bytes]:
        """Yield bytes `[start, end_inclusive]` from a completed transfer blob."""
        path = self.resolve_blob_path(transfer_id)
        remaining = max(0, end_inclusive - start + 1)
        with path.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                block = handle.read(min(chunk_size, remaining))
                if not block:
                    break
                remaining -= len(block)
                yield block

    @staticmethod
    def _dir_bytes(path: Path) -> int:
        total = 0
        try:
            for item in path.rglob("*"):
                with contextlib.suppress(OSError):
                    if item.is_file() and not item.is_symlink():
                        total += item.stat().st_size
        except OSError:
            pass
        return total

    def sweep_stale_detailed(
        self,
        max_age_seconds: int = DEFAULT_TRANSFER_TTL_SECONDS,
        *,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Remove (or preview removing) expired transfer sessions and unreferenced CAS blobs."""
        cutoff = time.time() - max(60, int(max_age_seconds))
        removed_sessions = 0
        removed_blobs = 0
        freed_bytes = 0
        referenced_blobs: set[str] = set()
        for entry in list(self.sessions_dir.iterdir()):
            if not entry.is_dir():
                continue
            meta_file = entry / "meta.json"
            updated_at = entry.stat().st_mtime
            sha = ""
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    updated_at = float(meta.get("updated_at") or updated_at)
                    sha = str(meta.get("sha256") or "")
                except (OSError, ValueError, TypeError):
                    pass
            if updated_at < cutoff:
                freed_bytes += self._dir_bytes(entry)
                if not dry_run:
                    shutil.rmtree(entry, ignore_errors=True)
                removed_sessions += 1
            elif sha:
                referenced_blobs.add(sha)

        for bucket in list(self.blobs_dir.iterdir()):
            if not bucket.is_dir():
                continue
            for blob in list(bucket.iterdir()):
                if not blob.is_file():
                    continue
                try:
                    st = blob.stat()
                except OSError:
                    continue
                if blob.name not in referenced_blobs and st.st_mtime < cutoff:
                    if dry_run:
                        freed_bytes += st.st_size
                        removed_blobs += 1
                    else:
                        with contextlib.suppress(OSError):
                            blob.unlink(missing_ok=True)
                            freed_bytes += st.st_size
                            removed_blobs += 1
        return {
            "removed": removed_sessions + removed_blobs,
            "removed_sessions": removed_sessions,
            "removed_blobs": removed_blobs,
            "freed_bytes": freed_bytes,
        }

    def sweep_stale(self, max_age_seconds: int = DEFAULT_TRANSFER_TTL_SECONDS) -> int:
        """Remove expired transfer sessions and unreferenced CAS blobs."""
        return self.sweep_stale_detailed(max_age_seconds, dry_run=False)["removed"]


_DEFAULT_STORE_HOLDER = process_store_registry.register(
    "foundation.transfer.store",
    TransferStore,
)


def get_transfer_store(root: Path | None = None) -> TransferStore:
    """Return the process-wide unified TransferStore singleton."""
    if root is not None:
        return TransferStore(root)
    return _DEFAULT_STORE_HOLDER.get()
