"""Cross-process, crash-released lock for explicitly requested background syncs.

The file descriptor stays open for the full job lifetime. An exited process
releases the kernel lock automatically, unlike persistent boolean flags.
"""
from __future__ import annotations

import errno
import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO


def try_acquire_sync_lock(path: Path) -> int | None:
    """Acquire a nonblocking, process-wide exclusive lock; None means busy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(descriptor)
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return None
        raise
    return descriptor


def release_sync_lock(descriptor: int) -> None:
    """Unlock and close a lock held throughout the worker's lifetime."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def sync_lock_held(path: Path) -> bool:
    """Return whether another live file descriptor holds this sync lock."""
    descriptor = try_acquire_sync_lock(path)
    if descriptor is None:
        return True
    release_sync_lock(descriptor)
    return False


def sync_lock_busy(path: Path) -> bool:
    """Read-only probe: is the lock held, without creating a file or writing.

    A missing lock file is an unlocked resource, not an error, and a caller
    without write permission can still ask that question. Status paths use this
    instead of opening the file themselves.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return True
            raise
        return False
    finally:
        os.close(descriptor)


@contextmanager
def hold_sync_lock(path: Path):
    """Serialize work that must wait for the previous owner to finish."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


_LOCK = threading.Lock()
_CONTROLLER_LOCKS: dict[Path, tuple[TextIO, int]] = {}


def _reset_controller_locks_after_fork() -> None:
    # Closing the child's duplicate descriptors preserves the parent's locks.
    for handle, _ in _CONTROLLER_LOCKS.values():
        handle.close()
    _CONTROLLER_LOCKS.clear()
    _LOCK.release()


os.register_at_fork(
    before=_LOCK.acquire, after_in_parent=_LOCK.release,
    after_in_child=_reset_controller_locks_after_fork,
)


@contextmanager
def controller_process_lock(data_root: Path) -> Iterator[None]:
    """Lock one runtime data root, with reentry by the owning process."""
    pid = os.getpid()
    path = Path(data_root).resolve() / "controller.lock"
    with _LOCK:
        entry = _CONTROLLER_LOCKS.get(path)
        if entry is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a+", encoding="utf-8")
            try:
                os.fchmod(handle.fileno(), 0o600)
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                handle.seek(0)
                owner = handle.read().strip() or "unknown"
                handle.close()
                raise RuntimeError(
                    f"another GMS Controller already owns {path} (pid={owner})"
                ) from exc
            except BaseException:
                handle.close()
                raise
            try:
                handle.seek(0)
                handle.truncate()
                handle.write(str(pid))
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                raise
            _CONTROLLER_LOCKS[path] = (handle, 1)
        else:
            handle, references = entry
            _CONTROLLER_LOCKS[path] = (handle, references + 1)
    try:
        yield
    finally:
        if os.getpid() == pid:
            with _LOCK:
                handle, references = _CONTROLLER_LOCKS[path]
                if references == 1:
                    del _CONTROLLER_LOCKS[path]
                    handle.close()
                else:
                    _CONTROLLER_LOCKS[path] = (handle, references - 1)
