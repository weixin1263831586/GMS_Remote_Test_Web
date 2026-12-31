import logging
import os
import re
import shlex
import sys
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from features.auth import (
    AGENT_ROLE,
    authentication_required,
    get_authenticated_user,
    principal_actor_id,
    require_elevated_admin,
)
from features.devices import (
    device_fencing_owner_id,
    device_lock_manager,
    usbip_source_host_for_device,
)
from features.devices import (
    resume_usbip_reconnect as _resume_usbip_reconnect,
)
from features.test_execution import get_default_suites_path
from foundation.net.websocket_registry import has_notification_target
from foundation.ports.cluster import (
    release_local_firmware_recovery,
    validate_local_firmware_recovery,
)
from foundation.task_runtime.tasks import run_owned_task, run_owned_thread, start_background_task
from foundation.transfer import get_active_transfer_store
from foundation.web.assistant_tools import assistant_tool
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response, success_response

from . import runtime, task_contract
from .api_helpers import DeviceClaimKeepalive as _DeviceClaimKeepalive
from .api_helpers import (
    adb_proxy_devices as _adb_proxy_devices,
)
from .api_helpers import lock_burn_devices as _lock_devices
from .api_helpers import (
    normalize_firmware_devices as _normalize_firmware_devices,
)
from .api_helpers import (
    remote_file_exists as _remote_file_exists,
)
from .browser_uploads import BROWSER_IMAGE_NAMES, publish_browser_firmware
from .burn_helpers import (
    _agent_approval_preflight_failure,
    _approval_refusal_response,
    _authorize_step,
    _cached_remote_sha256,
    _reject_invalid_firmware,
    _sha256_of_source,
    _usbip_device_route_map,
    failure_detail,
)
from .burn_pipeline import (
    BurnRunState,
    execute_local_usb_burn,
    execute_usbip_source_burn,
    finalize_burn_cleanup,
    prepare_agent_burn_approver,
    stage_firmware_source,
)
from .firmware_validation import (
    validate_local_update_image,
    validate_remote_update_image,
)
from .local_flash import prepare_recovery, recover_after_burn
from .local_flash import run_local_firmware_batch as _run_local_firmware_batch
from .source_flash import run_source_flash
from .upload_transport import (
    controller_firmware_for_source_flash as _controller_firmware_for_source_flash,
)
from .upload_transport import scp_put_with_deadline as _scp_put_with_deadline
from .upload_transport import (
    upload_firmware_to_test_host as _upload_firmware_to_test_host,
)
from .usbip_transport import (
    device_flash_protocols as _device_flash_protocols,
)
from .usbip_transport import (
    prepare_usbip_firmware_routes as _prepare_usbip_firmware_routes,
)
from .usbip_transport import (
    release_usbip_devices_to_source as _release_usbip_devices_to_source,
)
from .usbip_transport import (
    schedule_usbip_mode_reconnect as _schedule_usbip_mode_reconnect,
)
from .usbip_transport import (
    wait_for_adb_devices as _wait_for_adb_devices,
)


# Symbols resolved dynamically by ``burn_pipeline`` (and patched by tests) via this module.
_PIPELINE_COLLABORATORS = (
    device_lock_manager,
    has_notification_target,
    recover_after_burn,
    release_local_firmware_recovery,
    run_source_flash,
    validate_local_firmware_recovery,
    _agent_approval_preflight_failure,
    _approval_refusal_response,
    _authorize_step,
    _controller_firmware_for_source_flash,
    _release_usbip_devices_to_source,
    _remote_file_exists,
    _resume_usbip_reconnect,
    _run_local_firmware_batch,
    _schedule_usbip_mode_reconnect,
    _sha256_of_source,
    _upload_firmware_to_test_host,
    _usbip_device_route_map,
    _wait_for_adb_devices,
)

logger = logging.getLogger(__name__)

router = APIRouter()

