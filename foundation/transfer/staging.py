"""Unified resumable parallel/sequential binary staging engine inside `foundation.transfer`."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundation.config.private import atomic_write_json
from foundation.storage.files import sha256_file
from foundation.transfer.uploads import (
    DEFAULT_FIRMWARE_CHUNK_BYTES,
    DEFAULT_FIRMWARE_CONCURRENCY,
    DEFAULT_PARALLEL_TRANSFER_THRESHOLD_BYTES,
    DEFAULT_SSH_TRANSFER_READ_BYTES,
)


STAGE_META_SUFFIX = ".meta.json"


@dataclass(frozen=True)
class StagedBinaryResult:
    """Output metadata from one verified binary staging transfer."""

    part_path: Path
    target_path: Path
    size_bytes: int
    sha256: str


def _meta_path_for(part_path: Path) -> Path:
    return Path(f"{part_path}{STAGE_META_SUFFIX}")


def _remove_meta(part_path: Path) -> None:
    with contextlib.suppress(OSError):
        _meta_path_for(part_path).unlink(missing_ok=True)


def remove_stage_artifacts(part_path: Path) -> None:
    """Remove a staging partial and its sidecar bitmap metadata if present."""
    _remove_meta(part_path)
    with contextlib.suppress(OSError):
        part_path.unlink(missing_ok=True)


def publish_staged_file(part_path: Path, target_path: Path) -> None:
    """Atomically promote a verified staging partial to its published target."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part_path, target_path)
    _remove_meta(part_path)


class RangeCallableSource:
    """Adapter exposing a `(offset, length) -> Iterable[bytes]` function to unified staging."""

    def __init__(
        self,
        fetch_range: Callable[[int, int], Iterable[bytes]],
        *,
        size: int | None,
        allow_parallel: bool = True,
        parallel_threshold_bytes: int = DEFAULT_PARALLEL_TRANSFER_THRESHOLD_BYTES,
        pre_verify: Callable[[], None] | None = None,
    ) -> None:
        self._fetch_range = fetch_range
        self.size = int(size) if size is not None else None
        self._allow_parallel = bool(allow_parallel)
        self._parallel_threshold_bytes = int(parallel_threshold_bytes)
        self._pre_verify = pre_verify

    @property
    def supports_parallel_ranges(self) -> bool:
        return (
            self._allow_parallel
            and self.size is not None
            and self.size >= self._parallel_threshold_bytes
        )

    def iter_full(self) -> Iterator[bytes]:
        yield from self._fetch_range(0, int(self.size or 0))

    def iter_from(self, offset: int) -> Iterator[bytes]:
        start = max(0, int(offset))
        if self.size is None:
            if start > 0:
                raise ValueError("Cannot resume unsized range source")
            yield from self._fetch_range(0, 0)
            return
        remaining = max(0, int(self.size) - start)
        if remaining > 0:
            yield from self._fetch_range(start, remaining)

    def iter_worker_slices(
        self,
        next_slice: Callable[[], tuple[int, int, int] | None],
        write_at: Callable[[int, bytes], None],
        cancel_event: threading.Event,
    ) -> None:
        while not cancel_event.is_set():
            item = next_slice()
            if item is None:
                break
            _index, offset, length = item
            pos = offset
            written = 0
            for chunk in self._fetch_range(offset, length):
                if cancel_event.is_set():
                    return
                if not chunk:
                    continue
                if written + len(chunk) > length:
                    raise ValueError(
                        f"Range read exceeded length at {offset}: "
                        f"expected {length}, got {written + len(chunk)}"
                    )
                write_at(pos, chunk)
                pos += len(chunk)
                written += len(chunk)
            if written != length:
                raise ValueError(
                    f"Short range read at {offset}: expected {length}, got {written}"
                )

    def verify_unchanged(self) -> None:
        if self._pre_verify is not None:
            self._pre_verify()


def _report_progress(
    on_progress: Callable[[dict[str, Any]], None] | None,
    *,
    downloaded: int,
    total: int,
    session_bytes: int,
    started: float,
) -> None:
    if on_progress is None:
        return
    elapsed = max(time.monotonic() - started, 1e-3)
    on_progress({
        "downloaded_bytes": downloaded,
        "total_bytes": total,
        "bytes_per_second": session_bytes / elapsed,
        "elapsed_seconds": elapsed,
    })


