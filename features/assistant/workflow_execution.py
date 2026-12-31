"""WorkflowDraft 执行与计划操作（从 api.py 拆出，file-size baseline）。

职责：把已确认的 WorkflowDraft 提交到自动工坊（唯一执行通道），跟踪
run 终态，并处理待确认草案的 plan.update/replan/cancel/status 操作。
本模块不实现任何编排状态机；资源预检只读。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import uuid
from typing import Any

from features.assistant.plan_context import (
    _list_suites,
    is_local_worker_id,
    local_worker_id,
)
from features.assistant.plan_submission import MAX_AGENT_RETRIES
from features.assistant.session_log import (
    _append_message,
    _append_step,
    clear_monitor_recovery,
    confirm_monitor_recovery,
    update_step,
)
from features.assistant.session_registry import (
    AgentRequestShim,
    _agent_monitor_tasks,
    _agent_sessions,
    _now_iso,
    start_monitor_task,
)
from features.assistant.session_registry import (
    finish_run_state as _finish_run_state,
)
from features.assistant.session_registry import (
    monitor_run_is_current as _monitor_run_is_current,
)
from features.assistant.session_registry import (
    save_session_anchor as _save_session_anchor,
)
from features.assistant.workflow_draft import (
    detect_plan_action,
    draft_blocks,
    draft_serials,
    firmware_mode,
    preflight_draft,
    summarize_draft,
    update_draft,
    workflow_stage_label,
)
from features.auth import build_elevation_required_detail
from foundation.ports.cluster import worker_devices
from foundation.task_runtime.execution_spec import normalize_test_type, suite_type_for_test
from foundation.task_runtime.tasks import finish_keyed_task
from foundation.web.error_model import record_internal_error


logger = logging.getLogger(__name__)

WORKFLOW_PLAN_TYPE = "workflow_draft"

# 步骤面板反查标题：update_workflow_run_step 与 execute_workflow_plan 必须共用。
WORKFLOW_CREATE_STEP_TITLE = "创建 ATS 工作流"

_WORKFLOW_CONFIRM_RE = re.compile(r"^(确认执行|开始执行|执行|确认|start|run|go)$", re.IGNORECASE)

def is_workflow_confirm_message(message: str) -> bool:
    return bool(_WORKFLOW_CONFIRM_RE.match((message or "").strip()))


def has_unsubmitted_workflow_plan(session: dict[str, Any]) -> bool:
    pending = session.get("pending_plan")
    return bool(pending and pending.get("type") == WORKFLOW_PLAN_TYPE)


def discard_stale_pending_plan(session: dict[str, Any]) -> bool:
    """普通回合结束时的 pending_plan 收敛；未提交工作流计划不隐式销毁。

    审核不变量（两条路由同一状态机语义）：非取消、非确认、非明确修改的
    消息（读工具查询、参数补问、低置信度澄清等）不得销毁待确认的
    WorkflowDraft 计划——计划保留在会话中，状态回到 planning，用户仍可
    「重新规划 / 取消计划 / 确认执行」。返回 True 表示保留了工作流计划。
    """
    if has_unsubmitted_workflow_plan(session):
        session["status"] = "planning"
        return True
    session["pending_plan"] = None
    return False


def workflow_plan_busy_hint(tool_display: str) -> str:
    """已有未提交工作流计划时，拒绝用新的确认计划覆盖它。"""
    return (
        "已有待确认的工作流计划（烧写/AOA/测试）。"
        "请先「确认执行」「取消计划」或「重新规划」；"
        f"如需执行「{tool_display}」，请先取消当前计划。"
    )


# automation/ui/state.js STAGE_LABELS_ZH 的后端镜像：步骤面板的实时进展
# 文案需要中文阶段名，与自动工坊页显示保持一致。
RUN_STAGE_LABELS_ZH = {
    "queued": "排队", "jenkins_queued": "构建排队", "jenkins_building": "编译中",
    "artifact_fetching": "固件下载中",
    "artifact_ready": "固件就绪", "waiting_device": "等待设备", "device_locked": "设备已锁",
    "flashing": "刷机中", "flash_completed": "刷机完成", "aoa_recovering": "恢复 USB 调试",
    "post_flash_verifying": "固件校验中", "flash_verified": "固件已校验",
    "gsi_flashing": "GSI 镜像烧写中", "gsi_verifying": "GSI 版本校验中",
    "bootloader_preparing": "Bootloader 准备中", "bootloader_verifying": "Bootloader 校验中",
    "wifi_connecting": "连接并验证 Wi-Fi", "testing": "启动测试",
    "test_running": "测试中", "report_collecting": "收集报告", "analyzing": "分析中",
    "reporting": "上报中", "completed": "完成",
    "failed": "失败", "cancelled": "已取消", "jenkins_failed": "构建失败",
    "artifact_missing": "固件缺失", "flash_failed": "刷机失败", "aoa_failed": "USB 调试恢复失败", "wifi_failed": "Wi-Fi 验证失败",
    "test_failed": "测试失败", "analysis_failed": "分析失败", "reporting_failed": "上报失败",
}


def workflow_run_progress(run: dict[str, Any]) -> dict[str, Any]:
    from features.automation import artifact_download_progress

    status = str(run.get("status") or "")
    return {
        "status": status,
        "current_stage": run.get("current_stage") or status,
        "error": str(run.get("error") or ""),
        "updated_at": run.get("updated_at") or _now_iso(),
        "artifact_download": artifact_download_progress(run),
    }


def update_workflow_run_step(
    session: dict[str, Any],
    run_id: str,
    run: dict[str, Any],
    *,
    live_digest: str = "",
) -> bool:
    """就地更新「创建 ATS 工作流」步骤的实时进展，供步骤面板轮询展示。

    返回 status 是否发生变化：监控循环只在变化时持久化恢复锚点，
    避免每 5 秒一次落盘放大写放大。
    """
    step = next(
        (item for item in reversed(session.get("steps") or [])
         if str((item.get("data") or {}).get("automation_run_id") or "") == run_id
         and item.get("title") == WORKFLOW_CREATE_STEP_TITLE),
        None,
    )
    if not step:
        # 恢复会话的 steps 不随锚点持久化：补一个可被本函数就地更新的
        # 进展步骤；run_id 与当前 active_run 不符时不补（旧监控轮次）。
        if str((session.get("active_run") or {}).get("automation_run_id") or "") != run_id:
            return False
        _append_step(
            session, WORKFLOW_CREATE_STEP_TITLE, "running",
            f"恢复监控 Run {run_id}",
            {"automation_run_id": run_id},
        )
        step = session["steps"][-1]
    status = str(run.get("status") or "")
    label = RUN_STAGE_LABELS_ZH.get(status) or status or "未知"
    if step.get("status") in {"done", "warning", "error"}:
        return False
    if status == "completed":
        step_status = "done"
    elif status == "cancelled":
        step_status = "warning"
    elif status:
        from features.automation import AUTOMATION_TERMINAL_STATUSES

        step_status = "error" if status in AUTOMATION_TERMINAL_STATUSES else "running"
    else:
        step_status = "running"
    detail = f"Run {run_id} · 当前阶段：{label}（{status or 'unknown'}）"
    progress = workflow_run_progress(run)
    if live_digest:
        progress["live_digest"] = live_digest
        detail += f" · 实时进展：{live_digest}"
    if progress["error"]:
        detail += f"；原因：{progress['error']}"
    previous = (step.get("data") or {}).get("progress") or {}
    changed = any(
        previous.get(key) != progress.get(key)
        for key in ("status", "current_stage", "error", "live_digest")
    )
    update_step(session, step, step_status, detail,
                {**(step.get("data") or {}), "status": status, "progress": progress},
                persist=changed)
    return changed


def wants_message_execution(req, message: str) -> bool:
    return bool(req.execute) or is_workflow_confirm_message(message)


def workflow_preflight_lookups(
    workspace: dict[str, Any], owner_id: str
) -> dict[str, Any]:
    """只读资源查询回调：固件分享 / 全局设备定位 / AOA / 套件。"""

    def share_lookup(share_id: str) -> dict[str, Any]:
        from features.firmware import firmware_share_record_snapshot

        snapshot = firmware_share_record_snapshot(share_id)
        if not snapshot:
            return {"ok": False, "reason": f"固件分享不存在: {share_id}"}
        if snapshot.get("expired"):
            return {"ok": False, "reason": f"固件分享已过期: {share_id}"}
        return {
            # 预检只验证分享记录有效（存在且未过期）；真实 SFTP 认证、
            # 路径与文件读取发生在执行期暂存阶段，文案不得给过强承诺。
            "ok": True,
            "detail": (
                f"{snapshot.get('filename') or snapshot.get('path')}（{snapshot.get('size', 0)} 字节，"
                "分享记录有效；文件可读取性在烧写暂存时校验）"
            ),
        }

    def device_lookup(serial: str, worker_id: str | None) -> dict[str, Any]:

        from features.cluster import get_cluster_service

        try:
            rows = worker_devices(get_cluster_service())
        except Exception:
            # 预检 reason 会回显给 Agent：异常细节（含 DB 路径等）只进日志。
            logger.warning("[Agent] device inventory unavailable during preflight", exc_info=True)
            return {"ok": False, "reason": "集群设备库存暂不可用，请稍后重试"}
        serial_rows = [
            row for row in rows if str(row.get("serial") or "") == serial
        ]
        if not serial_rows:
            return {"ok": False, "reason": f"设备 {serial} 未出现在任何 Worker 的设备清单中"}
        matches = [
            row for row in serial_rows
            if not worker_id or str(row.get("worker_id") or "") == worker_id
        ]
        # 序列号跨 Worker 重复时结果依赖库存顺序——必须消歧：serial 与
        # Worker 的 USB 物理绑定是唯一身份；未指定 Worker 且跨机重复时
        # 拒绝预检，要求显式指定 Worker。
        workers = sorted({str(row.get("worker_id") or "") for row in serial_rows})
        if len(workers) > 1 and not worker_id:
            return {
                "ok": False,
                "reason": (
                    f"设备 {serial} 出现在多个 Worker（{', '.join(workers)}）上，"
                    "无法唯一定位；请指定 Worker（如「worker:<ID>」）后再规划"
                ),
            }
        if not matches:
            found_on = "、".join(workers)
            return {
                "ok": False,
                "reason": (
                    f"设备 {serial} 在 {found_on or '未知'} 上，"
                    f"与指定 Worker {worker_id} 不符，不会自动换设备"
                ),
            }
        row = matches[0]
        resolved_worker = str(row.get("worker_id") or "")
        # 与 automation.create_run 的执行期校验同标准：设备必须出现在
        # 指定 Worker 的清单中，且 state == available（service.py 会以
        # "Devices are unavailable" 拒绝）；预检放行执行期必挂的组合。
        claimed = bool(row.get("claimed"))
        state = str(row.get("state") or "")
        detail = f"Worker {resolved_worker} / {state or 'unknown'}"
        if claimed:
            return {"ok": False, "reason": f"设备 {serial} 被占用（{row.get('claim_username') or row.get('claim_owner_id') or '其他任务'}），不会自动换设备"}
        if state != "available":
            return {"ok": False, "reason": f"设备 {serial} 当前状态 {state or 'unknown'}，非空闲（需 available），不会自动换设备"}
        return {"ok": True, "worker_id": resolved_worker, "detail": detail}

    def aoa_lookup(profile: str, _owner: str) -> dict[str, Any]:
        from features.devices import profile_store

        try:
            profiles = profile_store().list_profiles(owner_id, include_all=False)
        except Exception:
            # 预检 reason 会回显给 Agent：异常细节只进日志。
            logger.warning("[Agent] AOA profile store unavailable during preflight", exc_info=True)
            return {"ok": False, "reason": "AOA 配置读取暂不可用，请稍后重试"}
        if any(p.get("name") == profile or p.get("id") == profile for p in profiles):
            return {"ok": True, "detail": f"AOA 配置 {profile} 存在于当前账号"}
        return {"ok": False, "reason": f"AOA 配置 {profile} 不存在或不属于当前账号"}

    def suite_lookup(test_type: str, worker_id: str | None) -> dict[str, Any]:
        context = dict(workspace or {})
        if worker_id:
            context["worker_id"] = worker_id
            context["scope_mode"] = "cluster" if not is_local_worker_id(worker_id) else "single"
        try:
            suites = _list_suites(context)
        except Exception:  # SSH/网络/超时等基础设施异常
            # 套件查询涉及远程访问：失败只把 test 阶段标记为
            # 阻塞，不得让异常中断整个对话预检（权限等其余检查仍正常展示）。
            # 预检 reason 会回显给 Agent：SSH/网络细节只进日志。
            logger.warning("[Agent] suite lookup failed during preflight", exc_info=True)
            return {"ok": False, "reason": "测试套件查询暂不可用（远程访问失败）"}
        requested_plan = normalize_test_type(test_type)
        # 与 automation/service.py 对齐：APTS 匹配已安装的 apts 套件，
        # GTS-ROOT / GTS-INTERACTIVE 匹配已安装的 gts 套件（绝不把 apts
        # 套件误当成 gts 套件冻结进 GTS-INTERACTIVE 草案）。
        requested_suite = "apts" if requested_plan == "apts" else suite_type_for_test(test_type)
        matched = [
            suite for suite in suites
            if suite.get("available", True)
            and normalize_test_type(suite.get("suite_type") or suite.get("test_type") or "") == requested_suite
        ]
        if matched:
            suite = matched[0]
            # 返回 tools_path：preflight_draft 把它冻结进草案 test.test_suite，
            # 提交 ATS 后执行同一版本；变化时由 create_run 的套件校验拒绝。
            return {
                "ok": True,
                "detail": suite.get("tools_path") or suite.get("full_path") or test_type,
                "tools_path": suite.get("tools_path") or suite.get("full_path") or "",
            }
        return {"ok": False, "reason": f"该 Worker 上没有 {test_type} 的可用测试套件"}

    return {
        "share_lookup": share_lookup,
        "device_lookup": device_lookup,
        "aoa_lookup": aoa_lookup,
        "suite_lookup": suite_lookup,
    }


def refresh_workflow_preflight(
    session: dict[str, Any],
    draft: dict[str, Any],
    *,
    request: Any = None,
) -> dict[str, Any]:
    workspace = session.get("workspace_context") or {}
    owner_id = str(session.get("owner_id") or "")
    # 权限门槛必须先于任何远程资源访问（审核 P1）：human-only / 能力缺失
    # 直接短路返回，未授权请求不得发起 SSH 套件查询、Worker 探测或固件
    # 下载——否则网络不可用时预检以异常收场，用户看不到权限提示。
    permission = workflow_permission_block(draft, workspace, request)
    if permission is not None:
        return {"ready": False, "checks": [permission], "blocks": [permission]}
    preflight = preflight_draft(draft, **workflow_preflight_lookups(workspace, owner_id))
    # 权限门槛通过后才做集群执行预检：复用 automation preflight（与
    # create_run 同一入口校验），覆盖 Worker 在线、命令 Agent、磁盘/
    # 内存准入、高级执行参数（preparations/sharding）Worker 能力与
    # retry 策略——聊天预检不允许比最终创建更宽松（ADR 0012）。
    execution = workflow_execution_readiness_block(draft, workspace, request)
    if execution is not None:
        preflight["checks"] = [*list(preflight.get("checks") or []), execution]
        preflight["blocks"] = [*list(preflight.get("blocks") or []), execution]
        preflight["ready"] = False
    return preflight


# 能力 → 中文说明：聊天预检与创建失败提示共用同一张表，避免两处文案漂移。
_WORKFLOW_CAPABILITY_LABELS: dict[str, str] = {
    "firmware.stage": "烧写固件（firmware.stage）",
    "devices.lease": "设备预留（devices.lease）",
    "devices.read": "读取设备（devices.read）",
    "devices.use_leased": "操作预留设备（devices.use_leased）",
    "tests.execute": "启动测试（tests.execute）",
    "tests.cancel": "取消测试（tests.cancel）",
    "build.read": "读取构建配置（build.read）",
    "build.execute": "启动构建（build.execute）",
    "build.cancel": "取消构建（build.cancel）",
}


def workflow_execution_readiness_block(
    draft: dict[str, Any], workspace: dict[str, Any], request: Any = None
) -> dict[str, Any] | None:
    """把 automation preflight（create 的权威校验）作为聊天预检的一部分。

    资源级 lookups 只回答"分享/设备/AOA/套件是否存在"，这里让最终
    ``create_run`` 会在集群侧做的全部准入校验原样跑一遍；任何 ValueError
    （含 MachineAuthorityError）转成阻塞项而不是异常，保证预检摘要完整。
    """
    from features.auth import get_authenticated_user, is_elevated
    from features.automation import get_automation_service

    principal = get_authenticated_user(request) if request is not None else None
    elevated = bool(is_elevated(request)) if request is not None else False
    try:
        get_automation_service().preflight(
            run_body_from_draft(draft, workspace),
            principal=principal,
            elevated=elevated,
        )
    except ValueError as exc:
        return {"stage": "execution", "ok": False, "reason": str(exc)}
    except Exception:  # 基础设施异常：按依赖不可用阻塞，而非崩溃
        # 与 executor/route_invocation 同一脱敏契约：exc 细节不外显。
        request_id = uuid.uuid4().hex[:12]
        logger.error(
            "[Agent] workflow preflight dependency failure (request_id=%s)",
            request_id, exc_info=True,
        )
        return {
            "stage": "execution",
            "ok": False,
            "reason": f"执行预检暂不可用（依赖服务异常，request_id={request_id}）",
        }
    return None


def workflow_permission_block(
    draft: dict[str, Any], workspace: dict[str, Any], request: Any = None
) -> dict[str, Any] | None:
    """创建者权限预检：与 automation create_run 同一能力编译器。

    返回阻塞项 dict（计入 preflight.ready），无阻塞或无法判定时返回
    ``None``。匿名/dev 模式调用方与 create_run 的语义一致（空 union 直接
    放行）；提权会话（管理员重认证）视为同意全部计划能力，与固件工作台
    的门槛对齐（ADR 0012）。
    """
    if request is None:
        return None
    from features.auth import (
        AGENT_ROLE,
        automation_required_capabilities,
        get_authenticated_user,
        is_elevated,
        is_machine_principal,
    )

    principal = get_authenticated_user(request)
    if principal is None:
        return None
    # human-only 是创建边界：机器主体在预检期就显示阻塞，而不是预检
    # Ready 后由 create_run 拒绝（ADR 0012）。
    if is_machine_principal(principal) or principal.role in {AGENT_ROLE, "worker_service"}:
        return {
            "stage": "permission",
            "ok": False,
            "reason": "ATS 工作流只能由人类账号创建（human-only）；"
                      "当前会话是机器身份（Agent/Worker），预检不通过。",
        }
    if is_elevated(request):
        return None
    try:
        test_plan = run_body_from_draft(draft, workspace).get("test_plan")
    except ValueError as exc:
        return {"stage": "execution", "ok": False, "reason": str(exc)}
    missing = [
        name for name in automation_required_capabilities(test_plan)
        if not principal.has_permission(name)
    ]
    if not missing:
        return None
    labels = "、".join(_WORKFLOW_CAPABILITY_LABELS.get(name, name) for name in missing)
    reason = (
        f"当前账号缺少工作流所需权限：{labels}。"
        "完成管理员提权（重新验证管理员凭据）后重试，或联系管理员为账号授予相应能力。"
    )
    return build_elevation_required_detail(
        reason,
        action_label="执行自动化工作流",
        extra={"stage": "permission", "ok": False, "reason": reason},
    )


def run_body_from_draft(draft: dict[str, Any], workspace: dict[str, Any]) -> dict[str, Any]:
    """把草案转换为 automation create_run 的请求体（唯一执行通道）。"""
    device = draft.get("device") or {}
    firmware = draft.get("firmware") or {}
    aoa = draft.get("aoa") or {}
    test = draft.get("test") or {}
    serials = draft_serials(draft)
    worker_id = str(device.get("worker_id") or workspace.get("worker_id") or "")
    flash_only = (str(test.get("scope") or "") == "skip")
    flash_plan = (
        {"mode": "skip"}
        if firmware_mode(firmware) == "skip"
        else {"mode": "firmware", "firmware_share_id": firmware.get("share_id") or ""}
    )
    test_plan: dict[str, Any] = {
        "flash": flash_plan,
    }
    if flash_only:
        # 纯烧写/纯 AOA：显式 test_mode=skip（orchestrator 在固件校验通过后
        # 直接收尾），不带空 test_type，否则会被契约当作漏填拒绝。
        test_plan["test_mode"] = "skip"
    else:
        test_plan["test_type"] = test.get("type") or ""
    if worker_id:
        test_plan["worker_id"] = worker_id
    if aoa.get("mode") == "user_build_recovery":
        test_plan["aoa"] = {
            "mode": "user_build_recovery",
            "profile": aoa.get("profile") or "",
        }
    if test.get("module"):
        test_plan["test_module"] = test["module"]
    if test.get("case"):
        test_plan["test_case"] = test["case"]
    # 预检冻结的套件精确绑定到 run：执行期不再按 test_type 重新模糊选择，
    # 避免预检看到的套件与实际执行的版本不一致（automation 会校验该
    # tools_path 在所选 Worker 上仍可用，变化时显式失败而非静默换版本）。
    if test.get("test_suite"):
        test_plan["test_suite"] = str(test["test_suite"])
    # A composite workflow must use the ATS network stage, not the radio-only
    # preparation template. The SSID is non-secret; ATS resolves credentials.
    if test.get("connect_wifi"):
        from foundation.config import config_manager

        wifi = config_manager.load_config().get("wifi") or {}
        ssid = str(wifi.get("ssid") or "")
        if not ssid:
            raise ValueError("请先配置系统 Wi-Fi 网络，再创建自动化工作流")
        test_plan["wifi"] = {"ssid": ssid}
    retry_count = int(test.get("retry_count") or 0)
    if retry_count > 0:
        test_plan["retry_policy"] = {"max_retries": min(retry_count, MAX_AGENT_RETRIES)}
    return {
        "source_type": "assistant_chat",
        "source_key": str(draft.get("operation_id") or ""),
        "devices": serials,
        "test_plan": test_plan,
    }


async def execute_workflow_plan(
    session: dict[str, Any], request, draft: dict[str, Any]
) -> dict[str, Any]:
    """提交 WorkflowDraft 到 automation 服务并启动状态跟踪。"""
    from features.auth import get_authenticated_user
    from features.automation import get_automation_service

    automation_service = get_automation_service()
    plain_test = draft.get("type") == "plain_test"
    if not plain_test:
        blocks = draft_blocks(draft)
        if blocks:
            return {"success": False, "error": blocks[0].get("reason") or "工作流缺少必要实体"}
    try:
        # The plain test adapter translates to the exact same ATS create_run
        # validation and permission boundary as a composite workflow.
        body = (
            dict(draft.get("_automation_body") or {})
            if plain_test else run_body_from_draft(draft, session.get("workspace_context") or {})
        )
        if plain_test and not body:
            raise ValueError("普通测试没有有效的 ATS 执行计划")
        from features.auth import MachineAuthorityError, is_elevated

        principal = get_authenticated_user(request)
        run = await asyncio.to_thread(
            automation_service.create_run, body,
            created_by=str(session.get("owner_id") or ""),
            principal=principal,
            elevated=is_elevated(request),
        )
    except MachineAuthorityError as exc:
        # 与聊天预检同一张能力说明表：报错即给下一步（提权或找管理员），
        # 不透出英文原始能力清单。
        from features.auth import automation_required_capabilities

        missing = [
            name for name in automation_required_capabilities(body.get("test_plan"))
            if principal is None or not principal.has_permission(name)
        ]
        if missing:
            labels = "、".join(
                _WORKFLOW_CAPABILITY_LABELS.get(name, name) for name in missing
            )
            logger.warning("[Agent] workflow run rejected for missing capabilities: %s", exc)
            return {
                "success": False,
                "error": (
                    f"当前账号缺少工作流所需权限：{labels}。"
                    "完成管理员提权（重新验证管理员凭据）后重试，或联系管理员为账号授予相应能力。"
                ),
            }
        return {"success": False, "error": str(exc)}
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    except sqlite3.IntegrityError:
        # The ATS transaction may have committed just before the Agent lost
        # the response. Reattach the exact owner-bound run instead of
        # dispatching again or leaving the conversation detached.
        run = automation_service.get_owned_run_by_source_key(
            str(body.get("source_key") or ""),
            owner_id=str(session.get("owner_id") or ""),
        )
        if not run:
            return {
                "success": False,
                "error": "同一操作标识已被占用，无法安全确认任务归属，请到自动工坊页面核对",
            }
    except Exception as exc:
        message = record_internal_error(logger, "工作流创建", "[Agent] workflow run create failed")
        logger.error("%s: %s", message, exc)
        return {"success": False, "error": message}

    monitor_token = str(uuid.uuid4())
    session["status"] = "running"
    # 审核修正：约束作用域绑定单个未提交计划。计划已成功提交执行，草案
    # 自含 user_constraints 快照，会话级冻结约束在此关闭作用域——下一个
    # 独立任务从干净状态开始，不被上一轮已执行完的要求（如 CTS/AOA）
    # 污染。提交失败时不清理：同一计划仍需按原约束重试。
    session["workflow_user_constraints"] = {}
    session["active_run"] = {
        "workflow_draft": draft,
        "automation_run_id": run.get("id") or "",
        "operation_id": draft.get("operation_id") or "",
        "started_at": _now_iso(),
        "monitor_token": monitor_token,
        "worker_id": (draft.get("device") or {}).get("worker_id") or local_worker_id(),
    }
    draft["status"] = "submitted"
    _save_session_anchor(session)
    stage_label = workflow_stage_label(draft)
    _append_step(
        session, WORKFLOW_CREATE_STEP_TITLE, "running",
        (
            f"Run {run.get('id')}（Wi-Fi → 测试 → Retry，状态机推进由自动工坊执行）"
            if plain_test else
            f"Run {run.get('id')}（{stage_label}，状态机推进由自动工坊执行）"
        ),
        {"automation_run_id": run.get("id"), "status": run.get("status"),
         "progress": workflow_run_progress(run)},
    )
    request_shim = AgentRequestShim(request)
    task = start_monitor_task(
        session["session_id"], monitor_workflow_run(session["session_id"], request_shim, monitor_token)
    )
    session["monitor_task_id"] = id(task)
    return {"success": True, "automation_run_id": run.get("id"), "data": {"automation_run_id": run.get("id")}}


async def monitor_workflow_run(
    session_id: str, request_shim, monitor_token: str
) -> None:
    """跟踪 ATS run 直到终态；不重复实现编排逻辑。"""
    from features.automation import (
        AUTOMATION_TERMINAL_STATUSES,
        AutomationNotFoundError,
        get_automation_service,
    )

    automation_service = get_automation_service()
    session = _agent_sessions.get(session_id)
    if not session:
        return
    run_id = str((session.get("active_run") or {}).get("automation_run_id") or "")
    if not run_id:
        return
    workspace_linked = False
    status = ""
    run: dict[str, Any] | None = None
    active = session.setdefault("active_run", {})
    poll_tick = 0
    last_live_digest = ""
    import time as _time

    from foundation.config.runtime_env import env_get as _env_get

    started_mono = _time.monotonic()
    last_milestone_mono = started_mono
    milestone_count = 0
    try:
        milestone_interval = max(
            60,
            int(_env_get("GMS_ASSISTANT_MILESTONE_INTERVAL_SECONDS", "900") or 900),
        )
    except ValueError:
        milestone_interval = 900
    try:
        while True:
            if not _monitor_run_is_current(session, monitor_token):
                return
            try:
                run = automation_service.get_run(run_id)
            except AutomationNotFoundError:
                run = None
            if not run:
                if _monitor_run_is_current(session, monitor_token):
                    clear_monitor_recovery(
                        session, active, status="warning", detail="恢复后读取 ATS 工作流失败。",
                    )
                    _finish_run_state(session, "error", monitor_token=monitor_token)
                    _append_step(session, "读取 ATS 工作流", "error", f"运行不存在: {run_id}")
                return
            if not workspace_linked and run.get("cluster_job_id"):
                workspace_linked = True
                workspace = session.setdefault("workspace_context", {})
                workspace.update({
                    "automation_run_id": run_id,
                    "cluster_job_id": run["cluster_job_id"],
                    "origin_page": "agent",
                })
                _save_session_anchor(session)
            status = str(run.get("status") or "")
            if status in {"testing", "test_running"} and run.get("cluster_job_id"):
                if poll_tick % 3 == 0:
                    try:
                        from features.assistant.execution_diagnosis import extract_live_progress_digest
                        from features.cluster import read_job_live_progress

                        live = await asyncio.to_thread(
                            read_job_live_progress,
                            str(run["cluster_job_id"]),
                            owner_id=str(session.get("owner_id") or ""),
                            is_admin=False,
                            limit=30,
                        )
                        digest = extract_live_progress_digest(live.get("recent_lines") or [])
                        if digest:
                            last_live_digest = digest
                    except Exception:
                        pass
                now_mono = _time.monotonic()
                if milestone_count < 12 and (now_mono - last_milestone_mono) >= milestone_interval:
                    elapsed_min = max(1, int((now_mono - started_mono) // 60))
                    stage_zh = RUN_STAGE_LABELS_ZH.get(status) or status
                    milestone_text = (
                        f"阶段进度播报（Run {run_id}，已运行约 {elapsed_min} 分钟，当前阶段：{stage_zh}）："
                        + (f"最新日志摘要：`{last_live_digest}`。" if last_live_digest else "任务仍在稳定执行中，可随时前往自动工坊查看完整实时日志。")
                    )
                    _append_message(
                        session,
                        "assistant",
                        milestone_text,
                        data={
                            "automation_run_id": run_id,
                            "cluster_job_id": str(run.get("cluster_job_id") or ""),
                            "status": status,
                            "milestone": True,
                            "elapsed_minutes": elapsed_min,
                            "live_digest": last_live_digest,
                        },
                    )
                    last_milestone_mono = now_mono
                    milestone_count += 1
            else:
                last_live_digest = ""
            poll_tick += 1
            if update_workflow_run_step(session, run_id, run, live_digest=last_live_digest):
                _save_session_anchor(session)
            if status in AUTOMATION_TERMINAL_STATUSES:
                # ATS owns automatic retries. A terminal parent is NOT the
                # end of an Agent test plan until its persisted follow-up
                # decision and any retry child have been observed.
                if int(run.get("retry_limit") or 0):
                    decision = str(run.get("followup_state") or "")
                    if not decision:
                        confirm_monitor_recovery(session, active)
                        await asyncio.sleep(5)
                        continue
                    if decision == "retried":
                        child = automation_service.get_retry_successor(run_id)
                        if not _monitor_run_is_current(session, monitor_token):
                            return
                        if not child:
                            raise RuntimeError("ATS retry successor is missing")
                        run_id = str(child["id"])
                        active["automation_run_id"] = run_id
                        workspace_linked = False
                        _save_session_anchor(session)
                        _append_step(
                            session, "ATS 自动 Retry", "done",
                            f"已创建 Run {run_id}（第 {child.get('retry_index')} 次）",
                            {"automation_run_id": run_id,
                             "retry_of_run_id": child.get("retry_of_run_id") or ""},
                        )
                        continue
                break
            # Non-terminal status: monitoring is back, the ATS run is not done.
            confirm_monitor_recovery(session, active)
            await asyncio.sleep(5)
        if not _monitor_run_is_current(session, monitor_token):
            return
        # cancelled 不是失败：用户/系统主动取消，收尾为 warning，文案不引导 retry。
        cancelled = status == "cancelled"
        try:
            summary = json.loads(run.get("test_summary_json") or "{}")
        except (TypeError, ValueError):
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        outcome = str(summary.get("outcome") or "").strip().lower()
        modules_done = summary.get("modules_done")
        modules_total = summary.get("modules_total")
        modules_incomplete = (
            isinstance(modules_total, int)
            and not isinstance(modules_total, bool)
            and modules_total > 0
            and (
                not isinstance(modules_done, int)
                or isinstance(modules_done, bool)
                or modules_done < modules_total
            )
        )
        module_error = str(summary.get("module_error") or "").strip()
        test_failed = status == "completed" and outcome == "failed"
        test_incomplete = (
            status == "completed"
            and not test_failed
            and (outcome == "incomplete" or modules_incomplete or bool(module_error))
        )
        failed = status not in ("completed", "cancelled") or test_failed
        warned = cancelled or test_incomplete
        incomplete_detail = ""
        if test_incomplete:
            module_progress = (
                f"（已完成 {modules_done if isinstance(modules_done, int) and not isinstance(modules_done, bool) else 0}/{modules_total} 个模块）"
                if modules_incomplete else ""
            )
            incomplete_detail = f"；测试结果不完整{module_progress}"
            if module_error:
                incomplete_detail += f"；模块异常：{module_error}"
        terminal_step_status = "warning" if warned else ("error" if failed else "done")
        terminal_step_data = {
            "automation_run_id": run_id,
            "status": status,
            "progress": workflow_run_progress(run),
            "report_timestamp": run.get("report_timestamp") or "",
        }
        if outcome:
            terminal_step_data["outcome"] = outcome
        if module_error:
            terminal_step_data["module_error"] = module_error
        _append_step(
            session, "ATS 工作流结束", terminal_step_status,
            f"Run {run_id} → {status}"
            + (f"，报告 {run.get('report_timestamp')}" if run.get("report_timestamp") else "")
            + incomplete_detail
            + (f"；原因：{run['error']}" if run.get("error") else ""),
            terminal_step_data,
        )
        if run.get("report_timestamp"):
            workspace = session.setdefault("workspace_context", {})
            workspace.update({
                "report_timestamp": run["report_timestamp"],
                "report_id": run.get("report_id") or "",
                "automation_run_id": run_id,
            })
            _save_session_anchor(session)
        _finish_run_state(
            session, terminal_step_status,
            monitor_token=monitor_token,
        )
        closing_hint = (
            "可在自动工坊页查看时间线。" if not failed and not warned
            else "Run 已取消，可在自动工坊页确认设备与任务状态。"
            if cancelled
            else "可在自动工坊页或报告管理中查看未完成原因与详情。"
            if test_incomplete
            else "可在自动工坊页查看失败原因或发起 retry。"
        )
        if test_incomplete:
            module_progress = (
                f"（已完成 {modules_done if isinstance(modules_done, int) and not isinstance(modules_done, bool) else 0}/{modules_total} 个模块）"
                if modules_incomplete else ""
            )
            closing_text = (
                f"工作流 {run_id} 流程已结束（{status}），但测试结果不完整{module_progress}。"
                + (f"模块异常：{module_error}。" if module_error else "")
                + (f"原因：{run['error']}。" if run.get("error") else "")
                + closing_hint
            )
        else:
            closing_text = (
                f"工作流 {run_id} 已结束：{status}。"
                + ("测试报告结果为失败。" if test_failed else "")
                + (f"原因：{run['error']}。" if run.get("error") else "")
                + closing_hint
            )
        auto_diagnosis: dict[str, Any] = {}
        if failed or test_incomplete:
            try:
                from features.assistant.execution_diagnosis import (
                    diagnose_automation_run_data,
                    format_auto_diagnosis_note,
                )

                owner_id = str(session.get("owner_id") or "")
                diag = await asyncio.to_thread(
                    diagnose_automation_run_data,
                    run_id,
                    owner_id=owner_id,
                    is_admin=False,
                    cluster_job_id=str(run.get("cluster_job_id") or ""),
                )
                if not diag.get("found") and run.get("created_by"):
                    # Fallback for admin sessions inspecting another owner's run:
                    # recheck authenticated role rather than elevating implicitly.
                    from features.auth import get_authenticated_user

                    principal = get_authenticated_user(request_shim)
                    if principal is not None and principal.role == "admin":
                        diag = await asyncio.to_thread(
                            diagnose_automation_run_data,
                            run_id,
                            owner_id=owner_id,
                            is_admin=True,
                            cluster_job_id=str(run.get("cluster_job_id") or ""),
                        )
                note = format_auto_diagnosis_note(diag)
                if note:
                    closing_text += note
                    auto_diagnosis = {
                        "findings": diag.get("findings") or [],
                        "log_excerpt": diag.get("log_excerpt") or [],
                    }
            except Exception:
                logger.debug("[Agent] auto-diagnosis skipped for run %s", run_id, exc_info=True)
        message_data: dict[str, Any] = {"automation_run_id": run_id, "status": status}
        if outcome:
            message_data["outcome"] = outcome
        if module_error:
            message_data["module_error"] = module_error
        if auto_diagnosis:
            message_data["diagnosis"] = auto_diagnosis
        if failed or test_incomplete:
            from features.assistant.run_actions import build_post_run_quick_actions

            failed_count = summary.get("failed") if isinstance(summary.get("failed"), int) else 0
            message_data["quick_actions"] = build_post_run_quick_actions(
                run_id=run_id,
                status=status,
                report_timestamp=str(run.get("report_timestamp") or ""),
                failed_count=failed_count,
                test_incomplete=test_incomplete,
                can_retry_failed_cases=bool(summary.get("retry_dir")),
            )
        _append_message(
            session, "assistant",
            closing_text,
            data=message_data,
        )
    except asyncio.CancelledError:
        # 用户主动取消已由 cancel_agent_session 同步落终态并清理锚点；
        # 服务重启/关闭触发的 CancelledError 必须保留持久恢复锚点，重启后由
        # restore_session 自动续接监控，不得误判为用户取消或覆盖为 cancelled。
        raise
    except Exception:
        if _monitor_run_is_current(session, monitor_token):
            _finish_run_state(session, "error", monitor_token=monitor_token)
            err = record_internal_error(logger, "工作流监控", "[Agent] workflow monitor failed")
            _append_step(session, "工作流监控异常", "error", err)
    finally:
        finish_keyed_task(_agent_monitor_tasks, session_id, asyncio.current_task())


async def handle_workflow_plan_message(
    session: dict[str, Any], message: str, pending_plan: dict[str, Any],
    request: Any = None,
) -> dict[str, Any] | None:
    """处理待确认工作流草案的修改/重规划/取消/状态查询。

    返回 None 表示消息与草案无关，交回通用意图路由。``request`` 用于
    replan 刷新预检时重算创建者权限阻塞（与计划生成时同一编译器）。
    """
    draft = pending_plan.setdefault("draft", {})
    preflight = pending_plan.get("preflight") or {"ready": False, "checks": []}
    action = detect_plan_action(message)
    # 已提交（或提交中）的计划是执行历史，不是活草案：replan/status 只读
    # 展示；修改意见不套用（v2 无法再执行，会产生“看起来可执行”的假象）。
    # 新目标必须重新描述指令，由 _make_workflow 生成全新草案与新 operation_id。
    if str(pending_plan.get("submit_state") or "") in {"submitting", "submitted"}:
        if action == "status":
            _append_message(session, "assistant", summarize_draft(draft, preflight), kind="plan",
                                data={"plan": {"type": WORKFLOW_PLAN_TYPE, "draft": draft, "preflight": preflight}})
            return {"handled": True}
        _append_message(
            session, "assistant",
            "该计划已提交执行，进入只读状态：修改意见与重新规划不再套用（避免与"
            "已启动的 Run 冲突）。如需变更，请重新描述完整指令生成新计划。",
            data={"automation_run_id": str((session.get("active_run") or {}).get("automation_run_id") or "")},
        )
        return {"handled": True}
    version_bumped = False
    if not action:
        draft, applied = update_draft(draft, message)
        if not applied:
            return None
        # update_draft 命中修改规则时已递增 plan_version。
        version_bumped = True
        action = "replan"
        # 约束变更（含显式删除的约束重置）同步回会话级副本：后续模型
        # 重新生成计划（_make_workflow）以最新冻结约束为准，不得复活
        # 已撤回的要求（如「去掉 AOA」后的 aoa_requested）。
        if draft.get("user_constraints"):
            session["workflow_user_constraints"] = draft["user_constraints"]
    if action == "cancel":
        session["pending_plan"] = None
        # 审核修正：约束作用域绑定未提交计划——取消计划后冻结约束一并
        # 失效，下一次独立任务不被上一轮未执行的 AOA/CTS 要求污染。
        session["workflow_user_constraints"] = {}
        session["status"] = "idle"
        _append_step(session, "工作流计划已取消", "warning", "已保留对话记录；重新发送指令可再次生成计划")
        _append_message(session, "assistant", "工作流计划已取消。需要时重新描述指令即可再次生成计划。")
        return {"handled": True}
    if action == "replan":
        # 重新规划：保留已解析实体，刷新资源预检；裸 replan 在此递增版本，
        # 修改路径已由 update_draft 递增，不重复加。
        if not version_bumped:
            draft["plan_version"] = int(draft.get("plan_version") or 1) + 1
        preflight = refresh_workflow_preflight(session, draft, request=request)
        pending_plan["preflight"] = preflight
        _append_step(session, "重新规划", "done", f"计划 v{draft['plan_version']}，资源预检已刷新", {"plan": draft, "preflight": preflight})
        _append_message(
            session, "assistant", summarize_draft(draft, preflight),
            kind="plan",
            data={"plan": {"type": WORKFLOW_PLAN_TYPE, "draft": draft, "preflight": preflight}},
        )
        return {"handled": True}
    # status
    _append_message(session, "assistant", summarize_draft(draft, preflight), kind="plan",
                        data={"plan": {"type": WORKFLOW_PLAN_TYPE, "draft": draft, "preflight": preflight}})
    return {"handled": True}
