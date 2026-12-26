"""Agent session transcript: messages, steps, and redacted parameter text."""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, is_dataclass
from typing import Any

from features.assistant import session_store
from foundation.observability.timestamps import elapsed_seconds, parse_utc, utc_iso_seconds_offset
from foundation.security.redaction import redact_sensitive_data


_logger = logging.getLogger(__name__)


def jsonable(value: Any) -> Any:
    """Return a JSON-serializable copy of Agent session data."""
    if is_dataclass(value):
        return jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "model_dump"):
        return jsonable(value.model_dump())
    return str(value)


def session_payload(session: dict[str, Any]) -> dict[str, Any]:
    return redact_sensitive_data(jsonable(session))


def display_record(session: dict[str, Any], record: dict[str, Any], private_params=None) -> dict[str, Any]:
    """Sanitize public history without replacing the internal execution plan."""
    safe = session_payload({
        'record': record, 'messages': session.get('messages', []), 'steps': session.get('steps', []),
        'pending_plan': session.get('pending_plan'),
        'context': session.get('context'), 'private_params': private_params,
    })
    session['messages'] = safe['messages']
    session['steps'] = safe['steps']
    if 'context' in session:
        session['context'] = safe['context']
    return safe['record']


# 步骤终态集合：进入这些状态时记录 finished_at / duration_seconds。
_STEP_TERMINAL_STATUSES = ("done", "warning", "error")


def _settle_step(step: dict[str, Any]) -> None:
    """步骤进入终态时补记结束时刻与耗时（秒，1 位小数）。幂等。

    开始时刻取 ``started_at``（追加时刻）；历史数据缺字段时回退
    ``created_at``，解析失败按 0 秒兜底——耗时只是展示信息，
    任何异常都不应影响会话流转。
    """
    if step.get("status") not in _STEP_TERMINAL_STATUSES or step.get("finished_at"):
        return
    finished = utc_iso_seconds_offset()
    step["finished_at"] = finished
    duration = max(0.0, elapsed_seconds(
        str(step.get("started_at") or step.get("created_at") or finished),
        now=parse_utc(finished),
    ) or 0.0)
    step["duration_seconds"] = round(duration, 1)


def _persist_transcript(session: dict[str, Any]) -> None:
    """会话记录落盘（尽力而为）：Controller 重启后可恢复对话正文。

    消息/步骤在进入会话时已经 ``display_record`` 脱敏，这里只是转存；
    落盘失败只记日志，不阻断对话。
    """
    try:
        session_store.save_transcript(session)
    except Exception:
        _logger.warning(
            "保存 Agent 会话记录失败，Controller 重启后该会话不可恢复",
            exc_info=True,
        )


def _new_message(role: str, content: str, kind: str = "text", data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "role": role,
        "kind": kind,
        "content": content,
        "data": data or {},
        "created_at": utc_iso_seconds_offset(),
    }


def _next_step_activity(session: dict[str, Any]) -> int:
    """A session-local order independent of wall-clock precision or clock changes."""
    return 1 + max((int(item.get("activity_seq") or 0)
                    for item in session.get("steps", [])), default=0)


def update_step(session: dict[str, Any], step: dict[str, Any] | str, status: str, detail: str,
                data: dict[str, Any] | None = None, *, persist: bool = True) -> bool:
    """Update one live step, never reopen or overwrite a settled terminal outcome.

    Identity, creation time and start time stay fixed. A change advances the
    activity sequence; terminal changes always persist, including progress-only
    callers that deliberately suppress intermediate disk writes.
    """
    step_id = step if isinstance(step, str) else step.get("id")
    if step_id:
        # A new transcript record may have replaced the old dictionary during an await.
        step = next((item for item in session.get("steps", []) if item.get("id") == step_id), None)
    if not isinstance(step, dict):
        return False
    if step.get("status") in _STEP_TERMINAL_STATUSES:
        if not step.get("finished_at"):
            _settle_step(step)
            _persist_transcript(session)
        return False
    detail = redact_sensitive_data(detail)
    safe_data = redact_sensitive_data(jsonable(data)) if data is not None else step.get("data", {})
    changed = (step.get("status"), step.get("detail"), step.get("data")) != (status, detail, safe_data)
    if not changed:
        return False
    step.update(status=status, detail=detail, data=safe_data,
                updated_at=utc_iso_seconds_offset(), activity_seq=_next_step_activity(session))
    _settle_step(step)
    session["updated_at"] = step["updated_at"]
    if persist or status in _STEP_TERMINAL_STATUSES:
        _persist_transcript(session)
    return True