UPLOAD_PROGRESS_EXPIRATION = 24 * 60 * 60
_FASTBOOT_OKAY_RE = re.compile(r"\s+OKAY\s+\[\s*[\d.]+s\]$")


def _transfer_principal_id(request: Request, client_id: str = "") -> str:
    from features.auth import transfer_owner_id

    def _anonymous_client(req: Request) -> str:
        if client_id:
            return client_id
        if callable(runtime.get_client_id_from_request):
            return str(runtime.get_client_id_from_request(req) or "")
        return ""

    return transfer_owner_id(request, anonymous_owner_resolver=_anonymous_client)


def _resolve_unified_firmware_transfer(
    request: Request,
    transfer_id: str,
    *,
    client_id: str = "",
) -> tuple[dict | None, str | None]:
    """Resolve a completed `/api/transfers` CAS blob for firmware burn or ATS publish."""
    tid = str(transfer_id or "").strip()
    if not tid:
        return None, "Missing transfer_id"
    store = get_active_transfer_store()
    try:
        session = store.get_session(tid)
    except ValueError:
        return None, "Invalid transfer_id"
    principal = _transfer_principal_id(request, client_id)
    if session is None or not session.can_read(principal):
        return None, "Firmware transfer session not found"
    if session.status != "completed" or not session.sha256:
        return None, "Firmware transfer is not complete"
    try:
        blob_path = store.resolve_blob_path(session.transfer_id)
    except FileNotFoundError:
        return None, "Firmware transfer blob is missing"
    return {
        "path": str(blob_path),
        "name": session.filename,
        "size": session.size_bytes,
        "sha256": session.sha256,
        "upload_id": session.transfer_id,
    }, None


@router.get("/api/burn/upload-progress")
async def get_firmware_upload_progress(
    request: Request,
    transfer_id: str | None = Query(default=None),
):
    """Query firmware upload progress (unified CAS transfer_id or legacy client_id)."""
    client_id = runtime.get_client_id_from_request(request)

    if transfer_id:
        store = get_active_transfer_store()
        try:
            session = store.get_session(str(transfer_id).strip())
        except ValueError:
            session = None
        principal = _transfer_principal_id(request, client_id)
        if session is not None and session.can_read(principal):
            total_size = int(session.size_bytes or 0)
            uploaded_size = int(getattr(session, "received_bytes", 0) or 0)
            if session.status == "completed" and total_size:
                uploaded_size = total_size
            progress = (
                100
                if session.status == "completed"
                else (round(uploaded_size * 100 / total_size, 1) if total_size > 0 else 0)
            )
            return JSONResponse(content={
                "in_progress": session.status != "completed",
                "progress": progress,
                "filename": session.filename,
                "uploaded_size": uploaded_size,
                "total_size": total_size,
                "stage": "completed" if session.status == "completed" else "uploading_to_server",
                "upload_id": session.transfer_id,
                "transport": "unified_transfer",
            })

    with runtime.global_state.firmware_upload_progress_lock:
        current_time = time.time()
        expired_clients = [
            cid for cid, data in runtime.global_state.firmware_upload_progress.items()
            if current_time - data["timestamp"] > UPLOAD_PROGRESS_EXPIRATION
        ]
        for cid in expired_clients:
            del runtime.global_state.firmware_upload_progress[cid]

        if client_id in runtime.global_state.firmware_upload_progress:
            progress_data = runtime.global_state.firmware_upload_progress[client_id]
            return JSONResponse(content={
                "in_progress": True,
                "progress": progress_data["progress"],
                "filename": progress_data["filename"],
                "uploaded_size": progress_data["uploaded_size"],
                "total_size": progress_data["total_size"],
                "stage": progress_data.get("stage", "uploading_to_server"),
                "upload_id": progress_data.get("upload_id", ""),
            })
        else:
            return JSONResponse(content={"in_progress": False})


