"""Lease-protected device actions for local and remote Cluster Workers."""

from __future__ import annotations

import asyncio
import logging
import uuid
from threading import Thread
from typing import Any

from fastapi import APIRouter, Request

from features.auth import (
    machine_has_permission,
    principal_actor_id,
    require_authenticated_user,
    require_elevated_admin_when_auth_required,
    require_human_principal,
)
from foundation.aoa.profile import MAX_AOA_OPERATION_SECONDS, MAX_AOA_PAUSE_SECONDS
from foundation.aoa.recovery_policy import (
    confirmed_bootloader_application,
    confirmed_firmware_replay,
    recovery_correlation,
)
from foundation.config import config_manager
from foundation.devices.action_spec import (
    adb_proxy_forbidden_device_actions,
    device_action_wait_steps,
    elevated_device_actions,
    read_only_device_actions,
)
from foundation.net.remote_execution import begin_remote_execution
from foundation.web.error_model import ApiError, record_internal_error

from ..api import _require_cluster_enabled, service
from ..models import ClusterDeviceAction
from .execution import (
    device_action_claim_payload,
    execute_local_device_action,
    execute_local_operation,
    release_current_operation_claim,
    request_digest,
    require_same_request,
)


router = APIRouter()
logger = logging.getLogger(__name__)


def execute_local_firmware_aoa(action, devices, options, **kwargs):
    """Same-host execution seam for the fenced firmware continuation."""
    from foundation.ports.local_worker import execute_device_action

    return execute_device_action(action, devices, {
        **options, "suppress_adb_daemon": _local_aoa_adb_suppression_allowed(),
    }, **kwargs)


def validate_local_firmware_identity(device_id: str, port: str) -> None:
    from foundation.ports.local_worker import probe_devices

    serial = device_id.split(":", 1)[-1]
    device = next((item for item in probe_devices() if item["serial"] == serial), {})
    if (not device or device.get("transport") == "adb_proxy"
            or (device.get("properties") or {}).get("usb") != port):
        raise ApiError.conflict("烧写前 USB 物理端口已变化，请刷新设备后重试")


def _local_aoa_adb_suppression_allowed() -> bool:
    """本机 AOA 回放可否抑制主机 adb daemon（失败即关闭抑制）。

    抑制会杀掉 adb server 并让 Worker 心跳跳过 adb 枚举（见
    worker.adb_suppression）；本机存在 Tradefed 任务或 ADB Proxy
    导入时会破坏它们的设备通信，此时保持抑制关闭，回放退回与 adb
    daemon 共存的现状。
    """
    try:
        from foundation.adb.proxy import imported_devices
        from foundation.proc.inventory import discover_tradefed_processes

        return (not discover_tradefed_processes()
                and not imported_devices())
    except (OSError, RuntimeError, ValueError):
        return False


# 派生集合：真值在 device_action_spec.DeviceActionSpec 中，这里只为
# 保持既有模块级引用兼容。
READ_ONLY_DEVICE_ACTIONS = read_only_device_actions()
ELEVATED_DEVICE_ACTIONS = elevated_device_actions()
# 派生集合：真值在 device_action_spec.DeviceActionSpec 中（forbidden_on_adb_proxy）。
ADB_PROXY_FORBIDDEN_DEVICE_ACTIONS = adb_proxy_forbidden_device_actions()


def _require_machine_reservation(
    request: Request, worker_id: str, devices: list[str]
) -> dict:
    """Restrict machine principals to devices inside their run reservation.

    A machine capability (ADR 0012) must not widen into "operate any device
    the account could lease": the automation run may only probe devices
    reserved under its own run id.
    """

    principal = getattr(request.state, "current_user", None)
    principal_id = str(getattr(principal, "id", "") or "")
    run_id = principal_id.removeprefix("automation:")
    reservation = (
        service().repository.get_reservation_by_source(run_id) if run_id else None
    )
    reserved = {
        str(item.get("id") or "")
        for item in (reservation or {}).get("devices") or []
    }
    if (
        not reservation
        or str(reservation.get("worker_id") or "") != worker_id
        or any(device_id not in reserved for device_id in devices)
    ):
        raise ApiError.forbidden(
            "machine principal may only operate devices in its own reservation",
            next_actions=({"action": "Target only devices reserved for this automation run"},),
        )
    return reservation