def close_unowned_steps(session: dict[str, Any], *, planning_only: bool = False,
                        detail: str = "原执行已中断，无法确认最终结果；请重新发起。") -> None:
    """Settle orphaned running steps without inventing a backend task outcome."""
    active = session.get("active_run") or {}
    owned = active_monitor_step(session, active) if active else None
    for step in session.get("steps") or []:
        if step is owned or step.get("status") != "running":
            continue
        if planning_only and not (step.get("title") == "Agent 规划" or
                                  (step.get("data") or {}).get("kind") in {"agent_planning", "agent_model_wait"}):
            continue
        update_step(session, step, "warning", detail)


def _append_step(session: dict[str, Any], title: str, status: str = "done", detail: str = "",
                 data: dict[str, Any] | None = None, *, started_at: str | None = None) -> str:
    now = utc_iso_seconds_offset()
    step = {
        "id": str(uuid.uuid4()),
        "title": title,
        "status": status,
        "detail": detail,
        "data": data or {},
        "created_at": now,
        "started_at": started_at or now,
        "updated_at": now,
        "activity_seq": _next_step_activity(session),
    }
    safe = display_record(session, step)
    session.setdefault("steps", []).append(safe)
    _settle_step(safe)
    session["updated_at"] = utc_iso_seconds_offset()
    _persist_transcript(session)
    return safe["id"]


RECOVERY_STEP_TITLE = "任务监控恢复"
_RECOVERY_TITLES = frozenset((RECOVERY_STEP_TITLE, "会话已恢复"))


def clear_legacy_monitor_steps(session: dict[str, Any]) -> None:
    """Remove obsolete internal monitor markers from persisted UI history."""
    steps = session.get("steps") or []
    remaining = [step for step in steps if step.get("title") not in _RECOVERY_TITLES
                 and (step.get("data") or {}).get("kind") != "agent_recovery_monitor"]
    if len(remaining) != len(steps):
        session["steps"] = remaining
        _persist_transcript(session)
    (session.get("active_run") or {}).pop("recovery_step_id", None)


def active_monitor_step(session: dict[str, Any], active: dict[str, Any]) -> dict[str, Any] | None:
    """Match the business step to the durable run, never to a query or recovery marker."""
    for step in reversed(session.get("steps") or []):
        data = step.get("data") or {}
        if step.get("title") in _RECOVERY_TITLES or data.get("kind") == "agent_recovery_monitor":
            continue
        if active.get("redmine_run_id"):
            if (data.get("redmine_run_id") == active["redmine_run_id"]
                    and (step.get("id") == active.get("redmine_step_id")
                         or step.get("title") == f"Redmine #{active.get('redmine_issue_id')} 分析")):
                return step
        elif active.get("automation_run_id"):
            if (data.get("automation_run_id") == active["automation_run_id"]
                    and step.get("title") == "创建 ATS 工作流"):
                return step
        elif active.get("cluster_job_id"):
            job_id = data.get("cluster_job_id") or (data.get("correlation") or {}).get("cluster_job_id")
            if job_id == active["cluster_job_id"] and step.get("title") in {"启动测试", "启动 retry"}:
                return step
        elif active.get("test_step_id") and step.get("id") == active["test_step_id"]:
            return step
    return None


