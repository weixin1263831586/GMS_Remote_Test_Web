from __future__ import annotations

import asyncio
import logging
import shlex

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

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

# Give the device time to deliver video and the host time to create the texture.
# 出画面耗时随设备浮动：Pixel Tablet ~2s，RK3588/GSI 需要更久（实测 >20s
# 仍可能在建流）。窗口必须够宽，否则会把正在启动的会话误判为失败；真正的
# 崩溃靠 scrcpy_log_state 的 failed 判定立即返回，不必等满窗口。
_SCRCPY_START_POLL_INTERVAL = 0.5
_SCRCPY_START_POLL_ATTEMPTS = 40

# 设备端编码器崩溃（如 Codec2 空指针）在客户端日志里表现为段错误。
_SCRCPY_CRASH_MARKERS = ("segmentation fault", "sigsegv", "fatal signal")


async def _verify_scrcpy_started(ssh, device_id: str) -> tuple[bool, str]:
    """启动后确认投屏真正就绪，而不是只看进程存在。

    仅凭 pgrep 会在 scrcpy 随后立即失败（设备端编码器崩溃/ADB 未授权/
    编码参数被拒）时误报成功；这里复用 check_scrcpy_healthy 轮询到最多
    ``_SCRCPY_START_POLL_ATTEMPTS × _SCRCPY_START_POLL_INTERVAL``，并区分
    「仍在启动」与「已崩溃」：崩溃（日志给出断开/段错误，或进程已消失且
    日志从未出画面）立即失败并带回原因，不让用户等满整个窗口。
    """
    saw_process = False
    for attempt in range(_SCRCPY_START_POLL_ATTEMPTS):
        await asyncio.sleep(_SCRCPY_START_POLL_INTERVAL)
        is_healthy, detail = await asyncio.to_thread(
            DeviceUtils.check_scrcpy_healthy, ssh, device_id,
        )
        if is_healthy:
            return True, ""
        if detail and detail not in {"failed", "not-running"}:
            # 执行层异常（SSH/命令失败）：继续等下去没有意义，直接带回原因。
            return False, detail
        if detail == "failed":
            return False, await asyncio.to_thread(_scrcpy_log_tail, ssh, device_id)
        if detail is None:
            saw_process = True
        elif saw_process:
            # 刚才还在、现在进程没了且从未出画面：会话已失败。
            return False, await asyncio.to_thread(_scrcpy_log_tail, ssh, device_id)
        if attempt == _SCRCPY_START_POLL_ATTEMPTS - 1:
            break
    return False, await asyncio.to_thread(_scrcpy_log_tail, ssh, device_id)


def _scrcpy_log_tail(ssh, device_id: str) -> str:
    """抓取 scrcpy 日志尾部作为失败原因（取整行、压成单行、截断）。

    按行取：``tail -c 400`` 会从词中间切入，日志变成
    ``evice found: INFO: ...`` 这种残缺文本，反而掩盖真实原因。
    """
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
        # 视频流建立时崩溃也会带一行 Device disconnected，但设备是在线的：
        # 此时提示"确认设备在线"会把排查引向错误方向，优先报告崩溃并保留证据。
        # 实机形态（RK3562/RK3588 GSI）：设备端 Codec2 编码器在 CCodec::start
        # 的 ION 分配器路径上空指针（logcat -b crash 可见 CodecLooper SIGSEGV），
        # 主机 scrcpy 随之段错误退出——这是镜像问题，换设备或换镜像才能解。
        if any(marker in lowered for marker in _SCRCPY_CRASH_MARKERS):
            hint = ("scrcpy 建立视频流时段错误崩溃（常见为该镜像的设备端视频编码器崩溃，"
                    "可用 `adb -s <序列号> logcat -d -b crash` 确认），"
                    "请换一台设备或更换镜像后重试")
            return f"{hint}：{tail}" if tail else hint
        if any(marker in lowered for marker in ("device disconnected", "server disconnected")):
            return "设备连接在投屏画面就绪前断开，请确认设备在线后重试"
        return tail
    except Exception:
        return ""