async def _require_elevated_admin_or_agent_approval(request: Request) -> None:
    """Burn authorization gate (ADR 0006)."""
    if not authentication_required():
        return None
    caller = get_authenticated_user(request)
    if caller is not None and caller.role == AGENT_ROLE:
        return caller
    return require_elevated_admin(request)


async def _handle_browser_firmware_upload(request: Request, form, owner_id: str, action: str):
    # Publish a firmware image already uploaded through `/api/transfers` into
    # durable account-scoped ATS storage (never triggers physical device burning).
    kind = str(form.get("ats_image_kind") or "firmware")
    if kind not in BROWSER_IMAGE_NAMES:
        return error_response("Invalid browser firmware image kind", 400)
    if action != "publish":
        return error_response("Invalid browser firmware upload action", 400)
    staged, error = _resolve_unified_firmware_transfer(
        request,
        str(form.get("transfer_id") or ""),
    )
    if not staged:
        return error_response(error or "Firmware transfer is not staged", 409)
    try:
        result = await run_owned_thread(publish_browser_firmware, staged, owner_id, kind)
        return success_response(data=result)
    except ValueError as exc:
        return error_response(str(exc), 409)
    except OSError:
        message = record_internal_error(logger, "发布固件", "Browser firmware publication failed")
        return ApiError.internal(message).to_response()


@router.post("/api/burn/firmware")
async def burn_firmware(
    request: Request,
    help: bool = Query(False),
    _authorized=Depends(_require_elevated_admin_or_agent_approval),
):
    """Firmware burning - supports file upload."""
    resp = runtime.generate_help_or_continue(help, "POST", "/api/burn/firmware")
    if resp:
        return resp

    caller = get_authenticated_user(request)
    agent_burn = caller is not None and caller.role == AGENT_ROLE
    approval_token = ""
    if agent_burn:
        # 令牌绝不进 URL：Controller/代理访问日志会留存 query，仅允许通过
        # X-GMS-Approval-Token 请求头传递。
        approval_token = str(request.headers.get("x-gms-approval-token") or "").strip()
        if not approval_token:
            return error_response(
                "Agent 烧录需要一次性审批令牌：请让用户运行 "
                "gms-rt-approval-create --tool gms_rt_burn_firmware ... 并通过 X-GMS-Approval-Token 请求头携带重试",
                status_code=403,
            )

    try:
        form = await request.form()
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(logger, "烧写固件", "Error in burn_firmware")
        return ApiError.internal(message).to_response()

    if form.get("ats_upload") is not None:
        if agent_burn:
            return error_response("Browser firmware upload requires a human administrator", 403)
        owner = require_elevated_admin(request)
        return await run_owned_task(_handle_browser_firmware_upload(
            request, form, owner.resource_owner_id, str(form.get("ats_upload") or ""),
        ))

    return await run_owned_task(_burn_firmware(request, form, agent_burn, approval_token))


def _validated_erase_flash(form, devices: list[str], agent_burn: bool) -> bool:
    """One erase contract for synchronous execution and asynchronous admission."""
    erase_value = str(form.get("erase_flash", "false")).strip().lower()
    if erase_value not in {"true", "false", "1", "0"}:
        raise ApiError.malformed_request("Invalid erase_flash flag")
    erase_flash = erase_value in {"true", "1"}
    if erase_flash and agent_burn:
        raise ApiError.forbidden("擦除 Flash 需要人工提权，现有 Agent 烧写审批不包含整机擦除")
    if erase_flash and (len(devices) != 1 or any(usbip_source_host_for_device(d) for d in devices)):
        raise ApiError.conflict("擦除 Flash 仅支持单台本地 USB 设备，不支持 USB/IP 源端烧写")
    return erase_flash


