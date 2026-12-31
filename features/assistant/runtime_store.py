"""Durable process-safe SqliteStore for Assistant planning checkpoints and native sessions."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from foundation.config import settings
from foundation.storage.sqlite_store import SqliteStore
from foundation.storage.store_registry import process_store_registry


class AssistantRuntimeStore(SqliteStore):
    """Stores planning recovery checkpoints and native multi-turn message history."""

    _REQUIRED_TABLES = frozenset({
        "assistant_planning_checkpoints",
        "assistant_native_sessions",
    })
    _FILE_MODE = 0o600

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS assistant_planning_checkpoints (
                session_id TEXT PRIMARY KEY,
                retry_id TEXT NOT NULL,
                expires_at REAL NOT NULL,
                owner_id TEXT NOT NULL,
                workspace_json TEXT NOT NULL,
                state_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_assistant_planning_checkpoints_expires
                ON assistant_planning_checkpoints(expires_at);
            CREATE TABLE IF NOT EXISTS assistant_native_sessions (
                session_id TEXT PRIMARY KEY,
                expires_at REAL NOT NULL,
                messages_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_assistant_native_sessions_expires
                ON assistant_native_sessions(expires_at);
            """
        )

    def save_checkpoint(
        self,
        session_id: str,
        retry_id: str,
        expires_at: float,
        owner_id: str,
        workspace_json: str,
        state_json: str,
    ) -> None:
        with self.write_transaction() as conn:
            conn.execute(
                "DELETE FROM assistant_planning_checkpoints WHERE expires_at <= ?",
                (time.time(),),
            )
            conn.execute(
                """INSERT OR REPLACE INTO assistant_planning_checkpoints
                   (session_id, retry_id, expires_at, owner_id, workspace_json, state_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (session_id, retry_id, expires_at, owner_id, workspace_json, state_json),
            )

    def load_checkpoint(self, session_id: str) -> tuple[str, float, str, str, str] | None:
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT retry_id, expires_at, owner_id, workspace_json, state_json
                   FROM assistant_planning_checkpoints WHERE session_id = ?""",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return (
            str(row["retry_id"]),
            float(row["expires_at"]),
            str(row["owner_id"]),
            str(row["workspace_json"]),
            str(row["state_json"]),
        )

    def delete_checkpoint(self, session_id: str) -> None:
        with self.write_transaction() as conn:
            conn.execute(
                "DELETE FROM assistant_planning_checkpoints WHERE session_id = ?",
                (session_id,),
            )

    def save_native_messages(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        *,
        ttl_seconds: float,
    ) -> None:
        now = time.time()
        payload = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        with self.write_transaction() as conn:
            conn.execute(
                "DELETE FROM assistant_native_sessions WHERE expires_at <= ?",
                (now,),
            )
            conn.execute(
                """INSERT OR REPLACE INTO assistant_native_sessions
                   (session_id, expires_at, messages_json)
                   VALUES (?, ?, ?)""",
                (session_id, now + float(ttl_seconds), payload),
            )

    def load_native_messages(self, session_id: str) -> list[dict[str, Any]] | None:
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT expires_at, messages_json
                   FROM assistant_native_sessions WHERE session_id = ?""",
                (session_id,),
            ).fetchone()
        if not row or float(row["expires_at"]) <= now:
            return None
        try:
            parsed = json.loads(str(row["messages_json"]))
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, list) else None

    def delete_native_messages(self, session_id: str) -> None:
        with self.write_transaction() as conn:
            conn.execute(
                "DELETE FROM assistant_native_sessions WHERE session_id = ?",
                (session_id,),
            )


_RUNTIME_STORES = process_store_registry.register_keyed("features.assistant.runtime_store")


def default_runtime_db_path() -> Path:
    return settings.data_root / "assistant" / "assistant_checkpoints.sqlite3"


def get_runtime_store(db_path: Path | str | None = None) -> AssistantRuntimeStore:
    path = Path(db_path) if db_path is not None else default_runtime_db_path()
    return _RUNTIME_STORES.get_or_create(
        str(path.resolve()),
        lambda: AssistantRuntimeStore(path),
    )
