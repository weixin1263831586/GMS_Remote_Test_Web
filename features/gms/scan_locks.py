"""Cross-process ownership of independent GMS source writers."""
import errno
import fcntl
import os
from contextlib import ExitStack

from foundation.process_sync import release_sync_lock, try_acquire_sync_lock

from .sources import SOURCE_KEYS, select_sources


def source_lock(path, key):
    if key not in SOURCE_KEYS:
        raise ValueError('unknown scan source')
    return path.with_suffix(f'.{key}.sync.lock')


def acquire_sources(path, keys):
    """Acquire the entire requested set or release every partial acquisition."""
    with ExitStack() as rollback:
        descriptors = {}
        for source in select_sources(keys):
            fd = try_acquire_sync_lock(source_lock(path, source.key))
            if fd is None:
                return None
            descriptors[source.key] = fd
            rollback.callback(release_sync_lock, fd)
        rollback.pop_all()
        return descriptors


def release_sources(descriptors):
    for fd in descriptors.values():
        release_sync_lock(fd)


def _held(path):
    # Status probes must not create lock files or require write permissions.
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return True
            raise
        return False
    finally:
        os.close(fd)


def busy_sources(path):
    return [key for key in SOURCE_KEYS if _held(source_lock(path, key))]
