from __future__ import annotations

import asyncio
import logging
import re
import shlex

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from features.auth import require_permission_when_auth_required
from foundation.adb_binary import adb_binary
from foundation.error_model import ApiError, record_internal_error
from foundation.novnc import novnc_url
from foundation.security import sanitize_device_ids

from . import runtime
from .models import DeviceActionRequest
from .support import (
    device_claim_conflict_response,
    device_fencing_owner_id,
    device_mutation_guard,
    ssh_connection_failed_response,
)
from .utils import DeviceUtils


logger = logging.getLogger(__name__)
router = APIRouter()

_SCRCPY_START_POLL_INTERVAL = 0.5
_SCRCPY_START_POLL_ATTEMPTS = 40
_SCRCPY_READY_SAMPLES = 3
_SCRCPY_CRASH_MARKERS = ("segmentation fault", "sigsegv", "fatal signal")
# 设备端 server 与 Android 版本不兼容时的日志指纹（主机端随后段错误退出）。
_SCRCPY_SERVER_INCOMPATIBLE_MARKERS = ("nosuchmethodexception", "surfacecontrol.createdisplay")
# 部署布局：<software_root>/scrcpy-linux-x86_64-v<version>/scrcpy。
_DEPLOYED_SOFTWARE_ROOT = "Software"
_DEPLOYED_SCRCPY_GLOB = "scrcpy-linux-x86_64-v*"
_ABSOLUTE_PATH_RE = re.compile(r"\A/[A-Za-z0-9._/@+-]+\Z")


async def _deployed_scrcpy_binary(ssh, ubuntu_user: str) -> str:
    """Return the newest scrcpy from the deployment software root, if present.

    ``install.sh`` writes ``scrcpy_path`` for a fresh installation, but an
    upgraded deployment can keep an empty key and silently fall back to an
    obsolete distro package. The deployed tree is the authoritative host
    install, so prefer it over whatever ``scrcpy`` PATH resolves to.
    """
    software_root = f"/home/{ubuntu_user}/{_DEPLOYED_SOFTWARE_ROOT}"
    command = (
        f"ls -d {shlex.quote(software_root)}/{_DEPLOYED_SCRCPY_GLOB}/scrcpy "
        "2>/dev/null | sort -V | tail -n 1"
    )
    result = await asyncio.to_thread(
        runtime.ssh_manager.execute_command, ssh, command, timeout=5,
    )
    candidate = (result.stdout or "").strip().splitlines()
    if not result.ok or not candidate:
        return ""
    path = candidate[0].strip()
    return path if _ABSOLUTE_PATH_RE.match(path) else ""


async def _ensure_deployed_scrcpy_binary(ssh, ubuntu_user: str) -> str:
    """Download the pinned host binary on the first screen request only."""
    from foundation.scrcpy_runtime import (
        SCRCPY_ARCHIVE,
        SCRCPY_DIR,
        SCRCPY_MAX_ARCHIVE_BYTES,
        SCRCPY_SHA256,
        SCRCPY_URL,
    )

    software_root = f"/home/{ubuntu_user}/{_DEPLOYED_SOFTWARE_ROOT}"
    archive_root = f"/home/{ubuntu_user}/.cache/gms-worker/tools"
    install_dir = f"{software_root}/{SCRCPY_DIR}"
    target = f"{install_dir}/scrcpy"
    command = (
        "set -eu; "
        f"software_root={shlex.quote(software_root)}; "
        f"archive_root={shlex.quote(archive_root)}; "
        f"archive={shlex.quote(archive_root + '/' + SCRCPY_ARCHIVE)}; "
        f"install_dir={shlex.quote(install_dir)}; "
        f"scrcpy_dir={shlex.quote(SCRCPY_DIR)}; "
        f"target={shlex.quote(target)}; "
        "mkdir -p \"$software_root\" \"$archive_root\"; "
        "exec 9>\"$archive.lock\"; flock 9; "
        "if [ ! -x \"$target\" ]; then "
        "tmp=\"\"; stage=\"\"; "
        "trap '[ -z \"$tmp\" ] || rm -f \"$tmp\"; [ -z \"$stage\" ] || rm -rf \"$stage\"' EXIT; "
        f"if [ ! -f \"$archive\" ] || ! printf '%s  %s\\n' {shlex.quote(SCRCPY_SHA256)} \"$archive\" | sha256sum -c - >/dev/null 2>&1; then "
        "tmp=$(mktemp \"$archive.tmp.XXXXXX\"); "
        f"curl -fL --retry 2 --connect-timeout 15 --max-filesize {int(SCRCPY_MAX_ARCHIVE_BYTES)} -o \"$tmp\" {shlex.quote(SCRCPY_URL)}; "
        f"printf '%s  %s\\n' {shlex.quote(SCRCPY_SHA256)} \"$tmp\" | sha256sum -c -; "
        "mv -f \"$tmp\" \"$archive\"; "
        "tmp=\"\"; "
        "fi; "
        "stage=$(mktemp -d \"$software_root/.scrcpy-stage.XXXXXX\"); "
        "tar -xzf \"$archive\" -C \"$stage\"; "
        "test -x \"$stage/$scrcpy_dir/scrcpy\"; "
        "rm -rf \"$install_dir\"; "
        "mv \"$stage/$scrcpy_dir\" \"$install_dir\"; "
        "rmdir \"$stage\" 2>/dev/null || true; "
        "stage=\"\"; "
        "fi; "
        "test -x \"$target\"; printf '%s\\n' \"$target\""
    )
    result = await asyncio.to_thread(
        runtime.ssh_manager.execute_command, ssh, command, timeout=180,
    )
    path = (result.stdout or "").strip().splitlines()
    if not result.ok or not path or path[-1] != target:
        raise ApiError.not_found(
            "首次使用 scrcpy 下载/校验/安装失败；请检查 Worker 网络及 GitHub Release 可达性"
        )
    return path[-1]


