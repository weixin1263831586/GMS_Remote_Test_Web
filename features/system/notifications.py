"""通知管理 - 消息存储、推送及客户端通知接口"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request

from features.auth import require_human_principal_when_auth_required
from features.system.models import NotificationCreateRequest, NotificationReadRequest
from features.system.state import global_state
from features.users import get_client_id_from_request
from foundation.config import (
    MAX_NOTIFICATIONS_PER_CLIENT,
    VALID_NOTIFICATION_LEVELS,
    settings,
)
from foundation.net.websocket_registry import notification_owners, send_to_owner
from foundation.observability.events import (
    EVENT_DEVICE_LOCK_CHANGED,
    EVENT_WORKER_AVAILABILITY_CHANGED,
    EVENT_WORKER_DEVICES_CHANGED,
    EVENT_WORKER_UPDATED,
    event_bus,
)
from foundation.observability.timestamps import parse_utc, utc_iso, utc_now
from foundation.storage.database import sqlite_transaction
from foundation.storage.sqlite_store import SqliteStore
from foundation.tradefed.common_utils import strip_ansi_codes
from foundation.web.errors import handle_api_errors
from foundation.web.responses import ApiResponse


logger = logging.getLogger(__name__)

# 同一 owner 相同消息文本的去重窗口：覆盖“后端推送 + 前端回存”双写的
# 秒级间隔，同时不会把间隔很久的真实重复事件（如反复断连）合并。
_DUPLICATE_WINDOW_SECONDS = 120

_event_loop: asyncio.AbstractEventLoop | None = None
_event_subscription: Callable[[], None] | None = None
_event_subscription_lock = threading.Lock()


class NotificationStore(SqliteStore):
    """Transactional, owner-scoped notification history."""

    _REQUIRED_TABLES = frozenset({"notifications"})
    _FILE_MODE = 0o600
    _BEGIN_IMMEDIATE_SCHEMA = False

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                notification_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                level TEXT NOT NULL,
                category TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                data_json TEXT NOT NULL DEFAULT '{}',
                dedupe_key TEXT NOT NULL DEFAULT '',
                UNIQUE(owner_id, notification_id)
            );
            CREATE INDEX IF NOT EXISTS idx_notifications_owner_sequence
                ON notifications(owner_id, sequence DESC);
            """
        )
        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(notifications)").fetchall()
        }
        if "dedupe_key" not in columns:
            conn.execute(
                "ALTER TABLE notifications ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_notifications_owner_dedupe
               ON notifications(owner_id, dedupe_key)"""
        )

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["notification_id"]),
            "timestamp": str(row["timestamp"]),
            "title": str(row["title"]),
            "message": str(row["message"]),
            "level": str(row["level"]),
            "category": str(row["category"]),
            "read": bool(row["is_read"]),
            "data": json.loads(str(row["data_json"])),
        }

    def _dedupe_key_id(
        self, conn: sqlite3.Connection, owner_id: str, dedupe_key: str,
    ) -> str | None:
        """Deterministic idempotency lookup by explicit caller-supplied dedupe_key."""
        key = str(dedupe_key or "").strip()
        if not key:
            return None
        row = conn.execute(
            """SELECT notification_id FROM notifications
               WHERE owner_id=? AND dedupe_key=?
               ORDER BY sequence DESC LIMIT 1""",
            (owner_id, key),
        ).fetchone()
        return str(row["notification_id"]) if row is not None else None

    def _recent_duplicate_id(
        self, conn: sqlite3.Connection, owner_id: str, message: str,
    ) -> str | None:
        """同一 owner 短窗口内相同消息文本的通知视为同一事件的双写。

        前后端（如固件烧写失败）或页面与 terminal workspace 连接都可能
        对同一事实各写一条，标题不同但消息一致。合并为一条（保留首个
        ID）可让未刷新的旧页面也无法制造重复。空消息不参与去重。
        """
        text = str(message or "").strip()
        if not text:
            return None
        row = conn.execute(
            """SELECT notification_id, timestamp FROM notifications
               WHERE owner_id=? AND message=? AND title<>?
               ORDER BY sequence DESC LIMIT 1""",
            (owner_id, text, ""),
        ).fetchone()
        if row is None:
            return None
        try:
            seen_at = parse_utc(str(row["timestamp"]), naive_timezone=None)
        except ValueError:
            return None
        if not 0 <= (utc_now() - seen_at).total_seconds() <= _DUPLICATE_WINDOW_SECONDS:
            return None
        return str(row["notification_id"])

    def upsert(self, owner_id: str, record: dict[str, Any]) -> dict[str, Any]:
        data_dict = record.get("data") or {}
        dedupe_key = str(
            record.get("dedupe_key")
            or (data_dict.get("dedupe_key") if isinstance(data_dict, dict) else "")
            or ""
        ).strip()[:160]
        with sqlite_transaction(self._connect()) as conn:
            if dedupe_key:
                duplicate_id = self._dedupe_key_id(conn, owner_id, dedupe_key)
            else:
                duplicate_id = self._recent_duplicate_id(
                    conn, owner_id, record["message"],
                )
            record_id = duplicate_id or record["id"]
            conn.execute(
                """INSERT INTO notifications (
                       notification_id, owner_id, timestamp, title, message,
                       level, category, is_read, data_json, dedupe_key
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(owner_id, notification_id) DO UPDATE SET
                       timestamp=excluded.timestamp,
                       title=excluded.title,
                       message=excluded.message,
                       level=excluded.level,
                       category=excluded.category,
                       is_read=excluded.is_read,
                       data_json=excluded.data_json,
                       dedupe_key=CASE
                           WHEN excluded.dedupe_key <> '' THEN excluded.dedupe_key
                           ELSE notifications.dedupe_key
                       END""",
                (
                    record_id,
                    owner_id,
                    record["timestamp"],
                    record["title"],
                    record["message"],
                    record["level"],
                    record["category"],
                    int(bool(record["read"])),
                    json.dumps(
                        data_dict,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    dedupe_key,
                ),
            )
            conn.execute(
                """DELETE FROM notifications
                   WHERE owner_id=? AND sequence NOT IN (
                       SELECT sequence FROM notifications
                       WHERE owner_id=? ORDER BY sequence DESC LIMIT ?
                   )""",
                (owner_id, owner_id, MAX_NOTIFICATIONS_PER_CLIENT),
            )
        return {**record, "id": record_id}

    def list(self, owner_id: str, limit: int) -> dict[str, Any]:
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT * FROM notifications WHERE owner_id=?
                   ORDER BY sequence DESC LIMIT ?""",
                (owner_id, limit),
            ).fetchall()
            unread_count = int(conn.execute(
                """SELECT COUNT(*) FROM notifications
                   WHERE owner_id=? AND is_read=0""",
                (owner_id,),
            ).fetchone()[0])
        return {
            "records": [self._decode(row) for row in rows],
            "unread_count": unread_count,
        }

    def mark_read(self, owner_id: str, ids: list[str] | None) -> dict[str, Any]:
        with sqlite_transaction(self._connect()) as conn:
            if ids:
                unique_ids = list(dict.fromkeys(str(item) for item in ids))[:500]
                placeholders = ",".join("?" for _ in unique_ids)
                cursor = conn.execute(
                    f"""UPDATE notifications SET is_read=1
                        WHERE owner_id=? AND is_read=0
                        AND notification_id IN ({placeholders})""",
                    (owner_id, *unique_ids),
                )
            else:
                cursor = conn.execute(
                    """UPDATE notifications SET is_read=1
                       WHERE owner_id=? AND is_read=0""",
                    (owner_id,),
                )
            unread_count = int(conn.execute(
                """SELECT COUNT(*) FROM notifications
                   WHERE owner_id=? AND is_read=0""",
                (owner_id,),
            ).fetchone()[0])
        return {"updated": cursor.rowcount, "unread_count": unread_count}

    def clear(self, owner_id: str) -> dict[str, Any]:
        with sqlite_transaction(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM notifications WHERE owner_id=?",
                (owner_id,),
            )
        return {"removed": cursor.rowcount, "unread_count": 0}


notification_store = NotificationStore(
    settings.data_root / "notifications" / "notifications.sqlite3"
)


async def safe_websocket_send(client_id: str, message: dict):
    """Send private messages through the shared notification boundary."""
    await send_to_owner(global_state, client_id, message)


_PUBLIC_EVENT_FIELDS = {
    EVENT_WORKER_UPDATED: ("worker_id", "status"),
    EVENT_WORKER_AVAILABILITY_CHANGED: ("worker_id", "name", "status"),
    EVENT_DEVICE_LOCK_CHANGED: ("devices",),
}


async def broadcast_event(event_type: str, payload: dict[str, Any] | None = None):
    """Unowned events fail closed except declared public inventory events."""
    public_payload = dict(payload or {})
    target_client_id = str(public_payload.pop("_target_client_id", "") or "")
    message = {"type": "event", "event": event_type, "payload": public_payload}
    if target_client_id:
        await safe_websocket_send(target_client_id, message)
        return
    if event_type not in _PUBLIC_EVENT_FIELDS:
        logger.warning("Dropped unowned WebSocket event: %s", event_type)
        return
    allowed = {field: public_payload[field] for field in _PUBLIC_EVENT_FIELDS[event_type]
               if isinstance(public_payload.get(field), str)}
    if event_type == EVENT_DEVICE_LOCK_CHANGED:
        devices = public_payload.get("devices")
        if isinstance(devices, list):
            allowed["devices"] = [device for device in devices if isinstance(device, str)]
    message["payload"] = allowed
    await asyncio.gather(
        *(safe_websocket_send(client_id, message)
          for client_id in notification_owners(global_state)),
        return_exceptions=True,
    )


def bind_event_bus_loop(
    loop: asyncio.AbstractEventLoop | None = None,
) -> asyncio.AbstractEventLoop:
    """Bind the EventBus bridge to the ASGI loop used by this process."""
    global _event_loop, _event_subscription

    bound = loop or asyncio.get_running_loop()
    with _event_subscription_lock:
        if _event_subscription is None:
            _event_subscription = event_bus.subscribe("*", _event_bus_listener)
        _event_loop = bound
    return bound


def unbind_event_bus_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Detach a previously bound ASGI loop during application shutdown."""
    global _event_loop, _event_subscription

    with _event_subscription_lock:
        if loop is None or _event_loop is loop:
            _event_loop = None
            if _event_subscription is not None:
                _event_subscription()
                _event_subscription = None


def _schedule_event_broadcast(event_type: str, payload: dict[str, Any]) -> None:
    loop = _event_loop
    if loop is None or loop.is_closed():
        return

    def create_task() -> None:
        if _event_loop is not loop:
            return
        task = loop.create_task(broadcast_event(event_type, payload))
        global_state.background_tasks.add(task)
        task.add_done_callback(global_state.background_tasks.discard)

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    try:
        if running_loop is loop:
            create_task()
        else:
            loop.call_soon_threadsafe(create_task)
    except RuntimeError:
        logger.debug("EventBus loop stopped before %s could be sent", event_type)


def _event_bus_listener(event_type: str, payload: dict[str, Any]) -> None:
    """Forward EventBus emissions to WebSocket clients via the ASGI loop.

    FastAPI runs synchronous endpoints in worker threads, so their current
    thread has no event loop.  The bridge therefore schedules onto the loop
    captured by the application lifespan.
    """
    if event_type == EVENT_WORKER_DEVICES_CHANGED:
        # Routed through bootstrap/lifecycle.py's owner-scoped devices_changed queue.
        return
    _schedule_event_broadcast(event_type, dict(payload))


_NOTIFICATION_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_notification_text(text: Any) -> str:
    cleaned = strip_ansi_codes(str(text or ""))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _NOTIFICATION_CONTROL_CHARS_RE.sub("", cleaned)


def _sanitize_notification_record(record: dict[str, Any]) -> dict[str, Any]:
    title = _sanitize_notification_text(record.get("title") or "通知")[:120]
    message = _sanitize_notification_text(record.get("message") or "")[:600]
    if title == record.get("title") and message == record.get("message"):
        return record
    return {**record, "title": title, "message": message}


def store_notification(
    client_id: str,
    title: str,
    message: str = "",
    level: str = "info",
    category: str = "system",
    data: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    """持久化通知，供页面通知中心读取。

    前端同步通知时会通过 data._synced_id 和 data._synced_read
    传递原始 ID 和已读状态，此方法会自动识别并去重。
    调用方传入显式 dedupe_key（或 data['dedupe_key']）时按确定性幂等键合并，
    不再依赖 120 秒模糊文本去重窗口。
    """
    normalized_level = level if level in VALID_NOTIFICATION_LEVELS else 'info'
    # 在副本上移除传输元数据，避免修改调用方对象。
    data = dict(data or {})
    synced_id = data.pop('_synced_id', None)
    synced_read = data.pop('_synced_read', None)
    explicit_dedupe = str(dedupe_key or data.get('dedupe_key') or '').strip()[:160]

    record = {
        'id': str(synced_id) if synced_id else str(uuid.uuid4()),
        'timestamp': utc_iso(),
        'title': _sanitize_notification_text(title or '通知')[:120],
        'message': _sanitize_notification_text(message or '')[:600],
        'level': normalized_level,
        'category': str(category or 'system')[:50],
        'read': bool(synced_read) if synced_read is not None else False,
        'data': data,
    }
    if explicit_dedupe:
        record['dedupe_key'] = explicit_dedupe

    owner_id = str(client_id or '').strip()
    if not owner_id:
        raise ValueError('notification owner is required')
    return notification_store.upsert(owner_id, record)


def queue_notification(
    client_id: str,
    title: str,
    message: str = "",
    level: str = "info",
    category: str = "system",
    data: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """保存通知并异步调度 WebSocket 推送；供同步端点/工作线程调用。

    不需要事件循环：推送被调度到应用 lifespan 绑定的 ASGI 循环上。
    owner 为空时什么也不做。
    """
    owner_id = str(client_id or '').strip()
    if not owner_id:
        return None
    record = store_notification(owner_id, title, message, level, category, data)
    loop = _event_loop
    if loop is None or loop.is_closed():
        return record

    def create_task() -> None:
        task = loop.create_task(safe_websocket_send(owner_id, {
            'type': 'notification',
            'notification': record,
        }))
        global_state.background_tasks.add(task)
        task.add_done_callback(global_state.background_tasks.discard)

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    try:
        if running_loop is loop:
            create_task()
        else:
            loop.call_soon_threadsafe(create_task)
    except RuntimeError:
        logger.debug("EventBus loop stopped before notification could be sent")
    return record


def list_client_notifications(client_id: str, limit: int = 100) -> dict[str, Any]:
    """获取客户端通知列表"""
    limit = max(1, min(int(limit or 100), MAX_NOTIFICATIONS_PER_CLIENT))
    result = notification_store.list(client_id, limit)
    items = result.get("notifications")
    if isinstance(items, list):
        result = {
            **result,
            "notifications": [
                _sanitize_notification_record(item) if isinstance(item, dict) else item
                for item in items
            ],
        }
    return result


def mark_client_notifications_read(client_id: str, ids: list[str] | None = None) -> dict[str, Any]:
    """标记客户端通知为已读"""
    return notification_store.mark_read(client_id, ids)


def clear_client_notifications(client_id: str) -> dict[str, Any]:
    """清除客户端所有通知"""
    return notification_store.clear(client_id)


router = APIRouter()


@router.get("/api/notifications")
@handle_api_errors
async def get_notifications(request: Request, limit: int = Query(100, ge=1, le=200)):
    """获取当前客户端通知列表。"""
    client_id = get_client_id_from_request(request)
    return ApiResponse.success(list_client_notifications(client_id, limit))


@router.post("/api/notifications")
@handle_api_errors
async def create_notification(req: NotificationCreateRequest, request: Request):
    """创建当前客户端本地通知，用于前端检测到的状态变化。"""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    record = store_notification(
        client_id,
        req.title,
        req.message,
        req.level,
        req.category,
        req.data
    )
    return ApiResponse.success({'notification': record})


@router.post("/api/notifications/mark-read")
@handle_api_errors
async def mark_notifications_read(req: NotificationReadRequest, request: Request):
    """将当前客户端通知标记为已读；未传 ids 时标记全部。"""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    return ApiResponse.success(mark_client_notifications_read(client_id, req.ids))


@router.post("/api/notifications/clear")
@handle_api_errors
async def clear_notifications(request: Request):
    """清空当前客户端通知。"""
    require_human_principal_when_auth_required(request)
    client_id = get_client_id_from_request(request)
    return ApiResponse.success(clear_client_notifications(client_id))
