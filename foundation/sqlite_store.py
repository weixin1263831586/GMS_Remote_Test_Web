"""Shared SQLite store base class for transactional domain repositories.

Eliminates repeated ``__init__`` / ``_schema_lock`` / ``_open_connection`` /
``_connect`` (missing-table self-heal) / ``BEGIN IMMEDIATE`` migration
boilerplate across feature stores while delegating all SQLite connections to
``foundation.database``.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from foundation.database import connect_readonly, open_write_sqlite, sqlite_transaction


def ensure_columns(
    conn: sqlite3.Connection,
    table: str,
    column_defs: dict[str, str],
    *,
    return_added: bool = False,
) -> set[str]:
    """Idempotently add missing columns to ``table``.

    Returns the full post-migration column set by default, or only the newly
    added column names when ``return_added=True``.
    """
    existing = {
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    added: set[str] = set()
    for column_name, ddl_tail in column_defs.items():
        if column_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} {ddl_tail}")
            existing.add(column_name)
            added.add(column_name)
    return added if return_added else existing


class SqliteStore:
    """Base class for process-safe, self-healing SQLite feature stores.

    Subclasses declare ``_REQUIRED_TABLES`` and override :meth:`_apply_schema`.
    Optional class attributes:
    - ``_SCHEMA_VERSION``: optional ``PRAGMA user_version`` target enforced on init and connect.
    - ``_FILE_MODE``: chmod mode applied after schema init (e.g. ``0o600``).
    - ``_BEGIN_IMMEDIATE_SCHEMA``: serialize DDL under ``BEGIN IMMEDIATE`` (default True).
    - ``_TIMEOUT``: write connection busy timeout in seconds (default 30.0).
    """

    _REQUIRED_TABLES: frozenset[str] = frozenset()
    _SCHEMA_VERSION: int | None = None
    _FILE_MODE: int | None = None
    _BEGIN_IMMEDIATE_SCHEMA: bool = True
    _TIMEOUT: float = 30.0

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._schema_lock = threading.RLock()
        self._verified_schema_identity: tuple[int, int, int, int, int] | None = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        """Create tables, indexes, and idempotent migrations on ``conn``."""
        raise NotImplementedError

    def _open_connection(self) -> sqlite3.Connection:
        if not self.db_path.parent.is_dir():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return open_write_sqlite(self.db_path, timeout=self._TIMEOUT)

    def _schema_identity(
        self, conn: sqlite3.Connection
    ) -> tuple[int, int, int, int, int] | None:
        try:
            info = self.db_path.stat()
        except OSError:
            return None
        if info.st_size == 0:
            return None
        schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        user_version = (
            int(conn.execute("PRAGMA user_version").fetchone()[0])
            if self._SCHEMA_VERSION is not None
            else 0
        )
        return (os.getpid(), info.st_dev, info.st_ino, schema_version, user_version)

    def _init_schema(self) -> None:
        with self._schema_lock, sqlite_transaction(self._open_connection()) as conn:
            if self._BEGIN_IMMEDIATE_SCHEMA:
                conn.execute("BEGIN IMMEDIATE")
            self._apply_schema(conn)
            if self._SCHEMA_VERSION is not None:
                conn.execute(f"PRAGMA user_version = {int(self._SCHEMA_VERSION)}")
            self._verified_schema_identity = self._schema_identity(conn)
        if self._FILE_MODE is not None and self.db_path.exists():
            os.chmod(self.db_path, self._FILE_MODE)

    # Compatibility alias for stores whose callers/tests invoke ``_initialize()``.
    _initialize = _init_schema

    def _connect(self) -> sqlite3.Connection:
        conn = self._open_connection()
        try:
            identity = self._schema_identity(conn)
            if identity is not None and identity == self._verified_schema_identity:
                return conn
            needs_init = False
            if self._REQUIRED_TABLES:
                existing_tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if not self._REQUIRED_TABLES.issubset(existing_tables):
                    needs_init = True
            if not needs_init and self._SCHEMA_VERSION is not None:
                current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if current_version < self._SCHEMA_VERSION:
                    needs_init = True
            if needs_init:
                conn.close()
                self._init_schema()
                conn = self._open_connection()
                identity = self._schema_identity(conn)
            if identity is not None:
                self._verified_schema_identity = identity
            return conn
        except BaseException:
            conn.close()
            raise

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Open a self-healing write connection wrapped in a transaction."""
        with sqlite_transaction(self._connect()) as conn:
            yield conn

    @contextmanager
    def _readonly(self, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
        """Open a managed read-only connection against ``self.db_path``."""
        with connect_readonly(self.db_path, timeout=timeout) as conn:
            yield conn


__all__ = [
    "SqliteStore",
    "ensure_columns",
]
