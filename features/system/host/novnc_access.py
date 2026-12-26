"""Short-lived, session-bound grants for noVNC proxy access."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from datetime import timedelta

from features.auth import CurrentUser, auth_service
from foundation.config.runtime_env import env_get
from foundation.observability.timestamps import utc_iso, utc_now
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore


class _NoVNCGrantStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"novnc_access_grants"})

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS novnc_access_grants (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                session_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_novnc_access_scope
            ON novnc_access_grants(user_id, worker_id, expires_at)
            """
        )


def _hash(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


class NoVNCAccessService:
    """Persist noVNC grants in the authentication database.

    Every grant is bound to one authenticated browser session, one user, and
    one Worker.  Keeping grants in SQLite avoids process-local token state while
    their deliberately short lifetime limits replay exposure.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._store_path: str | None = None
        self._store: _NoVNCGrantStore | None = None

    @staticmethod
    def _ttl_seconds() -> int:
        try:
            configured = int(env_get("GMS_NOVNC_TOKEN_TTL_SECONDS", "120"))
        except ValueError:
            configured = 120
        return min(300, max(30, configured))

    def _get_store(self) -> _NoVNCGrantStore:
        current_path = str(auth_service.db_path)
        with self._lock:
            if self._store is None or self._store_path != current_path:
                auth_service.initialize()
                self._store = _NoVNCGrantStore(auth_service.db_path)
                self._store_path = current_path
            return self._store

    def _connect(self) -> sqlite3.Connection:
        return self._get_store()._connect()

    def issue(self, user: CurrentUser, session_token: str, worker_id: str) -> tuple[str, str]:
        if not session_token:
            raise ValueError("当前登录会话无效")
        normalized_worker = str(worker_id or "").strip()
        if not normalized_worker:
            raise ValueError("缺少 Worker 标识")

        token = secrets.token_urlsafe(32)
        now = utc_now()
        expires_at = now + timedelta(seconds=self._ttl_seconds())
        with self._lock, sqlite_transaction(self._connect()) as conn:
            conn.execute(
                """
                DELETE FROM novnc_access_grants
                WHERE revoked_at IS NOT NULL OR expires_at <= ?
                """,
                (utc_iso(now, timespec='auto', zulu=False),),
            )
            conn.execute(
                """
                INSERT INTO novnc_access_grants (
                    token_hash, user_id, worker_id, session_hash,
                    created_at, expires_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    _hash(token),
                    # 会话授权是短时运行时状态，记 actor 而非资源 owner
                    # （ADR 0010）；.actor_id 是 .id 的显式别名。
                    user.actor_id,
                    normalized_worker,
                    _hash(session_token),
                    utc_iso(now, timespec='auto', zulu=False),
                    utc_iso(expires_at, timespec='auto', zulu=False),
                ),
            )
            conn.commit()
        return token, utc_iso(expires_at, timespec='auto', zulu=False)

    def validate(
        self,
        token: str,
        user: CurrentUser,
        session_token: str,
        worker_id: str,
    ) -> bool:
        if not token or not session_token:
            return False
        now = utc_iso(timespec='auto', zulu=False)
        with self._lock, sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM novnc_access_grants
                WHERE token_hash = ?
                  AND user_id = ?
                  AND worker_id = ?
                  AND session_hash = ?
                  AND revoked_at IS NULL
                  AND expires_at > ?
                """,
                (
                    _hash(token),
                    user.actor_id,
                    str(worker_id or "").strip(),
                    _hash(session_token),
                    now,
                ),
            ).fetchone()
        return row is not None


novnc_access_service = NoVNCAccessService()
