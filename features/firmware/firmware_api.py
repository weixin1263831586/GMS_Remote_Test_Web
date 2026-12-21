import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import time
import uuid
from functools import partial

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
from foundation.cluster_port import (
    release_local_firmware_recovery,
    validate_local_firmware_recovery,
)
from foundation.command_result import remote_work_unconfirmed
from foundation.error_model import ApiError, record_internal_error
from foundation.files import sha256_file, sha256_stream
from foundation.remote_execution import (
    begin_remote_execution,
    observe_remote_execution,
    public_remote_execution,
)
from foundation.responses import error_response, success_response
from foundation.task_lifecycle import TaskResourceScope
from foundation.tasks import run_owned_task, run_owned_thread
from foundation.uploads import upload_temp_root
from foundation.websocket_registry import has_notification_target

from . import chunk_uploads, runtime, task_contract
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
from .firmware_validation import (
    FirmwareValidationResult,
    validate_local_update_image,
    validate_remote_update_image,
)
from .local_flash import prepare_recovery, recover_after_burn
from .local_flash import run_local_firmware_batch as _run_local_firmware_batch
from .source_flash import (
    SourceFlashError,
    run_source_flash,
)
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


logger = logging.getLogger(__name__)

router = APIRouter()

UPLOAD_PROGRESS_EXPIRATION = 24 * 60 * 60
_FASTBOOT_OKAY_RE = re.compile(r"\s+OKAY\s+\[\s*[\d.]+s\]$")
_FIRMWARE_CHUNK_ROOT = upload_temp_root("gms_firmware_uploads")
MAX_FIRMWARE_CHUNKS = chunk_uploads.MAX_FIRMWARE_CHUNKS