async def _resolve_scrcpy_binary(ssh, config: dict, ubuntu_user: str) -> str:
    """Return the scrcpy executable to launch on the test host."""
    configured = str(config.get("scrcpy_path") or "").strip()
    if configured:
        path = configured.replace("${ubuntu_user}", ubuntu_user)
        exists = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh,
            f"test -f {shlex.quote(path)} && echo 'exists' || echo 'not_found'",
        )
        if "not_found" in (exists.stdout or ""):
            raise ApiError.not_found(
                f"scrcpy not found: {path}",
                next_actions=(
                    {"action": "correct scrcpy_path in the runtime config", "config_key": "scrcpy_path"},
                ),
            )
        return path

    deployed = await _deployed_scrcpy_binary(ssh, ubuntu_user)
    if deployed:
        return deployed
    return await _ensure_deployed_scrcpy_binary(ssh, ubuntu_user)


async def _scrcpy_major_version(ssh, scrcpy_path: str) -> int | None:
    """Read the host scrcpy major version; unknown versions stay unjudged."""
    quoted = scrcpy_path if scrcpy_path == "scrcpy" else shlex.quote(scrcpy_path)
    result = await asyncio.to_thread(
        runtime.ssh_manager.execute_command, ssh, f"{quoted} --version", timeout=5,
    )
    if not result.ok:
        return None
    return DeviceUtils.parse_scrcpy_major_version(result.stdout or "")


async def _android_release(ssh, adb_exec: str, device_id: str) -> int | None:
    """Read the device Android release through the same adb the launch uses."""
    try:
        result = await asyncio.to_thread(
            runtime.ssh_manager.execute_command, ssh,
            f"{adb_exec} -s {shlex.quote(device_id)} shell getprop ro.build.version.release",
            timeout=10,
        )
    except Exception:
        return None
    if not result.ok:
        return None
    return DeviceUtils.parse_android_release(result.stdout or "")


async def _incompatible_devices(
    ssh, scrcpy_path: str, devices: list[str], *, adb_exec: str = "adb",
) -> dict[str, str]:
    """Map devices that this host scrcpy cannot mirror to the reason why.

    Nothing is probed when the host binary is new enough: only legacy scrcpy
    1.x talks to the removed ``SurfaceControl.createDisplay`` API.
    """
    major = await _scrcpy_major_version(ssh, scrcpy_path)
    if major is None or major >= DeviceUtils.MINIMUM_SCRCPY_MAJOR:
        return {}
    incompatible: dict[str, str] = {}
    for device_id in devices:
        release = await _android_release(ssh, adb_exec, device_id)
        if DeviceUtils.scrcpy_incompatible_android(major, release):
            incompatible[device_id] = DeviceUtils.scrcpy_version_mismatch_reason(
                scrcpy_path, major, release,
            )
    return incompatible


async def _verify_scrcpy_started(ssh, device_id: str, ubuntu_user: str) -> tuple[bool, str]:
    """Wait for the same scrcpy window to survive consecutive startup checks."""
    saw_process = False
    ready_pid = None
    ready_samples = 0
    for _ in range(_SCRCPY_START_POLL_ATTEMPTS):
        await asyncio.sleep(_SCRCPY_START_POLL_INTERVAL)
        is_healthy, detail = await asyncio.to_thread(
            DeviceUtils.check_scrcpy_healthy, ssh, device_id, ubuntu_user,
        )
        if is_healthy:
            saw_process = True
            ready_samples = ready_samples + 1 if detail == ready_pid else 1
            ready_pid = detail
            if ready_samples >= _SCRCPY_READY_SAMPLES:
                return True, ""
            continue
        ready_samples = 0
        if detail and detail not in {"failed", "not-running"}:
            return False, detail
        if detail == "failed" or (detail == "not-running" and saw_process):
            return False, await asyncio.to_thread(_scrcpy_log_tail, ssh, device_id)
        saw_process = saw_process or detail is None
    return False, await asyncio.to_thread(_scrcpy_log_tail, ssh, device_id, timed_out=True)