@router.post("/api/devices/scrcpy")
@device_mutation_guard("scrcpy")
async def show_device_screens(req: DeviceActionRequest, request: Request):
    """Display device screen (launch scrcpy mirroring)."""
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

            try:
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

                scrcpy_path = config.get("scrcpy_path", "")
                if scrcpy_path:
                    scrcpy_path = scrcpy_path.replace("${ubuntu_user}", ubuntu_user)
                    scrcpy_check_cmd = f"test -f {shlex.quote(scrcpy_path)} && echo 'exists' || echo 'not_found'"
                    scrcpy_result = await asyncio.to_thread(
                        runtime.ssh_manager.execute_command, ssh, scrcpy_check_cmd,
                    )

                    if "not_found" in scrcpy_result.stdout:
                        return JSONResponse(
                            content={
                                "success": False,
                                "error": f"scrcpy not found: {scrcpy_path}",
                                "instructions": "Please check scrcpy_path in config",
                            },
                            status_code=404,
                        )
                else:
                    scrcpy_check_cmd = "which scrcpy"
                    scrcpy_result = await asyncio.to_thread(
                        runtime.ssh_manager.execute_command, ssh, scrcpy_check_cmd,
                    )

                    if not scrcpy_result.ok:
                        return JSONResponse(
                            content={
                                "success": False,
                                "error": "scrcpy not installed",
                                "instructions": "sudo apt-get install -y scrcpy",
                            },
                            status_code=404,
                        )
                    scrcpy_path = "scrcpy"

                results = []
                vnc_sessions = []

                existing_devices = []
                for device_id in devices:
                    is_healthy, pid_or_error = await asyncio.to_thread(
                        DeviceUtils.check_scrcpy_healthy, ssh, device_id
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
                local_adb_path = adb_binary() if runtime.config_manager.is_config_host_local(config) else ""

                for idx, device_id in enumerate(sorted(existing_devices + new_devices)):
                    if device_id not in new_devices:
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
                        is_started, health_error = await _verify_scrcpy_started(ssh, device_id)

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
                    if not is_started and health_error:
                        result_entry["error"] = health_error
                    results.append(result_entry)

                    vnc_sessions.append(
                        {
                            "device": device_id,
                            # 不返回 http://<host>:6080 直连 URL：websockify
                            # 仅监听 loopback，浏览器应经桌面页的同源代理
                            # （/novnc/vnc.html + access_token）访问。
                            "message": "VNC view available" if vnc_available else "Local display only",
                        }
                    )


                failed_devices = [r["device"] for r in results if not r.get("started")]

                # 逐设备结果行（前端按 ✅/❌ 前缀着色），失败行附带真实原因。
                message_parts = []
                for entry in results:
                    device = entry["device"]
                    if entry.get("started"):
                        message_parts.append(f"✅ 设备 {device}: 投屏已就绪")
                    else:
                        detail = str(entry.get("error") or "进程未就绪（无 scrcpy 就绪日志）").strip()
                        message_parts.append(f"❌ 设备 {device}: 投屏启动失败 - {detail}")

                message = "\n".join(message_parts) if message_parts else "Screen mirror started"

                return JSONResponse(
                    content={
                        "success": len(failed_devices) == 0,
                        "message": message,
                        "results": results,
                        "vnc_sessions": vnc_sessions,
                        "desktop_url": "/desktop",
                        "note": (
                            'Click "Host Desktop" to view screens'
                            if vnc_available
                            else "VNC not started, screen only shown locally"
                        ),
                    }
                )
            except Exception:
                raise

    except Exception:
        message = record_internal_error(
            logger, "读取设备画面", "Error showing device screens"
        )
        return ApiError.internal(message).to_response()