async def _wait_for_command(
    repository, action, command: dict, *, deduplicated: bool = False
) -> dict:
    """短轮询一条 Worker 命令到终态；超时则返回 accepted 交由调用方续查。"""
    flag = {"deduplicated": True} if deduplicated else {}
    if (command.get("payload") or {}).get("aoa_debug_session_id"):
        flag["debug_sequence"] = 1
    reference_action = ((command.get("payload") or {}).get("aoa_record") or {}).get("action")
    if (action in {"bootloader_lock", "bootloader_unlock"}
            and (command.get("payload") or {}).get("automation_run_id")):
        return {"success": True, "accepted": True, "command_id": command["id"], **flag}
    if action == "wifi" and (command.get("payload") or {}).get("verify_wifi"):
        return {"success": True, "accepted": True, "command_id": command["id"], **flag}
    if action == "aoa_sequence" or reference_action in {"verify_direct", "observe_frame"}:
        return {"success": True, "accepted": True, "command_id": command["id"],
                "operation_timeout_seconds": MAX_AOA_OPERATION_SECONDS + (
                    MAX_AOA_PAUSE_SECONDS if command.get("payload", {}).get("playback_control_id") else 0), **flag}
    wait_steps = device_action_wait_steps(action)
    for _ in range(wait_steps):
        await asyncio.sleep(0.1)
        current = repository.get_command(command["id"])
        if current and current["status"] in {"completed", "failed", "cancelled"}:
            if current["status"] != "completed":
                message = current.get("error") or "worker device action failed"
                # 结构化失败标记进入 ApiError.details。工作台 aoaApi 从
                # error.details 读取，再挂到错误对象上引导一键部署。
                details: dict[str, Any] = {
                    key: True
                    for key in ("calibration_app_missing", "reconcile_required")
                    if (current.get("result") or {}).get(key)
                }
                if action in {"bootloader_lock", "bootloader_unlock", "factory_reset"}:
                    results = (current.get("result") or {}).get("results")
                    if isinstance(results, list):
                        details["results"] = results
                    details["command_id"] = command["id"]
                raise ApiError.upstream_failure(message, details=details or None)
            result = current.get("result") or {}
            if action == "screenshot" and result.get("image"):
                repository.compact_command_result(command["id"], {
                    "serial": result.get("serial", ""),
                    "image_bytes": len(result["image"]),
                    "transient_result": True,
                })
            return {"success": True, **result, "command_id": command["id"], **flag}
    return {"success": True, "accepted": True, "command_id": command["id"], **flag}