def _scrcpy_log_tail(ssh, device_id: str, *, timed_out: bool = False) -> str:
    """Summarize the latest scrcpy diagnostics for a failed startup."""
    fallback = "等待投屏窗口就绪超时" if timed_out else "scrcpy 在投屏就绪前退出"
    try:
        from foundation.ssh_executor import ssh_executor

        result = ssh_executor.run(
            ssh,
            f"tail -n 10 {shlex.quote(DeviceUtils.scrcpy_log_path(device_id))}",
            timeout=10,
        )
        output = result.stdout or ""
        lowered = output.lower()
        tail = " ".join(output.split())[-300:]
        if any(marker in lowered for marker in _SCRCPY_SERVER_INCOMPATIBLE_MARKERS):
            hint = (
                "设备端 scrcpy server 与该 Android 版本不兼容"
                "（SurfaceControl.createDisplay 已被移除）；"
                "请把 scrcpy_path 指向 scrcpy 2 及以上的可执行文件"
            )
            return f"{hint}：{tail}" if tail else hint
        if any(marker in lowered for marker in _SCRCPY_CRASH_MARKERS):
            hint = (
                "投屏会话段错误退出：设备端视频编码器在初始化时崩溃，主机 scrcpy 随之退出；"
                "换设备或更换镜像才能恢复"
            )
            crash_hint = _crash_log_hint(device_id)
            if crash_hint:
                hint = f"{hint}（{crash_hint}）"
            return f"{hint}：{tail}" if tail else hint
        if any(marker in lowered for marker in ("device disconnected", "server disconnected")):
            return "scrcpy 视频流在投屏窗口稳定前断开，请检查设备连接和视频编码器"
        return f"{fallback}：{tail}" if tail else fallback
    except Exception:
        return fallback


def _crash_log_hint(device_id: str) -> str:
    """Return a copy-pasteable device crash-log command for a sanitized serial."""
    safe = sanitize_device_ids([device_id])
    if not safe:
        return ""
    return f"adb -s {safe[0]} logcat -d -b crash"


