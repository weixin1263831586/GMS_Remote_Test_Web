"""Durable inbox for convergence wake events dispatched to the Personal Assistant."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from foundation.config import settings
from foundation.observability.timestamps import utc_iso
from foundation.storage.sqlite_store import SqliteStore
from foundation.storage.store_registry import process_store_registry


logger = logging.getLogger(__name__)


class _ConvergenceInboxStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"assistant_convergence_wakes"})

    def _apply_schema(self, conn) -> None:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS assistant_convergence_wakes (
                session_id TEXT PRIMARY KEY,
                event TEXT NOT NULL,
                status TEXT NOT NULL,
                iteration_count INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL,
                received_at TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0
            )"""
        )


_INBOX_STORES = process_store_registry.register_keyed("features.assistant.convergence_inbox")


def _inbox_store(db_path: Path | str | None = None) -> _ConvergenceInboxStore:
    path = (
        Path(db_path)
        if db_path is not None
        else settings.data_root / "automation" / "assistant_convergence_inbox.sqlite3"
    )
    return _INBOX_STORES.get_or_create(
        str(path.resolve()),
        lambda: _ConvergenceInboxStore(path),
    )


def record_convergence_wake(
    payload: dict[str, Any],
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Persist an actionable convergence wake event for Personal Assistant takeover."""
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        return {"ok": False, "error": "missing session_id"}
    now = utc_iso()
    store = _inbox_store(db_path)
    with store.write_transaction() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO assistant_convergence_wakes
               (session_id, event, status, iteration_count, payload_json, received_at, acknowledged)
               VALUES (?, ?, ?, ?, ?, ?, 0)""",
            (
                session_id,
                str(payload.get("event") or ""),
                str(payload.get("status") or ""),
                int(payload.get("iteration_count") or 0),
                json.dumps(payload, ensure_ascii=False),
                now,
            ),
        )
    logger.info("[AssistantInbox] recorded convergence wake for session %s (%s)", session_id, payload.get("status"))
    return {"ok": True, "session_id": session_id, "received_at": now}


def list_pending_convergence_wakes(
    *,
    limit: int = 20,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return unacknowledged convergence wake events ordered by most recent first."""
    path = (
        Path(db_path)
        if db_path is not None
        else settings.data_root / "automation" / "assistant_convergence_inbox.sqlite3"
    )
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), 100))
    with _inbox_store(path).transaction() as conn:
        rows = conn.execute(
            """SELECT session_id, event, status, iteration_count, payload_json, received_at
               FROM assistant_convergence_wakes
               WHERE acknowledged = 0
               ORDER BY received_at DESC
               LIMIT ?""",
            (bounded,),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            payload = {}
        items.append({
            "session_id": str(row["session_id"]),
            "event": str(row["event"]),
            "status": str(row["status"]),
            "iteration_count": int(row["iteration_count"]),
            "received_at": str(row["received_at"]),
            "payload": payload,
        })
    return items


def acknowledge_convergence_wake(
    session_id: str,
    *,
    db_path: Path | str | None = None,
) -> bool:
    """Mark a convergence wake notification as handled by the Personal Assistant."""
    sid = str(session_id or "").strip()
    if not sid:
        return False
    path = (
        Path(db_path)
        if db_path is not None
        else settings.data_root / "automation" / "assistant_convergence_inbox.sqlite3"
    )
    if not path.exists():
        return False
    with _inbox_store(path).write_transaction() as conn:
        cur = conn.execute(
            "UPDATE assistant_convergence_wakes SET acknowledged = 1 WHERE session_id = ?",
            (sid,),
        )
        return cur.rowcount > 0


__all__ = [
    "acknowledge_convergence_wake",
    "list_pending_convergence_wakes",
    "record_convergence_wake",
]
