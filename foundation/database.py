"""SQLite connections and per-database schema initialization."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def sqlite_transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, and close the owned connection."""
    with closing(connection), connection:
        yield connection


@contextmanager
def connect_sqlite(path: Path | str, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    database_path = Path(path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_transaction(open_sqlite(database_path, timeout=timeout)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        yield connection


_lock = threading.Lock()
_initialized: OrderedDict[Path, tuple[int, ...]] = OrderedDict()
_MAX_DATABASES = 256


def _identity(conn: sqlite3.Connection, path: Path) -> tuple[int, ...]:
    info = path.stat()
    # Schema cookies change on DDL, but ordinary writes leave them alone.
    # A truncated/rebuilt file can keep its inode, so inode alone is insufficient.
    return (
        os.getpid(), info.st_dev, info.st_ino,
        conn.execute('PRAGMA schema_version').fetchone()[0],
        conn.execute('PRAGMA user_version').fetchone()[0],
    )


def invalidate_schema(path: Path) -> None:
    """Invalidate cached schema identity after replacing a database file."""
    with _lock:
        _initialized.pop(Path(path).resolve(), None)


def ensure_schema(
    conn: sqlite3.Connection, path: Path, initialize: Callable[[sqlite3.Connection], object],
) -> None:
    """Check file/schema identity; initializers version migrations with user_version."""
    path = Path(path).resolve()
    identity = _identity(conn, path)
    with _lock:
        if _initialized.get(path) == identity:
            _initialized.move_to_end(path)
            return
        # Another reader may have initialized this file while we waited.
        identity = _identity(conn, path)
        if _initialized.get(path) == identity:
            _initialized.move_to_end(path)
            return
        try:
            initialize(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            _initialized.pop(path, None)
            raise
        _initialized[path] = _identity(conn, path)
        _initialized.move_to_end(path)
        while len(_initialized) > _MAX_DATABASES:
            _initialized.popitem(last=False)


def _readonly_uri(path: Path | str) -> str:
    """Build a ``mode=ro`` URI; the database file must already exist."""
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def open_sqlite(path: Path | str, *, timeout: float = 30, readonly: bool = False) -> sqlite3.Connection:
    """Open a caller-owned connection with row mapping and a busy timeout.

    ``readonly=True`` opens the file through a ``mode=ro`` URI so a reader can
    never create or modify the database; the caller still closes the
    connection (wrap in :func:`contextlib.closing`). Journal and foreign-key
    pragmas stay with :func:`connect_sqlite`, whose managed transaction scope
    is the only place they are toggled.
    """
    if readonly:
        connection = sqlite3.connect(_readonly_uri(path), uri=True, timeout=timeout)
    else:
        connection = sqlite3.connect(path, timeout=timeout)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    except BaseException:
        connection.close()
        raise
    return connection


@contextmanager
def connect_readonly(path: Path | str, *, timeout: float = 5) -> Iterator[sqlite3.Connection]:
    """Managed read-only scope: never commits, always closes."""
    connection = open_sqlite(path, timeout=timeout, readonly=True)
    try:
        yield connection
    finally:
        connection.close()


def open_memory_sqlite() -> sqlite3.Connection:
    """Shared in-memory database for registries used from several threads."""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


def open_initialized_sqlite(
    path: Path, initialize: Callable[[sqlite3.Connection], object], *, timeout: float = 10,
) -> sqlite3.Connection:
    """Open a caller-owned SQLite connection with row mapping and schema validation.

    Preserve the caller's transaction and journal settings; connect_sqlite is
    the separate managed WAL/foreign-key context for callers that need it.
    """
    connection = open_sqlite(path, timeout=timeout)
    try:
        ensure_schema(connection, path, initialize)
    except BaseException:
        connection.close()
        raise
    return connection