def begin_monitor_recovery(session: dict[str, Any], active: dict[str, Any]) -> None:
    """Reconnect the original task without introducing a separate execution step."""
    if not any(active.get(key) for key in ("redmine_run_id", "automation_run_id", "cluster_job_id")):
        return
    clear_legacy_monitor_steps(session)
    step = active_monitor_step(session, active)
    if step is None:
        if active.get("redmine_run_id"):
            title = f"Redmine #{active['redmine_issue_id']} 分析"
            data = {key: active[key] for key in ("redmine_run_id", "redmine_issue_id")}
        elif active.get("automation_run_id"):
            title = "创建 ATS 工作流"
            data = {"automation_run_id": active["automation_run_id"]}
        else:
            title = "启动测试"
            data = {"cluster_job_id": active["cluster_job_id"]}
        _append_step(session, title, "running", "等待后台任务状态", data,
                     started_at=active.get("started_at"))
        step = session["steps"][-1]
        if active.get("started_at"):
            step["created_at"] = active["started_at"]
    if active.get("redmine_run_id"):
        active["redmine_step_id"] = step["id"]
    active["monitor_recovering"] = True
    active["monitor_step_id"] = step["id"]
    session["updated_at"] = utc_iso_seconds_offset()
    _persist_transcript(session)
    from .session_registry import save_session_anchor

    save_session_anchor(session)
    _logger.info("Agent monitor reconnecting: %s", session.get("session_id"))


def confirm_monitor_recovery(session: dict[str, Any], active: dict[str, Any]) -> None:
    """A successful read confirms the connection, not completion of the task."""
    if active.pop("monitor_recovering", False):
        active.pop("monitor_step_id", None)
        session["updated_at"] = utc_iso_seconds_offset()
        _logger.info("Agent monitor reconnected: %s", session.get("session_id"))


def clear_monitor_recovery(
    session: dict[str, Any], active: dict[str, Any], *,
    status: str = "done", detail: str = "",
) -> None:
    """Clear connection state; uncertain monitoring must not imply backend failure."""
    confirm_monitor_recovery(session, active)
    active.pop("monitor_step_id", None)
    clear_legacy_monitor_steps(session)
    if status == "warning":
        step = active_monitor_step(session, active)
        if step and step.get("status") == "running":
            update_step(session, step, "warning", detail)


def _derive_session_title(session: dict[str, Any], content: str) -> None:
    """首次用户输入派生会话标题（会话目录展示用），只取首个非空行。"""
    if session.get("title"):
        return
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
    if first_line:
        session["title"] = first_line[:40]


def append_gms_policy_lookup(session, target, *, public_comparison=""):
    """Give the browser a lookup reference for the elevated read route."""
    message = _append_message(
        session, "assistant",
        public_comparison or "正在读取 GMS Requirements，按条款与表格展示授权原文及适用条件。",
        data={"gms_policy_lookup": target, **({"gms_policy_with_cdd": True} if public_comparison else {})},
    )
    _append_step(session, "GMS 政策来源定位", "done", "已选择授权原文查询入口，尚未读取内容",
                 data={"policy_message_id": message["id"]})


def _append_message(session: dict[str, Any], role: str, content: str, kind: str = "text", data: dict[str, Any] | None = None, *, private_params=None) -> dict[str, Any]:
    if role == "user":
        _derive_session_title(session, content)
    msg = _new_message(role, content, kind=kind, data=data)
    msg = display_record(session, msg, private_params)
    session.setdefault("messages", []).append(msg)
    session["updated_at"] = utc_iso_seconds_offset()
    _persist_transcript(session)
    return msg


def _format_params(params: dict[str, Any]) -> str:
    """格式化参数为可读文本。"""
    if not params:
        return "无"
    display = redact_sensitive_data(jsonable(params))
    lines = [f"- {k}: {v}" for k, v in display.items() if v]
    return "\n".join(lines) if lines else "无"
