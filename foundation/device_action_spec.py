"""DeviceActionSpec：设备操作的单一真值（single source of truth）。

历史上同一个 action 的属性散落在多套集合里：

- Controller ``READ_ONLY_DEVICE_ACTIONS``（是否申请独占 claim）
- Controller ``ELEVATED_DEVICE_ACTIONS``（是否需要管理员提权）
- Controller ``NOTIFIED_DEVICE_ACTIONS``（是否发终态通知）
- Worker ``inspection_actions``（单设备 inspection 通道）
- Controller/Worker 各自的 ADB Proxy forbidden 集合
- Controller wait timeout 分档

每新增一个 action（wipe_data / reboot_recovery / install_apk …）都容易漏
其中一处。本模块把每个 action 的全部属性收敛到一条 ``DeviceActionSpec``
记录，Controller 与 Worker 各自按需读取派生集合；新增 action 只需在这里
登记一行。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum

from foundation.security import has_control_chars, quote_device_shell_arg


@dataclass(frozen=True)
class DeviceActionSpec:
    action: str
    # read_only: 不申请独占 claim、不做 exclusive fencing，
    # 测试占用中的设备仍可执行（Device Info / UI 操控等查看类操作）。
    read_only: bool = False
    # elevated: 需要管理员提权（bootloader 解锁、dm-verity override 等）。
    elevated: bool = False
    # terminal_notification: 完成后向通知中心发终态通知。
    terminal_notification: bool = False
    # inspection: Worker 端走 android_inspection 通道，且要求恰好一台设备。
    inspection: bool = False
    # forbidden_on_adb_proxy: ADB Proxy 远程设备没有本地 USB/Fastboot 通道。
    forbidden_on_adb_proxy: bool = False
    # wait_steps: Controller 同步等待 Worker ack 的轮询步数（0.1s/步）。
    # None = 默认 100 步（10s）。
    wait_steps: int | None = None


# Wait for the display, then request normal (non-credential) keyguard dismissal.
# dumpsys power reports "Display Power: state=ON" / "mScreenState=ON" up to
# Android 11; Android 12+ only exposes mWakefulness, so accept both forms.
WAKE_SCREEN_SHELL_COMMAND = (
    "input keyevent 224 || exit $?; "
    "screen=unknown; "
    "for i in 1 2 3 4 5; do "
    "power=$(dumpsys power); "
    "if echo \"$power\" | grep -Eq 'mWakefulness=Awake|Display Power: state=ON|mScreenState=ON'; "
    "then screen=on; break; fi; sleep 1; done; "
    "echo GMS_SCREEN=$screen; "
    "[ \"$screen\" = on ] || exit 1; "
    "wm dismiss-keyguard || exit $?; "
    "keyguard=unknown; "
    "for i in 1 2 3 4 5; do "
    "policy=$(dumpsys window policy); "
    "if echo \"$policy\" | grep -Eq 'mKeyguardShowing=true|^[[:space:]]*showing=true'; "
    "then keyguard=locked; "
    "elif echo \"$policy\" | grep -Eq 'mKeyguardShowing=false|^[[:space:]]*showing=false'; "
    "then keyguard=unlocked; break; else keyguard=unknown; fi; sleep 1; done; "
    "echo GMS_KEYGUARD=$keyguard; "
    # 亮屏解锁后维持设备可用状态：屏幕超时设为 Never（0x7FFFFFFF，与
    # Settings -> Display -> Screen timeout 的 None 同值），并在任意供电
    # 方式下保持屏幕常亮。自动化测试期间设备一旦进入 suspend，adb 连接
    # 中断会让安装/卸载请求落在休眠窗口内，表现为安装失败且设备端不返回
    # 错误原因。这两项属于加固，失败不影响亮屏解锁本身的结论，因此把实际
    # 写入值回显出来供调用方核对。
    "settings put system screen_off_timeout 2147483647 >/dev/null 2>&1; "
    "settings put global stay_on_while_plugged_in 7 >/dev/null 2>&1; "
    "echo GMS_SCREEN_TIMEOUT=$(settings get system screen_off_timeout 2>/dev/null); "
    "echo GMS_STAY_ON=$(settings get global stay_on_while_plugged_in 2>/dev/null)"
)


def wake_screen_result(device: str, ok: bool, output: str) -> dict:
    """Report observed screen and keyguard state separately from command exit."""
    lines = set(output.splitlines())
    screen = "on" if "GMS_SCREEN=on" in lines else "unknown"
    keyguard = ("unlocked" if "GMS_KEYGUARD=unlocked" in lines else
                "locked" if "GMS_KEYGUARD=locked" in lines else "unknown")

    def setting(prefix: str) -> str:
        for line in lines:
            if line.startswith(prefix):
                return line[len(prefix):].strip()
        return ""

    # 唤醒时同步写入的屏幕保持设置；回显实际值，让调用方能确认设备端
    # 真的接受了 Never/常亮，而不是只相信命令退出码。
    return {
        "device": device,
        "success": ok and screen == "on" and keyguard == "unlocked",
        "screen": screen,
        "keyguard": keyguard,
        "screen_timeout": setting("GMS_SCREEN_TIMEOUT="),
        "stay_on": setting("GMS_STAY_ON="),
        "output": output.strip(),
    }


WIFI_ENABLE_SHELL_COMMAND = "cmd wifi set-wifi-enabled enabled"


def wifi_connect_shell_command(ssid: str, password: str) -> str:
    """One Android-shell command for both SSH and Worker device operations."""
    if not ssid:
        raise ValueError("wifi action requires an SSID")
    if has_control_chars(ssid) or has_control_chars(password):
        raise ValueError("wifi ssid/password must not contain control characters")
    command = "cmd wifi connect-network " + quote_device_shell_arg(ssid)
    return command + (" wpa2 " + quote_device_shell_arg(password) if password else " open")


def wifi_connection_verified(ssid: str, wifi_status: str, connectivity: str) -> bool:
    """Require association, a usable IP and validation on the matching Wi-Fi network.

    Accept known quoted/unquoted Android status headings and IPv4/IPv6 link
    addresses. Do not interpret a different transport, a captive portal, or
    the string VALIDATED inside an SSID as network validation.
    """
    if not any(line.strip() in {f'Wifi is connected to "{ssid}"', f'Wifi is connected to {ssid}'}
               for line in wifi_status.splitlines()):
        return False
    addresses = set()
    for match in re.finditer(r"\bIP:\s*/?([0-9a-fA-F:.]+)", wifi_status):
        try:
            address = ipaddress.ip_address(match.group(1))
        except ValueError:
            continue
        if not (address.is_unspecified or address.is_loopback or address.is_link_local):
            addresses.add(address)
    if not addresses:
        return False
    # A NetworkAgentInfo record may wrap onto subsequent lines in dumpsys.
    # Restrict matching to one record; never join separate Wi-Fi/cellular records.
    records = re.split(r"(?=NetworkAgentInfo(?:\{|\s*\[))", connectivity)
    for record in records:
        if not record.startswith("NetworkAgentInfo"):
            continue
        network = re.search(r"\bTransports:\s*WIFI\s+Capabilities:\s*([A-Z0-9_]+(?:\s*&\s*[A-Z0-9_]+)*)", record)
        if not network or "VALIDATED" not in {item.strip() for item in network.group(1).split("&")}:
            continue
        names = re.findall(r'\bSSID:\s*"([^"\r\n]*)"', record)
        if names:
            if set(names) == {ssid}:
                return True
            continue
        links = re.search(r"\bLinkAddresses:\s*\[([^\]]*)\]", record)
        if not links:
            continue
        for match in re.finditer(r"([0-9a-fA-F:.]+)/\d+", links.group(1)):
            try:
                if ipaddress.ip_address(match.group(1)) in addresses:
                    return True
            except ValueError:
                continue
    return False


_DEVICE_ACTION_SPECS: tuple[DeviceActionSpec, ...] = (
    # ---- 状态改变 / 重启类（通知 + 独占 claim）----
    DeviceActionSpec(action="reboot", terminal_notification=True),
    DeviceActionSpec(action="reboot_bootloader", terminal_notification=True,
                     forbidden_on_adb_proxy=True),
    DeviceActionSpec(action="reboot_recovery", terminal_notification=True,
                     forbidden_on_adb_proxy=True),
    DeviceActionSpec(action="reboot_fastbootd", terminal_notification=True,
                     forbidden_on_adb_proxy=True),
    DeviceActionSpec(action="remount", terminal_notification=True),
    # 恢复出厂：擦除 userdata 后自动重启，破坏性不可逆，与 bootloader
    # 解锁同档要求提权。user build 静默丢弃 MASTER_CLEAR 广播，实现统一
    # 走 fastboot erase（worker.device_actions._factory_reset_via_fastboot
    # 与 features.devices.manager.factory_reset_device 两个执行面同构）。
    DeviceActionSpec(action="factory_reset", elevated=True,
                     terminal_notification=True, forbidden_on_adb_proxy=True,
                     wait_steps=1800),
    # ---- Bootloader / verity override（提权 + 通知）----
    DeviceActionSpec(action="bootloader_lock", elevated=True,
                     terminal_notification=True, forbidden_on_adb_proxy=True),
    DeviceActionSpec(action="bootloader_unlock", elevated=True,
                     terminal_notification=True, forbidden_on_adb_proxy=True),
    DeviceActionSpec(action="override_apply", elevated=True,
                     terminal_notification=True, inspection=True, wait_steps=1800),
    DeviceActionSpec(action="override_revert", elevated=True,
                     terminal_notification=True, inspection=True, wait_steps=1800),
    DeviceActionSpec(action="override_disable_verity", elevated=True,
                     terminal_notification=True, inspection=True),
    DeviceActionSpec(action="override_enable_verity", elevated=True,
                     terminal_notification=True, inspection=True),
    DeviceActionSpec(action="override_reboot", elevated=True,
                     terminal_notification=True, inspection=True),
    # ---- 网络等配置类 ----
    DeviceActionSpec(action="wifi"),
    # ---- AOA（无 ADB 的 UI 注入，user build 烧写后恢复 USB 调试）----
    # aoa_probe 只读探测 AOAv2 协议版本；aoa_sequence 执行 HID 输入序列
    # （可选等待 ADB 恢复，由 entries 携带 wait_adb_seconds）。两者都要求
    # 本地 USB 通道；等待 ADB 需要更长窗口。
    DeviceActionSpec(action="aoa_probe", read_only=True, forbidden_on_adb_proxy=True,
                     wait_steps=350),
    DeviceActionSpec(action="aoa_sequence", forbidden_on_adb_proxy=True,
                     wait_steps=3200),
    # aoa_record：在 userdebug 设备（ADB 可用）上录制 AOA 恢复旅程——
    # uiautomator 定位真实元素、换算 AOA 逻辑坐标并产出等价命令序列。
    DeviceActionSpec(action="aoa_record", forbidden_on_adb_proxy=True,
                     wait_steps=3200),
    # Web 交互录制：在 userdebug 录制机上执行一个 ADB 输入并返回等价
    # AOA 命令。每步都经过设备 claim/fencing，不开放任意 shell。
    DeviceActionSpec(action="aoa_record_input", forbidden_on_adb_proxy=True,
                     wait_steps=500),
    # ---- UI 交互（即时返回，不通知）----
    DeviceActionSpec(action="tap"),
    DeviceActionSpec(action="wake_screen"),
    DeviceActionSpec(action="scrcpy_start"),
    # ---- 只读 inspection（并发安全：不申请 claim）----
    DeviceActionSpec(action="screenshot", read_only=True, wait_steps=350),
    DeviceActionSpec(action="layout", read_only=True, wait_steps=350),
    DeviceActionSpec(action="get_properties", read_only=True, wait_steps=350),
    DeviceActionSpec(action="bootloader_status", read_only=True, wait_steps=350),
    DeviceActionSpec(action="packages_with_path", read_only=True, inspection=True,
                     wait_steps=350),
    DeviceActionSpec(action="packages_all", read_only=True, inspection=True,
                     wait_steps=350),
    DeviceActionSpec(action="features", read_only=True, inspection=True,
                     wait_steps=350),
    DeviceActionSpec(action="props", read_only=True, inspection=True,
                     wait_steps=350),
    DeviceActionSpec(action="config_explore", read_only=True, inspection=True,
                     wait_steps=1800),
    DeviceActionSpec(action="override_status", read_only=True, inspection=True,
                     wait_steps=350),
)


DEVICE_ACTION_SPECS: dict[str, DeviceActionSpec] = {
    spec.action: spec for spec in _DEVICE_ACTION_SPECS
}


# 设备操作枚举——从 DEVICE_ACTION_SPECS 派生的单一真值。
# ClusterDeviceAction.action 直接使用本枚举；新增 action 只需在
# _DEVICE_ACTION_SPECS 登记一行，Pydantic 模型自动接受，不存在
# Literal 与 Spec 各列一份的漂移可能。
DeviceAction = Enum(  # type: ignore[misc]
    "DeviceAction",
    {spec.action.upper(): spec.action for spec in _DEVICE_ACTION_SPECS},
    type=str,
)


def read_only_device_actions() -> frozenset[str]:
    return frozenset(
        action for action, spec in DEVICE_ACTION_SPECS.items() if spec.read_only)


def elevated_device_actions() -> frozenset[str]:
    return frozenset(
        action for action, spec in DEVICE_ACTION_SPECS.items() if spec.elevated)


def notified_device_actions() -> frozenset[str]:
    return frozenset(
        action for action, spec in DEVICE_ACTION_SPECS.items()
        if spec.terminal_notification)


def inspection_device_actions() -> frozenset[str]:
    return frozenset(
        action for action, spec in DEVICE_ACTION_SPECS.items() if spec.inspection)


def adb_proxy_forbidden_device_actions() -> frozenset[str]:
    return frozenset(
        action for action, spec in DEVICE_ACTION_SPECS.items()
        if spec.forbidden_on_adb_proxy)


def device_action_wait_steps(action: str, default: int = 100) -> int:
    spec = DEVICE_ACTION_SPECS.get(action)
    return spec.wait_steps if spec and spec.wait_steps is not None else default
