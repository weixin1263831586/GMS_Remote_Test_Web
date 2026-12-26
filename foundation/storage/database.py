"""SQLite connections and per-database schema initialization."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path


@contextmanager
def sqlite_transaction(
    connection: sqlite3.Connection,
    *,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, and close the owned connection.

    When ``immediate=True``, explicitly acquires a SQLite write reservation via
    ``BEGIN IMMEDIATE`` up front (when not already in a transaction) so a
    read-then-write block respects ``busy_timeout`` instead of failing on lock
    upgrade with ``SQLITE_BUSY``.
    """
    with closing(connection), connection:
        if immediate and not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        yield connection


@contextmanager
def connect_sqlite(
    path: Path | str,
    *,
    timeout: float = 30,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Managed write scope with the shared journal/foreign-key policy."""
    database_path = Path(path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_transaction(
        open_write_sqlite(database_path, timeout=timeout),
        immediate=immediate,
    ) as connection:
        yield connection


_lock = threading.Lock()
_initialized: OrderedDict[Path, tuple[int, ...]] = OrderedDict()
_wal_verified: OrderedDict[Path, tuple[int, int, int]] = OrderedDict()
_MAX_DATABASES = 256


def _file_identity(path: Path | str) -> tuple[Path, tuple[int, int, int]] | None:
    if str(path) == ":memory:":
        return None
    resolved = Path(path).resolve()
    try:
        info = resolved.stat()
    except OSError:
        return None
    if info.st_size == 0:
        return None
    return resolved, (os.getpid(), info.st_dev, info.st_ino)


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
    """Invalidate cached schema and WAL identities after replacing a database file."""
    resolved = Path(path).resolve()
    with _lock:
        _initialized.pop(resolved, None)
        _wal_verified.pop(resolved, None)


def ensure_schema(
    conn: sqlite3.Connection, path: Path, initialize: Callable[[sqlite3.Connection], object],
) -> None:
    """Check file/schema identity; initializers version migrations with user_version."""
    path = Path(path).resolve()
    with _lock:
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


def _is_journal_lock_error(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xff) in (5, 6)  # SQLITE_BUSY / SQLITE_LOCKED, including extended codes
    # Python 3.10 exposes only the SQLite error message.
    return str(error).lower() in ("database is locked", "database table is locked", "database schema is locked")


def _ensure_wal(connection: sqlite3.Connection, timeout: float) -> None:
    """Bound the cold journal-mode race by the configured connection timeout.

    SQLite can report BUSY immediately when competing connections both try
    to change a rollback journal into WAL, even with busy_timeout set.
    Retry only that transient condition; never retry a transaction or DDL.
    """
    deadline = time.monotonic() + timeout
    last_error: sqlite3.OperationalError | None = None
    try:
        # Always attempt once, including for a zero timeout. Subsequent attempts
        # must stay within the same operation deadline, not a periodic loop.
        while last_error is None or time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            connection.execute(f"PRAGMA busy_timeout={int(remaining * 1000)}")
            try:
                mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode or "").lower() != "wal":
                    connection.execute("PRAGMA journal_mode=WAL").fetchone()
                return
            except sqlite3.OperationalError as error:
                remaining = deadline - time.monotonic()
                if not _is_journal_lock_error(error) or remaining <= 0:
                    raise
                last_error = error
                time.sleep(min(0.05, remaining))
        if last_error is None:
            raise sqlite3.OperationalError("database is locked while enabling WAL mode")
        raise last_error
    finally:
        with suppress(sqlite3.Error):
            connection.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")


def _apply_connection_policy(
    connection: sqlite3.Connection,
    *,
    wal: bool,
    foreign_keys: bool,
    timeout: float,
    path: Path | str | None = None,
) -> None:
    """Switch the file to WAL once, then enable per-connection FK enforcement.

    ``journal_mode`` is a property of the database file that survives the
    connection, so it is verified once per process/inode and cached; skipping
    redundant PRAGMA round-trips avoids lock traffic on every open.
    """
    if wal:
        ident = _file_identity(path) if path is not None else None
        needs_wal = True
        if ident is not None:
            resolved, key = ident
            with _lock:
                if _wal_verified.get(resolved) == key:
                    _wal_verified.move_to_end(resolved)
                    needs_wal = False
        if needs_wal:
            _ensure_wal(connection, timeout)
            post_ident = _file_identity(path) if path is not None else None
            if post_ident is not None:
                resolved, key = post_ident
                with _lock:
                    _wal_verified[resolved] = key
                    _wal_verified.move_to_end(resolved)
                    while len(_wal_verified) > _MAX_DATABASES:
                        _wal_verified.popitem(last=False)
        connection.execute("PRAGMA synchronous=NORMAL")
    if foreign_keys:
        connection.execute("PRAGMA foreign_keys=ON")


def open_sqlite(
    path: Path | str, *, timeout: float = 30, readonly: bool = False,
    wal: bool = False, foreign_keys: bool = False,
) -> sqlite3.Connection:
    """Open a caller-owned connection with an explicit connection policy.

    Every connection gets row mapping and a busy timeout. ``wal`` and
    ``foreign_keys`` opt into the write policy: a SQLite database file that is
    written by several processes should use WAL, and foreign-key enforcement is
    per connection, so it must be requested on every write connection of a
    schema that declares references.

    ``readonly=True`` opens the file through a ``mode=ro`` URI so a reader can
    never create or modify the database; it cannot switch journal mode, so
    ``wal`` is rejected there. The caller still closes the connection (wrap in
    :func:`contextlib.closing`).
    """
    if readonly and wal:
        raise ValueError("a read-only SQLite connection cannot change journal mode")
    if readonly:
        connection = sqlite3.connect(_readonly_uri(path), uri=True, timeout=timeout)
    else:
        # Use IMMEDIATE isolation on WAL write connections so implicit DML
        # transactions acquire the writer lock up front (honoring busy_timeout)
        # while still permitting explicit ``BEGIN IMMEDIATE`` before SELECTs.
        isolation = "IMMEDIATE" if wal else ""
        connection = sqlite3.connect(path, timeout=timeout, isolation_level=isolation)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA cache_size=-8000")
        _apply_connection_policy(
            connection, wal=wal, foreign_keys=foreign_keys, timeout=timeout, path=path,
        )
    except BaseException:
        connection.close()
        raise
    return connection


def open_write_sqlite(
    path: Path | str, *, timeout: float = 30, foreign_keys: bool = True,
) -> sqlite3.Connection:
    """Caller-owned connection with the platform write policy (WAL + FK checks).

    Use this instead of ``open_sqlite(path)`` inside ``sqlite_transaction`` for
    a database this process writes, so the journal mode and foreign-key
    enforcement are identical for Web, Worker and CLI writers.
    """
    return open_sqlite(path, timeout=timeout, wal=True, foreign_keys=foreign_keys)


@contextmanager
def connect_readonly(path: Path | str, *, timeout: float = 5) -> Iterator[sqlite3.Connection]:
    """Managed read-only scope: never commits, always closes."""
    connection = open_sqlite(path, timeout=timeout, readonly=True)
    try:
        yield connection
    finally:
        connection.close()


def open_memory_sqlite(*, foreign_keys: bool = True) -> sqlite3.Connection:
    """Shared in-memory database for registries used from several threads."""
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    if foreign_keys:
        connection.execute("PRAGMA foreign_keys=ON")
    return connection


def open_initialized_sqlite(
    path: Path, initialize: Callable[[sqlite3.Connection], object], *, timeout: float = 10,
    foreign_keys: bool = True,
) -> sqlite3.Connection:
    """Open a caller-owned connection with the write policy and a valid schema.

    These databases are written by more than one process (Web, Worker, CLI), so
    the connection uses the shared WAL and foreign-key policy before the schema
    check runs. The caller owns the connection and its transactions.
    """
    connection = open_write_sqlite(path, timeout=timeout, foreign_keys=foreign_keys)
    try:
        ensure_schema(connection, path, initialize)
    except BaseException:
        connection.close()
        raise
    return connection
