"""Confirmation-gated assistant follow-up & remediation actions for ATS runs."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any

from features.assistant.response import ToolResult
from features.users import owner_id_from_request
from foundation.ports.cluster import get_local_worker_id
from foundation.security.redaction import redact_sensitive_text


_RETRY_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")


def normalize_serial_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
    elif isinstance(raw, str):
        items = [part.strip() for part in re.split(r"[\s,，;；]+", raw) if part.strip()]
    else:
        items = []
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def build_post_run_quick_actions(
    *,
    run_id: str,
    status: str,
    report_timestamp: str = "",
    failed_count: int = 0,
    test_incomplete: bool = False,
    can_retry_failed_cases: bool = False,
) -> list[dict[str, Any]]:
    """Build actionable one-click follow-up buttons for failed/incomplete ATS runs."""
    actions: list[dict[str, Any]] = [
        {"label": "查看自动工坊", "page": "automation", "params": {"automation_run_id": run_id}},
    ]
    if report_timestamp:
        actions.append({
            "label": "打开报告分析",
            "page": "reports",
            "params": {"report_timestamp": report_timestamp},
        })
    if failed_count > 0 and can_retry_failed_cases:
        actions.append({
            "label": "仅重测失败用例",
            "action": "automation_retry_failed_cases",
            "params": {"run_id": run_id},
        })
    if status != "cancelled":
        actions.append({
            "label": "重跑流水线",
            "action": "automation_run_retry",
            "params": {"run_id": run_id},
        })
    if failed_count > 0:
        actions.append({
            "label": "发起智能收敛",
            "page": "automation",
            "params": {"automation_run_id": run_id},
        })
    elif test_incomplete:
        actions.append({
            "label": "深入诊断本次运行",
            "action": "automation_run_diagnose",
            "params": {"run_id": run_id},
        })
    if failed_count > 0 or test_incomplete or status not in {"completed", "cancelled"}:
        actions.append({
            "label": "生成 kkagent 排障交接包",
            "action": "assistant_kkagent_handoff",
            "params": {"run_id": run_id},
        })
    return actions


def _attach_retry_monitor(
    session: dict[str, Any],
    request: Any,
    source_run_id: str,
    retried_run: dict[str, Any],
) -> str:
    from features.assistant.session_registry import AgentRequestShim, start_monitor_task
    from features.assistant.workflow_execution import monitor_workflow_run

    new_run_id = str(retried_run.get("id") or "")
    monitor_token = uuid.uuid4().hex
    session["active_run"] = {
        "automation_run_id": new_run_id,
        "retry_of_run_id": source_run_id,
        "monitor_token": monitor_token,
    }
    session["status"] = "monitoring"
    session.setdefault("workspace_context", {})["automation_run_id"] = new_run_id
    if session.get("session_id"):
        start_monitor_task(
            session["session_id"],
            monitor_workflow_run(session["session_id"], AgentRequestShim(request), monitor_token),
        )
    return new_run_id


def _load_owned_source_run(
    run_id: str,
    *,
    tool_name: str,
    owner_id: str,
    is_admin: bool,
    is_unprivileged_admin: bool = False,
) -> tuple[Any, dict[str, Any] | None, ToolResult | None]:
    from features.auth import build_elevation_required_detail
    from features.automation import get_automation_service

    if not run_id:
        return None, None, ToolResult(
            success=False,
            tool_name=tool_name,
            error="请提供需要重跑的 run_id",
            formatted_text="请提供需要重跑的自动工坊 run_id。",
        )
    service = get_automation_service()
    existing = service.get_run(run_id)
    if not existing:
        return service, None, ToolResult(
            success=False,
            tool_name=tool_name,
            error=f"未找到自动工坊运行记录: {run_id}",
            formatted_text=f"未找到自动工坊运行记录：{run_id}。",
        )
    if not is_admin and str(existing.get("created_by") or "") != owner_id:
        if is_unprivileged_admin:
            detail = build_elevation_required_detail(
                "管理员跨用户重跑需先完成提权验证",
                action_label="跨用户重跑流水线",
            )
            return service, None, ToolResult(
                success=False,
                tool_name=tool_name,
                data={"status_code": 403, **detail},
                error="管理员跨用户重跑需先完成提权验证",
                formatted_text="权限不足：管理员操作他人流水线需先完成提权验证（Sudo Mode）。",
            )
        return service, None, ToolResult(
            success=False,
            tool_name=tool_name,
            error="仅运行创建者或管理员可发起重跑",
            formatted_text="权限不足：仅运行创建者或管理员可操作该流水线。",
        )
    return service, existing, None


async def run_automation_retry_tool(
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Confirmation-gated full-pipeline retry of an owned ATS run."""
    from features.auth import is_elevated, require_authenticated_user

    principal = require_authenticated_user(request)
    owner_id = str(principal.resource_owner_id or owner_id_from_request(request) or "")
    elevated = bool(is_elevated(request))
    # Sudo Mode: is_elevated(request) already honors admin_sudo_mode_enabled()
    # (returns True for role=="admin" when Sudo Mode is off, and requires a live
    # elevation grant when Sudo Mode is on).
    is_admin = elevated
    is_unprivileged_admin = principal.role == "admin" and not elevated

    workspace = session.get("workspace_context") or {}
    run_id = str(
        params.get("run_id")
        or params.get("automation_run_id")
        or workspace.get("automation_run_id")
        or ""
    ).strip()

    service, _existing, err = await asyncio.to_thread(
        _load_owned_source_run,
        run_id,
        tool_name="automation_run_retry",
        owner_id=owner_id,
        is_admin=is_admin,
        is_unprivileged_admin=is_unprivileged_admin,
    )
    if err is not None:
        return err

    try:
        retried = await asyncio.to_thread(
            service.retry_run, run_id, principal=principal, elevated=elevated
        )
    except ValueError as exc:
        msg = redact_sensitive_text(str(exc))
        return ToolResult(
            success=False,
            tool_name="automation_run_retry",
            error=msg,
            formatted_text=f"无法重跑 {run_id}：{msg}",
        )

    new_run_id = _attach_retry_monitor(session, request, run_id, retried)
    return ToolResult(
        success=True,
        tool_name="automation_run_retry",
        data={"run_id": new_run_id, "retry_of_run_id": run_id, "status": retried.get("status") or "queued"},
        formatted_text=f"已基于 `{run_id}` 创建重跑流水线 `{new_run_id}`，正在持续监控执行进展。",
        kind="status",
        page="automation",
    )


