"""Authenticated Worker command polling, ACK, and reconnect reconciliation."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Header, Query, Request

from foundation.devices.action_spec import notified_device_actions
from foundation.net.remote_execution import (
    device_result_unconfirmed,
    load_remote_execution,
    observe_remote_execution,
    reconcile_remote_execution,
    request_remote_stop,
)
from foundation.proc.command_result import CommandResult
from foundation.tradefed.common_utils import strip_ansi_codes
from foundation.web.error_model import ApiError

from .api import _authenticate, require_command_access, service
from .models import CommandAck, CommandEventBatch


router = APIRouter()


# 派生集合：真值在 device_action_spec.DeviceActionSpec 中。
# 需要终态通知的 device_action 集合：改变设备状态/可能触发重启的高风险
# 操作。读操作（screenshot/props/scrcpy 等）即时返回，不进通知中心。
NOTIFIED_DEVICE_ACTIONS = notified_device_actions()

def _require_worker_session(
    worker_id: str, session_id: str = "", generation: int = 0
) -> None:
    if not service().repository.validate_worker_session(
        worker_id, session_id, generation
    ):
        raise ApiError.conflict(
            "stale worker session",
            next_actions=({"action": "Re-register Worker session to obtain the current generation"},),
        )


def synchronize_command(command: dict[str, Any]) -> None:
    """Apply a durable ACK to its Job and correlated transfer/report state."""
    service().repository.sync_job_from_command(command)
    if command.get("command_type") in {"usbip_attach", "usbip_detach"}:
        from features.devices import (
            reconcile_cluster_usbip_command,
        )

        reconcile_cluster_usbip_command(command, service().repository.refresh_worker_devices)
    if (
        command.get("command_type") == "refresh_suites"
        and command.get("status") == "completed"
    ):
        suites = (command.get("result") or {}).get("suites")
        if isinstance(suites, list):
            service().repository.replace_worker_suites(
                str(command.get("worker_id") or ""), suites
            )
    if (
        command.get("command_type") == "refresh_devices"
        and command.get("status") == "completed"
    ):
        # 结果不依赖刷新端点的同步等待：即使等待方 504 超时，
        # ACK 到达时快照仍然落库。
        devices = (command.get("result") or {}).get("devices")
        if isinstance(devices, list):
            service().repository.refresh_worker_devices(
                str(command.get("worker_id") or ""), devices
            )
    if command.get("status") in {"completed", "failed", "cancelled"}:
        payload = command.get("payload") or {}
        result_payload = command.get("result") or {}
        exec_id = str(payload.get("remote_execution_id") or "")
        reported_id = result_payload.get("execution_id")
        unconfirmed = device_result_unconfirmed(result_payload) or bool(
            exec_id and reported_id and reported_id != exec_id
        )
        # The job state machine validates stop evidence on the current attempt.
        # Completion of the stop command alone does not prove Tradefed exited.
        if exec_id and command.get("command_type") != "stop_test":
            loaded = load_remote_execution(exec_id)
            if loaded is not None:
                if (
                    command.get("status") == "cancelled"
                    or payload.get("stop_requested")
                    or result_payload.get("stop_requested")
                ):
                    loaded = request_remote_stop(loaded)
                if unconfirmed:
                    reconcile_remote_execution(loaded)
                else:
                    observe_remote_execution(
                        loaded,
                        CommandResult(
                            code=0 if command.get("status") in {"completed", "cancelled"} else 1,
                            remote_exit_confirmed=True,
                        ),
                    )
        if payload.get("release_claim_on_terminal") is True:
            from .device_operations.execution import release_current_operation_claim

            release_status = (
                "released" if command.get("status") == "completed"
                else "cancelled" if command.get("status") == "cancelled"
                else "failed"
            )
            reconcile_devices = (
                result_payload.get("reconcile_devices")
                if isinstance(result_payload, dict)
                else None
            )
            if not unconfirmed:
                release_current_operation_claim(
                    service().repository,
                    payload,
                    status=release_status,
                )
            elif (
                isinstance(reconcile_devices, list)
                and reconcile_devices
                and len(payload.get("devices") or []) > 1
            ):
                release_current_operation_claim(
                    service().repository,
                    payload,
                    status=release_status,
                    exclude_devices={str(dev) for dev in reconcile_devices if dev},
                )
    if command.get("job_id") and command.get("command_type") == "start_test" \
            and command.get("status") in {"completed", "failed", "cancelled"} and not unconfirmed:
        from .report_index import update_cluster_report_status

        update_cluster_report_status(
            command["job_id"], command["status"], command.get("error", "")
        )
        # 用户切走 Worker/页面后不再轮询该 job，后台测试的
        # 完成/失败只能靠持久通知触达。
        command_id = str(command.get("id") or "")
        if command_id and service().repository.claim_terminal_notification(command_id):
            _notify_start_test_result(command)
    from .transfers.staging import cleanup_staged_firmware

    cleanup_staged_firmware(command)
    if command.get("command_type") in {"suite_export", "device_export"} \
            and command.get("status") in {"failed", "cancelled"}:
        transfer_id = (command.get("payload") or {}).get("transfer_id", "")
        if transfer_id:
            service().repository.update_transfer(
                transfer_id,
                status="failed",
                error=command.get("error") or "worker export failed",
            )
    if command.get("command_type") == "suite_action" \
            and command.get("status") in {"completed", "failed", "cancelled"}:
        command_id = str(command.get("id") or "")
        if command_id and service().repository.claim_terminal_notification(command_id):
            _notify_suite_action_result(command)
    if command.get("command_type") in {"flash_firmware", "flash_gsi"} \
            and command.get("status") in {"completed", "failed", "cancelled"}:
        command_id = str(command.get("id") or "")
        if command_id and service().repository.claim_terminal_notification(command_id):
            _notify_flash_result(command)
    # 长耗时/改变设备状态的 device_action 也要终态通知（集合见
    # NOTIFIED_DEVICE_ACTIONS）。
    if command.get("command_type") == "device_action" \
            and command.get("status") in {"completed", "failed", "cancelled"}:
        action = str((command.get("payload") or {}).get("action") or "")
        if action in NOTIFIED_DEVICE_ACTIONS:
            command_id = str(command.get("id") or "")
            if command_id and service().repository.claim_terminal_notification(command_id):
                _notify_device_action_result(command)
    if command.get("command_type") == "file_transfer" \
            and command.get("status") in {"failed", "cancelled"}:
        # 拉取成功无需通知（后续烧写命令会发）；失败必须让发起人知道，
        # 否则页面关闭后跨 Worker 镜像传输失败将无任何记录。
        command_id = str(command.get("id") or "")
        if command_id and service().repository.claim_terminal_notification(command_id):
            _notify_file_transfer_failed(command)


def _notify_file_transfer_failed(command: dict[str, Any]) -> None:
    """Worker 镜像拉取命令失败时，向发起人发送通知中心消息。"""
    from features.system import queue_notification

    payload = command.get("payload") or {}
    owner_id = str(payload.get("owner_id") or "")
    if not owner_id:
        return
    worker_id = str(command.get("worker_id") or "")
    source_path = str(payload.get("source_path") or "")
    error = str(command.get("error") or "拉取失败").strip()
    queue_notification(
        owner_id,
        "Worker 镜像拉取失败",
        f"从 {worker_id} 拉取 {source_path} 失败：{error[:300]}",
        "error",
        "cluster",
        {
            "command_id": str(command.get("id") or ""),
            "worker_id": worker_id,
            "transfer_id": str(payload.get("transfer_id") or ""),
            "status": str(command.get("status") or ""),
        },
    )


def _notify_device_action_result(command: dict[str, Any]) -> None:
    """长耗时/改变设备状态的 device_action 终态通知。

    Controller 等待超时转 accepted 后浏览器不再轮询，Worker 后台完成的
    结果只能靠通知中心触达。owner 从 payload 取（device_action payload
    带 owner_id；无 owner 时静默跳过）。
    """
    # 跨 feature 只允许走 features.system 公开包边界。
    from features.system import queue_notification

    payload = command.get("payload") or {}
    owner_id = str(payload.get("owner_id") or "")
    if not owner_id:
        return
    status = str(command.get("status") or "")
    action = str(payload.get("action") or "device_action")
    action_labels = {
        "override_apply": "RRO 配置应用",
        "override_revert": "RRO 配置还原",
        "override_disable_verity": "关闭 dm-verity",
        "override_enable_verity": "开启 dm-verity",
        "override_reboot": "Override 后重启",
        "bootloader_lock": "Bootloader 锁定",
        "bootloader_unlock": "Bootloader 解锁",
        "reboot": "设备重启",
        "reboot_bootloader": "进入 Bootloader",
        "remount": "Remount",
        "factory_reset": "恢复出厂",
    }
    subject = action_labels.get(action, action)
    worker_id = str(command.get("worker_id") or "")
    devices = [str(item).split(":", 1)[-1] for item in payload.get("devices") or []]
    device_text = ", ".join(devices) or "-"
    title = f"{subject}{'完成' if status == 'completed' else '失败' if status == 'failed' else '已取消'}"
    parts = [f"设备 {device_text}（Worker: {worker_id}）"]
    error = str(command.get("error") or "").strip()
    if error:
        parts.append(error[:300])
    level = {"completed": "success", "failed": "error"}.get(status, "warning")
    queue_notification(
        owner_id,
        title,
        "；".join(parts),
        level,
        "cluster",
        {
            "command_id": str(command.get("id") or ""),
            "worker_id": worker_id,
            "command_type": "device_action",
            "action": action,
            "devices": devices,
            "status": status,
        },
    )


def _notify_start_test_result(command: dict[str, Any]) -> None:
    """Worker 测试命令到达终态时，向发起人发送通知中心消息。

    用户切到其他 Worker/页面后不再轮询该 job，后台测试的
    完成/失败必须持久通知。owner 从 job 记录反查（start_test 的
    payload 不带 owner_id）。
    """
    # 跨 feature 只允许走 features.system 公开包边界。
    from features.system import queue_notification

    job = service().repository.get_job(str(command.get("job_id") or "")) or {}
    owner_id = str(job.get("owner_id") or "")
    if not owner_id:
        return
    status = str(command.get("status") or "")
    job_id = str(command.get("job_id") or "")
    worker_id = str(command.get("worker_id") or job.get("assigned_worker_id") or "")
    request = job.get("request") or {}
    suite_key = str(request.get("suite_key") or "").strip() or "-"
    devices = [
        str(item).split(":", 1)[-1]
        for item in (
            request.get("devices")
            or [lease.get("device_id") for lease in job.get("leases") or []]
            or []
        )
    ]
    device_text = ", ".join(dict.fromkeys(devices)) or "-"
    title = f"{suite_key} 测试{'完成' if status == 'completed' else '失败' if status == 'failed' else '已取消'}"
    parts = [f"设备 {device_text}（主机：{worker_id}）" if worker_id else f"设备 {device_text}"]
    error = _clean_notification_text(str(command.get("error") or ""))
    if error:
        parts.append(_truncate_notification_text(error))
    raw_run_id = str(request.get("automation_run_id") or "").strip()
    automation_run_id = "" if raw_run_id.startswith("agent-op:") else raw_run_id
    level = {"completed": "success", "failed": "error"}.get(status, "warning")
    queue_notification(
        owner_id,
        title,
        "；".join(parts),
        level,
        "cluster",
        {
            "command_id": str(command.get("id") or ""),
            "worker_id": worker_id,
            "job_id": job_id,
            "cluster_job_id": job_id,
            "automation_run_id": automation_run_id,
            "attempt_id": str(job.get("current_attempt_id") or ""),
            # A completed job can be inspected by report_id even after it has
            # left the first page of report history. Missing report artifacts
            # are handled by the client as a link to this exact Job.
            "report_id": (
                f"cluster:{job_id}:{job['current_attempt_id']}"
                if status == "completed" and job.get("current_attempt_id")
                else ""
            ),
            "report_timestamp": f"cluster-{job_id}" if status == "completed" else "",
            "command_type": "start_test",
            "status": status,
        },
    )


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PROGRESS_LINE_RE = re.compile(r"^Download\s+Image\.\.\.\s*\(\d+%\)$", re.IGNORECASE)


def _clean_notification_text(text: str) -> str:
    cleaned = strip_ansi_codes(text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS_RE.sub("", cleaned).strip()


def _truncate_notification_text(text: str, limit: int = 240) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _summarize_flash_notification_detail(status: str, error: str, output: str) -> str:
    if status == "completed":
        return ""
    clean_error = _clean_notification_text(error)
    if clean_error:
        return _truncate_notification_text(clean_error)
    clean_output = _clean_notification_text(output)
    if not clean_output:
        return ""
    lines = [
        line.strip()
        for line in clean_output.splitlines()
        if line.strip() and not _PROGRESS_LINE_RE.fullmatch(line.strip())
    ]
    if not lines:
        lines = [line.strip() for line in clean_output.splitlines() if line.strip()]
    return _truncate_notification_text(" / ".join(lines[-2:]))


def _notify_flash_result(command: dict[str, Any]) -> None:
    """固件/GSI 烧写命令到达终态时，向发起人发送通知中心消息。"""
    # 跨 feature 只允许走 features.system 公开包边界。
    from features.system import queue_notification

    payload = command.get("payload") or {}
    owner_id = str(payload.get("owner_id") or "")
    if not owner_id:
        return
    status = str(command.get("status") or "")
    subject = "GSI" if command.get("command_type") == "flash_gsi" else "固件"
    worker_id = str(command.get("worker_id") or "")
    devices = [str(item).split(":", 1)[-1] for item in payload.get("devices") or []]
    device_text = ", ".join(devices) or "-"
    try:
        is_local = bool(worker_id) and worker_id == service().config.local_worker_id
    except RuntimeError:
        is_local = False
    scope = "本机" if is_local else "远端"
    title = f"{scope}{subject}烧写{'完成' if status == 'completed' else '失败' if status == 'failed' else '已取消'}"
    parts = [f"设备 {device_text}（主机：{worker_id}）" if worker_id else f"设备 {device_text}"]
    error = str(command.get("error") or "").strip()
    result = command.get("result") or {}
    output = str(result.get("output") or "").strip() if isinstance(result, dict) else ""
    detail = _summarize_flash_notification_detail(status, error, output)
    if detail:
        parts.append(detail)
    level = {"completed": "success", "failed": "error"}.get(status, "warning")
    queue_notification(
        owner_id,
        title,
        "；".join(parts),
        level,
        "cluster",
        {
            "command_id": str(command.get("id") or ""),
            "worker_id": worker_id,
            "command_type": str(command.get("command_type") or ""),
            "devices": devices,
            "status": status,
        },
    )


def _notify_suite_action_result(command: dict[str, Any]) -> None:
    """套件下发/解压命令到达终态时，向发起人发送通知中心消息。"""
    # 跨 feature 只允许走 features.system 公开包边界。
    from features.system import queue_notification

    payload = command.get("payload") or {}
    owner_id = str(payload.get("owner_id") or "")
    if not owner_id:
        return
    action = str(payload.get("action") or "")
    action_label = {"download_url": "下发", "extract": "解压"}.get(action, "处理")
    status = str(command.get("status") or "")
    subject = str(
        payload.get("filename") or payload.get("target_dir_name") or ""
    ).strip() or "测试套件"
    worker_id = str(command.get("worker_id") or "")
    title = f"测试套件{action_label}{'完成' if status == 'completed' else '失败' if status == 'failed' else '已取消'}"
    parts = [f"{subject}（主机：{worker_id}）"] if worker_id else [subject]
    error = _clean_notification_text(str(command.get("error") or ""))
    if error:
        parts.append(_truncate_notification_text(error))
    level = {"completed": "success", "failed": "error"}.get(status, "warning")
    queue_notification(
        owner_id,
        title,
        "；".join(parts),
        level,
        "cluster",
        {
            "command_id": str(command.get("id") or ""),
            "worker_id": worker_id,
            "action": action,
            "status": status,
        },
    )


@router.post("/workers/{worker_id}/commands/{command_id}/events")
def append_command_events(
    worker_id: str,
    command_id: str,
    body: CommandEventBatch,
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    """Worker 上报命令执行过程日志（实时日志通道）。

    与 job events 平行的 command 维度通道：烧写/device_action 等无 job 的
    长命令把 fastboot/upgrade_tool 逐行输出上报到这里，浏览器按
    command_id 增量拉取，达到与单机模式一致的实时日志体验。
    """
    _authenticate(worker_id, authorization)
    _require_worker_session(worker_id, worker_session, worker_generation)
    inserted = service().repository.append_command_events(
        worker_id, command_id, [item.model_dump() for item in body.events],
        expected_generation=worker_generation,
    )
    return {"success": True, "inserted": inserted}


@router.get("/commands/{command_id}/events")
def list_command_events(
    command_id: str,
    request: Request,
    after: int = Query(default=-1),
    limit: int = Query(default=500, ge=1, le=2000),
):
    """浏览器增量拉取命令过程日志（after 为上次收到的最大 sequence）。"""
    command = service().repository.get_command(command_id)
    if command is None:
        raise ApiError.not_found("command not found")
    require_command_access(request, command_id)
    events = service().repository.list_command_events(command_id, after, limit)
    return {
        "success": True,
        "command": {"id": command_id, "status": command.get("status", "")},
        "events": events,
    }


@router.post("/workers/{worker_id}/commands/poll")
async def poll_commands(
    worker_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    if service().repository.get_worker(worker_id) is None:
        raise ApiError.not_found(
            "worker is not registered",
            next_actions=({"action": "Register the Worker before polling commands"},),
        )
    _require_worker_session(worker_id, worker_session, worker_generation)
    for _ in range(20):
        # Uvicorn 排空连接前协议层会标记在途 scope，此时不再认领新命令。
        if request.scope.get("gms.shutdown_requested"):
            break
        commands = service().repository.poll_commands(
            worker_id, expected_generation=worker_generation,
        )
        if commands:
            return {"success": True, "commands": commands}
        await asyncio.sleep(0.5)
    return {"success": True, "commands": []}


@router.post("/workers/{worker_id}/commands/{command_id}/ack")
def ack_command(
    worker_id: str,
    command_id: str,
    body: CommandAck,
    authorization: str | None = Header(default=None),
    worker_session: str = Header(default="", alias="X-GMS-Worker-Session"),
    worker_generation: int = Header(default=0, alias="X-GMS-Worker-Generation"),
):
    _authenticate(worker_id, authorization)
    _require_worker_session(worker_id, worker_session, worker_generation)
    command = service().repository.ack_command(
        worker_id, command_id, body.model_dump(),
        expected_generation=worker_generation,
    )
    if command is None:
        raise ApiError.not_found("command not found")
    synchronize_command(command)
    return {"success": True, "command": command}
