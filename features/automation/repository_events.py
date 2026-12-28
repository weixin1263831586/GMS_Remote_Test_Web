"""Run-event and system-event persistence methods for AutomationStore."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from features.automation.models import utc_now_iso
from features.automation.run_system_events import (
    MAX_RUN_SYSTEM_EVENTS,
    normalize_level,
    sanitize_payload,
    sanitize_system_message,
    system_event_from_run_event,
)
from foundation.storage.database import sqlite_transaction


class AutomationEventStoreMixin:
    """Event log and bounded system-event persistence methods for AutomationStore."""

    def append_event(
        self,
        run_id: str,
        stage: str,
        level: str,
        message: str,
        payload: dict[str, Any] | None = None,
        *,
        event_type: str = "log",
        operation_id: str = "",
        from_status: str = "",
        to_status: str = "",
    ) -> dict[str, Any]:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute('SELECT trace_id FROM automation_runs WHERE id = ?', (run_id,)).fetchone()
            return self._insert_event(
                conn, run_id, stage, level, message, payload,
                trace_id=str(row['trace_id'] or run_id) if row else run_id,
                event_type=event_type, operation_id=operation_id, from_status=from_status, to_status=to_status,
            )

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection, run_id: str, stage: str, level: str, message: str, payload: dict[str, Any] | None,
        *, trace_id: str, event_type: str, operation_id: str, from_status: str, to_status: str,
    ) -> dict[str, Any]:
        created_at = utc_now_iso()
        structured_payload = {
            **(payload or {}),
            "run_id": run_id,
            "trace_id": trace_id,
            "operation_id": operation_id,
        }
        payload_json = json.dumps(
            structured_payload, ensure_ascii=False, separators=(",", ":")
        )
        cur = conn.execute(
            """
            INSERT INTO automation_run_events
                (run_id,stage,level,message,payload_json,trace_id,event_type,
                 operation_id,from_status,to_status,created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, stage, level, message, payload_json, trace_id, event_type,
             operation_id, from_status, to_status, created_at),
        )
        row = conn.execute('SELECT * FROM automation_run_events WHERE id = ?', (cur.lastrowid,)).fetchone()
        inserted = dict(row)
        derived = system_event_from_run_event(inserted)
        if derived:
            AutomationEventStoreMixin._insert_system_event_conn(
                conn,
                run_id=run_id,
                trace_id=trace_id,
                component=derived['component'],
                stage=derived['stage'],
                level=derived['level'],
                source=derived['source'],
                message=derived['message'],
                payload=derived.get('payload') or {},
                dedup_key=derived.get('dedup_key') or '',
                created_at=created_at,
            )
        return inserted

    def list_events(self, run_id: str) -> list[dict[str, Any]]:
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM automation_run_events WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def first_stage_event_times(self, run_ids: list[str], stage: str) -> dict[str, str]:
        """Batch-fetch earliest created_at per run for a given stage (avoids N+1 sweeps)."""
        clean_ids = [str(run_id) for run_id in run_ids if run_id]
        if not clean_ids or not stage:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT run_id, MIN(created_at) AS entered_at "
                f"FROM automation_run_events "
                f"WHERE stage = ? AND run_id IN ({placeholders}) "
                f"GROUP BY run_id",
                (stage, *clean_ids),
            ).fetchall()
        return {
            str(row["run_id"]): str(row["entered_at"] or "")
            for row in rows
            if row["entered_at"]
        }

    @staticmethod
    def _insert_system_event_conn(
        conn: sqlite3.Connection,
        *,
        run_id: str,
        trace_id: str,
        component: str,
        stage: str,
        level: str,
        source: str,
        message: str,
        payload: dict[str, Any] | None,
        dedup_key: str,
        created_at: str = '',
        prune: bool = True,
    ) -> bool:
        """Insert one sanitized system event; dedup and bound rows per run."""
        run_id = str(run_id or '').strip()
        if not run_id:
            return False
        clean_level = normalize_level(level)
        clean_component = sanitize_system_message(component).strip()[:32] or 'controller'
        clean_stage = sanitize_system_message(stage).strip()[:64] or clean_component
        clean_source = sanitize_system_message(source).strip()[:96]
        clean_message = sanitize_system_message(message).strip()[:2000]
        if not clean_message:
            clean_message = clean_stage
        clean_dedup = str(dedup_key or '').strip()[:200] or f'auto-{uuid.uuid4().hex}'
        clean_payload = sanitize_payload(payload or {})
        cursor = conn.execute(
            """INSERT OR IGNORE INTO automation_run_system_events
               (run_id,trace_id,component,stage,level,source,message,
                payload_json,dedup_key,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                str(trace_id or run_id)[:128],
                clean_component,
                clean_stage,
                clean_level,
                clean_source,
                clean_message,
                json.dumps(clean_payload, ensure_ascii=False, separators=(',', ':')),
                clean_dedup,
                created_at or utc_now_iso(),
            ),
        )
        if cursor.rowcount != 1:
            return False
        if prune:
            AutomationEventStoreMixin._prune_system_events_conn(conn, run_id)
        return True

    @staticmethod
    def _prune_system_events_conn(conn: sqlite3.Connection, run_id: str) -> None:
        """Keep the newest bounded system rows for one run."""
        conn.execute(
            """DELETE FROM automation_run_system_events
               WHERE run_id=? AND id NOT IN (
                   SELECT id FROM automation_run_system_events
                   WHERE run_id=? ORDER BY id DESC LIMIT ?
               )""",
            (run_id, run_id, MAX_RUN_SYSTEM_EVENTS),
        )

    def record_system_event(
        self,
        *,
        run_id: str,
        component: str = 'controller',
        stage: str = '',
        level: str = 'info',
        source: str = '',
        message: str = '',
        payload: dict[str, Any] | None = None,
        trace_id: str = '',
        dedup_key: str = '',
    ) -> bool:
        """Persist one run-scoped system event; unknown runs are dropped."""
        with sqlite_transaction(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT trace_id FROM automation_runs WHERE id=?", (run_id,),
            ).fetchone()
            if run is None:
                return False
            return self._insert_system_event_conn(
                conn,
                run_id=run_id,
                trace_id=trace_id or str(run['trace_id'] or run_id),
                component=component,
                stage=stage,
                level=level,
                source=source,
                message=message,
                payload=payload or {},
                dedup_key=dedup_key,
            )

    def list_system_events(
        self,
        run_id: str,
        *,
        level: str = '',
        query: str = '',
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return one page of system events, newest first, bounded per run."""
        limit = max(1, min(int(limit or 100), 200))
        offset = max(0, int(offset or 0))
        where = ['run_id=?']
        params: list[Any] = [run_id]
        clean_level = {
            'error': 'error', 'err': 'error', 'critical': 'error', 'failed': 'error',
            'warning': 'warning', 'warn': 'warning', 'info': 'info',
        }.get(str(level or '').strip().lower(), '')
        if clean_level:
            where.append('level=?')
            params.append(clean_level)
        text = str(query or '').strip().lower()
        if text:
            columns = ('message', 'component', 'stage', 'source')
            where.append('(' + ' OR '.join(
                f'instr(lower({column}), ?) > 0' for column in columns) + ')')
            params.extend([text[:120]] * len(columns))
        predicate = ' AND '.join(where)
        with sqlite_transaction(self._connect()) as conn:
            total = int(conn.execute(
                f'SELECT COUNT(*) FROM automation_run_system_events WHERE {predicate}',
                params,
            ).fetchone()[0])
            rows = conn.execute(
                f'SELECT * FROM automation_run_system_events WHERE {predicate} '
                'ORDER BY id DESC LIMIT ? OFFSET ?',
                [*params, limit, offset],
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            try:
                item['payload'] = json.loads(item.pop('payload_json') or '{}')
            except (TypeError, ValueError):
                item['payload'] = {}
            items.append(item)
        return {
            'items': items,
            'total': total,
            'limit': limit,
            'offset': offset,
            'has_more': offset + len(items) < total,
            'max_events': MAX_RUN_SYSTEM_EVENTS,
        }
