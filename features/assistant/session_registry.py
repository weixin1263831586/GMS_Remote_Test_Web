"""私人助理会话生命周期、运行关联和监控恢复。

恢复锚点关联后台任务；脱敏对话记录独立恢复消息和执行步骤。
待确认计划、运行协程和凭据不持久化。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

from fastapi import Request

from features.assistant import session_store
from features.users import owner_id_from_request
from foundation.responses import error_response, success_response
from foundation.timestamps import instant_time_key
from foundation.timestamps import utc_iso_seconds_offset as _now_iso


AGENT_SESSION_TTL_SECONDS = 6 * 60 * 60
AGENT_SESSION_MAX_LIFETIME_SECONDS = 24 * 60 * 60

# 单进程内的会话表与监控任务表；跨进程共享属于未来部署事项，
# 当前契约：本表为可丢弃 UI 状态，恢复只依赖 session_store 锚点。
_agent_sessions: dict[str, dict[str, Any]] = {}
_agent_sessions_lock = asyncio.Lock()
_agent_monitor_tasks: dict[str, asyncio.Task] = {}
# 会话恢复临界锁：查找内存会话 → 决定复用/重建 → 登记回注册表必须
# 原子完成，避免两个客户端同时恢复同一 session_id 时互相覆盖。
# 恢复路径无 await，线程锁足够。
_restore_lock = threading.Lock()
_last_session_cleanup = 0.0


class AgentRequestShim:
    """Minimal request object for reusing existing route handlers."""

    def __init__(
        self,
        request: Request,
        query_params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ):
        self.headers = request.headers
        self.client = request.client
        self.cookies = getattr(request, "cookies", {})
        self.state = getattr(request, "state", SimpleNamespace())
        self.method = getattr(request, "method", "POST")
        self.url = getattr(request, "url", None)
        self.query_params = query_params if query_params is not None else getattr(request, "query_params", {})
        self._json_body = dict(json_body or {})

    async def form(self):
        return {}

    async def json(self):
        return dict(self._json_body)


def expired_session_payload(session_id: str) -> dict[str, Any]:
    return {
        "expired": True,
        "session": {
            "session_id": session_id,
            "status": "idle",
            "messages": [],
            "steps": [],
            "pending_plan": None,
            "active_run": None,
        },
    }


def session_owned_by(record, client_id: str, owner_id: str = "") -> bool:
    """An explicit owner always wins over an actor/client identifier."""
    if not record:
        return False
    recorded_owner = str(record.get("owner_id") or "")
    # Existing private resources always require their explicit owner.
    # The client argument is only the owner for callers that create a
    # human/development session without a separate actor.
    return bool(recorded_owner and recorded_owner == (owner_id or client_id))


async def get_or_create_session(session_id: str | None, client_id: str, owner_id: str = "") -> dict[str, Any]:
    async with _agent_sessions_lock:
        existing = _agent_sessions.get(session_id or "")
        sid = session_id if session_owned_by(existing, client_id, owner_id) else str(uuid.uuid4())
        session = _agent_sessions.get(sid)
        if not session:
            session = {
                "session_id": sid,
                "client_id": client_id,
                "owner_id": owner_id or client_id,
                "title": "",
                "status": "idle",
                "messages": [],
                "steps": [],
                "pending_plan": None,
                "active_run": None,
                "workspace_context": {},
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
            _agent_sessions[sid] = session
        if not session.get("owner_id"):
            session["owner_id"] = owner_id or client_id
        session["client_id"] = client_id
        session["updated_at"] = _now_iso()
        return session


def cleanup_due() -> bool:
    """Rate-limit the periodic sweep (called on every chat request)."""
    global _last_session_cleanup
    if time.monotonic() - _last_session_cleanup < 50:
        return False
    _last_session_cleanup = time.monotonic()
    return True


async def cleanup_sessions() -> None:
    now = time.time()
    cutoff = now - AGENT_SESSION_TTL_SECONDS
    # running/monitoring 会话不受空闲 TTL 约束，但监控协程可能早已死亡
    # （进程重启、异常退出），不能让它们无限占用内存：超过最长存活时间
    # 后一并纳入清扫，并取消遗留的监控任务。
    max_lifetime_cutoff = now - AGENT_SESSION_MAX_LIFETIME_SECONDS
    async with _agent_sessions_lock:
        stale_ids = []
        for sid, session in _agent_sessions.items():
            if session.get("agent_image_busy"):
                continue
            updated = instant_time_key(session.get("updated_at")) or 0
            created = instant_time_key(session.get("created_at"))
            if created is None:
                created = updated
            if created < max_lifetime_cutoff or (
                updated < cutoff
                and session.get("status") not in {"running", "monitoring"}
            ):
                stale_ids.append(sid)
        for sid in stale_ids:
            _agent_sessions.pop(sid, None)
    for sid in stale_ids:
        task = _agent_monitor_tasks.pop(sid, None)
        if task and not task.done():
            task.cancel()
        # 被清扫的会话同步清掉持久锚点与对话记录，避免残留可恢复入口。
        try:
            session_store.drop_anchor(sid)
        except Exception:
            pass
        try:
            session_store.drop_transcript(sid)
        except Exception:
            pass


_logger = logging.getLogger(__name__)


def monitor_run_is_current(session: dict[str, Any], monitor_token: str | None) -> bool:
    """仅当 active_run 仍是本监控任务登记的那一轮时才允许改共享状态。

    同一会话连续提交新计划时，旧监控任务的取消回调可能晚于新一轮
    ``active_run`` 注册，旧任务据此识别自己已过期，
    不清空新任务的 active_run / 恢复锚点。恢复会话的 active_run 来自
    锚点、没有 token 字段，与恢复监控的 None token 匹配。active_run
    不存在（终态已清理）时必须返回 False：避免"空运行 + None token"
    意外匹配成当前轮。
    """
    active_run = session.get("active_run")
    if not active_run:
        return False
    return active_run.get("monitor_token") == monitor_token


def save_session_anchor(session: dict[str, Any]) -> None:
    """Persist the crash-recovery anchor，失败时显式标示「不可恢复」。

    持久化失败不能静默降级：Controller 重启后的恢复保证已失效，
    必须在日志与会话诊断里可见。下一次保存成功时
    清除失败标记，磁盘短暂不可写恢复后 UI 不再显示过期状态
    。
    """
    try:
        session_store.save_anchor(session)
        session.pop("recovery_anchor_failed", None)
    except Exception:
        _logger.warning(
            "保存 Agent 会话恢复锚点失败，Controller 重启后该会话不可恢复",
            exc_info=True,
        )
        session["recovery_anchor_failed"] = True


def clear_session_anchor(session: dict[str, Any]) -> None:
    try:
        session_store.drop_anchor(session.get("session_id") or "")
        session.pop("recovery_anchor_failed", None)
    except Exception:
        _logger.warning("清理 Agent 会话恢复锚点失败", exc_info=True)


def finish_run_state(session: dict[str, Any], status: str) -> None:
    """Finish a run and clear its recovery anchor together.

    Monitors must first check monitor_run_is_current() so an old run cannot
    clear the state or anchor belonging to its replacement.
    """
    # A recovered monitor is transient. Final status belongs to the real task.
    if session.get("active_run"):
        from .session_log import active_monitor_step, clear_monitor_recovery, update_step

        uncertain = status in {"error", "cancelled"}
        clear_monitor_recovery(
            session, session["active_run"],
            status="warning" if uncertain else "done",
            detail="已停止跟踪，后台任务状态未确认；请到对应任务页面查看。" if uncertain else "",
        )
        step = active_monitor_step(session, session["active_run"])
        if step and step.get("status") == "running":
            update_step(session, step, "warning", "监控已结束，后台任务最终状态未确认。")
    session["status"] = status
    session["active_run"] = None
    clear_session_anchor(session)
    from .session_log import _persist_transcript

    _persist_transcript(session)


def owner_id_from_request_shim(request_shim: Any) -> str:
    """Resolve the ADR 0010 owner from a request-like object, tolerantly.

    监控/恢复路径可能拿到没有 ``state`` 的极简请求对象（回归测试 shim、
    恢复会话的重建监控），此时返回空串，由调用方回退会话持久化的
    ``owner_id``，不因缺请求身份而中断监控。
    """
    try:
        return str(owner_id_from_request(request_shim) or "")
    except (AttributeError, TypeError):
        return ""


def session_from_anchor(anchor: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild a minimal monitoring session from a persisted anchor."""
    sid = str(anchor.get("session_id") or "")
    active_run = anchor.get("active_run") or {}
    if not sid or not (
        active_run.get("cluster_job_id") or active_run.get("automation_run_id")
        or (active_run.get("redmine_run_id") and active_run.get("redmine_issue_id"))
    ):
        return None
    return {
        "session_id": sid,
        "client_id": anchor.get("client_id") or "",
        "owner_id": anchor.get("owner_id") or "",
        "title": anchor.get("title") or "",
        "status": "monitoring",
        "messages": [],
        "steps": [],
        "pending_plan": None,
        "active_run": dict(active_run),
        "workspace_context": dict(anchor.get("workspace_context") or {}),
        "created_at": anchor.get("created_at") or _now_iso(),
        "updated_at": _now_iso(),
        "recovered": True,
    }


