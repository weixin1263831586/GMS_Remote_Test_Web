"""Cross-process ownership of independent GMS source writers."""
from contextlib import ExitStack

from foundation.process_sync import release_sync_lock, sync_lock_busy, try_acquire_sync_lock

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


def busy_sources(path):
    """Report held sources without creating lock files or needing write access."""
    return [key for key in SOURCE_KEYS if sync_lock_busy(source_lock(path, key))]