@router.post("/devices/actions")
async def device_action(body: ClusterDeviceAction, request: Request):
    if body.action in ELEVATED_DEVICE_ACTIONS:
        ats_bootloader = (body.action in {"bootloader_lock", "bootloader_unlock"}
                          and body.automation_run_id
                          and machine_has_permission(request, "firmware." + body.action.value)
                          and principal_actor_id(request) == f"automation:{body.automation_run_id}")
        if not ats_bootloader:
            require_elevated_admin_when_auth_required(request)
    repository = service().repository
    is_local = body.worker_id == service().config.local_worker_id
    _require_cluster_enabled(remote=not is_local)
    worker = repository.get_worker(body.worker_id)
    if not worker or worker.get("status") not in {"online", "busy", "draining"}:
        raise ApiError.conflict(
            "worker is not online",
            next_actions=({"action": "Ensure the target Worker is online before sending device actions"},),
        )
    capabilities = worker.get("capabilities") or {}
    if not is_local and body.action == "wake_screen" and not capabilities.get("wake_screen_state_v1"):
        raise ApiError.conflict("Worker 不支持亮屏状态验证，请更新 Worker")
    if (not is_local and body.action == "scrcpy_start" and capabilities.get("vnc_ensure_v1")
            and not capabilities.get("vnc_ensure_v2")):
        raise ApiError.conflict("Worker 投屏服务权限契约过旧，请更新 Worker")
    known = {item["id"]: item for item in repository.list_devices(body.worker_id)}
    is_read_only = body.action in READ_ONLY_DEVICE_ACTIONS
    # automation_run_id 只用于派生幂等 operation_id，不进入 Worker payload。
    action_payload = body.model_dump(
        exclude={"worker_id", "devices", "automation_run_id", "automation_recovery_stage"})
    if not body.verify_wifi:
        # Preserve the request digest of pre-existing durable operations.
        action_payload.pop("verify_wifi", None)
    elif body.action != "wifi" or len(body.devices) != 1:
        raise ApiError.invalid_semantics("Verified Wi-Fi requires one target device")
    elif not is_local and capabilities.get("wifi_verification_v1") is not True:
        raise ApiError.conflict("Worker does not support verified Wi-Fi; update Worker")
    if body.action == "wifi":
        if body.verify_wifi and body.automation_run_id:
            if body.password:
                raise ApiError.invalid_semantics("ATS uses configured Wi-Fi credentials only")
            try:
                wifi = config_manager.get_wifi_defaults(strict_ssid=body.ssid)
            except ValueError as exc:
                raise ApiError.conflict(str(exc)) from exc
            action_payload.update(wifi)
        else:
            resolved = config_manager.resolve_wifi_credentials(
                ssid=body.ssid or "",
                password=body.password or "",
            )
            action_payload["ssid"] = resolved["ssid"]
            action_payload["password"] = resolved["password"]
            if not action_payload["ssid"] or not action_payload["password"]:
                raise ApiError.bad_request("请提供Wi-Fi名称和密码（或选择已保存密码的Wi-Fi配置）")

    requested = []
    for value in body.devices:
        device_id = (
            value if value.startswith(f"{body.worker_id}:")
            else f"{body.worker_id}:{value}"
        )
        device = known.get(device_id)
        if not device:
            raise ApiError.conflict(f"device is not available on worker: {value}")
        state = device.get("state")
        is_aoa_recovery = (str(body.action.value) in {"aoa_probe", "aoa_sequence"}
            or (body.action == "aoa_record_input" and body.aoa_record.get("action") == "observe_frame"))
        if state in {"offline", "unknown"} and not is_aoa_recovery:
            raise ApiError.conflict(f"device is offline: {value}")
        if state == "usb_only" and not is_aoa_recovery:
            raise ApiError.conflict(
                f"device has no ADB connection; only AOA recovery is available: {value}",
                next_actions=({"action": "Use AOA recovery actions or reconnect USB/ADB"},),
            )
        if state == "unresponsive" and not is_aoa_recovery:
            # adb server 里残留 device 态幽灵传输（设备烧写后重枚举进
            # loader 或 adbd 已死）：下发任何 ADB 动作都必然失败，与
            # usb_only 同样只放行 AOA 恢复（走物理 USB，不依赖 adb）。
            raise ApiError.conflict(
                f"ADB transport is unresponsive (device may have rebooted "
                f"after flashing); only AOA recovery is available: {value}",
                next_actions=({"action": "Wait for boot or recover device via AOA"},),
            )
        if state == "external_busy" and not is_read_only:
            raise ApiError.conflict(f"device is busy with a manual Tradefed test: {value}")
        if (
            device.get("transport") == "adb_proxy"
            and body.action in ADB_PROXY_FORBIDDEN_DEVICE_ACTIONS
        ):
            raise ApiError.conflict(
                f"ADB Proxy remote device has no local USB/Fastboot channel: {value}",
                next_actions=({"action": "Run USB/Fastboot action on the source Worker or use USB/IP"},),
            )
        requested.append(device_id)

    user = require_authenticated_user(request)
    # ADR 0010: device-action claims/leases belong to the resource-owner
    # ACCOUNT, so machine principals and agent tokens attribute leases to the
    # creating account rather than a synthetic actor id.
    owner_id = user.resource_owner_id
    # Agent Service Token（ADR 0006）：额外要求 devices.use_leased scope
    # 与 allowed_devices/allowed_workers ACL。人类普通用户不做“先租后用”
    # 限制：常规操作可直接作用于空闲设备，冲突由下方 claim/fencing 的
    # 409 兜底；高危操作已在入口挂 require_elevated_admin_when_auth_required。
    if user.role == "agent_service":
        from features.auth import ensure_agent_device_allowed, ensure_agent_worker_allowed

        ensure_agent_worker_allowed(request, body.worker_id)
        if not user.has_permission("devices.use_leased"):
            raise ApiError.forbidden(
                "Agent token lacks devices.use_leased scope",
                details={
                    "message": "Agent token lacks devices.use_leased scope",
                    "scope_required": "devices.use_leased",
                },
                next_actions=({"action": "Request an agent token with devices.use_leased scope"},),
            )
        for item in body.devices:
            ensure_agent_device_allowed(request, item)
        # Machine principals (ADR 0012) additionally may only touch devices
        # inside their run's active reservation.
        if getattr(request.state, "auth_method", None) == "machine_authority":
            _require_machine_reservation(request, body.worker_id, requested)
    automation_run_id = str(body.automation_run_id or "").strip()
    recovery_stage = body.automation_recovery_stage
    if recovery_stage:
        if (body.action != "aoa_sequence" or not automation_run_id or len(requested) != 1
                or body.aoa_run_when_adb_online or body.aoa_debug_session_id
                or getattr(request.state, "auth_method", None) != "machine_authority"
                or principal_actor_id(request) != f"automation:{automation_run_id}"):
            raise ApiError.invalid_semantics("Post-mutation recovery requires the owning ATS machine principal")
        if not is_local and capabilities.get("aoa_stage_recovery_v1") is not True:
            raise ApiError.conflict("Worker does not support staged recovery; update Worker")
        command_type = "flash_gsi" if recovery_stage == "gsi_recovery" else "device_action"
        predecessor = repository.find_correlated_command(
            body.worker_id, command_type, "automation_run_id", automation_run_id) or {}
        if recovery_stage == "gsi_recovery":
            from foundation.net.remote_execution import device_result_unconfirmed

            receipt = predecessor.get("result") or {}
            applied = (predecessor.get("status") == "completed" and receipt.get("success") is True
                       and not device_result_unconfirmed(receipt))
        else:
            applied = ((predecessor.get("payload") or {}).get("action")
                       in {"bootloader_lock", "bootloader_unlock"}
                       and confirmed_bootloader_application(predecessor, requested[0]))
        if not applied:
            raise ApiError.conflict("Post-mutation recovery has no confirmed predecessor receipt")
        action_payload["automation_recovery_stage"] = recovery_stage
        action_payload["automation_recovery_id"] = recovery_correlation(automation_run_id, recovery_stage)
    if body.aoa_run_when_adb_online:
        if (not automation_run_id or body.action != "aoa_sequence" or len(requested) != 1
                or not body.usb_port_path or body.aoa_debug_session_id
                or getattr(request.state, "auth_method", None) != "machine_authority"
                or principal_actor_id(request) != f"automation:{automation_run_id}"):
            raise ApiError.invalid_semantics("烧写后强制回放需要所属 ATS 执行身份及物理 USB 绑定")
        action_payload["skip_if_adb_online"] = False
    if automation_run_id and body.action in {"bootloader_lock", "bootloader_unlock"}:
        action_payload["automation_run_id"] = automation_run_id
    if body.action == "wifi" and body.verify_wifi and automation_run_id:
        action_payload["wifi_run_id"] = automation_run_id
    if body.aoa_semantic_plan is not None:
        from features.devices import authorize_semantic_options

        if body.action != "aoa_sequence" or len(requested) != 1 or body.aoa_debug_session_id:
            raise ApiError.conflict("认证语义模板只支持单设备完整回放")
        if not is_local and (worker.get("capabilities") or {}).get("aoa_semantic_v1") is not True:
            raise ApiError.conflict("Worker 不支持认证语义回放，请更新 Worker")
        context = (known[requested[0]].get("properties") or {}).get("aoa_context") or {}
        action_payload = authorize_semantic_options(action_payload, owner_id, context,
            repository.find_correlated_command, body.worker_id, automation_run_id)
    digest = request_digest(body.worker_id, requested, action_payload, owner_id)
    if body.aoa_debug_session_id:
        require_human_principal(request)
        from .aoa_playback import prepare_debug_request

        operation_id, response = prepare_debug_request(
            repository, body, action_payload, requested, owner_id, is_local=is_local)
        if response is not None:
            return response
    elif body.aoa_debug_request_id or body.aoa_debug_command:
        raise ApiError.invalid_semantics("AOA debug fields require a debug session id")
    elif automation_run_id:
        reservation = repository.get_reservation_by_source(automation_run_id)
        if (not reservation or reservation.get("status") != "active" or reservation.get("owner_id") != owner_id
                or reservation.get("worker_id") != body.worker_id
                or set(requested) != {item["id"] for item in reservation.get("devices") or []}):
            raise ApiError.conflict("automation run does not own the requested reservation")
        if (getattr(request.state, "auth_method", None) == "machine_authority"
                and principal_actor_id(request) != f"automation:{automation_run_id}"):
            raise ApiError.conflict("automation operation belongs to a different run")
        # 幂等重放键（ADR 0022）：automation 发起的 device_action 用
        # run 维度确定性 operation_id，配合 repository.create_command 的
        # BEGIN IMMEDIATE 去重，使“派发成功但响应丢失”的重试收敛到
        # 既有命令；并发双发由数据库唯一索引兜底。
        if body.aoa_run_when_adb_online:
            predecessor = repository.find_correlated_command(
                body.worker_id, "flash_firmware", "automation_run_id", automation_run_id,
            ) or {}
            if not confirmed_firmware_replay(
                predecessor, run_id=automation_run_id, worker_id=body.worker_id,
                device=requested[0], reservation_id=str(reservation.get("id") or ""),
            ):
                raise ApiError.conflict("强制 AOA 回放需要当前任务、设备及预约对应的成功烧写回执")
        operation_id = f"automation:{automation_run_id}:{body.action.value}"
        if recovery_stage:
            operation_id += ":" + recovery_stage
        existing = repository.get_command_by_operation(body.worker_id, operation_id)
        if existing is not None:
            require_same_request(existing, owner_id, digest)
            # 重放命中：直接跟随既有命令（可能仍在执行或已完成），
            # 不再重复 claim/派发，避免整段重放 AOA 点击序列。
            return await _wait_for_command(
                repository, body.action, existing, deduplicated=True)
    else:
        operation_id = f"device-action-{uuid.uuid4().hex}"
    action_payload["request_sha256"] = digest
    action_payload["skip_if_adb_online"] = (
        bool(automation_run_id) and body.action == "aoa_sequence" and not body.aoa_run_when_adb_online
    )
    if automation_run_id and body.action == "aoa_sequence":
        # 不透传 automation_run_id（避免干扰 bootloader device_action 关联查询），
        # 改用独立标记通知 Worker 进入烧写后重启等待门 wait_for_boot_identity。
        action_payload["automation_boot_wait"] = True
    needs_mapping = (body.aoa_touch_mapping is not None or body.aoa_source_touch_mapping is not None
        or body.aoa_mapping_policy in {"unsupported", "direct_calibrated", "pointer_calibrated"}
        or (body.action == "aoa_record_input" and (body.aoa_record.get("touch_mapping") is not None
            or body.aoa_record.get("action") == "calibrate"))
        or (body.action == "aoa_record" and bool(body.aoa_record.get("calibrate_touch"))))
    if not is_local and needs_mapping and (worker.get("capabilities") or {}).get("aoa_affine_mapping_v2") is not True:
        raise ApiError.conflict("Worker 标定映射协议过旧，请更新 Worker 后重试")
    needs_focus = ((body.action == "aoa_record_input" and body.aoa_record.get("action") == "calibrate")
                   or (body.action == "aoa_record" and bool(body.aoa_record.get("calibrate_touch"))))
    if not is_local and needs_focus and (worker.get("capabilities") or {}).get("aoa_calibration_focus_v1") is not True:
        raise ApiError.conflict("Worker 不支持标定前台焦点检查，请更新 Worker 后再标定")
    if (not is_local and body.action == "aoa_record_input"
            and body.aoa_record.get("action") in {"verify_direct", "observe_frame"}
            and (worker.get("capabilities") or {}).get("aoa_semantic_v1") is not True):
        raise ApiError.conflict("Worker 不支持输入类别验证和外部画面观察，请更新 Worker")
    if (not is_local and body.action == "aoa_sequence" and body.aoa_hid_session_mode == "per_command"
            and (worker.get("capabilities") or {}).get("aoa_per_command_v1") is not True):
        raise ApiError.conflict("Worker 不支持按单条方式回放，请更新 Worker")
    if (not is_local and body.action == "aoa_sequence"
            and (worker.get("capabilities") or {}).get("aoa_hid_modes_v1") is not True):
        raise ApiError.conflict("Worker 不支持 AOA 输入模式选择，请更新 Worker 后再回放")
    if (not is_local and body.action in {"aoa_sequence", "aoa_record", "aoa_record_input"}
            and (worker.get("capabilities") or {}).get("aoa_identity_fencing_v1") is not True):
        raise ApiError.conflict("Worker AOA safety contract is outdated; update the Worker before recovery")
    if (body.playback_control_id and not is_local
            and (worker.get("capabilities") or {}).get("aoa_playback_control_v1") is not True):
        raise ApiError.conflict("Worker needs an update to support AOA pause/resume")
    reference_action = body.action == "aoa_record_input" and body.aoa_record.get("action") in {"verify_direct", "observe_frame"}
    if body.action in {"aoa_sequence", "aoa_probe"} or reference_action:
        if len(requested) != 1:
            raise ApiError.conflict("AOA requires exactly one physical device")
        current_port = str((known[requested[0]].get("properties") or {}).get("usb") or "")
        if body.usb_port_path and current_port != body.usb_port_path:
            raise ApiError.conflict("physical USB identity differs from the reserved device")
        action_payload["usb_port_path"] = body.usb_port_path or current_port
        if reference_action and not current_port:
            raise ApiError.conflict("参考验证和外部画面观察必须绑定目标设备的物理 USB 端口")
    elif body.usb_port_path and body.action in {"bootloader_lock", "bootloader_unlock", "props"}:
        if len(requested) != 1:
            raise ApiError.conflict("Physical USB binding requires exactly one device")
        current_port = str((known[requested[0]].get("properties") or {}).get("usb") or "")
        if current_port != body.usb_port_path:
            raise ApiError.conflict("physical USB identity differs from the reserved device")
        action_payload["usb_port_path"] = body.usb_port_path
    durable_local = is_local and (body.action == "aoa_sequence" or reference_action or body.verify_wifi
                                   or (automation_run_id and body.action in {"bootloader_lock", "bootloader_unlock"}))
    inline_local = is_local and not durable_local
    if not is_read_only:
        action_payload.update(device_action_claim_payload(
            repository, body.worker_id, requested, operation_id,
            owner_id, username=user.username,
        ))
        request.state.device_lease_tokens = [
            {**token, "owner_id": owner_id}
            for token in action_payload["lease_tokens"]
        ]
        if not inline_local:
            primary_token = (action_payload.get("lease_tokens") or [{}])[0]
            try:
                remote_exec = begin_remote_execution(
                    "aoa_remote" if body.action == "aoa_sequence" else f"device_action:{body.action.value}",
                    claim_id=str(primary_token.get("lease_id") or ""),
                    claim_generation=primary_token.get("generation"),
                    task_id=operation_id,
                    source_id=str(action_payload.get("claim_source_id") or ""),
                )
            except ApiError:
                if action_payload.get("release_claim_on_terminal"):
                    release_current_operation_claim(repository, action_payload, status="failed")
                raise
            action_payload["remote_execution_id"] = remote_exec.execution_id
    else:
        action_payload.update({"owner_id": owner_id, "read_only": True})

    if durable_local and not body.verify_wifi and body.action not in {"bootloader_lock", "bootloader_unlock"}:
        # AOA 会话期抑制主机 adb daemon（18d1:2D0x 复合 accessory 的 adb
        # 接口会让 daemon 与 pyusb 抢设备，实机 RK3576 复现 reset 风暴）。
        # 仅在无 Tradefed 任务且无 ADB Proxy 导入时启用：杀 adb server
        # 不能破坏本机其他任务的设备通信。远端 Worker 路径不携带本机
        # 决策，由 worker.app 按自身状态判定。
        action_payload["suppress_adb_daemon"] = _local_aoa_adb_suppression_allowed()
    if inline_local:
        try:
            from foundation.ports.local_worker import execute_device_action

            # ADB/aapt2/screenshot actions are blocking subprocess work. Keep
            # them off the FastAPI event loop so unrelated UI controls and
            # WebSockets remain responsive while Device Info is loading.
            if is_read_only:
                result = await asyncio.to_thread(execute_device_action, body.action, requested, action_payload)
            else:
                result = await asyncio.to_thread(
                    execute_local_device_action, repository, operation_id, body.action.value,
                    requested, action_payload, execute_device_action,
                )
            if body.action == "wifi" and not automation_run_id:
                _record_wifi_connect_history(action_payload.get("ssid", ""), body.password or "", result)
            return {"success": True, **result}
        except ApiError:
            raise
        except (ValueError, RuntimeError) as exc:
            # Worker 侧已分类的输入/操作错误使用 502，与远端命令路径一致。
            raise ApiError.upstream_failure(
                str(exc) or "Worker device action failed", service="worker") from exc
        except Exception as exc:
            message = record_internal_error(
                logger,
                "Worker device action failed",
                "local Worker device action raised an unexpected exception",
                context={"worker_id": body.worker_id, "action": body.action.value},
            )
            raise ApiError.upstream_failure(message, service="worker") from exc
    try:
        command = repository.create_command({
            "worker_id": body.worker_id,
            "command_type": "device_action",
            "operation_id": operation_id,
            "actor_id": principal_actor_id(request),
            "initial_status": "accepted" if durable_local else "queued",
            "payload": {**action_payload, "devices": requested},
        })
    except Exception:
        if (action_payload.get("release_claim_on_terminal")
                and repository.get_command_by_operation(body.worker_id, operation_id) is None):
            release_current_operation_claim(repository, action_payload, status="failed")
        raise

    if durable_local:
        try:
            started = repository.start_local_command(command["id"])
            if started:
                from foundation.ports.local_worker import execute_device_action

                Thread(target=execute_local_operation,
                                 args=(repository, command, execute_device_action),
                                 name=f"LocalAction-{command['id']}", daemon=True).start()
        except Exception as exc:
            # SQLite busy / 线程耗尽等派发失败：显式置 failed 并释放本请求
            # 拥有的 claim，否则行会永久停在 accepted/running 且 claim 卡到
            # TTL（sweeper 只兜底重启孤儿，兜不住派发即失败）。
            message = record_internal_error(
                logger,
                "Local device action dispatch failed",
                "durable_local command could not start; marked failed",
                context={"worker_id": body.worker_id, "command_id": command["id"]},
            )
            repository.ack_command(body.worker_id, command["id"], {
                "status": "failed",
                "error": f"{message}; reconcile required",
            })
            if action_payload.get("release_claim_on_terminal"):
                release_current_operation_claim(repository, action_payload, status="failed")
            raise ApiError.upstream_failure(message, service="worker") from exc
    response = await _wait_for_command(repository, body.action, command)
    if body.action == "wifi" and not automation_run_id:
        _record_wifi_connect_history(action_payload.get("ssid", ""), body.password or "", response)
    return response


def _record_wifi_connect_history(ssid: str, provided_password: str, result: dict[str, Any] | None) -> None:
    """Persist successfully connected Wi-Fi credentials into encrypted runtime history."""
    clean_ssid = str(ssid or "").strip()
    if not clean_ssid or not isinstance(result, dict):
        return
    if result.get("accepted"):
        return
    results = result.get("results")
    if isinstance(results, list) and results:
        if not any(isinstance(item, dict) and item.get("success") for item in results):
            return
    elif result.get("success") is False:
        return
    try:
        config_manager.upsert_wifi_profile(
            clean_ssid,
            password=provided_password or None,
            mark_used=True,
            source="history",
        )
    except Exception as exc:
        logger.warning("Failed to persist Wi-Fi history for %s: %s", clean_ssid, exc)
