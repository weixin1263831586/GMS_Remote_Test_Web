"""设备工具类 - 提供设备解析、窗口计算、进程管理等通用工具函数。"""
import logging
import re
import shlex
from typing import Any

from foundation.security import sanitize_device_ids


logger = logging.getLogger(__name__)


# 纹理建立与断流日志用于诊断。窗口就绪由 X11 状态确认。
_SCREEN_TEXTURE_RE = re.compile(r"(?:initial |new )?texture: \d+x\d+", re.IGNORECASE)
_SCREEN_STREAM_FAILURE_RE = re.compile(
    r"device disconnected|server disconnected|segmentation fault|sigsegv|fatal signal",
    re.IGNORECASE,
)
_SCRCPY_WINDOW_PID_RE = re.compile(r"^_NET_WM_PID = (\d+)$", re.MULTILINE)
_SCRCPY_WINDOW_VISIBLE_RE = re.compile(
    r"^\s*(?:window state: (?:Normal|Iconic)|Map State: IsViewable)$", re.MULTILINE,
)
# `scrcpy --version` 的首行，例如 ``scrcpy 3.3.4 <https://github.com/...>``。
_SCRCPY_VERSION_RE = re.compile(r"scrcpy\s+(\d+)\.(\d+)", re.IGNORECASE)
_ANDROID_RELEASE_RE = re.compile(r"^\s*(\d+)")


# scrcpy 1.x 的 server 用 SurfaceControl.createDisplay 建虚拟显示，该 API 在新
# 版 Android 上已被移除（设备端 NoSuchMethodException，主机端随之段错误退出）。
# 2.0 起 server 改用 DisplayManager，才能对接 Android 13+ 的投屏接口。
MINIMUM_SCRCPY_MAJOR = 2
CREATE_DISPLAY_REMOVED_ANDROID = 13