@router.post("/api/devices/scrcpy")
@device_mutation_guard("scrcpy")
async def show_device_screens(req: DeviceActionRequest, request: Request):
    """Display device screen (launch scrcpy mirroring)."""
    require_permission_when_auth_required("devices.use_leased")(request)
    try:
        devices = sanitize_device_ids(req.devices or [])

        config = runtime.config_manager.load_config()
        ubuntu_user = runtime.config_manager.get_ubuntu_user(config)

        conflict = device_claim_conflict_response(
            devices,
            device_fencing_owner_id(request),
            allow_owner=True,
        )
        if conflict:
            return conflict

        async with runtime.ssh_manager.async_optional_connection(config) as ssh:
            if not ssh:
                return ssh_connection_failed_response()

            # websockify 只绑定 127.0.0.1（浏览器经桌面页同源代理访问
            # noVNC），探测必须在测试主机本机对 loopback 发起；对
            # ubuntu_host 的外部地址探测会连接拒绝，把可用 VNC 误报为
            # "Local display only"。
            vnc_check_cmd = (
                f"curl -s -o /dev/null -w '%{{http_code}}' "
                f"{novnc_url('127.0.0.1', autoconnect=False)} --connect-timeout 3"
            )
            vnc_result = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh, vnc_check_cmd, timeout=5,
            )
            vnc_available = vnc_result.stdout.strip() == "200"

            scrcpy_path = await _resolve_scrcpy_binary(ssh, config, ubuntu_user)
            # Same adb the launch hands to scrcpy: a different platform-tools
            # client would flip-flop the shared adb server on this host.
            local_adb_path = adb_binary() if runtime.config_manager.is_config_host_local(config) else ""
            incompatible = await _incompatible_devices(
                ssh, scrcpy_path, devices, adb_exec=local_adb_path or "adb",
            )

            results = []
            vnc_sessions = []

            existing_devices = []
            for device_id in devices:
                is_healthy, pid_or_error = await asyncio.to_thread(
                    DeviceUtils.check_scrcpy_healthy, ssh, device_id, ubuntu_user,
                )

                if is_healthy and pid_or_error:
                    existing_devices.append(device_id)
                    logger.info(
                        f"Detected already mirrored device: {device_id} (PID: {pid_or_error})"
                    )
                else:
                    await asyncio.to_thread(
                        DeviceUtils.kill_process,
                        ssh,
                        DeviceUtils.scrcpy_process_pattern(device_id),
                    )

            new_devices = [d for d in devices if d not in existing_devices]

            if not new_devices:
                return JSONResponse(
                    content={
                        "success": True,
                        "message": f"All {len(devices)} devices already being mirrored",
                        "results": [
                            {
                                "device": d,
                                "started": False,
                                "already_running": True,
                            }
                            for d in devices
                        ],
                        "vnc_sessions": [
                            {"device": d, "message": "Already running"} for d in devices
                        ],
                        "note": "All devices already being mirrored",
                    }
                )

            positions = DeviceUtils.calculate_window_positions(
                existing_devices + new_devices, max_window_width=350
            )
            # Older scrcpy builds predate audio forwarding and do not
            # accept --no-audio. The desktop uses the video stream only.
            help_result = await asyncio.to_thread(
                runtime.ssh_manager.execute_command, ssh, f"{shlex.quote(scrcpy_path)} --help", timeout=5,
            )
            disable_audio = help_result.ok and "--no-audio" in help_result.stdout

            for idx, device_id in enumerate(sorted(existing_devices + new_devices)):
                if device_id not in new_devices:
                    results.append({"device": device_id, "started": False, "already_running": True})
                    vnc_sessions.append({"device": device_id, "message": "Already running"})
                    continue
                if device_id in incompatible:
                    # 已知不兼容就不启动：旧版 scrcpy 只会让设备端 server
                    # 抛异常、主机端段错误退出，白等一轮轮询。
                    results.append(
                        {"device": device_id, "started": False, "error": incompatible[device_id]}
                    )
                    continue

                x_offset = positions["start_x"] + idx * (
                    positions["window_width"] + positions["horizontal_gap"]
                )
                y_offset = positions["start_y"]
                window_width = positions["window_width"]
                window_height = positions["window_height"]
                cmd = DeviceUtils.build_scrcpy_command(
                    scrcpy_path=scrcpy_path,
                    device_id=device_id,
                    ubuntu_user=ubuntu_user,
                    x_offset=x_offset,
                    y_offset=y_offset,
                    window_width=window_width,
                    window_height=window_height,
                    use_gdm_xauthority_fallback=True,
                    background=True,
                    adb_path=local_adb_path,
                    disable_audio=disable_audio,
                )

                launch = await asyncio.to_thread(
                    runtime.ssh_manager.execute_command, ssh, cmd, timeout=10,
                )

                is_started, health_error = (False, "主机未能执行投屏启动命令")
                if launch.ok:
                    is_started, health_error = await _verify_scrcpy_started(ssh, device_id, ubuntu_user)

                result_entry: dict = {
                    "device": device_id,
                    "started": is_started,
                    "position": {
                        "x": x_offset,
                        "y": y_offset,
                        "width": window_width,
                        "height": window_height,
                    },
                }
                if not is_started:
                    result_entry["error"] = health_error or "投屏窗口未就绪"
                results.append(result_entry)

                if is_started:
                    vnc_sessions.append(
                        {
                            "device": device_id,
                            "message": "VNC view available" if vnc_available else "Local display only",
                        }
                    )

            failed_devices = []
            message_parts = []
            for entry in results:
                device = entry["device"]
                if entry.get("started"):
                    message_parts.append(f"✅ 设备 {device}: 投屏已就绪")
                elif entry.get("already_running"):
                    message_parts.append(f"✅ 设备 {device}: 已在投屏")
                else:
                    failed_devices.append(device)
                    detail = entry["error"]
                    message_parts.append(f"❌ 设备 {device}: 投屏启动失败 - {detail}")

            message = "\n".join(message_parts) if message_parts else "Screen mirror started"
            note = ""
            if vnc_sessions:
                note = ('Click "Host Desktop" to view screens' if vnc_available
                        else "VNC not started, screen only shown locally")

            return JSONResponse(
                content={
                    "success": len(failed_devices) == 0,
                    "message": message,
                    "results": results,
                    "vnc_sessions": vnc_sessions,
                    "desktop_url": "/desktop",
                    "note": note,
                }
            )

    except ApiError as exc:
        logger.info("scrcpy mirror rejected: %s %s", exc.code, exc.message)
        return exc.to_response()
    except Exception:
        message = record_internal_error(
            logger, "读取设备画面", "Error showing device screens"
        )
        return ApiError.internal(message).to_response()