@router.post("/api/burn/firmware/async")
@assistant_tool(
    name="burn_firmware_async",
    category="burn",
    description="按服务端固件路径或 Transfer ID 异步发起固件烧写（需确认与管理员提权）",
    keywords=["异步烧写", "异步刷固件", "burn firmware async", "固件烧写任务"],
    params=[
        {"name": "devices", "type": "string", "required": True, "desc": "目标设备序列号列表或逗号分隔字符串"},
        {"name": "firmware_path", "type": "string", "required": False, "desc": "服务端可见固件路径（与 transfer_id 二选一）"},
        {"name": "transfer_id", "type": "string", "required": False, "desc": "已通过 /api/transfers 暂存的传输 ID"},
        {"name": "erase_flash", "type": "boolean", "required": False, "desc": "是否执行整机擦除，默认 false"},
    ],
    is_readonly=False,
    is_dangerous=True,
    requires_confirm=True,
    response_type="status",
    executor_module="features.firmware.firmware_api",
)
async def burn_firmware_async(
    request: Request,
    _authorized=Depends(_require_elevated_admin_or_agent_approval),
):
    """Accept a firmware burn and return before the transfer/flash completes."""
    caller = get_authenticated_user(request)
    agent_burn = caller is not None and caller.role == AGENT_ROLE
    approval_token = ""
    if agent_burn:
        approval_token = str(request.headers.get("x-gms-approval-token") or "").strip()
        if not approval_token:
            return error_response(
                "Agent 烧录需要一次性审批令牌：请让用户运行 "
                "gms-rt-approval-create --tool gms_rt_burn_firmware ... 并通过 X-GMS-Approval-Token 请求头携带重试",
                status_code=403,
            )
    try:
        form = await request.form()
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(logger, "受理烧写固件", "Error in burn_firmware_async")
        return ApiError.internal(message).to_response()

    if form.get("chunk_index") is not None or form.get("check_chunks") is not None:
        return ApiError.malformed_request("异步烧写不接受分片上传或查询请求").to_response()
    if form.get("firmware_file") is not None:
        return ApiError.malformed_request(
            "异步烧写不接受 firmware_file 流式上传：请改用 firmware_path，"
            "或先通过 /api/transfers 上传再以 transfer_id 提交"
        ).to_response()
    transfer_id = str(form.get("transfer_id") or "").strip()
    firmware_path = str(form.get("firmware_path") or "").strip()
    if not transfer_id and not firmware_path:
        return ApiError.malformed_request(
            "firmware_path or transfer_id is required"
        ).to_response()

    devices_param = request.query_params.get("devices") or form.get("devices") or ""
    devices, invalid_devices = _normalize_firmware_devices(
        item for item in str(devices_param).split(",") if item.strip()
    )
    if invalid_devices:
        return error_response("Invalid device serial", status_code=400)
    if not devices:
        return ApiError.malformed_request("No devices selected").to_response()
    operation_id = uuid.uuid4().hex
    try:
        erase_flash = _validated_erase_flash(form, devices, agent_burn)
        burn = task_contract.BurnTask(
            device_fencing_owner_id(request),
            actor_id=principal_actor_id(request),
            devices=devices,
            firmware=firmware_path or transfer_id,
            erase_flash=erase_flash,
            operation_id=operation_id,
        )
        burn.start()
        await burn.start_heartbeat()
    except ApiError as api_error:
        return api_error.to_response()

    async def run_accepted_burn() -> None:
        try:
            response = await _burn_firmware(
                request, form, agent_burn, approval_token, pending_burn=burn,
            )
        except BaseException as error:
            burn.close(
                burn.outcome_rows,
                succeeded=burn.outcome_succeeded,
                error=f"firmware burn aborted: {type(error).__name__}",
            )
            raise
        else:
            burn.close(
                burn.outcome_rows,
                succeeded=burn.outcome_succeeded,
                error=failure_detail(response) or None,
            )
        finally:
            await burn.stop_heartbeat()

    background = start_background_task(
        run_accepted_burn(),
        name=f"firmware-burn-{operation_id}",
        logger=logger,
        on_done=runtime.global_state.background_tasks.discard,
    )
    runtime.global_state.background_tasks.add(background)
    return success_response(
        data={
            "operation_id": operation_id,
            "status": burn.status or task_contract.REQUESTED,
            "devices": devices,
            "firmware": firmware_path or transfer_id,
        },
        message="Firmware burn accepted",
    )


