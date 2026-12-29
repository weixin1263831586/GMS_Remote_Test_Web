"""Rockchip Loader/MaskROM 烧写模式设备的 USB 枚举。

烧写失败后设备常停留在 Loader/MaskROM 模式，对 adb/fastboot 不可见。
通过测试主机 sysfs 枚举 VID 2207 设备并读取 USB 序列号，
让设备列表与固件烧写链路都能继续定位这类设备。

判定必须同时满足 VID 与烧写模式身份。烧写模式身份有两层：
1. 烧写模式 PID 以平台配置 usbip_vid_pids 中 VID 2207 的条目为准
   （默认 2207:351a，见 features/devices/usb.py）；
2. ROM 级产品名标记（``USB download gadget`` / ``MaskROM`` /
   ``Rockusb Device``）随 Rockchip BootROM 固定，不随 SoC 改变。
PID 逐代不同（RK3572=351a、RK3576=350e，RK3562 又是新的值），新 SoC
仅靠 PID 清单会漏判；标记层保证未知 SoC 的 Loader 也能被识别。
标记层带健康功能 PID 否定清单（0006/0007 等）：健康设备的 iProduct
由厂商客制，可能恰含标记子串，PID 是硬约束，优先于标记。
Rockchip 健康设备会以多种 USB 功能枚举（如 2207:0006 ADB、
2207:0007 其他功能），这些 PID 永远不会出现在 adb 枚举里，且产品名
不带上述标记；若只按 VID 判定会把健康设备永久误报成 Loader。
注意：MaskROM 设备在 sysfs 中常无 iSerial，此类条目无法建立
序列号身份，会被解析层丢弃（可识别的 MaskROM 仅限带序列号的条目）；
USB/IP 重挂载用的产品名标记清单另见 features/devices/usb.py 的
ANDROID_USBIP_MARKERS（用途不同，保持独立）。
"""

from __future__ import annotations

from collections.abc import Iterable

from foundation.devices.usb_classification import (
    ROCKCHIP_USB_VENDOR_ID as ROCKCHIP_USB_VENDOR_ID,
)
from foundation.devices.usb_classification import (
    ROCKUSB_HEALTHY_FUNCTION_PIDS as ROCKUSB_HEALTHY_FUNCTION_PIDS,
)
from foundation.devices.usb_classification import (
    ROCKUSB_LOADER_PRODUCT_MARKERS as ROCKUSB_LOADER_PRODUCT_MARKERS,
)
from foundation.devices.usb_classification import (
    is_rockusb_loader_product as is_rockusb_loader_product,
)
from foundation.devices.usb_classification import (
    is_rockusb_loader_usb,
)
from foundation.devices.usb_classification import (
    rockusb_loader_vid_pids as rockusb_loader_vid_pids,
)


ROCKUSB_SYSFS_PROBE_COMMAND = (
    "for d in /sys/bus/usb/devices/*; do "
    "[ -f \"$d/idVendor\" ] || continue; "
    f"[ \"$(cat \"$d/idVendor\" 2>/dev/null)\" = \"{ROCKCHIP_USB_VENDOR_ID}\" ] || continue; "
    "printf '%s\\t%s\\t%s\\n' "
    "\"$(cat \"$d/idProduct\" 2>/dev/null)\" "
    "\"$(cat \"$d/serial\" 2>/dev/null)\" "
    "\"$(cat \"$d/product\" 2>/dev/null)\"; "
    "done"
)


def probe_rockusb_sysfs(ssh_manager, ssh, *, timeout: int = 8):
    """Read Rockchip sysfs identity on a Worker. Callers do not see the command."""
    return ssh_manager.execute_command(
        ssh, ROCKUSB_SYSFS_PROBE_COMMAND, timeout=timeout,
    )


def parse_rockusb_probe_output(output: str) -> list[dict[str, str]]:
    """解析 sysfs 探测输出，返回 [{'pid','serial','product'}, ...]。"""
    entries: list[dict[str, str]] = []
    for line in (output or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pid, serial, product = (part.strip() for part in parts)
        if not pid or not serial:
            continue
        entries.append({"pid": pid, "serial": serial, "product": product})
    return entries


def rockusb_loader_serials(
    probe_output: str,
    exclude_serials: Iterable[str] = (),
    loader_pids: Iterable[str] | None = None,
) -> list[str]:
    """提取处于 Loader/MaskROM 烧写模式的设备序列号。

    两层判定：sysfs 条目 PID 必须属于烧写模式 PID 集合（loader_pids，
    缺省为平台配置中 VID 2207 的 PID），或产品名命中 BootROM 烧写
    标记（见 ROCKUSB_LOADER_PRODUCT_MARKERS）；PID 随 SoC 逐代变化
    （RK3572=351a、RK3576=350e），新 SoC 的 Loader 依靠标记层兜底，
    无需先补 PID。此外序列号不得出现在 adb（含 unauthorized/offline
    等任意状态）或 fastboot 枚举中；调用方必须先合并这些序列号到
    exclude_serials，避免把健康的 adb 设备误判为可烧写。
    """
    excluded = {str(serial) for serial in (exclude_serials or ()) if str(serial).strip()}
    pids = (
        {str(pid).strip().lower() for pid in loader_pids if str(pid).strip()}
        if loader_pids is not None
        else rockusb_loader_vid_pids()
    )
    serials: list[str] = []
    for entry in parse_rockusb_probe_output(probe_output):
        serial = entry["serial"]
        if not is_rockusb_loader_usb(
            ROCKCHIP_USB_VENDOR_ID,
            entry["pid"],
            entry["product"],
            loader_pids=pids,
        ):
            continue
        if serial in excluded or serial in serials:
            continue
        serials.append(serial)
    return serials