def _calculate_window_positions(
    items: list[str],
    screen_width: int = 1920,
    screen_height: int = 1080,
    max_window_width: int = 350,
) -> dict[str, Any]:
    """Return shared tiled-window layout dimensions and offsets."""
    total = len(items)
    gap = 20

    max_available = screen_width - gap * (total + 1)
    width = (
        min(max_window_width, max_available // total)
        if total
        else max_window_width
    )
    height = int(width * 16 / 9)

    max_height = int(screen_height * 0.7)
    if height > max_height:
        height = max_height
        width = int(height * 9 / 16)

    total_width = total * width + (total - 1) * gap
    start_x = max(gap, (screen_width - total_width) // 2)
    start_y = max(50, (screen_height - height) // 2)

    return {
        'window_width': width,
        'window_height': height,
        'start_x': start_x,
        'start_y': start_y,
        'horizontal_gap': gap,
    }


def _require_safe_device(device_id: str) -> str:
    """Validate a single device id and return the sanitized serial."""
    safe_devices = sanitize_device_ids([device_id])
    if not safe_devices:
        raise ValueError(f"Invalid device id: {device_id!r}")
    return safe_devices[0]


def _scrcpy_display_setup(ubuntu_user: str, use_gdm_xauthority_fallback: bool) -> str:
    xauthority = f"export XAUTHORITY=/home/{shlex.quote(ubuntu_user)}/.Xauthority"
    if use_gdm_xauthority_fallback:
        xauthority = (
            "if [ -f /run/user/1000/gdm/Xauthority ]; then "
            "export XAUTHORITY=/run/user/1000/gdm/Xauthority; "
            f"else {xauthority}; fi"
        )
    return f"export DISPLAY=:0 && {xauthority}"


class DeviceUtils:
    """设备工具类"""

    # 版本兼容门禁的公开常量，供投屏启动路径判断是否需要探测。
    MINIMUM_SCRCPY_MAJOR = MINIMUM_SCRCPY_MAJOR
    CREATE_DISPLAY_REMOVED_ANDROID = CREATE_DISPLAY_REMOVED_ANDROID

    @staticmethod
    def parse_adb_devices(output: str) -> list[str]:
        """解析 `adb devices` 命令输出，返回处于 device 状态的设备ID列表。

        过滤掉 localhost:<port> 形式的 Microdroid/vsock 虚拟机设备，
        它们由 GTS/VTS 虚拟化测试临时创建，不属于真实物理设备。
        adbproxy-rs 接入的设备使用独立的 inventory 探测路径（带 proxy_source
        标记），不经过此函数。
        """
        return [
            line.split('\t')[0]
            for line in output.split('\n')[1:]
            if line.strip()
            and '\tdevice' in line
            and not line.split('\t')[0].startswith('localhost:')
        ]

    @staticmethod
    def parse_fastboot_devices(output: str) -> list[str]:
        """解析 Fastboot 枚举，兼容 ``Android Fastboot`` 等厂商标签。"""
        devices = []
        for line in (output or "").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            states = {part.lower() for part in parts[1:]}
            if states & {"fastboot", "fastbootd"}:
                devices.append(parts[0])
        return devices

    @staticmethod
    def calculate_window_positions(
        devices: list[str],
        screen_width: int = 1920,
        screen_height: int = 1080,
        max_window_width: int = 350,
    ) -> dict[str, Any]:
        """计算投屏窗口的位置和大小。返回 window_width/height, start_x/y, horizontal_gap。"""
        return _calculate_window_positions(
            devices,
            screen_width=screen_width,
            screen_height=screen_height,
            max_window_width=max_window_width,
        )

    @staticmethod
    def kill_process(ssh, process_pattern: str) -> bool:
        """终止匹配 process_pattern 的远程进程。"""
        try:
            # 统一执行层：结果不需要，但 drain 由 SSHExecutor 兜底。
            from foundation.ssh_runtime.executor import ssh_executor

            ssh_executor.run(
                ssh, f"pkill -f -- {shlex.quote(process_pattern)}", timeout=10,
            )
            return True
        except Exception as e:
            logger.error(f"Error killing process: {e}")
            return False

    @staticmethod
    def scrcpy_log_path(device_id: str) -> str:
        """Return a safe per-device scrcpy log path."""
        return f"/tmp/scrcpy_{_require_safe_device(device_id)}.log"

    @staticmethod
    def scrcpy_process_pattern(device_id: str) -> str:
        return f"scrcpy.*-s {_require_safe_device(device_id)}"

    @staticmethod
    def build_scrcpy_command(
        *,
        scrcpy_path: str,
        device_id: str,
        ubuntu_user: str,
        x_offset: int,
        y_offset: int,
        window_width: int,
        window_height: int,
        use_gdm_xauthority_fallback: bool = False,
        background: bool = True,
        adb_path: str = "",
        disable_audio: bool = False,
    ) -> str:
        safe_device = _require_safe_device(device_id)
        log_path = f"/tmp/scrcpy_{safe_device}.log"
        quoted_scrcpy = scrcpy_path if scrcpy_path == "scrcpy" else shlex.quote(scrcpy_path)
        quoted_device = shlex.quote(safe_device)
        quoted_log = shlex.quote(log_path)
        quoted_title = shlex.quote(safe_device)
        launcher = "nohup " if background else ""
        stdin = "</dev/null " if background else ""
        suffix = " &" if background else ""
        adb_env = f"ADB={shlex.quote(adb_path)} " if adb_path else ""
        audio_option = "--no-audio " if disable_audio else ""

        display_setup = _scrcpy_display_setup(ubuntu_user, use_gdm_xauthority_fallback)
        # Keep stdout and stderr ordered when they share the diagnostic log.
        buffered = (
            'BUF=""; if command -v stdbuf >/dev/null 2>&1; '
            'then BUF="stdbuf -oL -eL"; fi; '
        )
        return (
            f"{display_setup} && "
            f"{buffered}"
            f"{adb_env}$BUF {launcher}{quoted_scrcpy} -s {quoted_device} "
            "--max-size 800 "
            f"{audio_option}"
            f"--window-title {quoted_title} "
            f"--window-x {int(x_offset)} "
            f"--window-y {int(y_offset)} "
            f"--window-width {int(window_width)} "
            f"--window-height {int(window_height)} "
            f"{stdin}> {quoted_log} 2>&1{suffix}"
        )

    @staticmethod
    def scrcpy_log_state(log_text: str) -> str:
        """Classify the newest launch attempt: ``ready`` / ``failed`` / ``starting``.

        日志按设备共享一个文件，且每次启动用 ``>`` 截断，因此文件内容属于
        当前这次尝试；但 stderr（无缓冲）与 stdout（块缓冲）会交错写入，
        顺序只有在启动命令使用行缓冲（``stdbuf -oL -eL``）时才是时间顺序。
        据此比较最后一次就绪行与最后一次失败行的先后：就绪行在后才算这次
        会话已出画面；就绪之后又断开/崩溃就是 ``failed``；两者都没有就是
        仍在启动（``starting``）。
        """
        last_ready = -1
        last_failure = -1
        for index, line in enumerate(log_text.splitlines()):
            if _SCREEN_TEXTURE_RE.search(line):
                last_ready = index
            elif _SCREEN_STREAM_FAILURE_RE.search(line):
                last_failure = index
        if last_ready >= 0 and last_ready > last_failure:
            return "ready"
        if last_failure >= 0:
            return "failed"
        return "starting"

    @staticmethod
    def scrcpy_stream_ready(log_text: str) -> bool:
        """True when the latest stream marker records texture creation."""
        return DeviceUtils.scrcpy_log_state(log_text) == "ready"

    @staticmethod
    def parse_scrcpy_major_version(version_output: str) -> int | None:
        """Parse the major version from `scrcpy --version` output."""
        match = _SCRCPY_VERSION_RE.search(version_output or "")
        return int(match[1]) if match else None

    @staticmethod
    def parse_android_release(getprop_output: str) -> int | None:
        """Parse the API-facing Android release from ``getprop`` output."""
        match = _ANDROID_RELEASE_RE.match(getprop_output or "")
        return int(match[1]) if match else None

    @staticmethod
    def scrcpy_version_mismatch_reason(
        scrcpy_path: str, scrcpy_major: int, android_release: int,
    ) -> str:
        """Explain a host-scrcpy/device-Android mismatch in operator terms."""
        return (
            f"测试主机的 scrcpy {scrcpy_major}.x 不支持 Android {android_release}："
            "该版本的 server 通过 SurfaceControl.createDisplay 创建虚拟显示，"
            "新版 Android 已移除该方法，设备端报 NoSuchMethodException、"
            "主机端随之段错误退出。请把配置项 scrcpy_path 指向 scrcpy "
            f"{MINIMUM_SCRCPY_MAJOR} 及以上的 scrcpy 可执行文件"
            f"（当前解析为 {scrcpy_path}）"
        )

    @staticmethod
    def scrcpy_incompatible_android(
        scrcpy_major: int | None, android_release: int | None,
    ) -> bool:
        """True when this host scrcpy cannot mirror that Android release."""
        if scrcpy_major is None or android_release is None:
            return False
        return (
            scrcpy_major < MINIMUM_SCRCPY_MAJOR
            and android_release >= CREATE_DISPLAY_REMOVED_ANDROID
        )

    @staticmethod
    def check_scrcpy_healthy(ssh, device_id: str, ubuntu_user: str) -> tuple[bool, str | None]:
        """Report scrcpy readiness; the second item is the PID or a state marker.

        scrcpy creates its texture while its window is still hidden. Confirm
        that the matching process has a mapped or minimized X11 window.
        """
        try:
            safe_device = _require_safe_device(device_id)
            title = shlex.quote(safe_device)
            log_path = DeviceUtils.scrcpy_log_path(device_id)
            display_setup = _scrcpy_display_setup(ubuntu_user, use_gdm_xauthority_fallback=True)
            cmd = (
                f"{display_setup} && export LC_ALL=C; "
                "pid=''; "
                "for candidate in $(pgrep -x scrcpy); do "
                "args=$(tr '\\000' ' ' < \"/proc/$candidate/cmdline\" 2>/dev/null) || continue; "
                f'case " $args " in *" -s {safe_device} "*) ;; *) continue;; esac; '
                'case " $args " in *" --no-control "*) continue;; esac; '
                "pid=$candidate; break; "
                "done; "
                'if [ -n "$pid" ] && '
                'state=$(ps -p "$pid" -o state= 2>/dev/null | tr -d \' \'); then '
                'case "$state" in '
                'R|S|D) printf \'%s\\n\' "$pid" ;; '
                '*) printf \'%s\\n\' "" ;; '
                'esac; '
                'else printf \'%s\\n\' ""; fi; '
                'if [ -n "$pid" ]; then '
                f'properties=$(xprop -notype -name {title} _NET_WM_PID WM_STATE 2>/dev/null); '
                'printf \'%s\\n\' "$properties"; '
                'case "$properties" in *"window state:"*) ;; *) '
                f"xwininfo -name {title} 2>/dev/null ;; esac; "
                "fi; "
                "printf '%s\\n' '-- scrcpy log --'; "
                f"tail -c 65536 {shlex.quote(log_path)} 2>/dev/null || :"
            )
            from foundation.ssh_runtime.executor import ssh_executor

            result = ssh_executor.run(ssh, cmd, timeout=15)
            if not result.ok:
                return False, "无法检查测试主机上的投屏进程"
            window, _, log_text = result.stdout.partition("\n-- scrcpy log --\n")
            pid, _, properties = window.partition("\n")
            pid = pid.strip()
            state = DeviceUtils.scrcpy_log_state(log_text)
            if state == "failed":
                return False, "failed"
            if not pid:
                return False, "not-running"
            window_pid = _SCRCPY_WINDOW_PID_RE.search(properties)
            if window_pid and window_pid[1] == pid and _SCRCPY_WINDOW_VISIBLE_RE.search(properties):
                return True, pid
            return False, None
        except Exception as e:
            logger.error(f"Error checking scrcpy health for {device_id}: {e}")
            return (False, str(e))
