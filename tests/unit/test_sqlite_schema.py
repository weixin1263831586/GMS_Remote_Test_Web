import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

import pytest

from foundation.storage import database
from foundation.storage.database import (
    connect_readonly,
    ensure_schema,
    invalidate_schema,
    open_initialized_sqlite,
    open_sqlite,
    open_write_sqlite,
    sqlite_transaction,
)
from foundation.web.error_model import sqlite_dependency_error


def test_transaction_rolls_back_and_closes_connection_after_failure(tmp_path):
    db = tmp_path / 'state.db'
    connection = open_sqlite(db)
    connection.execute('CREATE TABLE entries (id TEXT)')
    with pytest.raises(RuntimeError, match='write failed'), sqlite_transaction(connection) as writer:
        writer.execute("INSERT INTO entries VALUES ('unfinished')")
        raise RuntimeError('write failed')
    with pytest.raises(sqlite3.ProgrammingError, match='closed database'):
        connection.execute('SELECT * FROM entries')
    with closing(open_sqlite(db, readonly=True)) as reader:
        assert reader.execute('SELECT count(*) FROM entries').fetchone()[0] == 0


def test_sqlite_quota_failure_rolls_back_the_entire_write(tmp_path):
    db = tmp_path / 'quota.db'
    with closing(open_sqlite(db)) as conn:
        conn.execute('CREATE TABLE files (payload BLOB)')
    with pytest.raises(sqlite3.OperationalError) as error, sqlite_transaction(open_sqlite(db)) as conn:
        page_count = conn.execute('PRAGMA page_count').fetchone()[0]
        conn.execute(f'PRAGMA max_page_count = {page_count}')
        conn.execute('INSERT INTO files VALUES (?)', (b'first',))
        conn.execute('INSERT INTO files VALUES (zeroblob(1048576))')
    assert sqlite_dependency_error(error.value).message == 'Database storage is full'
    with connect_readonly(db) as conn:
        assert conn.execute('SELECT count(*) FROM files').fetchone()[0] == 0


def test_readonly_connection_denies_writes_with_shared_error(tmp_path):
    db = tmp_path / 'readonly.db'
    with closing(open_sqlite(db)) as conn:
        conn.execute('CREATE TABLE entries (id TEXT)')
    with pytest.raises(sqlite3.OperationalError) as error, connect_readonly(db) as conn:
        conn.execute("INSERT INTO entries VALUES ('denied')")
    assert sqlite_dependency_error(error.value).status_code == 503


def test_readers_initialize_once_without_acquiring_write_lock_again(tmp_path):
    db = tmp_path / 'state.db'
    calls = []

    def initialize(conn):
        calls.append(True)
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE entries (id TEXT)')

    def read():
        conn = sqlite3.connect(db, timeout=1)
        try:
            ensure_schema(conn, db, initialize)
            return conn.execute('SELECT count(*) FROM entries').fetchone()[0]
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lambda _: read(), range(16))) == [0] * 16
    assert calls == [True]
    # An unrelated writer may hold the lock while initialized readers proceed.
    writer = sqlite3.connect(db)
    try:
        writer.execute('BEGIN IMMEDIATE')
        assert read() == 0
    finally:
        writer.close()


def test_failed_initialization_is_not_cached(tmp_path):
    db = tmp_path / 'state.db'
    with sqlite3.connect(db) as conn:
        try:
            ensure_schema(conn, db, lambda _: (_ for _ in ()).throw(ValueError('migration failed')))
        except ValueError:
            pass
        ensure_schema(conn, db, lambda c: c.execute('CREATE TABLE entries (id TEXT)'))
        assert conn.execute('SELECT count(*) FROM entries').fetchone()[0] == 0


