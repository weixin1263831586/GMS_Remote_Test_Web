"""MCP Async Tasks primitive (SEP-1686) and URL Elicitation (SEP-1036) helpers.

Supports non-blocking ``tools/call`` when clients supply ``params.task`` so
long-running firmware builds, test executions, and Redmine analyses return a
``CreateTaskResult`` immediately and can be polled via ``tasks/get``,
``tasks/result``, and ``tasks/cancel`` with strict owner isolation.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from foundation.observability.timestamps import utc_iso


DEFAULT_TASK_TTL_MS = 15 * 60 * 1000
MAX_TASK_TTL_MS = 2 * 60 * 60 * 1000
DEFAULT_POLL_INTERVAL_MS = 2000
MAX_ACTIVE_TASKS_PER_OWNER = 16
MAX_RETAINED_TASKS = 256


def _utc_now_iso() -> str:
    return utc_iso(timespec="microseconds")


def extract_elicitation(
    tool_name: str,
    result_data: dict[str, Any] | None,
    *,
    error: str | None = None,
    page: str | None = None,
    base_url: str = "",
) -> dict[str, Any] | None:
    """Extract MCP URL Elicitation metadata (``mode: 'url'``) when human action is required."""
    data = result_data if isinstance(result_data, dict) else {}
    explicit_url = (
        data.get("review_url")
        or data.get("approval_url")
        or data.get("elicitation_url")
        or data.get("action_url")
    )
    if isinstance(explicit_url, str) and explicit_url.strip():
        return {
            "mode": "url",
            "url": explicit_url.strip(),
            "message": str(
                data.get("elicitation_message")
                or data.get("message")
                or error
                or f"工具 {tool_name} 需要人工在浏览器中确认后继续。"
            ),
        }
    if data.get("requires_approval") or data.get("requires_confirm") or data.get("human_only"):
        origin = base_url.rstrip("/")
        target_path = f"/{page.lstrip('/')}" if page else "/"
        url = f"{origin}{target_path}" if origin else target_path
        return {
            "mode": "url",
            "url": url,
            "message": str(error or f"工具 {tool_name} 需要人工审批或确认。"),
        }
    return None


@dataclass
class McpTaskRecord:
    """In-memory owner-scoped record for one MCP async task."""

    task_id: str
    owner_id: str
    tool_name: str
    status: str = "working"
    status_message: str = "Task accepted and running"
    created_at: str = field(default_factory=_utc_now_iso)
    last_updated_at: str = field(default_factory=_utc_now_iso)
    ttl_ms: int = DEFAULT_TASK_TTL_MS
    poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS
    expires_monotonic: float = field(default=0.0)
    result: dict[str, Any] | None = None
    error: str | None = None
    elicitation: dict[str, Any] | None = None
    _runner: asyncio.Task[Any] | None = field(default=None, repr=False)
    _done: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_mcp_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "statusMessage": self.status_message,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.last_updated_at,
            "ttl": self.ttl_ms,
            "pollInterval": self.poll_interval_ms,
        }
        if self.elicitation:
            payload["_meta"] = {"elicitation": self.elicitation}
        return payload


class McpTaskManager:
    """Owner-isolated async task manager for MCP ``tasks/*`` primitives."""

    def __init__(self) -> None:
        self._tasks: dict[str, McpTaskRecord] = {}

    def _prune_expired(self) -> None:
        now = time.monotonic()
        expired_ids = [
            tid
            for tid, rec in self._tasks.items()
            if rec.expires_monotonic > 0
            and now >= rec.expires_monotonic
            and rec.status in {"completed", "failed", "cancelled"}
        ]
        for tid in expired_ids:
            self._tasks.pop(tid, None)

        if len(self._tasks) > MAX_RETAINED_TASKS:
            finished = [
                rec
                for rec in self._tasks.values()
                if rec.status in {"completed", "failed", "cancelled"}
            ]
            finished.sort(key=lambda r: r.last_updated_at)
            for rec in finished[: len(self._tasks) - MAX_RETAINED_TASKS]:
                self._tasks.pop(rec.task_id, None)

    def submit(
        self,
        *,
        owner_id: str,
        tool_name: str,
        coro_factory: Callable[[], Awaitable[dict[str, Any]]],
        ttl_ms: int | None = None,
    ) -> McpTaskRecord:
        self._prune_expired()
        active_for_owner = sum(
            1
            for rec in self._tasks.values()
            if rec.owner_id == owner_id and rec.status in {"working", "input_required"}
        )
        if active_for_owner >= MAX_ACTIVE_TASKS_PER_OWNER:
            raise RuntimeError(
                f"Active MCP task limit ({MAX_ACTIVE_TASKS_PER_OWNER}) exceeded for this account"
            )

        effective_ttl = DEFAULT_TASK_TTL_MS
        if isinstance(ttl_ms, int) and ttl_ms > 0:
            effective_ttl = min(ttl_ms, MAX_TASK_TTL_MS)

        task_id = f"mcpt_{uuid.uuid4().hex[:20]}"
        record = McpTaskRecord(
            task_id=task_id,
            owner_id=owner_id,
            tool_name=tool_name,
            ttl_ms=effective_ttl,
            expires_monotonic=time.monotonic() + (effective_ttl / 1000.0),
        )
        self._tasks[task_id] = record

        async def _run() -> None:
            try:
                call_result = await coro_factory()
                record.result = call_result
                meta = call_result.get("_meta") if isinstance(call_result, dict) else None
                if isinstance(meta, dict) and isinstance(meta.get("elicitation"), dict):
                    record.elicitation = meta["elicitation"]
                if isinstance(call_result, dict) and call_result.get("isError"):
                    record.status = "input_required" if record.elicitation else "failed"
                    record.status_message = (
                        record.elicitation.get("message", "Input required")
                        if record.elicitation
                        else "Tool execution returned an error"
                    )
                else:
                    record.status = "completed"
                    record.status_message = "Completed"
            except asyncio.CancelledError:
                record.status = "cancelled"
                record.status_message = "Cancelled by client"
                raise
            except Exception as exc:
                record.status = "failed"
                record.error = str(exc)
                record.status_message = f"Failed: {exc}"
            finally:
                record.last_updated_at = _utc_now_iso()
                record.expires_monotonic = time.monotonic() + (record.ttl_ms / 1000.0)
                record._done.set()

        record._runner = asyncio.create_task(_run())
        return record

    def get(self, task_id: str, owner_id: str) -> McpTaskRecord | None:
        self._prune_expired()
        record = self._tasks.get(task_id)
        if record is None or record.owner_id != owner_id:
            return None
        return record

    def list_for_owner(self, owner_id: str) -> list[dict[str, Any]]:
        self._prune_expired()
        records = [rec for rec in self._tasks.values() if rec.owner_id == owner_id]
        records.sort(key=lambda r: r.created_at, reverse=True)
        return [rec.to_mcp_dict() for rec in records]

    async def get_result(
        self,
        task_id: str,
        owner_id: str,
        *,
        wait_ms: int = 0,
    ) -> tuple[McpTaskRecord | None, dict[str, Any] | None]:
        record = self.get(task_id, owner_id)
        if record is None:
            return None, None
        if record.status == "working" and record._runner is not None and wait_ms > 0:
            timeout_s = min(max(wait_ms, 0), 30_000) / 1000.0
            try:
                if record._runner.get_loop() is asyncio.get_running_loop():
                    await asyncio.wait_for(asyncio.shield(record._runner), timeout=timeout_s)
                else:
                    await asyncio.to_thread(record._done.wait, timeout_s)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                if not record._runner.cancelled():
                    raise
            except RuntimeError:
                pass
        return record, record.result

    def cancel(self, task_id: str, owner_id: str) -> McpTaskRecord | None:
        record = self.get(task_id, owner_id)
        if record is None:
            return None
        if record.status in {"working", "input_required"}:
            if record._runner is not None and not record._runner.done():
                record._runner.cancel()
            record.status = "cancelled"
            record.status_message = "Cancelled by client"
            record.last_updated_at = _utc_now_iso()
        return record

    def clear(self) -> None:
        for rec in list(self._tasks.values()):
            if rec._runner is not None and not rec._runner.done():
                rec._runner.cancel()
        self._tasks.clear()


mcp_task_manager = McpTaskManager()
