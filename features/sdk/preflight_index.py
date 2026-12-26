"""Cross-process singleflight and owner-scoped preflight/SDK identity index.

Coordinates concurrent SSH probes and compatibility checks across worker
processes using ``foundation.proc.sync.hold_sync_lock`` and persists
verified non-secret results in an atomic SQLite WAL index under ``data_root``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundation import config as _config
from foundation.observability.timestamps import try_parse_utc, utc_iso, utc_now
from foundation.proc.sync import hold_sync_lock, sync_lock_busy
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore


_METRICS_LOCK = threading.Lock()
_METRICS: dict[str, int] = {
    "hits": 0,
    "misses": 0,
    "coalesced": 0,
    "evictions": 0,
    "ssh_calls": 0,
    "latency_ms_total": 0,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS preflight_index (
    cache_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    namespace_digest TEXT NOT NULL,
    workspace TEXT NOT NULL,
    source_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_preflight_index_owner_ws
    ON preflight_index (owner_id, source_id, workspace);
CREATE INDEX IF NOT EXISTS idx_preflight_index_expires
    ON preflight_index (expires_at);
"""

_MAX_INDEX_ENTRIES = 2048

# Hygiene bounds: the sweep runs at most once per interval per process, only a
# bounded slice of rows and lock files per pass, and lock files must be idle
# well beyond any real preflight duration before deletion is even considered.
_MAINTENANCE_INTERVAL_SECONDS = 600.0
_EXPIRED_ROW_BATCH = 64
_LOCK_FILE_SCAN_LIMIT = 256
_LOCK_FILE_MIN_AGE_SECONDS = 3600.0

_LAST_MAINTENANCE = 0.0


def _bump_metric(name: str, delta: int = 1) -> None:
    with _METRICS_LOCK:
        _METRICS[name] = _METRICS.get(name, 0) + int(delta)


def get_preflight_index_metrics() -> dict[str, int]:
    """Return process-local counters for SDK/preflight singleflight & cache reuse."""
    with _METRICS_LOCK:
        return dict(_METRICS)


def reset_preflight_index_metrics() -> None:
    global _LAST_MAINTENANCE
    with _METRICS_LOCK:
        for key in list(_METRICS):
            _METRICS[key] = 0
    _LAST_MAINTENANCE = 0.0


def prune_expired_preflight_rows(*, limit: int = _EXPIRED_ROW_BATCH, now: str | None = None) -> int:
    """Delete one bounded batch of expired cache rows (own transactions only)."""
    stamp = now or utc_iso(utc_now())
    with _open_index() as conn, sqlite_transaction(conn):
        cursor = conn.execute(
            "DELETE FROM preflight_index WHERE cache_key IN "
            "(SELECT cache_key FROM preflight_index WHERE expires_at <= ? LIMIT ?)",
            (stamp, max(1, int(limit))),
        )
        removed = int(cursor.rowcount or 0)
    if removed:
        _bump_metric("evictions", removed)
    return removed


def prune_stale_preflight_lock_files(
    *,
    min_age_seconds: float = _LOCK_FILE_MIN_AGE_SECONDS,
    scan_limit: int = _LOCK_FILE_SCAN_LIMIT,
) -> int:
    """Remove leftover singleflight lock files no live descriptor holds.

    Kernel flocks vanish with their process, but the small lock files stay
    behind. Only files idle for at least ``min_age_seconds`` are candidates and
    every candidate is probed with ``sync_lock_busy`` first, so a lock file
    whose loader is still running — even an unusually long one — is never
    deleted. A file turning lockable between probe and unlink only costs a
    temporary coalesce miss: the fresh writer recreates the path and the
    committed cache row stays correct.
    """
    lock_dir = _index_root() / "locks"
    if not lock_dir.is_dir():
        return 0
    cutoff = time.time() - max(0.0, float(min_age_seconds))
    removed = 0
    for candidate in sorted(lock_dir.glob("*.lock"))[: max(0, int(scan_limit))]:
        try:
            if candidate.stat().st_mtime > cutoff or sync_lock_busy(candidate):
                continue
            candidate.unlink()
        except (FileNotFoundError, OSError):
            continue
        removed += 1
    if removed:
        _bump_metric("evictions", removed)
    return removed


