"""Shared digest, approval-preflight, and validation helpers for firmware burns.

Extracted from ``firmware_api.py`` so HTTP route handlers and burn orchestration
stay focused and cleanly separated from remote-hash, approval-refusal, and
preflight-rejection mechanics.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shlex

from fastapi import Request

from foundation.net.websocket_registry import has_notification_target
from foundation.storage.files import sha256_file, sha256_stream
from foundation.web.error_model import ApiError

from . import runtime
from .firmware_validation import FirmwareValidationResult


logger = logging.getLogger(__name__)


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