def restore_session(session_id: str, client_id: str, owner_id: str = "") -> dict[str, Any] | None:
    """Restore a session for its owner after a Controller restart.

    锚点存的是会话创建时的 ``client_id``（浏览器稳定 ID）；而路由收到的
    请求主体身份可能是 agent/自动化 actor id（``agent:tok`` 等，ADR 0010
    下与 resource_owner_id 不同）。调用方需同时传入请求主体的
    resource_owner_id 做属主判定：必须命中明确的 owner，
    不允许通过旧 client_id 绕过资源归属。恢复时保留原 owner。

    同属主已有内存会话时必须复用现有对象（只重绑请求主体身份），不能
    从锚点重建覆盖：内存对象正被活跃监控任务持有并更新，重建会让
    监控任务继续写旧对象、新查询拿到停滞的副本。
    """
    with _restore_lock:
        anchor = session_store.load_anchors().get(session_id)
        if not anchor:
            return None
        if not session_owned_by(anchor, client_id, owner_id):
            return None
        existing = _agent_sessions.get(session_id)
        if existing and str(existing.get("owner_id") or "") == str(anchor.get("owner_id") or ""):
            existing["client_id"] = client_id
            if owner_id:
                existing["owner_id"] = owner_id
            return existing
        session = session_from_anchor(anchor)
        if session:
            session["client_id"] = client_id
            if owner_id:
                session["owner_id"] = owner_id
            # Restore history before the first recovery step can replace its transcript.
            transcript = session_store.load_transcript(session_id)
            if session_owned_by(transcript, client_id, owner_id):
                session["messages"] = list(transcript.get("messages") or [])
                session["steps"] = list(transcript.get("steps") or [])
            from .session_log import clear_legacy_monitor_steps, close_unowned_steps

            clear_legacy_monitor_steps(session)
            close_unowned_steps(session)
            _agent_sessions[session_id] = session
        return session


