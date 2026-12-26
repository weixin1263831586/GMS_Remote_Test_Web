"""Shared locking, checksum-verified download, and atomic swap for pinned lazy runtimes."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from foundation.net.outbound import open_pinned_outbound_url


class PinnedArchiveError(RuntimeError):
    """Typed failure from downloading or verifying a pinned upstream runtime archive."""

    def __init__(self, code: str, message: str, *, expected: object = None, actual: object = None):
        super().__init__(message)
        self.code = code
        self.expected = expected
        self.actual = actual


@contextmanager
def exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an advisory cross-process exclusive lock on ``lock_path``."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def download_pinned_archive(
    url: str,
    destination: Path,
    *,
    expected_sha256: str,
    max_bytes: int,
    exact_bytes: int | None = None,
    timeout: float = 90,
    opener: Callable | None = None,
    user_agent: str = "GMS-Remote-Test/1.0",
    chunk_size: int = 1024 * 1024,
) -> int:
    """Download ``url`` into ``destination`` atomically after verifying size and SHA-256."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".pinned-", suffix=".download", dir=destination.parent)
    temporary = Path(temp_name)

    def _open():
        if opener is None or opener is open_pinned_outbound_url:
            return open_pinned_outbound_url(url, timeout=timeout, user_agent=user_agent)
        return opener(url, timeout=timeout)

    digest = hashlib.sha256()
    size = 0
    try:
        try:
            with os.fdopen(fd, "wb") as output, _open() as response:
                while chunk := response.read(chunk_size):
                    size += len(chunk)
                    if size > max_bytes:
                        raise PinnedArchiveError(
                            "size_exceeded",
                            f"pinned archive exceeded maximum size ({max_bytes} bytes)",
                            expected=max_bytes,
                            actual=size,
                        )
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
        except PinnedArchiveError:
            raise
        except Exception as exc:
            raise PinnedArchiveError("download_failed", str(exc)) from exc

        if exact_bytes is not None and size != exact_bytes:
            raise PinnedArchiveError(
                "size_mismatch",
                f"pinned archive size mismatch: expected {exact_bytes}, got {size}",
                expected=exact_bytes,
                actual=size,
            )
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != expected_sha256:
            raise PinnedArchiveError(
                "checksum_mismatch",
                f"pinned archive SHA-256 mismatch: expected {expected_sha256}, got {actual_sha256}",
                expected=expected_sha256,
                actual=actual_sha256,
            )
        os.replace(temporary, destination)
        return size
    finally:
        temporary.unlink(missing_ok=True)


def replace_directory_atomically(staged: Path, target: Path, *, backup: Path | None = None) -> None:
    """Publish ``staged`` at ``target`` with optional backup rollback on rename failure."""
    staged = Path(staged)
    target = Path(target)
    if backup is None:
        if target.exists():
            shutil.rmtree(target)
        os.replace(staged, target)
        return
    backup = Path(backup)
    if backup.exists():
        shutil.rmtree(backup)
    if target.exists():
        os.replace(target, backup)
    try:
        os.replace(staged, target)
    except OSError:
        if backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    else:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