def _seek_source(source: Any, offset: int) -> bool:
    seek = getattr(source, "seek", None)
    if not callable(seek):
        return False
    try:
        seek(offset)
        return True
    except Exception:
        return False


def _load_parallel_state(
    meta_path: Path,
    part_path: Path,
    *,
    identity: str,
    size: int,
    chunk_size: int,
) -> set[int]:
    if not identity or not meta_path.is_file() or not part_path.is_file():
        return set()
    try:
        if part_path.stat().st_size > size:
            return set()
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if (
            data.get("version") != 1
            or data.get("identity") != identity
            or int(data.get("size") or -1) != size
            or int(data.get("chunk_size") or -1) != chunk_size
        ):
            return set()
        total_chunks = max(1, (size + chunk_size - 1) // chunk_size)
        return {
            int(idx) for idx in (data.get("completed") or [])
            if isinstance(idx, int) and 0 <= idx < total_chunks
        }
    except (OSError, ValueError, TypeError):
        return set()


def _save_parallel_state(
    meta_path: Path,
    *,
    identity: str,
    size: int,
    chunk_size: int,
    completed: set[int],
) -> None:
    if not identity:
        return
    atomic_write_json(meta_path, {
        "version": 1,
        "identity": identity,
        "size": size,
        "chunk_size": chunk_size,
        "completed": sorted(completed),
    })


def _stage_parallel(
    source: Any,
    *,
    part_path: Path,
    size: int,
    chunk_size: int,
    concurrency: int,
    source_identity: str,
    on_progress: Callable[[dict[str, Any]], None] | None,
    compute_sha256: bool,
) -> str:
    meta_path = _meta_path_for(part_path)
    completed = _load_parallel_state(
        meta_path, part_path, identity=source_identity, size=size, chunk_size=chunk_size,
    )
    slices: list[tuple[int, int, int]] = []
    offset = 0
    idx = 0
    while offset < size:
        length = min(chunk_size, size - offset)
        slices.append((idx, offset, length))
        offset += length
        idx += 1

    descriptor = os.open(part_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with os.fdopen(descriptor, "r+b") as output:
            fd = output.fileno()
            current_size = os.fstat(fd).st_size
            if not completed or current_size != size:
                completed.clear()
                os.ftruncate(fd, 0)
                os.ftruncate(fd, size)
                _save_parallel_state(
                    meta_path, identity=source_identity, size=size,
                    chunk_size=chunk_size, completed=completed,
                )

            pending = [item for item in slices if item[0] not in completed]
            already_bytes = sum(slices[i][2] for i in completed)
            started = time.monotonic()
            state_lock = threading.Lock()
            progress_lock = threading.Lock()
            cancel_event = threading.Event()
            session_bytes = 0
            last_report_at = 0.0
            pending_iter = iter(pending)

            def next_slice() -> tuple[int, int, int] | None:
                with state_lock:
                    return next(pending_iter, None)

            def emit_progress(*, force: bool = False) -> None:
                nonlocal last_report_at
                if on_progress is None:
                    return
                with progress_lock:
                    now = time.monotonic()
                    if not force and now - last_report_at < 0.5:
                        return
                    last_report_at = now
                    with state_lock:
                        total_done = min(size, already_bytes + session_bytes)
                        delta = session_bytes
                    try:
                        _report_progress(
                            on_progress,
                            downloaded=total_done,
                            total=size,
                            session_bytes=delta,
                            started=started,
                        )
                    except BaseException:
                        cancel_event.set()
                        raise

            def write_at(pos: int, chunk: bytes) -> None:
                nonlocal session_bytes
                view = memoryview(chunk)
                written_chunk = 0
                while written_chunk < len(view):
                    n = os.pwrite(fd, view[written_chunk:], pos + written_chunk)
                    if n <= 0:
                        raise OSError("pwrite wrote zero bytes")
                    written_chunk += n
                with state_lock:
                    session_bytes += len(chunk)
                emit_progress()

            def worker_run() -> None:
                local_done: list[int] = []

                def slice_supplier() -> tuple[int, int, int] | None:
                    if local_done:
                        with state_lock:
                            completed.add(local_done.pop())
                            if source_identity:
                                _save_parallel_state(
                                    meta_path, identity=source_identity, size=size,
                                    chunk_size=chunk_size, completed=completed,
                                )
                    item = next_slice()
                    if item is not None:
                        local_done.append(item[0])
                    return item

                source.iter_worker_slices(slice_supplier, write_at, cancel_event)
                if local_done and not cancel_event.is_set():
                    with state_lock:
                        completed.add(local_done.pop())
                        if source_identity:
                            _save_parallel_state(
                                meta_path, identity=source_identity, size=size,
                                chunk_size=chunk_size, completed=completed,
                            )

            emit_progress(force=True)
            worker_count = min(max(1, int(concurrency)), max(1, len(pending)))
            if pending:
                with ThreadPoolExecutor(max_workers=worker_count) as pool:
                    futures = [pool.submit(worker_run) for _ in range(worker_count)]
                    done, not_done = wait(futures, return_when=FIRST_EXCEPTION)
                    for fut in done:
                        exc = fut.exception()
                        if exc is not None:
                            cancel_event.set()
                            for rest in not_done:
                                rest.cancel()
                            wait(not_done)
                            raise exc

            verify = getattr(source, "verify_unchanged", None)
            if callable(verify):
                verify()
            output.flush()
            os.fsync(fd)
            _remove_meta(part_path)
            emit_progress(force=True)
    except Exception:
        raise
    return sha256_file(part_path) if compute_sha256 else ""


def _stage_sequential(
    source: Any,
    *,
    part_path: Path,
    size: int | None,
    max_bytes: int,
    read_size: int,
    on_progress: Callable[[dict[str, Any]], None] | None,
    progress_interval_seconds: float,
    compute_sha256: bool,
) -> tuple[int, str]:
    _remove_meta(part_path)
    descriptor = os.open(part_path, os.O_RDWR | os.O_CREAT, 0o600)
    digest = hashlib.sha256() if compute_sha256 else None
    try:
        with os.fdopen(descriptor, "r+b") as output:
            existing = os.fstat(output.fileno()).st_size
            iter_from = getattr(source, "iter_from", None)
            iter_full = getattr(source, "iter_full", None)
            can_resume = (
                existing > 0
                and size is not None
                and (callable(iter_from) or not callable(iter_full))
            )
            if existing > 0 and (not can_resume or (size is not None and existing > size)):
                os.ftruncate(output.fileno(), 0)
                existing = 0
            if (
                can_resume
                and existing
                and not callable(iter_from)
                and not _seek_source(source, existing)
            ):
                os.ftruncate(output.fileno(), 0)
                existing = 0
            if existing and digest is not None:
                output.seek(0)
                remaining = existing
                while remaining > 0:
                    prefix = output.read(min(1024 * 1024, remaining))
                    if not prefix:
                        break
                    digest.update(prefix)
                    remaining -= len(prefix)
            output.seek(existing)
            started = time.monotonic()
            last_report_at = started
            last_reported_bytes = -1
            written = 0
            if size:
                last_reported_bytes = existing
                _report_progress(
                    on_progress, downloaded=existing, total=size,
                    session_bytes=0, started=started,
                )
            chunks: Iterable[bytes]
            if callable(iter_from):
                chunks = () if (size is not None and existing >= size) else iter_from(existing)
            elif callable(iter_full):
                chunks = iter_full()
            else:
                chunks = iter(lambda: source.read(read_size), b"")
            for chunk in chunks:
                if not chunk:
                    continue
                written += len(chunk)
                total_written = existing + written
                if total_written > max_bytes:
                    raise ValueError(
                        f"Binary transfer exceeds size limit ({max_bytes} bytes)"
                    )
                if size is not None and total_written > size:
                    raise ValueError(
                        f"Binary size changed during transfer: expected {size}, got {total_written}"
                    )
                if digest is not None:
                    digest.update(chunk)
                output.write(chunk)
                if size:
                    now = time.monotonic()
                    if (
                        progress_interval_seconds <= 0
                        or now - last_report_at >= progress_interval_seconds
                        or total_written == size
                    ):
                        last_report_at = now
                        last_reported_bytes = total_written
                        _report_progress(
                            on_progress,
                            downloaded=total_written,
                            total=size,
                            session_bytes=written,
                            started=started,
                        )
            total_written = existing + written
            if size is not None and total_written != size:
                raise ValueError(
                    f"Binary transfer incomplete: expected {size}, got {total_written}"
                )
            if total_written <= 0:
                raise ValueError("Transferred binary file is empty")
            output.flush()
            os.fsync(output.fileno())
            if size and total_written > last_reported_bytes:
                _report_progress(
                    on_progress,
                    downloaded=total_written,
                    total=size,
                    session_bytes=written,
                    started=started,
                )
            return total_written, (digest.hexdigest() if digest is not None else "")
    except Exception:
        raise


def stage_resumable_binary(
    source: Any,
    *,
    target_path: Path,
    part_path: Path,
    size: int | None,
    max_bytes: int,
    chunk_size: int = DEFAULT_FIRMWARE_CHUNK_BYTES,
    concurrency: int = DEFAULT_FIRMWARE_CONCURRENCY,
    read_size: int = DEFAULT_SSH_TRANSFER_READ_BYTES,
    source_identity: str = "",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    progress_interval_seconds: float = 0.5,
    compute_sha256: bool = True,
    auto_publish: bool = False,
    keep_partial_on_error: bool = True,
) -> StagedBinaryResult:
    """Transfer a binary source into resumable staging using unified foundation policy."""
    if size is not None:
        if size <= 0:
            raise ValueError("Binary source is empty")
        if size > max_bytes:
            raise ValueError(f"Binary exceeds limit ({max_bytes} bytes)")

    part_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if size is not None and getattr(source, "supports_parallel_ranges", False):
            digest_hex = _stage_parallel(
                source,
                part_path=part_path,
                size=int(size),
                chunk_size=max(1024 * 1024, int(chunk_size)),
                concurrency=max(1, int(concurrency)),
                source_identity=source_identity,
                on_progress=on_progress,
                compute_sha256=compute_sha256,
            )
            final_size = int(size)
        else:
            final_size, digest_hex = _stage_sequential(
                source,
                part_path=part_path,
                size=int(size) if size is not None else None,
                max_bytes=max_bytes,
                read_size=max(32 * 1024, int(read_size)),
                on_progress=on_progress,
                progress_interval_seconds=progress_interval_seconds,
                compute_sha256=compute_sha256,
            )
        if auto_publish:
            publish_staged_file(part_path, target_path)
        return StagedBinaryResult(
            part_path=part_path,
            target_path=target_path,
            size_bytes=final_size,
            sha256=digest_hex,
        )
    except BaseException:
        if not keep_partial_on_error:
            remove_stage_artifacts(part_path)
        raise


def sweep_stale_stage_partials(
    root: Path,
    *,
    active_run_ids: set[str] | None = None,
    part_prefix: str = ".gms-stage-",
    temp_prefix: str = ".gms-",
    max_age_seconds: int = 1800,
) -> dict[str, int]:
    """Remove abandoned staging partials and sidecar bitmaps under ``root``."""
    removed = 0
    freed = 0
    if not root.is_dir():
        return {"removed_files": 0, "freed_bytes": 0}
    cutoff = time.time() - max(0, max_age_seconds)
    active = active_run_ids or set()
    for run_dir in list(root.iterdir()):
        if not run_dir.is_dir():
            continue
        is_active = run_dir.name in active
        for candidate in list(run_dir.iterdir()):
            name = candidate.name
            is_temp = name.startswith(temp_prefix) and (
                name.endswith(".tmp")
                or name.endswith(".part")
                or name.endswith(f".tmp{STAGE_META_SUFFIX}")
                or name.endswith(f".part{STAGE_META_SUFFIX}")
            )
            if not is_temp or not candidate.is_file():
                continue
            try:
                stat = candidate.stat()
            except OSError:
                continue
            if is_active and (name.startswith(part_prefix)):
                continue
            if stat.st_mtime >= cutoff:
                continue
            try:
                candidate.unlink(missing_ok=True)
                removed += 1
                freed += stat.st_size
            except OSError:
                continue
        if not is_active:
            with contextlib.suppress(OSError):
                run_dir.rmdir()
    return {"removed_files": removed, "freed_bytes": freed}