def _maintenance_sweep() -> None:
    """Rate-limited hygiene pass over expired rows and stale lock files."""
    global _LAST_MAINTENANCE
    started = time.monotonic()
    if started - _LAST_MAINTENANCE < _MAINTENANCE_INTERVAL_SECONDS:
        return
    _LAST_MAINTENANCE = started
    prune_expired_preflight_rows()
    prune_stale_preflight_lock_files()


def _index_root() -> Path:
    return Path(_config.settings.data_root) / "sdk"


def _db_path() -> Path:
    path = _index_root() / "preflight_index.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _lock_path(cache_key: str) -> Path:
    lock_dir = _index_root() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{cache_key[:24]}.lock"


class _PreflightIndexStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"preflight_index"})
    _TIMEOUT = 30.0

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(_SCHEMA)


_INDEX_STORE_LOCK = threading.Lock()
_INDEX_STORES: dict[str, _PreflightIndexStore] = {}


def _get_index_store(path: Path) -> _PreflightIndexStore:
    key = str(path.resolve())
    with _INDEX_STORE_LOCK:
        store = _INDEX_STORES.get(key)
        if store is None:
            store = _PreflightIndexStore(path)
            _INDEX_STORES[key] = store
        return store


@contextmanager
def _open_index():
    conn = _get_index_store(_db_path())._connect()
    try:
        yield conn
    finally:
        conn.close()


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_fresh(
    conn: sqlite3.Connection, cache_key: str, owner_id: str, namespace_digest: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT owner_id, namespace_digest, payload_json, expires_at FROM preflight_index WHERE cache_key = ?",
        (cache_key,),
    ).fetchone()
    if row is None:
        return None
    row_owner, row_ns, payload_json, expires_raw = row
    if row_owner != owner_id or row_ns != namespace_digest:
        return None
    expires_at = try_parse_utc(expires_raw)
    if expires_at is None or expires_at <= utc_now():
        with sqlite_transaction(conn):
            conn.execute("DELETE FROM preflight_index WHERE cache_key = ?", (cache_key,))
        _bump_metric("evictions")
        return None
    try:
        parsed = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def cross_process_preflight_cached(
    *,
    kind: str,
    owner_id: str,
    namespace: Any,
    key_parts: Any,
    ttl_seconds: float,
    loader: Callable[[], dict[str, Any]],
    workspace: str = "",
    source_id: str = "",
    refresh: bool = False,
    parser_version: str = "v1",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve ``loader()`` with cross-process singleflight and SQLite caching.

    - Unscoped callers (empty ``owner_id``) still get short burst singleflight
      inside the file lock against an isolated ``_unscoped`` slot only during
      concurrent waiters, without reading cross-user cached rows when ``ttl_seconds <= 0``.
    - Scoped callers (non-empty ``owner_id``) reuse fresh cached rows across
      processes and never share entries across owners or changed provider configs.
    """
    started = time.monotonic()
    ns_digest = _canonical_digest(namespace)
    effective_owner = str(owner_id or "")
    effective_ttl = max(0.0, float(ttl_seconds or 0.0))
    cache_key = _canonical_digest({
        "kind": kind,
        "owner_id": effective_owner,
        "namespace": ns_digest,
        "key": key_parts,
        "parser_version": parser_version,
    })

    _maintenance_sweep()

    if not refresh and effective_owner and effective_ttl > 0:
        with _open_index() as conn:
            cached = _read_fresh(conn, cache_key, effective_owner, ns_digest)
            if cached is not None:
                _bump_metric("hits")
                _bump_metric("latency_ms_total", int((time.monotonic() - started) * 1000))
                return cached, {"cache_status": "hit", "cache_key": cache_key}

    lock_target = _lock_path(cache_key)
    with hold_sync_lock(lock_target):
        # Double-check after acquiring the cross-process lock: concurrent waiters
        # coalesce onto the winner's freshly committed result without invoking SSH again.
        if not refresh and (effective_ttl > 0 or not effective_owner):
            with _open_index() as conn:
                cached = _read_fresh(conn, cache_key, effective_owner, ns_digest)
                if cached is not None:
                    _bump_metric("coalesced")
                    _bump_metric("latency_ms_total", int((time.monotonic() - started) * 1000))
                    return cached, {"cache_status": "coalesced", "cache_key": cache_key}

        _bump_metric("misses")
        _bump_metric("ssh_calls")
        result = loader()
        now = utc_now()
        # Unscoped callers write a tiny 2-second burst row solely so simultaneous
        # lock-waiters coalesce without exceeding the singleflight burst window.
        store_ttl = effective_ttl if effective_owner else 2.0
        if store_ttl > 0:
            expires = now + timedelta(seconds=store_ttl)
            payload_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            with _open_index() as conn, sqlite_transaction(conn):
                conn.execute(
                    """
                    INSERT INTO preflight_index
                        (cache_key, kind, owner_id, namespace_digest, workspace, source_id, payload_json, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at,
                        owner_id = excluded.owner_id,
                        namespace_digest = excluded.namespace_digest
                    """,
                    (
                        cache_key, kind, effective_owner, ns_digest,
                        str(workspace or ""), str(source_id or ""),
                        payload_json, utc_iso(now), utc_iso(expires),
                    ),
                )
                count_row = conn.execute("SELECT COUNT(*) FROM preflight_index").fetchone()
                total = int(count_row[0]) if count_row else 0
                if total > _MAX_INDEX_ENTRIES:
                    excess = total - _MAX_INDEX_ENTRIES
                    cur = conn.execute(
                        "DELETE FROM preflight_index WHERE cache_key IN "
                        "(SELECT cache_key FROM preflight_index ORDER BY expires_at ASC LIMIT ?)",
                        (excess,),
                    )
                    _bump_metric("evictions", cur.rowcount or 0)
        _bump_metric("latency_ms_total", int((time.monotonic() - started) * 1000))
        return result, {"cache_status": "miss", "cache_key": cache_key}


def invalidate_sdk_preflight_cache(
    *, owner_id: str = "", source_id: str = "", workspace: str = "",
) -> int:
    """Delete cached entries matching optional owner/source/workspace filters."""
    clauses: list[str] = []
    params: list[str] = []
    if owner_id:
        clauses.append("owner_id = ?")
        params.append(owner_id)
    if source_id:
        clauses.append("source_id = ?")
        params.append(source_id)
    if workspace:
        clauses.append("workspace = ?")
        params.append(workspace)
    sql = "DELETE FROM preflight_index"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    with _open_index() as conn, sqlite_transaction(conn):
        cur = conn.execute(sql, tuple(params))
        removed = int(cur.rowcount or 0)
    if removed:
        _bump_metric("evictions", removed)
    return removed


def invalidate_sdk_preflight_cache_if_stale(
    *,
    kind: str,
    owner_id: str,
    namespace: Any,
    key_parts: Any,
    workspace: str = "",
    source_id: str = "",
    parser_version: str = "v1",
) -> bool:
    """Evict one cache key only when its row is already expired or absent.

    The v1 identity change rules (Manifest / HEAD / Remote / Patchset) are
    hashed into the namespace/key parts by every caller, so a content change
    always lands on a fresh key; this helper handles the remaining stale-row
    case, and the returned flag lets tests prove both invalidation paths.
    """
    ns_digest = _canonical_digest(namespace)
    effective_owner = str(owner_id or "")
    cache_key = _canonical_digest({
        "kind": kind,
        "owner_id": effective_owner,
        "namespace": ns_digest,
        "key": key_parts,
        "parser_version": parser_version,
    })
    with _open_index() as conn, sqlite_transaction(conn):
        row = conn.execute(
            "SELECT owner_id, namespace_digest, expires_at FROM preflight_index WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if (
            row is None
            or row["owner_id"] != effective_owner
            or row["namespace_digest"] != ns_digest
            or _row_expired(row["expires_at"])
        ):
            conn.execute("DELETE FROM preflight_index WHERE cache_key = ?", (cache_key,))
            _bump_metric("evictions")
            return True
        return False


def _row_expired(expires_raw: str) -> bool:
    expires_at = try_parse_utc(expires_raw)
    return expires_at is None or expires_at <= utc_now()