def _restore_session_from_transcript(
    session_id: str, client_id: str, owner_id: str
) -> dict[str, Any] | None:
    """从落盘对话记录重建只读会话（无活跃运行的重启恢复）。

    消息/步骤原样回放（落盘前已脱敏）；pending_plan 不落盘，重启后
    待确认计划失效，用户需要重新描述或重新规划。
    """
    if not client_id and not owner_id:
        return None
    try:
        record = session_store.load_transcript(session_id)
    except Exception:
        return None
    if not record:
        return None
    if not session_owned_by(record, client_id, owner_id):
        return None
    session = {
        "session_id": session_id,
        "client_id": client_id or str(record.get("client_id") or ""),
        "owner_id": owner_id or str(record.get("owner_id") or ""),
        "title": record.get("title") or "",
        "status": record.get("status") or "idle",
        "messages": list(record.get("messages") or []),
        "steps": list(record.get("steps") or []),
        "pending_plan": None,
        "active_run": None,
        "workspace_context": dict(record.get("workspace_context") or {}),
        "created_at": record.get("created_at") or "",
        "updated_at": record.get("updated_at") or "",
        "recovered": True,
    }
    if session["status"] in {"running", "monitoring", "thinking", "planning", "awaiting_authorization", "analyzing"}:
        # 记录里的运行状态已无人续接，不能伪装成进行中。
        session["status"] = "idle"
    from .session_log import _persist_transcript, clear_legacy_monitor_steps, close_unowned_steps

    clear_legacy_monitor_steps(session)
    close_unowned_steps(session)
    _persist_transcript(session)
    _agent_sessions[session_id] = session
    return session