async def run_automation_retry_failed_cases_tool(
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Confirmation-gated failed-case subset Retry (skips build & flash, preserves suite/worker)."""
    from features.auth import is_elevated, require_authenticated_user

    principal = require_authenticated_user(request)
    owner_id = str(principal.resource_owner_id or owner_id_from_request(request) or "")
    elevated = bool(is_elevated(request))
    is_admin = elevated
    is_unprivileged_admin = principal.role == "admin" and not elevated

    workspace = session.get("workspace_context") or {}
    run_id = str(
        params.get("run_id")
        or params.get("automation_run_id")
        or workspace.get("automation_run_id")
        or ""
    ).strip()

    service, existing, err = await asyncio.to_thread(
        _load_owned_source_run,
        run_id,
        tool_name="automation_retry_failed_cases",
        owner_id=owner_id,
        is_admin=is_admin,
        is_unprivileged_admin=is_unprivileged_admin,
    )
    if err is not None or existing is None:
        return err  # type: ignore[return-value]

    try:
        summary = json.loads(existing.get("test_summary_json") or "{}")
    except (TypeError, ValueError):
        summary = {}
    if not isinstance(summary, dict):
        summary = {}

    retry_dir = str(summary.get("retry_dir") or "").strip()
    if not retry_dir or not _RETRY_DIR_RE.fullmatch(retry_dir):
        return ToolResult(
            success=False,
            tool_name="automation_retry_failed_cases",
            error="缺少原始套件报告目录（retry_dir），无法发起失败用例重测",
            formatted_text=f"`{run_id}` 缺少有效的原始套件结果目录（retry_dir），请使用「重跑流水线」。",
        )

    try:
        plan = json.loads(existing.get("test_plan_json") or "{}")
    except (TypeError, ValueError):
        plan = {}
    if not isinstance(plan, dict) or not plan.get("test_suite"):
        return ToolResult(
            success=False,
            tool_name="automation_retry_failed_cases",
            error="原运行缺少 test_suite 绑定",
            formatted_text=f"`{run_id}` 缺少 test_suite 绑定，无法按历史目录重测失败用例。",
        )

    subset_plan = {
        k: v
        for k, v in plan.items()
        if k not in {"build", "jenkins", "aoa", "gsi", "bootloader", "test_module", "test_case", "modules"}
    }
    subset_plan.update({
        "flash": {"mode": "skip"},
        "retry_dir": retry_dir,
        "worker_id": str(summary.get("retry_worker_id") or existing.get("worker_id") or ""),
    })
    try:
        devices = json.loads(existing.get("devices_json") or "[]")
        if not isinstance(devices, list):
            devices = []
    except (TypeError, ValueError):
        devices = []

    req_body = {
        "profile_id": str(existing.get("profile_id") or "assistant_retry"),
        "source_type": "manual_retry",
        "project": str(existing.get("project") or ""),
        "branch": str(existing.get("branch") or ""),
        "devices": devices,
        "test_plan": subset_plan,
    }
    try:
        retried = await asyncio.to_thread(
            service.create_run, req_body, principal=principal, elevated=elevated
        )
    except ValueError as exc:
        msg = redact_sensitive_text(str(exc))
        return ToolResult(
            success=False,
            tool_name="automation_retry_failed_cases",
            error=msg,
            formatted_text=f"无法创建失败用例重测 {run_id}：{msg}",
        )

    new_run_id = _attach_retry_monitor(session, request, run_id, retried)
    return ToolResult(
        success=True,
        tool_name="automation_retry_failed_cases",
        data={
            "run_id": new_run_id,
            "retry_of_run_id": run_id,
            "retry_dir": retry_dir,
            "status": retried.get("status") or "queued",
        },
        formatted_text=(
            f"已基于 `{run_id}`（报告目录 `{retry_dir}`）创建失败用例重测流水线 `{new_run_id}`，"
            "已跳过构建与烧写，正在监控执行进展。"
        ),
        kind="status",
        page="automation",
    )


async def run_device_prepare_screen_tool(
    executor_instance: Any,
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Confirmation-gated whitelisted device prep: wake screen, dismiss keyguard, stay awake."""
    from features.cluster import ClusterDeviceAction, device_action
    from foundation.web.error_model import ApiError

    serials = normalize_serial_list(
        params.get("device_serials") or params.get("devices") or params.get("device_id")
    )
    if not serials:
        return ToolResult(
            success=False,
            tool_name="device_prepare_screen",
            error="请指定需要唤醒常亮的设备序列号列表",
            formatted_text="请提供至少一台设备的序列号（device_serials）。",
        )
    loaded = await executor_instance._load_device_summaries(request)
    if isinstance(loaded, ToolResult):
        return loaded

    by_serial = {str(item.get("serial_no") or item.get("device_id") or ""): item for item in loaded}
    grouped: dict[str, list[str]] = {}
    missing: list[str] = []
    for serial in serials:
        row = by_serial.get(serial) or next(
            (item for item in loaded if str(item.get("device_id") or "").endswith(f":{serial}")),
            None,
        )
        if not row:
            missing.append(serial)
            continue
        wid = str(row.get("worker_id") or get_local_worker_id() or "").strip()
        full_id = str(row.get("device_id") or serial)
        grouped.setdefault(wid, []).append(full_id)

    if missing and not grouped:
        msg = f"未找到设备：{', '.join(missing)}"
        return ToolResult(success=False, tool_name="device_prepare_screen", error=msg, formatted_text=msg)

    per_worker_results: list[dict[str, Any]] = []
    all_ok = not missing
    lines = ["### 设备唤醒与常亮结果"]
    for wid, dev_ids in grouped.items():
        body = ClusterDeviceAction(
            worker_id=wid,
            action="wake_screen",
            devices=dev_ids,
            options={},
        )
        try:
            resp = await device_action(body, request)
        except ApiError as exc:
            all_ok = False
            err_msg = redact_sensitive_text(exc.message)
            per_worker_results.append({"worker_id": wid, "devices": dev_ids, "error": err_msg})
            lines.append(f"- Worker `{wid}`（{', '.join(dev_ids)}）：❌ 唤醒失败：{err_msg}")
            continue
        items = resp.get("results") if isinstance(resp, dict) else None
        items_ok = (
            all(isinstance(item, dict) and bool(item.get("success", True)) for item in items)
            if isinstance(items, list) and items
            else True
        )
        ok = bool(resp.get("success", True)) and items_ok
        if not ok:
            all_ok = False
        per_worker_results.append({"worker_id": wid, "devices": dev_ids, "result": resp})
        lines.append(
            f"- Worker `{wid}`（{', '.join(dev_ids)}）：{'✅ 已唤醒并设置常亮' if ok else '⚠️ 部分设备未确认亮屏解锁'}"
        )
    if missing:
        lines.append(f"- 未找到设备：{', '.join(missing)}")

    return ToolResult(
        success=all_ok,
        tool_name="device_prepare_screen",
        data={"results": per_worker_results, "missing": missing},
        formatted_text="\n".join(lines),
        error="" if all_ok else "部分设备唤醒常亮未完全成功",
        kind="status",
        page="devices",
    )