def test_rebuilt_file_with_same_inode_is_initialized(tmp_path):
    db = tmp_path / 'state.db'
    calls = []

    def initialize(conn):
        calls.append(True)
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS entries (id TEXT)')

    with closing(sqlite3.connect(db)) as conn:
        ensure_schema(conn, db, initialize)
    inode = db.stat().st_ino
    db.write_bytes(b'')
    assert db.stat().st_ino == inode
    with closing(sqlite3.connect(db)) as conn:
        ensure_schema(conn, db, initialize)
        assert conn.execute('SELECT count(*) FROM entries').fetchone()[0] == 0
    assert len(calls) == 2


def test_restore_invalidation_and_external_ddl_recheck_schema(tmp_path):
    db = tmp_path / 'state.db'
    calls = []

    def initialize(conn):
        calls.append(True)
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS entries (id TEXT)')

    with closing(sqlite3.connect(db)) as conn:
        ensure_schema(conn, db, initialize)
        conn.execute('DROP TABLE entries')
        conn.commit()
        ensure_schema(conn, db, initialize)
        invalidate_schema(db)
        ensure_schema(conn, db, initialize)
    assert len(calls) == 3


def test_write_policy_applies_wal_and_foreign_keys_on_every_connection(tmp_path):
    db = tmp_path / 'policy.db'
    with closing(open_write_sqlite(db)) as conn:
        conn.execute('CREATE TABLE parents (id TEXT PRIMARY KEY)')
        conn.execute('CREATE TABLE children (parent_id TEXT REFERENCES parents(id))')
        conn.commit()
    # Foreign-key enforcement is per connection, so every new write connection re-applies it.
    with closing(open_write_sqlite(db)) as conn:
        assert str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() == 'wal'
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            conn.execute("INSERT INTO children VALUES ('missing')")
    # A plain connection stays neutral: it neither switches the journal nor enforces keys.
    with closing(open_sqlite(tmp_path / 'plain.db')) as conn:
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 0
        assert str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() != 'wal'
    with pytest.raises(ValueError, match='read-only'):
        open_sqlite(db, readonly=True, wal=True)


def test_initialized_connections_carry_the_write_policy(tmp_path):
    db = tmp_path / 'initialized.db'
    with closing(open_initialized_sqlite(db, lambda conn: conn.execute('CREATE TABLE t (id TEXT)'))) as conn:
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() == 'wal'


def test_enabling_foreign_keys_does_not_change_journal_mode(tmp_path):
    database = tmp_path / 'foreign-keys.db'
    with closing(open_sqlite(database, foreign_keys=True)) as conn:
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'
    with closing(open_sqlite(database, readonly=True, foreign_keys=True)) as conn:
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'

def test_cold_journal_lock_retries_without_replaying_schema(monkeypatch):
    connection = Mock()
    journal = Mock()
    journal.fetchone.return_value = ("delete",)
    switched = Mock()
    switched.fetchone.return_value = ("wal",)
    attempts = []

    def execute(sql):
        if sql == "PRAGMA journal_mode":
            return journal
        if sql == "PRAGMA journal_mode=WAL":
            attempts.append(sql)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return switched
        return Mock()

    connection.execute.side_effect = execute
    database._ensure_wal(connection, 1)
    assert len(attempts) == 2
    assert connection.execute.call_args.args == ("PRAGMA busy_timeout=1000",)


def test_cold_journal_lock_respects_zero_timeout():
    connection = Mock()
    attempts = []

    def execute(sql):
        if sql == "PRAGMA journal_mode":
            attempts.append(sql)
            raise sqlite3.OperationalError("database is locked")
        return Mock()

    connection.execute.side_effect = execute
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        database._ensure_wal(connection, 0)
    assert len(attempts) == 1


def test_journal_setup_does_not_retry_non_lock_errors():
    connection = Mock()
    attempts = []

    def execute(sql):
        if sql == "PRAGMA journal_mode":
            attempts.append(sql)
            raise sqlite3.OperationalError("disk I/O error")
        return Mock()

    connection.execute.side_effect = execute
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        database._ensure_wal(connection, 1)
    assert len(attempts) == 1