def _session_directory_entry(session_id: str, anchor: dict[str, Any]) -> dict[str, Any]:
    live = _agent_sessions.get(session_id)
    source = live or anchor
    return {
        "session_id": session_id,
        "title": str(source.get("title") or "未命名会话"),
        "status": str(source.get("status") or "idle"),
        "created_at": source.get("created_at") or "",
        "updated_at": source.get("updated_at") or "",
        "active": bool(live and (live.get("active_run") or live.get("pending_plan"))),
    }


def _session_directory(client_id: str, owner_id: str) -> list[dict[str, Any]]:
    """合并内存会话、持久锚点与落盘记录，返回该客户端的会话目录（新→旧）。

    内存会话与同 id 锚点/记录合并去重；仅保留 client_id 或 owner_id
    命中的会话（与恢复属主判定同语义），记录文件携带重启前的对话
    元数据，保证强刷/重启后目录不丢会话。
    """
    entries: dict[str, dict[str, Any]] = {}
    for session_id, session in _agent_sessions.items():
        if session_owned_by(session, client_id, owner_id):
            entries[session_id] = _session_directory_entry(session_id, {})
    try:
        anchors = session_store.load_anchors()
    except Exception:
        anchors = {}
    for session_id, anchor in anchors.items():
        matched = session_owned_by(anchor, client_id, owner_id)
        if matched and session_id not in entries:
            entries[session_id] = _session_directory_entry(session_id, anchor)
    try:
        transcripts = session_store.load_transcripts()
    except Exception:
        transcripts = {}
    for session_id, record in transcripts.items():
        matched = session_owned_by(record, client_id, owner_id)
        if matched and session_id not in entries:
            entries[session_id] = {
                "session_id": session_id,
                "title": str(record.get("title") or "未命名会话"),
                "status": str(record.get("status") or "idle"),
                "created_at": record.get("created_at") or "",
                "updated_at": record.get("updated_at") or "",
                "active": False,
            }
    return sorted(entries.values(), key=lambda item: item.get("updated_at") or "", reverse=True)


def delete_session(session_id: str, client_id: str, owner_id: str):
    """Discard an owned session from live state, anchors or saved transcripts."""
    session = _agent_sessions.get(session_id)
    if not session_owned_by(session, client_id, owner_id):
        session = restore_session(session_id, client_id, owner_id)
    if not session:
        session = _restore_session_from_transcript(session_id, client_id, owner_id)
    if not session_owned_by(session, client_id, owner_id):
        return error_response("Agent session not found", 404)
    if session.get("agent_image_busy"):
        return error_response("图片分析尚未结束，请取消或等待完成后删除会话", 409)
    task = _agent_monitor_tasks.pop(session_id, None)
    if task and not task.done():
        task.cancel()
    from features.assistant.project_agent import cancel_project_turn

    cancel_project_turn(session_id)
    _agent_sessions.pop(session_id, None)
    try:
        session_store.drop_anchor(session_id)
    except Exception:
        pass
    try:
        session_store.drop_transcript(session_id)
    except Exception:
        pass
    return success_response({"session_id": session_id}, "Agent session deleted")
