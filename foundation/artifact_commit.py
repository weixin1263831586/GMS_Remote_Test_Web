"""Artifact publication protocol shared by long-running producers.

A producer writes into a staged directory or file next to the visible one.
Publication keeps the previous artifact as ``<staged>.previous`` until the
caller's durable commit is confirmed, so a crash at any point leaves either
the old artifact or a backup that :func:`reconcile_published_directory` or
:func:`reconcile_published_file` can resolve.

A first publication has no previous tree to keep. It still needs a durable,
filesystem-visible record that a swap is in flight, otherwise a crash between
the rename and the durable commit leaves a visible tree that no backup
distinguishes from a completed publication. That record is
``<staged>.publishing``: an empty marker directory created before the swap and
removed once the outcome is settled.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable


BACKUP_SUFFIX = '.previous'
PENDING_SUFFIX = '.publishing'
SIDECAR_SUFFIXES = (BACKUP_SUFFIX, PENDING_SUFFIX)


def backup_path(staged: str) -> str:
    return staged + BACKUP_SUFFIX


def pending_path(staged: str) -> str:
    return staged + PENDING_SUFFIX


def publication_sidecar_suffixes() -> tuple[str, ...]:
    """Suffixes of publication bookkeeping entries next to a staged tree."""
    return SIDECAR_SUFFIXES


def _remove_pending(staged: str) -> None:
    pending = pending_path(staged)
    if os.path.lexists(pending):
        os.rmdir(pending)


def _discard_backup(path: str, *, directory: bool) -> None:
    if directory:
        shutil.rmtree(path, ignore_errors=True)
        return
    with contextlib.suppress(OSError):
        os.remove(path)


def _sync_path(path: str, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_staged(path: str, *, directory: bool) -> None:
    if directory:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    _sync_staged(entry.path, directory=True)
                elif entry.is_file(follow_symlinks=False):
                    _sync_path(entry.path)
    _sync_path(path, directory=directory)


def _publish_artifact(
    staged: str,
    target: str,
    *,
    commit: Callable[[], bool],
    committed: Callable[[], bool | None],
    directory: bool,
    authorize: Callable[[], bool] | None,
) -> bool:
    """Swap ``staged`` into ``target`` and run the durable ``commit``.

    ``commit`` returns False when the durable record rejects the publication.
    After a failed ``commit`` (including an exception raised after the database
    already committed), ``committed`` decides: True keeps the new artifact,
    False restores the previous artifact, None means ownership changed and
    every artifact is preserved for reconciliation. Returns True when the new
    artifact is visible.
    """
    backup = backup_path(staged)
    pending = pending_path(staged)
    if os.path.lexists(backup) or os.path.lexists(pending):
        raise OSError('Unreconciled artifact backup')
    _sync_staged(staged, directory=directory)
    parents = tuple(dict.fromkeys(os.path.dirname(os.path.abspath(path)) for path in (staged, target)))
    if authorize is not None and not authorize():
        return False
    previous = os.path.lexists(target)
    if previous:
        os.rename(target, backup)
    else:
        # Durable first-publication intent: without it an interrupted swap is
        # indistinguishable from a finished one.
        os.mkdir(pending, 0o700)
    published = False
    try:
        # Persist recovery evidence before exposing a new artifact.
        for parent in parents:
            _sync_path(parent, directory=True)
        os.rename(staged, target)
        published = True
        # The database receipt may outlive this process and the filesystem cache.
        for parent in parents:
            _sync_path(parent, directory=True)
        if not commit():
            raise ValueError('Artifact commit was rejected')
    except Exception:
        if not published:
            _remove_pending(staged)
            if previous:
                os.rename(backup, target)
            raise
        state = committed()
        if state:
            _remove_pending(staged)
            if previous:
                _discard_backup(backup, directory=directory)
            return True
        if state is None:
            raise
        os.rename(target, staged)
        if previous:
            os.rename(backup, target)
        else:
            _remove_pending(staged)
        raise
    _remove_pending(staged)
    if previous:
        _discard_backup(backup, directory=directory)
    return True


def publish_directory(
    staged: str,
    target: str,
    *,
    commit: Callable[[], bool],
    committed: Callable[[], bool | None],
    authorize: Callable[[], bool] | None = None,
) -> bool:
    """Publish a staged directory. A rejected commit restores the previous tree."""
    return _publish_artifact(
        staged, target, commit=commit, committed=committed, directory=True, authorize=authorize,
    )


def publish_file(
    staged: str,
    target: str,
    *,
    commit: Callable[[], bool],
    committed: Callable[[], bool | None],
    authorize: Callable[[], bool] | None = None,
) -> bool:
    """Publish one staged file. A rejected commit restores the previous file."""
    if os.path.islink(staged) or not os.path.isfile(staged):
        raise OSError('Invalid artifact publication path')
    if os.path.lexists(target) and (os.path.islink(target) or not os.path.isfile(target)):
        raise OSError('Invalid artifact publication path')
    return _publish_artifact(
        staged, target, commit=commit, committed=committed, directory=False, authorize=authorize,
    )


def _path_is_artifact(path: str, *, directory: bool) -> bool:
    if os.path.islink(path):
        return False
    return os.path.isdir(path) if directory else os.path.isfile(path)


def _reconcile_published(
    staged: str,
    target: str,
    *,
    committed: bool,
    readable: Callable[[str], bool],
    directory: bool,
) -> None:
    backup = backup_path(staged)
    pending = pending_path(staged)
    first_publication = os.path.lexists(pending)
    if not os.path.lexists(backup) and not first_publication:
        return
    inspected = (target, staged) + ((backup,) if os.path.lexists(backup) else ())
    for path in inspected:
        if os.path.lexists(path) and not _path_is_artifact(path, directory=directory):
            raise OSError('Invalid artifact publication path')
    if first_publication and not _path_is_artifact(pending, directory=True):
        raise OSError('Invalid artifact publication path')
    if committed:
        if not readable(target):
            raise OSError('Committed artifact is not readable')
        if not first_publication:
            if directory:
                shutil.rmtree(backup)
            else:
                os.remove(backup)
        _remove_pending(staged)
        return
    if os.path.lexists(target):
        if os.path.lexists(staged):
            raise OSError('Ambiguous interrupted artifact publication')
        os.rename(target, staged)
    if not first_publication:
        os.rename(backup, target)
    _remove_pending(staged)


def reconcile_published_directory(
    staged: str,
    target: str,
    *,
    committed: bool,
    readable: Callable[[str], bool],
) -> None:
    """Resolve an interrupted :func:`publish_directory` for one staged tree.

    A durable commit authorizes deleting the backup once ``target`` is readable.
    Otherwise the previous tree is restored and the staged tree is kept. When
    only a first-publication marker exists, the visible tree never had a
    predecessor: an uncommitted swap goes back to ``staged``.
    """
    _reconcile_published(
        staged, target, committed=committed, readable=readable, directory=True,
    )


def reconcile_published_file(
    staged: str,
    target: str,
    *,
    committed: bool,
    readable: Callable[[str], bool],
) -> None:
    """Resolve an interrupted :func:`publish_file` for one staged file.

    The decision matches :func:`reconcile_published_directory`: a durable
    commit drops the backup once ``target`` is readable, and an uncommitted
    swap restores the previous file.
    """
    _reconcile_published(
        staged, target, committed=committed, readable=readable, directory=False,
    )
