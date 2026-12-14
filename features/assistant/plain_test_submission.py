"""Bridge plain Agent tests to the durable ATS Run contract.

Only historical recovery may use the Agent's old test monitor. A newly
confirmed plain test never dispatches Wi-Fi, tests or retries independently.
"""

from __future__ import annotations

import uuid
from typing import Any

from features.assistant.plan_submission import MAX_AGENT_RETRIES, validate_plain_test_plan
from foundation.config import config_manager


def automation_body_for_plain_test(plan: dict[str, Any]) -> dict[str, Any]:
    invalid = validate_plain_test_plan(plan)
    if invalid:
        raise ValueError(invalid)
    req = plan.get("request") or {}
    devices = list(req.get("devices") or [])
    suite = str(req.get("test_suite") or "").strip()
    if not devices:
        raise ValueError("没有可用设备")
    if not suite and not req.get("retry_dir"):
        raise ValueError("没有匹配到测试套件")
    test_type = str(req.get("test_type") or "").strip().upper()
    if not test_type and suite:
        from features.test_execution import detect_test_type_from_suite_path

        test_type = str(detect_test_type_from_suite_path(suite) or "").upper()
    if not test_type:
        raise ValueError("无法确认测试类型，请重新选择测试套件")

    from features.assistant.plan_context import local_worker_id

    test_plan: dict[str, Any] = {
        "flash": {"mode": "skip"},
        "test_type": test_type,
        "worker_id": str(req.get("worker_id") or local_worker_id()),
        "test_suite": suite,
    }
    for field in ("test_module", "test_case", "retry_dir"):
        value = str(req.get(field) or "").strip()
        if value:
            test_plan[field] = value

    actions = plan.get("pre_actions") or []
    if len(actions) > 1:
        raise ValueError("普通测试仅支持一个已验证的 Wi-Fi 前置阶段")
    if actions:
        action = actions[0]
        ssid = str(action.get("ssid") or "").strip()
        # ATS resolves secrets from the configured network profile. Do not
        # persist a password in the durable run or silently replace it.
        defaults = config_manager.get_wifi_defaults(strict_ssid=ssid)
        configured_password = str(defaults.get("password") or "")
        supplied_password = str(action.get("password") or "")
        if supplied_password and supplied_password != configured_password:
            raise ValueError("Wi-Fi 凭据与系统默认配置不一致，请先更新系统 Wi-Fi 配置")
        if len(devices) != 1:
            raise ValueError("Wi-Fi 验证工作流一次只能选择一台设备")
        test_plan["wifi"] = {"ssid": ssid}

    policy = plan.get("policy") or {}
    retries = int(policy.get("retry_count") or 0)
    if retries < 0 or retries > MAX_AGENT_RETRIES:
        raise ValueError(f"自动 Retry 次数必须为 0～{MAX_AGENT_RETRIES}")
    if retries:
        test_plan["retry_policy"] = {"max_retries": retries}

    operation_id = str(plan.get("operation_id") or "").strip()
    if not operation_id:
        operation_id = plan["operation_id"] = str(uuid.uuid4())
    return {
        "source_type": "assistant_chat",
        "source_key": f"agent-op:{operation_id}",
        "devices": devices,
        "test_plan": test_plan,
    }


async def execute_plain_test_plan(
    session: dict[str, Any], request: Any, plan: dict[str, Any],
) -> dict[str, Any]:
    try:
        body = automation_body_for_plain_test(plan)
    except (TypeError, ValueError) as exc:
        return {"success": False, "error": str(exc)}
    from features.assistant.workflow_execution import execute_workflow_plan

    return await execute_workflow_plan(
        session, request,
        {"type": "plain_test", "operation_id": plan["operation_id"],
         "_automation_body": body},
    )
