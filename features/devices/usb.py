from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from foundation.devices.usb_classification import (
    DEFAULT_ANDROID_USBIP_VID_PID_ADB as DEFAULT_ANDROID_USBIP_VID_PID_ADB,
)
from foundation.devices.usb_classification import (
    DEFAULT_ANDROID_USBIP_VID_PID_FASTBOOT as DEFAULT_ANDROID_USBIP_VID_PID_FASTBOOT,
)
from foundation.devices.usb_classification import (
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER as DEFAULT_ANDROID_USBIP_VID_PID_LOADER,
)
from foundation.devices.usb_classification import (
    DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3576 as DEFAULT_ANDROID_USBIP_VID_PID_LOADER_RK3576,
)
from foundation.devices.usb_classification import (
    DEFAULT_ANDROID_USBIP_VID_PIDS as DEFAULT_ANDROID_USBIP_VID_PIDS,
)
from foundation.devices.usb_classification import (
    VID_PID_RE as VID_PID_RE,
)
from foundation.devices.usb_classification import (
    configured_usbip_vid_pids as configured_usbip_vid_pids,
)
from foundation.devices.usb_classification import (
    normalize_usbip_vid_pids as normalize_usbip_vid_pids,
)
from foundation.tradefed.common_utils import strip_ansi_codes


ANDROID_USBIP_MARKERS = (
    'android',
    'adb',
    'fastboot',
    'usb download gadget',
    'rockusb',
    'rk356',
    'rockchip',
)
USBIPD_BUSID_RE = re.compile(r'^\d+(?:-\d+)+$')


def _iter_connected_lines(output: str) -> Iterator[str]:
    in_connected = False
    saw_section = False
    for line in strip_ansi_codes(output).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith('Connected:'):
            in_connected = True
            saw_section = True
            continue
        if stripped.startswith('Persisted:'):
            break
        if in_connected or (not saw_section and _looks_like_usbipd_device_line(stripped)):
            yield stripped


def _looks_like_usbipd_device_line(line: str) -> bool:
    parts = line.split()
    return bool(parts and USBIPD_BUSID_RE.match(parts[0]))


def parse_usbipd_android_busids(
    output: str,
    vid_pid: str | Iterable[str] | None = None,
) -> list[str]:
    configured = normalize_usbip_vid_pids(vid_pid)
    accepted_vid_pids = set(configured or DEFAULT_ANDROID_USBIP_VID_PIDS)

    busids: list[str] = []
    for stripped in _iter_connected_lines(output):
        lowered = stripped.lower()
        if (
            any(pid in lowered for pid in accepted_vid_pids)
            or any(marker in lowered for marker in ANDROID_USBIP_MARKERS)
        ):
            parts = stripped.split()
            if parts and USBIPD_BUSID_RE.match(parts[0]):
                busids.append(parts[0])
    return busids


def parse_usbipd_busid_statuses(output: str) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for stripped in _iter_connected_lines(output):
        parts = stripped.split()
        if not parts or not USBIPD_BUSID_RE.match(parts[0]):
            continue
        lowered = stripped.lower()
        if 'not shared' in lowered:
            statuses[parts[0]] = 'not_shared'
        elif 'attached' in lowered:
            statuses[parts[0]] = 'attached'
        elif 'shared' in lowered:
            statuses[parts[0]] = 'shared'
        else:
            statuses[parts[0]] = 'unknown'
    return statuses