@router.get("/api/burn/firmware/{operation_id}")
@assistant_tool(
    name="burn_firmware_status",
    category="burn",
    description="查询已受理的异步固件烧写任务状态（按 operation_id）",
    keywords=["异步烧写状态", "烧写进度", "burn status", "operation_id"],
    response_type="status",
    executor_module="features.firmware.firmware_api",
)
async def burn_firmware_status(
    operation_id: str,
    request: Request,
    _authorized=Depends(_require_elevated_admin_or_agent_approval),
):
    """Read one accepted burn by its operation id, scoped to its owner."""
    if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
        return ApiError.malformed_request("Invalid operation id").to_response()
    try:
        record = await run_owned_thread(
            task_contract.burn_status,
            operation_id=operation_id,
            owner_id=device_fencing_owner_id(request),
        )
    except ApiError as api_error:
        return api_error.to_response()
    if record is None:
        return ApiError.not_found("Burn operation not found").to_response()
    return success_response(data=record)


async def _burn_firmware(
    request: Request,
    form,
    agent_burn: bool,
    approval_token: str,
    pending_burn: "task_contract.BurnTask | None" = None,
):
    api = sys.modules[__name__]
    client_id = ""
    merged_firmware = None
    aoa_recovery = None
    locked_devices: list[str] = []
    # Keeps the device claim alive for burns longer than the lock TTL.
    claim_keepalive = None
    usbip_flash_routes: list[dict] = []
    devices: list[str] = []
    # 设备锁属主（ADR 0010 resource owner 身份）与 client_id（websocket/暂存键）解耦。
    lock_owner_id = ""
    firmware_name = ""
    state = BurnRunState()
    burn = pending_burn
    try:
        client_id = runtime.get_client_id_from_request(request)
        lock_owner_id = device_fencing_owner_id(request)

        transfer_id = str(form.get("transfer_id") or "").strip()
        if transfer_id:
            merged_firmware, staged_error = _resolve_unified_firmware_transfer(
                request,
                transfer_id,
                client_id=client_id,
            )
            if not merged_firmware:
                return error_response(staged_error or "Firmware transfer is not staged", 409)

        devices_param = request.query_params.get("devices")
        if devices_param:
            raw_devices = devices_param.split(",")
        else:
            devices_str = form.get("devices")
            raw_devices = devices_str.split(",") if devices_str else []

        devices, invalid_devices = _normalize_firmware_devices(raw_devices)
        if invalid_devices:
            return error_response("Invalid device serial", status_code=400)

        if not devices:
            return ApiError.malformed_request("No devices selected").to_response()
        erase_flash = _validated_erase_flash(form, devices, agent_burn)
        if pending_burn is not None and pending_burn.erase_flash != erase_flash:
            return ApiError.conflict("Accepted burn erase option changed").to_response()
        proxy_devices = _adb_proxy_devices(devices)
        if proxy_devices:
            return error_response(
                "ADB Proxy远程设备不支持固件烧写，请在设备来源主机操作: "
                + ", ".join(proxy_devices),
                status_code=409,
            )

        if burn is None:
            burn = task_contract.BurnTask(
                lock_owner_id, actor_id=principal_actor_id(request), devices=devices,
                erase_flash=erase_flash,
            )
        claim_source_id = f"firmware:{burn.execution_id}"
        locked_devices, lock_err = await _lock_devices(
            request, lock_owner_id, devices, "The following devices are occupied",
            source_id=claim_source_id,
        )
        if lock_err:
            return lock_err
        claim_keepalive = _DeviceClaimKeepalive(lock_owner_id, locked_devices, source_id=claim_source_id)
        claim_keepalive.start()

        if pending_burn is not None:
            burn.check_execution()
        else:
            burn.start()
            await burn.start_heartbeat()

        firmware_file = form.get("firmware_file")
        firmware_path = form.get("firmware_path", "").strip()
        burn_mode = str(form.get("burn_mode", "auto")).strip().lower() or "auto"
        if burn_mode not in {"auto", "uf"}:
            return ApiError.malformed_request(
                "Invalid burn_mode, expected 'auto' or 'uf'"
            ).to_response()
        wipe_data = str(form.get("wipe_data", "true")).strip().lower() not in {
            "0", "false", "no"
        }
        if merged_firmware:
            firmware_file = None
            firmware_path = merged_firmware["path"]

        if not firmware_file and not firmware_path:
            return ApiError.malformed_request(
                "Please upload a firmware file or provide a firmware path"
            ).to_response()

        local_tool = os.path.join(runtime.project_root, "tools", "upgrade_tool")
        if not await run_owned_thread(os.path.exists, local_tool):
            return ApiError.dependency_unavailable(
                f"upgrade_tool not found: {local_tool}"
            ).to_response()

        if merged_firmware:
            local_validation = await run_owned_thread(
                validate_local_update_image,
                local_tool,
                firmware_path,
            )
            if not local_validation.valid:
                return await _reject_invalid_firmware(
                    client_id,
                    devices,
                    merged_firmware["name"],
                    local_validation,
                )

        config = runtime.config_manager.load_config()
        aoa_recovery = prepare_recovery(
            request, form, lock_owner_id, devices, config,
            source_id=claim_source_id,
        )
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            try:
                gms_suite_dir = get_default_suites_path(config)
                (
                    firmware_name,
                    remote_firmware,
                    local_firmware_path,
                    stage_error,
                ) = await stage_firmware_source(
                    api,
                    request=request,
                    ssh=ssh,
                    client_id=client_id,
                    devices=devices,
                    gms_suite_dir=gms_suite_dir,
                    local_tool=local_tool,
                    firmware_file=firmware_file,
                    firmware_path=firmware_path,
                    merged_firmware=merged_firmware,
                    agent_burn=agent_burn,
                    approval_token=approval_token,
                    burn_mode=burn_mode,
                    wipe_data=wipe_data,
                )
                if stage_error is not None:
                    return stage_error

                remote_digest_cache: dict[str, str] = {}
                if aoa_recovery and aoa_recovery["snapshot"].get("firmware_compatibility"):
                    from foundation.aoa.recovery_policy import require_firmware_digest

                    actual_digest = await _cached_remote_sha256(
                        ssh, remote_firmware, remote_digest_cache
                    )
                    try:
                        require_firmware_digest(
                            aoa_recovery["snapshot"]["firmware_compatibility"],
                            actual_digest,
                        )
                    except ValueError as exc:
                        raise ApiError.conflict(str(exc)) from exc

                firmware_sha256 = ""
                consume_agent_approval = None
                if agent_burn:
                    (
                        firmware_sha256,
                        consume_agent_approval,
                        preflight_failure,
                    ) = await prepare_agent_burn_approver(
                        api,
                        request=request,
                        ssh=ssh,
                        devices=devices,
                        remote_firmware=remote_firmware,
                        remote_digest_cache=remote_digest_cache,
                        approval_token=approval_token,
                        burn_mode=burn_mode,
                        wipe_data=wipe_data,
                    )
                    if preflight_failure is not None:
                        return preflight_failure

                logger.info("[Firmware Burn] Uploading upgrade_tool...")
                remote_tool = os.path.join(gms_suite_dir, ".gms_upgrade_tool")
                await _scp_put_with_deadline(ssh, local_tool, remote_tool)
                chmod_res = await run_owned_thread(
                    runtime.ssh_manager.execute_command,
                    ssh,
                    f"chmod 0755 {shlex.quote(remote_tool)}",
                    timeout=15,
                )
                if not getattr(chmod_res, "ok", False):
                    raise ApiError.upstream_failure(
                        "远端 upgrade_tool 设置可执行权限失败"
                    )

                remote_validation = await run_owned_thread(
                    validate_remote_update_image,
                    runtime.ssh_manager,
                    ssh,
                    remote_tool,
                    remote_firmware,
                )
                if not remote_validation.valid:
                    return await _reject_invalid_firmware(
                        client_id,
                        devices,
                        firmware_name,
                        remote_validation,
                    )

                usbip_flash_routes, usbip_route_error = (
                    await _prepare_usbip_firmware_routes(devices)
                )
                if usbip_route_error:
                    return error_response(usbip_route_error, status_code=409)
                if erase_flash and usbip_flash_routes:
                    return ApiError.conflict("USB/IP 源端暂不支持擦除 Flash").to_response()
                if aoa_recovery and usbip_flash_routes:
                    return ApiError.conflict("USB/IP 源端烧写暂不支持自动接续 AOA").to_response()

                protocols = await run_owned_thread(
                    _device_flash_protocols,
                    ssh,
                    devices,
                )
                unavailable = [
                    device for device in devices if not protocols.get(device)
                ]
                if unavailable:
                    return error_response(
                        "设备未处于可烧写的 ADB/Fastboot 状态: "
                        + ", ".join(unavailable),
                        status_code=409,
                    )

                routed_usbip_devices = {
                    str(device or "").strip()
                    for route in usbip_flash_routes
                    for device in route.get("device_ids") or []
                    if str(device or "").strip()
                }
                if usbip_flash_routes and routed_usbip_devices != set(devices):
                    return error_response(
                        "不能在同一次固件任务中混合Windows USB/IP设备与Ubuntu"
                        "本地USB设备；请分开选择后重试。",
                        status_code=409,
                    )

                if usbip_flash_routes:
                    return await execute_usbip_source_burn(
                        api,
                        state=state,
                        ssh=ssh,
                        client_id=client_id,
                        devices=devices,
                        firmware_name=firmware_name,
                        remote_firmware=remote_firmware,
                        local_firmware_path=local_firmware_path,
                        usbip_flash_routes=usbip_flash_routes,
                        agent_burn=agent_burn,
                        firmware_sha256=firmware_sha256,
                        consume_approval=consume_agent_approval,
                        burn=burn,
                        claim_keepalive=claim_keepalive,
                        claim_source_id=claim_source_id,
                    )

                return await execute_local_usb_burn(
                    api,
                    state=state,
                    ssh=ssh,
                    client_id=client_id,
                    devices=devices,
                    protocols=protocols,
                    gms_suite_dir=gms_suite_dir,
                    remote_tool=remote_tool,
                    remote_firmware=remote_firmware,
                    firmware_name=firmware_name,
                    erase_flash=erase_flash,
                    aoa_recovery=aoa_recovery,
                    agent_burn=agent_burn,
                    consume_approval=consume_agent_approval,
                    burn=burn,
                    claim_keepalive=claim_keepalive,
                    claim_source_id=claim_source_id,
                )

            except ApiError as api_error:
                return api_error.to_response()
            except Exception:
                message = record_internal_error(logger, "烧写固件", "Firmware burn error")
                runtime.store_notification(
                    client_id,
                    "Firmware burn error",
                    message[:300],
                    "error",
                    "firmware",
                    {"devices": devices, "firmware": firmware_name},
                )
                return ApiError.internal(message).to_response()
    except ApiError as api_error:
        return api_error.to_response()
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(logger, "烧写固件", "Error in burn_firmware")
        return ApiError.internal(message).to_response()
    finally:
        await finalize_burn_cleanup(
            api,
            state=state,
            devices=devices,
            locked_devices=locked_devices,
            lock_owner_id=lock_owner_id,
            usbip_flash_routes=usbip_flash_routes,
            claim_keepalive=claim_keepalive,
            burn=burn,
            pending_burn=pending_burn,
            aoa_recovery=aoa_recovery,
        )
