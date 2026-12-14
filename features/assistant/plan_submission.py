"""Shared validation and idempotent submission for confirmed Agent plans.

Execution and retry decisions remain owned by the ATS workflow, not this module.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any


MAX_AGENT_RETRIES = 3


def validate_plain_test_plan(plan: dict[str, Any]) -> str:
    """Reject unsupported stages before the Agent submits to the ATS run contract."""
    if plan.get("type") not in (None, "test_execution"):
        return "此计划不是普通测试计划，请通过 GMS ATS 工作流执行"
    if any(plan.get(name) for name in ("flash", "firmware", "aoa", "build", "workflow_draft")):
        return "编译、固件和 AOA 阶段只能通过 GMS ATS 工作流执行"
    actions = plan.get("pre_actions") or []
    if not isinstance(actions, list):
        return "测试前置阶段格式无效，请重新生成执行计划"
    for action in actions:
        if not isinstance(action, dict) or action.get("type") != "connect_wifi":
            return "测试前置阶段不受旧执行入口支持，请改用 GMS ATS 工作流"
        if not str(action.get("ssid") or "").strip():
            return "测试前连接 Wi-Fi 缺少 SSID，请先配置网络"
    return ""



async def submit_pending_plan_once(
    plan: dict[str, Any],
    execute: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> tuple[dict[str, Any] | None, str]:
    """同一计划只允许提交一次；返回 ``(提交结果, 重复确认提示语)``。

    - 结果非 ``None``：本次调用真正执行了提交（成功或失败），调用方按
      既有失败分支呈现错误；
    - 结果为 ``None``：重复确认被状态机吸收，提示语可直接追加为助手
      消息，不再次进入启动逻辑。

    失败把计划置回 ``failed`` 并保留在会话上，允许修正后重新确认；
    ``submitted`` 是终态，新一轮计划生成时会整体覆盖。
    """
    state = str(plan.get("submit_state") or "pending")
    if state == "submitting":
        return None, "该计划正在提交中，请勿重复确认。"
    if state == "submitted":
        return None, "该计划已提交执行，请勿重复确认；当前运行进度见会话状态。"
    if not plan.get("operation_id"):
        plan["operation_id"] = str(uuid.uuid4())
    plan["submit_state"] = "submitting"
    try:
        result = await execute(plan)
    except (asyncio.CancelledError, Exception):
        plan["submit_state"] = "failed"
        raise
    if result.get("success"):
        plan["submit_state"] = "submitted"
    else:
        plan["submit_state"] = "failed"
    return result, ""