def failure_detail(response) -> str:
    """Return the caller-visible failure reason of a workflow response.

    An accepted burn has no HTTP caller left, so the message the synchronous
    endpoint would have returned is the only explanation its record can carry.
    """
    body = getattr(response, "body", None)
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict) or payload.get("success") is not False:
        return ""
    for key in ("error", "message", "detail"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(payload.get("code") or "").strip()


def _authorize_step(burn, keepalive):
    """Combine the burn lease check with the device-claim check.

    Both are prerequisites for one physical step: the durable task lease proves
    this process still owns the burn record, and the claim keepalive proves it
    still owns the devices. Either loss aborts before the next device write.
    """
    def authorize() -> None:
        burn.check_execution()
        if keepalive is not None:
            keepalive.authorize()

    return authorize


def _usbip_device_route_map(routes: list[dict]) -> dict[str, dict]:
    """Return the immutable physical route captured for each burn device."""
    mapped: dict[str, dict] = {}
    for route in routes or []:
        route_base = {
            "device_host": str(route.get("device_host") or "").strip(),
            "source_host": str(route.get("source_host") or "").strip(),
        }
        bindings = route.get("bindings") or []
        if bindings:
            for binding in bindings:
                device_id = str(binding.get("device_id") or "").strip()
                busid = str(binding.get("busid") or "").strip()
                if device_id and busid:
                    mapped[device_id] = {**route_base, **dict(binding)}
            continue
        for device_id, busid in zip(
            route.get("device_ids") or [], route.get("busids") or [],
        ):
            device_id = str(device_id or "").strip()
            busid = str(busid or "").strip()
            if device_id and busid:
                mapped[device_id] = {**route_base, "busid": busid}
    return mapped


def _sha256_of_source(source) -> str:
    """Hash the exact firmware bytes that are about to be transferred.

    ``source`` is either a seekable upload stream or a local file path. The
    stream is rewound before and after so the following SCP upload reads the
    same bytes.
    """
    if hasattr(source, "read"):
        with contextlib.suppress(Exception):
            source.seek(0)
        digest = sha256_stream(source)
        with contextlib.suppress(Exception):
            source.seek(0)
        return digest
    return sha256_file(source)


def _parse_remote_sha256(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if (
            len(parts) == 2
            and parts[0]
            and len(parts[0]) == 64
            and all(c in "0123456789abcdef" for c in parts[0])
        ):
            return parts[0]
    return ""


# 远端摘要读取的时间预算：固件镜像动辄数 GB，固定 120 秒会把“构建机磁盘
# 正忙”误报成传输失败（5 GB 冷缓存实测约 70 秒）。按体积缩放并保留小镜像
# 的下限；预算只影响等待上限，不改变校验语义。
_REMOTE_DIGEST_BASE_TIMEOUT_SECONDS = 120
_REMOTE_DIGEST_MIN_BYTES_PER_SECOND = 25 * 1024 * 1024
_REMOTE_DIGEST_SIZE_PROBE_TIMEOUT_SECONDS = 15


def _remote_digest_timeout_seconds(file_size: int | None) -> int:
    """Hash time budget for one firmware image on the test host."""
    try:
        size = int(file_size or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return _REMOTE_DIGEST_BASE_TIMEOUT_SECONDS
    return int(max(
        _REMOTE_DIGEST_BASE_TIMEOUT_SECONDS,
        size // _REMOTE_DIGEST_MIN_BYTES_PER_SECOND,
    ))


async def _remote_file_size(ssh, remote_path: str) -> int | None:
    """Best-effort remote size; only sizes the digest budget, never validates."""
    try:
        output = await asyncio.to_thread(
            runtime.ssh_manager.execute_command,
            ssh,
            f"stat -c %s {shlex.quote(remote_path)}",
            timeout=_REMOTE_DIGEST_SIZE_PROBE_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("remote firmware size probe failed", exc_info=True)
        return None
    if getattr(output, "timed_out", False) or output.code != 0:
        return None
    lines = (output.stdout or "").strip().splitlines()
    try:
        return int(lines[0].strip()) if lines else None
    except (TypeError, ValueError):
        return None


async def _remote_sha256(ssh, remote_path: str) -> str:
    """SHA-256 of a file on the test host.

    Transport failure raises ApiError; it is not a missing file or digest mismatch.
    """
    digest_timeout = _remote_digest_timeout_seconds(
        await _remote_file_size(ssh, remote_path)
    )
    output = await asyncio.to_thread(
        runtime.ssh_manager.execute_command,
        ssh,
        f"sha256sum {shlex.quote(remote_path)}",
        timeout=digest_timeout,
    )
    if getattr(output, "timed_out", False):
        raise ApiError.dependency_timeout(
            f"读取固件摘要超时（等待 {digest_timeout} 秒）：测试主机磁盘繁忙或镜像过大，可预热文件后重试",
            details={
                "path": remote_path,
                "timeout_seconds": digest_timeout,
            },
            next_actions=(
                {"action": "在测试主机上对镜像执行一次 sha256sum 预热页缓存后重试"},
            ),
        )
    text = f"{output.stderr or ''}\n{output.stdout or ''}"
    if output.code != 0 and "No such file" in text:
        raise ApiError.not_found(
            f"无法读取固件摘要，固件不存在或不可读: {remote_path}"
        )
    digest = _parse_remote_sha256(output.stdout if output.code == 0 else "")
    if output.code != 0 or not digest:
        logger.warning("remote firmware digest failed code=%s", output.code)
        raise ApiError.upstream_failure("读取固件摘要失败", service="ssh")
    return digest


async def _cached_remote_sha256(
    ssh, remote_path: str, cache: dict[str, str],
) -> str:
    """Hash the resolved remote image once per burn operation.

    The AOA firmware-compatibility check and the agent approval binding both
    need the digest of the exact bytes on the test host. Hashing a multi-GB
    image twice doubles the preflight window and the chance of a timeout, so
    the result is reused for the life of that one burn.
    """
    cached = cache.get(remote_path)
    if cached is None:
        cached = await _remote_sha256(ssh, remote_path)
        cache[remote_path] = cached
    return cached


# 每种拒绝原因对应不同的补救动作：过期/已用要重新签发，参数不匹配要按新
# 参数签发。合并成一句 403 会让操作者以为是设备或固件出了问题。
_APPROVAL_REFUSALS: dict[str, tuple[str, str]] = {
    "missing": (
        "缺少一次性审批令牌：请运行 gms-rt-approval-create --tool gms_rt_burn_firmware 签发后重试",
        "签发一次性审批令牌并随请求携带 approval_token",
    ),
    "used": (
        "审批令牌已被使用（一次性）：请重新运行 gms-rt-approval-create 签发新令牌后重试",
        "重新签发一次性审批令牌",
    ),
    "expired": (
        "审批令牌已过期（5 分钟 TTL）：请重新运行 gms-rt-approval-create 签发新令牌后重试",
        "重新签发一次性审批令牌后立即重试",
    ),
    "mismatch": (
        "审批令牌与本次烧录操作不匹配（设备/固件 SHA256/wipe_data/burn_mode 至少一项不同）：请按本次参数重新签发",
        "用本次烧录的设备、固件 SHA256、wipe_data、burn_mode 重新签发令牌",
    ),
    "unknown": (
        "审批令牌无效：当前账号名下没有该令牌，请重新运行 gms-rt-approval-create 签发",
        "重新运行 gms-rt-approval-create 签发一次性审批令牌",
    ),
}


def _approval_refusal_response(state: str):
    """403 naming why the approval token was refused, with the matching remedy."""
    message, action = _APPROVAL_REFUSALS.get(
        state, _APPROVAL_REFUSALS["unknown"]
    )
    return ApiError.forbidden(
        message,
        details={"reason": f"approval_{state or 'unknown'}"},
        next_actions=({"action": action},),
    ).to_response()


async def _agent_approval_preflight_failure(
    request: Request,
    devices: list[str],
    approval_token: str,
    burn_mode: str,
    wipe_data: bool,
    firmware_sha256: str,
):
    """Non-consuming approval validation before any remote write.

    消费时机不变（仍由 _consume_agent_burn_approval 在第一个破坏性动作
    前完成）；本预检只做工具 + 设备绑定 + TTL + 操作串（含固件 SHA256）
    的只读校验，让垃圾/过期/绑定不匹配的令牌在固件 SCP 上传或
    upgrade_tool 推送等任何远端写入之前就被 4xx 拒绝。
    """
    from features.auth import auth_service as _auth

    canonical_devices = ",".join(sorted(devices))
    agent_record = getattr(request.state, "agent_token_record", None)
    if agent_record is not None and not _auth.agent_acl_allows_all(
        agent_record,
        "devices",
        [str(dev).strip() for dev in devices if str(dev).strip()],
    ):
        return ApiError.forbidden(
            f"Agent token 不允许操作设备 {canonical_devices}"
        ).to_response()
    command = _auth.derive_burn_command(
        device=canonical_devices,
        firmware_sha256=firmware_sha256,
        wipe_data=wipe_data,
        burn_mode=burn_mode,
    )
    if not _auth.validate_approval_token(
        approval_token,
        tool="gms_rt_burn_firmware",
        device=canonical_devices,
        command=command,
    ):
        return _approval_refusal_response(
            _auth.approval_token_state(
                approval_token,
                tool="gms_rt_burn_firmware",
                device=canonical_devices,
                command=command,
            )
        )
    return None


def _firmware_upload_session_dir(client_id: str, upload_id: str) -> str:
    return chunk_uploads.upload_session_dir(_FIRMWARE_CHUNK_ROOT, client_id, upload_id)


async def _handle_firmware_chunk_upload(form, client_id: str):
    return await chunk_uploads.handle_chunk_upload(
        form,
        client_id,
        _FIRMWARE_CHUNK_ROOT,
        runtime.global_state,
        UPLOAD_PROGRESS_EXPIRATION,
    )


async def _reject_invalid_firmware(
    client_id: str,
    devices: list[str],
    firmware_name: str,
    validation: FirmwareValidationResult,
):
    if has_notification_target(runtime.global_state, client_id):
        with contextlib.suppress(Exception):
            await runtime.safe_websocket_send(client_id, {
                "type": "log_update",
                "log": validation.message,
                "log_type": "error",
            })
    if runtime.store_notification:
        runtime.store_notification(
            client_id,
            "Firmware validation failed",
            validation.message[:300],
            "error",
            "firmware",
            {"devices": devices, "firmware": firmware_name, "stage": "preflight"},
        )
    failure = validation.failure or "invalid"
    if failure == "timeout":
        return ApiError.dependency_timeout(validation.message).to_response()
    if failure == "unavailable":
        return ApiError.upstream_failure(
            validation.message, service="firmware",
        ).to_response()
    return ApiError.invalid_semantics(validation.message).to_response()


@router.get("/api/burn/upload-progress")
async def get_firmware_upload_progress(request: Request):
    """Query firmware upload progress."""
    client_id = runtime.get_client_id_from_request(request)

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
    """Burn authorization gate (ADR 0006).

    Two credential paths may authorize a firmware burn:

    - human session: a live admin elevation (cookie), exactly as before;
    - agent_service principal (Bearer Agent Service Token): allowed through
      the gate, but every later stage of the endpoint still consumes a
      one-shot approval token bound to tool+device+burn command. Without
      that approval the request never reaches the flasher.

    Anything else fails with 403 in authenticated deployments. Unauthenticated
    access is only possible when the deployment globally disabled auth (dev).
    """
    if not authentication_required():
        return None
    caller = get_authenticated_user(request)
    if caller is not None and caller.role == AGENT_ROLE:
        return caller
    return require_elevated_admin(request)


async def _handle_browser_firmware_upload(form, owner_id: str, action: str):
    # Use the common staging engine, but never let these upload-only
    # sessions flow into physical device burning.
    kind = str(form.get("ats_image_kind") or "firmware")
    if kind not in BROWSER_IMAGE_NAMES:
        return error_response("Invalid browser firmware image kind", 400)
    # Legacy complete firmware sessions retain their namespace. Partition uploads
    # must never be published using a different image kind than was staged.
    client_id = "ats-" + hashlib.sha256(owner_id.encode()).hexdigest()
    if kind != "firmware":
        client_id += "-" + kind
    if action == "stage":
        if (str(form.get("stage_only") or "") != "1"
                or form.get("finalize_upload") is not None
                or (form.get("chunk_index") is None and form.get("check_chunks") is None)):
            return error_response("Expected an upload-only firmware chunk", 400)
        if not str(form.get("file_name") or "").lower().endswith(".img"):
            return error_response("ATS requires a complete .img firmware image", 400)
        response, _ = await _handle_firmware_chunk_upload(form, client_id)
        return response if response is not None else error_response("Firmware staging did not complete", 409)
    if action != "publish":
        return error_response("Invalid browser firmware upload action", 400)
    staged, error = await run_owned_thread(
        chunk_uploads.load_staged_upload, _FIRMWARE_CHUNK_ROOT, client_id,
        str(form.get("upload_id") or ""),
    )
    if not staged:
        return error_response(error or "Firmware upload is not staged", 409)
    lock = chunk_uploads.acquire_burn_lock(staged)
    if not lock:
        return error_response("Firmware publication already in progress", 409)
    try:
        result = await run_owned_thread(publish_browser_firmware, staged, owner_id, kind)
        return success_response(data=result)
    except ValueError as exc:
        return error_response(str(exc), 409)
    except OSError:
        message = record_internal_error(logger, "发布固件", "Browser firmware publication failed")
        return ApiError.internal(message).to_response()
    finally:
        chunk_uploads.release_burn_lock(lock)


@router.post("/api/burn/firmware")
async def burn_firmware(
    request: Request,
    help: bool = Query(False),
    h: str | None = Query(
        None, deprecated=True,
        description="历史 shorthand，等价于 help；仅为兼容保留",
    ),
    _authorized=Depends(_require_elevated_admin_or_agent_approval),
):
    """Firmware burning - supports file upload."""
    # `h` 是历史 shorthand（?h=1）：真实生效并标记 deprecated，避免
    # "看起来支持但实际无效"的 API 参数。
    show_help = help or bool(h)
    resp = runtime.generate_help_or_continue(show_help, "POST", "/api/burn/firmware")
    if resp:
        return resp

    # Approval Token enforcement: agent principals
    # (Bearer token, role=agent_service) burn only with a valid one-shot
    # approval. The token is consumed ONCE per burn operation and binds the
    # canonical device list (one approval covers the whole multi-device
    # operation; per-device consumption always failed on the second device).
    # Human admin sessions are unaffected.
    caller = get_authenticated_user(request)
    agent_burn = caller is not None and caller.role == AGENT_ROLE
    approval_token = ""
    if agent_burn:
        # 令牌绝不进 URL：Controller/代理访问日志会留存 query。新 CLI 把
        # approval token 放在 X-GMS-Approval-Token 请求头；query 参数仅为
        # 旧版客户端兼容保留。
        approval_token = str(
            request.headers.get("x-gms-approval-token")
            or request.query_params.get("approval_token")
            or ""
        ).strip()
        if not approval_token:
            return error_response(
                "Agent 烧录需要一次性审批令牌：请让用户运行 "
                "gms-rt-approval-create --tool gms_rt_burn_firmware ... 并携带 approval_token 重试",
                status_code=403,
            )

    # Parse the request body before accepting ownership of its file handles.
    # A disconnected/incomplete multipart body must not start a burn.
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
            form, owner.resource_owner_id, str(form.get("ats_upload") or ""),
        ))

    # Accepted uploads and physical burn work must not release their staged
    # files, SSH connection or device ownership merely because the HTTP
    # waiter disappeared. The business workflow still owns all validation,
    # approval consumption and terminal cleanup.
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
async def burn_firmware_async(
    request: Request,
    _authorized=Depends(_require_elevated_admin_or_agent_approval),
):
    """Accept a firmware burn and return before the transfer/flash completes.

    The synchronous endpoint holds the HTTP connection for the whole copy and
    flash. A client that caps one tool call (60s) therefore could not use it,
    and the previous workaround kept a detached CLI process with its own
    task lifecycle beside the platform's. This endpoint registers the burn in
    the shared task registry first, then runs the same workflow in-process, so
    status, ownership, lease fencing and restart recovery are the platform's.

    Only inputs that outlive the request are accepted: a Worker/Controller
    ``firmware_path`` or a staged chunk upload (``finalize_upload``). A
    multipart ``firmware_file`` stream is closed when this response returns, so
    it stays on the synchronous endpoint and is rejected here.
    """
    caller = get_authenticated_user(request)
    agent_burn = caller is not None and caller.role == AGENT_ROLE
    approval_token = ""
    if agent_burn:
        approval_token = str(
            request.headers.get("x-gms-approval-token")
            or request.query_params.get("approval_token")
            or ""
        ).strip()
        if not approval_token:
            return error_response(
                "Agent 烧录需要一次性审批令牌：请让用户运行 "
                "gms-rt-approval-create --tool gms_rt_burn_firmware ... 并携带 approval_token 重试",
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
            "或先分块上传再以 finalize_upload 提交"
        ).to_response()
    finalize_upload = str(form.get("finalize_upload") or "").strip().lower() in {
        "1", "true", "yes"
    }
    firmware_path = str(form.get("firmware_path") or "").strip()
    if not finalize_upload and not firmware_path:
        return ApiError.malformed_request(
            "firmware_path or finalize_upload is required"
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
            firmware=firmware_path,
            erase_flash=erase_flash,
            operation_id=operation_id,
        )
        burn.start()
        await burn.start_heartbeat()
    except ApiError as api_error:
        return api_error.to_response()

    async def run_accepted_burn() -> None:
        # The workflow drains its own locks and staging; this endpoint owns the
        # record, because the reason a burn failed is only known from the
        # response the workflow returns.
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

    background = asyncio.create_task(run_accepted_burn())
    runtime.global_state.background_tasks.add(background)

    def _finish_burn_task(done: asyncio.Task) -> None:
        runtime.global_state.background_tasks.discard(done)
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                logger.error("Background firmware burn task failed: %s", type(exc).__name__, exc_info=exc)

    background.add_done_callback(_finish_burn_task)
    return success_response(
        data={
            "operation_id": operation_id,
            "status": burn.status or task_contract.REQUESTED,
            "devices": devices,
            "firmware": firmware_path,
        },
        message="Firmware burn accepted",
    )


@router.get("/api/burn/firmware/{operation_id}")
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
        # Another account's operation is indistinguishable from a missing one.
        return ApiError.not_found("Burn operation not found").to_response()
    return success_response(data=record)


async def _burn_firmware(
    request: Request,
    form,
    agent_burn: bool,
    approval_token: str,
    pending_burn: "task_contract.BurnTask | None" = None,
):
    client_id = ""
    merged_firmware = None
    burn_lock_path = None
    downloaded_firmware = None
    burn_succeeded = False
    aoa_recovery = None
    aoa_recovery_confirmed = False
    locked_devices: list[str] = []
    # Devices whose remote command exit was not observed keep their lock.
    retained_devices: set[str] = set()
    # Keeps the device claim alive for burns longer than the lock TTL.
    claim_keepalive = None
    usbip_flash_routes: list[dict] = []
    usbip_reconnect_after_finish = False
    # 分块上传/check 分支会在 devices 解析前提前 return；finally 的
    # resume/schedule 清理必须能安全遍历空表（分支差异导致
    # finally 引用未绑定变量 → UnboundLocalError 500）。
    devices: list[str] = []
    # 两条烧写链路（源端 / 本地 upgrade_tool）都写入同一个 results；初值
    # 让 finally 能在任一链路提前 return 时判定终态（无逐台结果 = 无设备
    # 确认烧写成功）。
    results: list[dict] = []
    # 设备锁属主（ADR 0010 resource owner 身份）与 client_id（websocket/
    # 暂存键）解耦：agent 令牌的 client_id 是合成 actor id，锁登记到它
    # 名下会让属主账号看到 occupied 且无法释放。finally 释放必须用同一
    # 身份（unlock_device 按 owner_id+source_id 双重比对）。
    lock_owner_id = ""
    # multipart 上传分支不产生本地 staging 文件，摘要必须基于测试
    # 主机上实际烧写的 remote_firmware 字节；显式初始化避免分支差异导致
    # NameError 500。
    local_firmware_path = None
    # 通知与异常通知都需要固件名；显式初始化替代脆弱的
    # `'firmware_name' in dir()` 探测（分支提前 return 时恒为空）。
    firmware_name = ""
    # 烧写是本平台唯一会重写设备存储的操作，作业记录（归属/状态/终态）
    # 由共享任务登记表持有；设备锁、逐台结果与审批消费仍由本流程负责。
    # 异步受理已提前登记该记录，此时直接接管，finally 才会闭合它。
    burn = pending_burn
    try:
        client_id = runtime.get_client_id_from_request(request)
        lock_owner_id = device_fencing_owner_id(request)

        finalize_upload = str(form.get("finalize_upload") or "").strip().lower() in {
            "1", "true", "yes"
        }
        if finalize_upload:
            upload_id = str(form.get("upload_id") or "").strip()
            merged_firmware, staged_error = chunk_uploads.load_staged_upload(
                _FIRMWARE_CHUNK_ROOT,
                client_id,
                upload_id,
            )
            if not merged_firmware:
                return error_response(staged_error or "Firmware upload is not staged", 409)
            burn_lock_path = chunk_uploads.acquire_burn_lock(merged_firmware)
            if not burn_lock_path:
                return error_response("Firmware burn is already being finalized", 409)
        elif form.get("chunk_index") is not None or form.get("check_chunks") is not None:
            chunk_response, merged_firmware = await _handle_firmware_chunk_upload(form, client_id)
            if chunk_response is not None:
                return chunk_response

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
        # The claim is renewed until the burn finishes; without this the lock
        # expires mid-flash and the device becomes claimable by another owner.
        claim_keepalive = _DeviceClaimKeepalive(lock_owner_id, locked_devices, source_id=claim_source_id)
        claim_keepalive.start()

        # Ownership is claimed and device work is now certain: register the burn
        # under the same resource owner as the device locks, so a restart can
        # tell an interrupted burn from "never started".
        if pending_burn is not None:
            # Accepting the request registered its record; the fence is
            # re-checked because acceptance alone authorizes no physical work.
            burn.check_execution()
        else:
            burn.start()
            await burn.start_heartbeat()

        firmware_file = form.get("firmware_file")
        firmware_path = form.get("firmware_path", "").strip()
        # 烧写传输：auto（默认）/ uf（本地 upgrade_tool）。旧的
        # fastboot/partition/transport-probe-force USB/IP 后端已随
        # 重构移除——USB/IP 设备统一走 source-side flashing：Windows 源端
        # 由 Source Agent + RKDevTool 执行，烧写前 Controller 将 USB
        # ownership 从 Worker 交还 Source 主机（见 docs/usbip/
        # firmware-flashing.md）。
        # See docs/architecture/adr/0005-usbip-firmware-ownership.md.
        burn_mode = str(form.get("burn_mode", "auto")).strip().lower() or "auto"
        if burn_mode not in {"auto", "uf"}:
            return ApiError.malformed_request(
                "Invalid burn_mode, expected 'auto' or 'uf'"
            ).to_response()
        # 精确绑定：wipe_data 进入审批绑定串；默认 true（与
        # CLI/API 文档语义一致）。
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
        if not os.path.exists(local_tool):
            # 本地工具缺失属部署依赖问题（503），不是编程错误。
            return ApiError.dependency_unavailable(
                f"upgrade_tool not found: {local_tool}"
            ).to_response()

        # Staged browser uploads are local files, so reject malformed Rockchip
        # update images before spending time on SCP or rebooting a device.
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
        aoa_recovery = prepare_recovery(request, form, lock_owner_id, devices, config,
                                        source_id=claim_source_id)
        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                # SSH 建连失败属远端基础设施故障（502）。
                return ApiError.upstream_failure(
                    "SSH connection failed", service="ssh"
                ).to_response()

            try:
                gms_suite_dir = get_default_suites_path(config)
                local_firmware_path = None
                if firmware_file:
                    firmware_name = os.path.basename(firmware_file.filename or "").strip()
                    if not firmware_name:
                        return ApiError.malformed_request(
                            "Invalid firmware filename"
                        ).to_response()

                    firmware_stream = firmware_file.file
                    try:
                        firmware_stream.seek(0, os.SEEK_END)
                        firmware_size = firmware_stream.tell()
                        firmware_stream.seek(0)
                    except Exception:
                        message = record_internal_error(logger, "检查固件大小", "Failed to inspect firmware size")
                        return ApiError.internal(message).to_response()

                    if firmware_size <= 0:
                        return ApiError.malformed_request(
                            "Uploaded firmware file is empty"
                        ).to_response()

                    remote_firmware = os.path.join(gms_suite_dir, firmware_name)
                    if agent_burn:
                        # SCP 前不消费地校验审批：垃圾令牌不得触发任何
                        # 远端写入。摘要取将要上传的确切本地字节。
                        preflight_sha = await run_owned_thread(
                            _sha256_of_source, firmware_stream
                        )
                        preflight_failure = await _agent_approval_preflight_failure(
                            request, devices, approval_token,
                            burn_mode, wipe_data, preflight_sha,
                        )
                        if preflight_failure is not None:
                            return preflight_failure
                    await _upload_firmware_to_test_host(ssh, client_id, firmware_stream, remote_firmware, firmware_name, firmware_size)
                else:
                    firmware_name = (
                        merged_firmware["name"]
                        if merged_firmware
                        else os.path.basename(firmware_path.rstrip("/"))
                    )
                    remote_firmware = os.path.join(gms_suite_dir, firmware_name)

                    if firmware_path.startswith("/") or firmware_path.startswith("./"):
                        if await run_owned_thread(_remote_file_exists, ssh, firmware_path):
                            remote_firmware = firmware_path
                        elif os.path.exists(firmware_path):
                            local_firmware_path = firmware_path
                        else:
                            return ApiError.not_found(
                                f"Firmware not found: {firmware_path}"
                            ).to_response()
                    elif os.path.exists(firmware_path):
                        local_firmware_path = firmware_path
                    else:
                        remote_candidate = os.path.join(gms_suite_dir, firmware_path)
                        if await run_owned_thread(_remote_file_exists, ssh, remote_candidate):
                            remote_firmware = remote_candidate
                        else:
                            return ApiError.not_found(
                                f"Firmware not found: {firmware_path}"
                            ).to_response()

                    if local_firmware_path:
                        file_size = os.path.getsize(local_firmware_path)
                        if file_size <= 0:
                            return ApiError.malformed_request(
                                "Firmware file is empty"
                            ).to_response()
                        if not merged_firmware:
                            local_validation = await run_owned_thread(
                                validate_local_update_image,
                                local_tool,
                                local_firmware_path,
                            )
                            if not local_validation.valid:
                                return await _reject_invalid_firmware(
                                    client_id,
                                    devices,
                                    firmware_name,
                                    local_validation,
                                )
                        if agent_burn:
                            # 同 multipart 分支：SCP 上传前做不消费的审批
                            # 预检（摘要取本地文件的真实字节）。
                            preflight_sha = await run_owned_thread(
                                _sha256_of_source, local_firmware_path
                            )
                            preflight_failure = (
                                await _agent_approval_preflight_failure(
                                    request, devices, approval_token,
                                    burn_mode, wipe_data, preflight_sha,
                                )
                            )
                            if preflight_failure is not None:
                                return preflight_failure
                        await _upload_firmware_to_test_host(
                            ssh,
                            client_id,
                            local_firmware_path,
                            remote_firmware,
                            firmware_name,
                            file_size,
                            upload_id=merged_firmware.get("upload_id", "") if merged_firmware else "",
                        )

                # ---- Agent approval consumption (operation 级一次性消费 +
                # 精确绑定)
                # Placed AFTER the firmware source is fully resolved and
                # validated: the approval is bound server-side to the whole
                # operation (canonical device list + SHA256 of the exact
                # firmware bytes + wipe_data + burn_mode) and consumed
                # exactly once. An approval minted for firmware A is
                # rejected for firmware B; reuse fails on used_at.
                # 同一次烧写里 AOA 固件兼容性与审批绑定需要同一份远端摘要；
                # 5 GB 镜像每次哈希要几十秒，重复计算会把预检窗口翻倍。
                # 缓存只活在本函数调用内：同一路径在一次烧写中不会被重写。
                remote_digest_cache: dict[str, str] = {}

                if aoa_recovery and aoa_recovery["snapshot"].get("firmware_compatibility"):
                    from foundation.aoa_recovery_policy import require_firmware_digest

                    actual_digest = await _cached_remote_sha256(
                        ssh, remote_firmware, remote_digest_cache
                    )
                    try:
                        require_firmware_digest(aoa_recovery["snapshot"]["firmware_compatibility"], actual_digest)
                    except ValueError as exc:
                        raise ApiError.conflict(str(exc)) from exc

                if agent_burn:

                    from features.auth import auth_service as _auth

                    burn_mode_for_approval = burn_mode
                    # 审批必须绑定"将要烧写的确切字节"。该字节位于
                    # 测试主机的 remote_firmware（multipart / 本地路径 /
                    # 远端路径最终都归一到这里），不能再用本机
                    # os.path.exists/open 读 Controller 文件系统的同名
                    # 路径——同名路径不代表同一主机的同一文件。改为在
                    # 测试主机上执行 sha256sum 取真实摘要。
                    # See docs/architecture/adr/0005-usbip-firmware-ownership.md.
                    _remote_digest = await _cached_remote_sha256(
                        ssh, remote_firmware, remote_digest_cache
                    )
                    firmware_sha256 = _remote_digest
                    _canonical_devices = ",".join(sorted(devices))
                    # Agent token device ACL + 不消费的审批复检：远端路径
                    # 分支此前未做过任何校验；multipart/本地分支在此用
                    # 权威远端摘要再拦一次（上传损坏/换包在推送
                    # upgrade_tool 之前暴露）。消费时机不变。
                    _preflight_failure = await _agent_approval_preflight_failure(
                        request, devices, approval_token,
                        burn_mode_for_approval, wipe_data, firmware_sha256,
                    )
                    if _preflight_failure is not None:
                        return _preflight_failure
                    _wipe = wipe_data
                    # 审批消费时机：一次性 token 在全部
                    # deterministic preflight 通过、即将执行第一个破坏性
                    # 动作时才消费——否则"设备不在 fastboot/路由不匹配/
                    # 校验失败"等无损失败会把用户刚批准的 5 分钟 token 白白
                    # 烧掉。两个分支（USB/IP ownership 交还 / 本地 fastboot
                    # 重启）各自在破坏点前调用本闭包，恰好消费一次。
                    _approval_consumed = False

                    def _consume_agent_burn_approval():
                        nonlocal _approval_consumed
                        if _approval_consumed:
                            return None
                        _approval_consumed = True
                        if not _auth.consume_approval_token(
                            approval_token,
                            tool="gms_rt_burn_firmware",
                            device=_canonical_devices,
                            command=_auth.derive_burn_command(
                                device=_canonical_devices,
                                firmware_sha256=firmware_sha256,
                                wipe_data=_wipe,
                                burn_mode=burn_mode_for_approval,
                            ),
                        ):
                            return _approval_refusal_response(
                                _auth.approval_token_state(
                                    approval_token,
                                    tool="gms_rt_burn_firmware",
                                    device=_canonical_devices,
                                    command=_auth.derive_burn_command(
                                        device=_canonical_devices,
                                        firmware_sha256=firmware_sha256,
                                        wipe_data=_wipe,
                                        burn_mode=burn_mode_for_approval,
                                    ),
                                )
                            )
                        return None

                # Upload upgrade_tool only after the firmware source has been
                # validated. Missing paths must not reboot devices into loader.
                logger.info("[Firmware Burn] Uploading upgrade_tool...")
                # Use a private path so the platform does not overwrite a
                # potentially newer operator-managed upgrade_tool.
                remote_tool = os.path.join(gms_suite_dir, ".gms_upgrade_tool")

                # 裸 scp put 无超时曾可永挂请求；统一走带单调时钟 deadline
                # 的传输 helper（超时 504 并关闭 SSH transport 中止线程）。
                await _scp_put_with_deadline(ssh, local_tool, remote_tool)

                # Validate the exact remote bytes that will be burned. This
                # catches both invalid loader packages and transport damage.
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

                # ---- USB/IP 设备的完整固件烧写由设备物理源端执行：
                # Windows Source 主机由 Source Agent + RKDevTool 烧写
                # （run_source_flash）；烧写前 Controller 先将 USB ownership
                # 从 Worker 交还 Source 主机。USB/IP 链路上的 Rockchip
                # 多次重枚举（ADB→Loader→MaskROM）无法维持会话，历次
                # Worker/Ubuntu 端方案（fastboot 分区/DI 同会话/uf+watcher）
                # 实测均不可靠，已全部移除；Linux Source 完整烧写 backend
                # 尚未实现，探测失败一律 fail closed（见下方 source_os 分流）。
                # See docs/architecture/adr/0005-usbip-firmware-ownership.md.
                if usbip_flash_routes:
                    routed_set = {
                        str(dev or "").strip()
                        for route in usbip_flash_routes
                        for dev in route.get("device_ids") or []
                        if str(dev or "").strip()
                    }
                    if routed_set != set(devices):
                        return error_response(
                            "USB/IP固件路由与所选设备不一致，请刷新设备列表后重试",
                            status_code=409,
                        )

                    route_map = _usbip_device_route_map(usbip_flash_routes)

                    # ---- source_os 分流：route 必须显式
                    # 携带来源 OS；Linux source 拒绝进入 Windows backend，
                    # 探测失败同样 fail closed，绝不默默走 Windows。
                    linux_source_hosts = sorted({
                        str(route.get("device_host") or "").strip()
                        for route in usbip_flash_routes
                        if route.get("source_os") == "linux"
                    })
                    unknown_source_hosts = sorted({
                        str(route.get("device_host") or "").strip()
                        for route in usbip_flash_routes
                        if not str(route.get("source_os") or "").strip()
                    })
                    if linux_source_hosts or unknown_source_hosts:
                        if linux_source_hosts:
                            detail = (
                                "Ubuntu/Linux 来源主机: "
                                + ", ".join(linux_source_hosts)
                                + "。Linux Source 完整固件烧写 backend 尚未实现。"
                            )
                        else:
                            detail = (
                                "无法确认来源主机操作系统: "
                                + ", ".join(unknown_source_hosts)
                                + "。请在设备管理页重新连接 USB 设备以完成探测。"
                            )
                        runtime.store_notification(
                            client_id,
                            "Source-side firmware burn rejected",
                            detail[:300],
                            "error",
                            "firmware",
                            {"devices": devices, "firmware": firmware_name},
                        )
                        return error_response(
                            "完整固件烧写仅支持 Windows 来源的 USB/IP 设备。"
                            + detail,
                            status_code=409,
                        )

                    async def _source_log(message: str) -> None:
                        if has_notification_target(runtime.global_state, client_id):
                            with contextlib.suppress(Exception):
                                await runtime.safe_websocket_send(client_id, {
                                    "type": "log_update",
                                    "log": message,
                                    "log_type": "info",
                                })

                    await _source_log(
                        "Starting source-side firmware burn "
                        "(Windows Source Agent + RKDevTool)..."
                    )

                    # remote_firmware 在测试主机上。Source Agent 的 SFTP put
                    # 只接受 Controller 本地文件；同名路径不能拿去上传。
                    controller_firmware, downloaded_firmware = (
                        await _controller_firmware_for_source_flash(
                            ssh, remote_firmware, local_firmware_path,
                        )
                    )
                    if agent_burn:
                        source_digest = await run_owned_thread(
                            _sha256_of_source, controller_firmware,
                        )
                        if source_digest != firmware_sha256:
                            raise ApiError.conflict("源端待烧写固件与已审批的固件摘要不一致")
                    # ---- ownership handoff：烧写前显式
                    # 释放设备——暂停通用重连 watchdog + target 侧 vhci
                    # detach + fail-closed 复核，保证源主机物理持有设备。
                    # 这是第一个破坏性动作：审批 token 在此消费。
                    # See docs/architecture/adr/0005-usbip-firmware-ownership.md.
                    _approval_failure = (
                        _consume_agent_burn_approval() if agent_burn else None
                    )
                    if _approval_failure is not None:
                        return _approval_failure
                    # The executor-owned transition must commit before the
                    # first destructive ownership handoff.
                    burn.mark(task_contract.FLASHING)
                    usbip_reconnect_after_finish = True
                    released, release_error = await _release_usbip_devices_to_source(
                        ssh, usbip_flash_routes,
                    )
                    if not released:
                        return error_response(
                            f"USB/IP 所有权交还源主机失败: {release_error}",
                            status_code=409,
                        )
                    await _source_log(
                        "USB/IP device released to source host; "
                        "waiting for Source Agent..."
                    )
                    async def _run_source_device(device: str):
                        route = route_map.get(device) or {}
                        device_host = str(route.get("device_host") or "").strip()
                        if not device_host:
                            raise SourceFlashError(
                                f"设备 {device} 缺少 Windows 源主机路由",
                                status_code=409, stage="DISPATCH",
                            )
                        _authorize_step(burn, claim_keepalive)()
                        lock_status = device_lock_manager.get_lock_status(device) or {}
                        claim_gen = lock_status.get("generation")
                        return await run_source_flash(
                            device=device,
                            device_host=device_host,
                            firmware_path=controller_firmware,
                            authorize=_authorize_step(burn, claim_keepalive),
                            on_log=_source_log,
                            keepalive=lambda: chunk_uploads.refresh_burn_lock(
                                burn_lock_path
                            ),
                            claim_id=str(lock_status.get("lease_id") or ""),
                            claim_generation=claim_gen,
                            task_id=burn.execution_id,
                            task_generation=burn.task_generation,
                            source_id=claim_source_id,
                        )

                    # Dispatch independent physical source hosts concurrently;
                    # each Source Agent still serializes tasks for its own GUI.
                    outcomes = await asyncio.gather(
                        *(_run_source_device(device) for device in devices),
                        return_exceptions=True,
                    )

                    failures = []
                    for device, outcome in zip(devices, outcomes):
                        if isinstance(outcome, BaseException):
                            failures.append((device, outcome))
                            retain_lock = bool(getattr(outcome, "retain_device_lock", False))
                            if retain_lock:
                                retained_devices.add(device)
                            exec_id = str(getattr(outcome, "execution_id", "") or "")
                            exec_conf = str(getattr(outcome, "remote_confirmation", "") or "")
                            results.append({
                                "device": device, "success": False,
                                "stage": getattr(outcome, "stage", "DISPATCH"),
                                "error": str(outcome),
                                "retain_lock": retain_lock,
                                **({"execution_id": exec_id} if exec_id else {}),
                                **({"remote_confirmation": exec_conf} if exec_conf else {}),
                            })
                            continue
                        if getattr(outcome, "remote_confirmation", "") == "unconfirmed":
                            retained_devices.add(device)
                        results.append({
                            "device": outcome.device,
                            "success": outcome.success,
                            "stage": outcome.stage,
                            "status": outcome.status,
                            "elapsed_seconds": round(outcome.elapsed_seconds, 1),
                            **({"execution_id": outcome.execution_id} if outcome.execution_id else {}),
                            **({"remote_confirmation": outcome.remote_confirmation} if outcome.remote_confirmation else {}),
                        })
                        if not outcome.success:
                            failures.append((device, SourceFlashError(
                                outcome.error or outcome.status or "烧写失败",
                                status_code=502, stage=outcome.stage,
                            )))
                    if failures:
                        first_device, first_error = failures[0]
                        detail = f"设备 {first_device}: {first_error}"
                        runtime.store_notification(
                            client_id, "Source-side firmware burn failed",
                            detail[:300], "error", "firmware",
                            {"devices": devices, "firmware": firmware_name,
                             "results": results},
                        )
                        return error_response(
                            f"源端烧写失败（{getattr(first_error, 'stage', 'FLASHING')}）: {detail}",
                            status_code=getattr(first_error, "status_code", 502),
                        )

                    runtime.store_notification(
                        client_id,
                        "Source-side firmware burn complete",
                        f"Devices: {', '.join(devices)}",
                        "success",
                        "firmware",
                        {
                            "devices": devices,
                            "firmware": firmware_name,
                            "backend": "source-agent",
                        },
                    )
                    if has_notification_target(runtime.global_state, client_id):
                        with contextlib.suppress(Exception):
                            await runtime.safe_websocket_send(client_id, {
                                "type": "firmware_burn_complete",
                                "devices": devices,
                                "success": True,
                                "backend": "source-agent",
                            })
                    burn_succeeded = True
                    # 成功后按原物理路由重新导出 USB/IP。
                    return success_response(
                        data={
                            "results": results,
                            "execution_mode": "parallel-by-source-host",
                        },
                        message="Source-side firmware burn completed successfully",
                    )

                # ---- 以下为 Ubuntu 本地 USB 设备（非 USB/IP）的传统链路 ----
                # Rockchip update.img is written by upgrade_tool in Loader
                # mode. A device selected in Fastboot first returns to Android
                # so the established `adb reboot loader` path remains valid.
                # fastboot reboot 是本链路第一个破坏性动作：审批 token
                # 在此消费（此前所有 preflight 均已通过）。
                _approval_failure = (
                    _consume_agent_burn_approval() if agent_burn else None
                )
                if _approval_failure is not None:
                    return _approval_failure
                burn.mark(task_contract.FLASHING)
                fastboot_devices = [
                    device
                    for device, protocol in protocols.items()
                    if protocol == "fastboot"
                ]
                unconfirmed_reboots = []
                for device in fastboot_devices:
                    burn.check_execution()
                    lock_status = device_lock_manager.get_lock_status(device) or {}
                    claim_gen = lock_status.get("generation")
                    execution = begin_remote_execution(
                        "firmware_fastboot_reboot",
                        claim_id=str(lock_status.get("lease_id") or ""),
                        claim_generation=claim_gen,
                        task_id=burn.execution_id,
                        task_generation=burn.task_generation,
                        source_id=claim_source_id,
                    )
                    cmd = f"fastboot -s {shlex.quote(device)} reboot"
                    reboot = await run_owned_thread(
                        runtime.ssh_manager.execute_command,
                        ssh,
                        cmd,
                        timeout=15,
                    )
                    execution = observe_remote_execution(execution, reboot)
                    if remote_work_unconfirmed(reboot):
                        retained_devices.add(device)
                        unconfirmed_reboots.append({
                            "device": device,
                            **public_remote_execution(execution),
                        })
                if retained_devices:
                    return error_response(
                        "未观察到 fastboot reboot 退出，设备锁保留到租约到期: "
                        + ", ".join(sorted(retained_devices)),
                        status_code=504,
                        remote_executions=unconfirmed_reboots,
                    )

                if fastboot_devices:
                    adb_ready, observed = await _wait_for_adb_devices(
                        ssh,
                        fastboot_devices,
                    )
                    if not adb_ready:
                        return error_response(
                            "Fastboot 设备重启后未恢复 ADB，无法自动进入 Loader；"
                            "请确认系统可正常启动，或手动进入 Loader/MaskROM 后重试。"
                            f" 设备: {', '.join(fastboot_devices)}；"
                            f"当前 ADB: {', '.join(observed) or '无'}",
                            status_code=409,
                        )

                # ``upgrade_tool uf`` cannot select a serial.  Run a verified
                # per-device batch so a multi-device request never reports
                # success for a board that was not actually flashed.
                if len(devices) > 1 and has_notification_target(runtime.global_state, client_id):
                    with contextlib.suppress(Exception):
                        await runtime.safe_websocket_send(client_id, {
                            "type": "log_update",
                            "log": "多设备固件任务将按设备安全执行并逐台校验（upgrade_tool 不支持并发选择）",
                            "log_type": "info",
                        })
                validate_local_firmware_recovery(aoa_recovery)
                _authorize_step(burn, claim_keepalive)()
                results, batch_error = await _run_local_firmware_batch(
                    ssh=ssh,
                    devices=devices,
                    protocols=protocols,
                    suite_dir=gms_suite_dir,
                    remote_tool=remote_tool,
                    remote_firmware=remote_firmware,
                    client_id=client_id,
                    authorize=_authorize_step(burn, claim_keepalive),
                    task_id=burn.execution_id,
                    task_generation=burn.task_generation,
                    erase_flash=erase_flash,
                )
                retained_devices.update(
                    str(item.get("device"))
                    for item in results
                    if item.get("retain_lock") and item.get("device")
                )
                if batch_error is None:
                    burn_succeeded = True
                    if aoa_recovery:
                        recovery = await recover_after_burn(aoa_recovery, client_id, results)
                        aoa_recovery_confirmed = recovery["success"] is True
                        if not aoa_recovery_confirmed:
                            return ApiError.upstream_failure(
                                recovery["error"], service="aoa",
                                details={"flash_success": True, "results": results},
                                next_actions=["检查设备当前页面，在 AOA 工作台单独调试；无需重新烧写固件"],
                            ).to_response()
                    if has_notification_target(runtime.global_state, client_id):
                        with contextlib.suppress(Exception):
                            await runtime.safe_websocket_send(client_id, {
                                "type": "firmware_progress", "percentage": 100,
                            })
                            await runtime.safe_websocket_send(client_id, {
                                "type": "log_update",
                                "log": "固件烧写、AOA 回放及 ADB 验证完成" if aoa_recovery else "Firmware burn complete!",
                                "log_type": "success",
                            })
                            await runtime.safe_websocket_send(client_id, {
                                "type": "firmware_burn_complete",
                                "devices": devices, "success": True,
                                "results": results,
                            })
                    runtime.store_notification(
                        client_id, "Firmware burn complete",
                        f"Devices: {', '.join(devices)}", "success", "firmware",
                        {"devices": devices, "firmware": firmware_name,
                         "results": results, "backend": "local-upgrade-tool"},
                    )
                    burn_succeeded = True
                    return success_response(
                        data={
                            "results": results,
                            "execution_mode": "serial-per-device",
                        },
                        message="Firmware burn completed successfully",
                    )

                detail = batch_error or "Firmware burn failed"
                if has_notification_target(runtime.global_state, client_id):
                    with contextlib.suppress(Exception):
                        await runtime.safe_websocket_send(client_id, {
                            "type": "log_update", "log": detail,
                            "log_type": "error",
                        })
                        await runtime.safe_websocket_send(client_id, {
                            "type": "firmware_burn_complete",
                            "devices": devices, "success": False,
                            "results": results,
                        })
                runtime.store_notification(
                    client_id, "Firmware burn failed", detail[:300], "error",
                    "firmware", {"devices": devices, "firmware": firmware_name,
                                 "results": results},
                )
                # upgrade_tool over SSH 执行失败属设备/基础设施侧故障，按错误码表映射 502；422 保留给前置校验。
                return ApiError.upstream_failure(
                    f"Firmware burn failed: {detail}", service="upgrade_tool",
                ).to_response()

            except ApiError as api_error:
                # 语义化基础设施错误（如 Worker 探测失败 502）按全局
                # 错误码表返回信封，不落回通用 500。
                return api_error.to_response()
            except Exception:
                message = record_internal_error(logger, "烧写固件", "Firmware burn error")
                runtime.store_notification(client_id, "Firmware burn error", message[:300], "error", "firmware", {"devices": devices, "firmware": firmware_name})
                return ApiError.internal(message).to_response()
    except ApiError as api_error:
        return api_error.to_response()
    except HTTPException:
        # Authentication/owner rejection is a client error, not an internal failure.
        raise
    except Exception:
        message = record_internal_error(logger, "烧写固件", "Error in burn_firmware")
        return ApiError.internal(message).to_response()
    finally:
        # ownership handoff 在 release 阶段暂停了通用重连
        # watchdog（2h TTL，按 host + device_ids 双键记录，见
        # release_usbip_devices_to_source）。烧写结束（成功/失败/异常）必须
        # 对称恢复：只 resume device_id 会留下 host 级 pause，
        # schedule_usbip_reconnect 会因 host pause 拒绝调度，设备最长
        # 2 小时无法自动回到平台管理。
        # See docs/architecture/adr/0005-usbip-firmware-ownership.md.
        _resume_hosts = sorted({
            str(route.get("device_host") or "").strip()
            for route in usbip_flash_routes
            if str(route.get("device_host") or "").strip()
        })
        # Preserve the existing cleanup order; a failed reconnect or staged
        # upload cleanup must not skip recovery/ownership release.
        # Stop renewing before any claim release so a late heartbeat cannot
        # resurrect a claim this cleanup is about to drop.
        if claim_keepalive is not None:
            await claim_keepalive.stop()
        cleanup = TaskResourceScope("firmware-burn")
        if retained_devices:
            logger.warning(
                "Firmware burn keeping device locks; remote exit was not confirmed: %s",
                ", ".join(sorted(retained_devices)),
            )
        # Record the burn's own outcome before releasing anything: a cleanup
        # failure is an infrastructure fact about locks and staging, not a
        # statement that the flash did not happen. An accepted burn is closed
        # by its accepting endpoint, which also holds the failing response the
        # record must explain; here only its verdict is handed over.
        if burn is not None:
            # Physical flash success permits staged-file cleanup, but a
            # requested recovery that failed is not a successful full workflow.
            workflow_succeeded = (
                burn_succeeded
                and all(row.get("success") for row in results)
                and (not aoa_recovery or aoa_recovery_confirmed)
            )
            burn.note_outcome(results, succeeded=workflow_succeeded)
            if pending_burn is None:
                await burn.stop_heartbeat()
                burn.close(results, succeeded=workflow_succeeded)
        # An incomplete recovery is not permission to drop its USB fence.
        # Keep the complete group even if the request is cancelled during AOA.
        retain_recovery = bool(aoa_recovery and (
            retained_devices or (burn_succeeded and not aoa_recovery_confirmed)
        ))
        if retain_recovery:
            retained_devices.update(locked_devices)
            try:
                isolated = device_lock_manager.registry.isolate_recorded_group(
                    [(token["device_id"], token["lease_id"], int(token["generation"]))
                     for token in aoa_recovery["lease_tokens"]],
                    reason="Firmware/AOA remote exit or device recovery not confirmed",
                )
                if not isolated:
                    logger.warning("Firmware/AOA group isolation requires reconciliation; retaining leases")
            except Exception:
                logger.exception("Firmware/AOA group isolation failed; retaining leases")
        releasable_devices = [device for device in locked_devices if device not in retained_devices]
        if locked_devices and lock_owner_id:
            if releasable_devices and claim_keepalive is not None:
                cleanup.defer_async(
                    "device locks", partial(runtime.release_firmware_devices, lock_owner_id, releasable_devices,
                                            source_id=claim_keepalive.source_id, anchors=claim_keepalive.anchors),
                )
            if not retain_recovery:
                cleanup.defer("local recovery", partial(release_local_firmware_recovery, aoa_recovery))
        if burn_succeeded and merged_firmware:
            cleanup.defer("staged upload", partial(chunk_uploads.remove_staged_upload, merged_firmware))
        cleanup.defer("burn lock", partial(chunk_uploads.release_burn_lock, burn_lock_path))
        if merged_firmware and client_id:
            cleanup.defer("upload progress", partial(
                chunk_uploads.clear_upload_progress, runtime.global_state,
                client_id, merged_firmware.get("upload_id", ""),
            ))
        if downloaded_firmware:
            cleanup.defer("downloaded firmware", partial(os.remove, downloaded_firmware))
        if usbip_reconnect_after_finish:
            for device in reversed(devices):
                cleanup.defer("schedule reconnect", partial(_schedule_usbip_mode_reconnect, device, "adb"))
        for device in reversed(devices):
            cleanup.defer("resume device", partial(_resume_usbip_reconnect, device_id=str(device or "").strip()))
        for host in reversed(_resume_hosts):
            cleanup.defer("resume host", partial(_resume_usbip_reconnect, device_host=host))
        failures = await cleanup.release_async()
        fatal_error = None
        for step, error in failures:
            logger.warning("Firmware cleanup failed (%s): %s", step, type(error).__name__)
            # Preserve the prior fatal/nonfatal policy, but only raise after
            # every independent cleanup has been attempted.
            if fatal_error is None and (
                not isinstance(error, Exception)
                or step in {"staged upload", "burn lock", "upload progress", "schedule reconnect"}
                or (step == "downloaded firmware" and not isinstance(error, OSError))
            ):
                fatal_error = error
        if fatal_error is not None:
            raise fatal_error
