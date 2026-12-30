"""Shared admission rules for persisted Cluster firmware commands.

An elevated interactive local USB erase is not interchangeable with a staged
firmware upgrade. Persisted commands must reject unsupported intent before
downloading an image or dispatching any destructive device operation.
"""

import re
from collections.abc import Mapping
from typing import Any

from foundation.tradefed.common_utils import strip_ansi_codes


GSI_PARTITION_OPTIONS = frozenset({"gki", "vendor_img", "vendor_partition", "system_img", "misc_img"})

_ROCKUSB_CONNECTED_RE = re.compile(r"List of rockusb connected\s*\(\s*(\d+)\s*\)", re.I)
_ROCKUSB_ROW_RE = re.compile(
    r"\bDevNo\s*=\s*\d+[^\r\n]*?\bLocationID\s*=\s*([0-9A-Fa-f]+)\s+Mode\s*=\s*(Loader|Maskrom)\b",
    re.I,
)
_ROCKUSB_DETAIL_ROW_RE = re.compile(
    r"\bDevNo\s*=\s*\d+[^\r\n]*?\bLocationID\s*=\s*([0-9A-Fa-f]+)\s+Mode\s*=\s*(Loader|Maskrom)\b"
    r"(?:[^\r\n]*?\bSerialNo\s*=\s*([^\s\r\n]*))?",
    re.I,
)
_ROCKUSB_SERIAL_FIELD_RE = re.compile(r"\bSerialNo\s*=", re.I)
_ERASE_FLASH_OK_RE = re.compile(r"erase\s*flash\s*(?:ok|success(?:ful(?:ly)?)?)\b", re.I)
_UPGRADE_FIRMWARE_OK_RE = re.compile(r"upgrade\s*firmware\s*(?:ok|success(?:ful(?:ly)?)?)\b", re.I)


def parse_rockusb_ld_count(output: str) -> int | None:
    """Parse connected RockUSB device count from ``upgrade_tool ld`` output."""
    clean = strip_ansi_codes(output or "")
    match = _ROCKUSB_CONNECTED_RE.search(clean)
    return int(match.group(1)) if match else None


def parse_rockusb_ld_devices(output: str) -> list[dict[str, str]]:
    """Parse RockUSB rows (location_id, mode, serial) from ``upgrade_tool ld`` output."""
    clean = strip_ansi_codes(output or "")
    devices: list[dict[str, str]] = []
    for location_id, mode, serial in _ROCKUSB_DETAIL_ROW_RE.findall(clean):
        devices.append({
            "location_id": location_id.strip(),
            "mode": mode.strip().lower(),
            "serial": (serial or "").strip(),
        })
    return devices


def resolve_rockusb_target_location(
    output: str,
    serial: str = "",
    *,
    require_explicit_identity: bool = False,
) -> tuple[bool, str | None, bool]:
    """Resolve whether ``upgrade_tool`` can safely target ``serial`` from ``ld`` output.

    Returns ``(ready, location_id, fatal_ambiguity)``:
    - ``ready=True, location_id=<id>``: ``serial`` uniquely matches one ``Mode=Loader``
      (or ``maskrom:<LocationID>``) row with a valid ``LocationID`` so callers must
      pass ``-s <location_id>``.
    - ``ready=True, location_id=None``: single RockUSB device (``count == 1``) with
      either a matching ``SerialNo`` or no conflicting ``SerialNo`` column (only when
      ``require_explicit_identity=False``).
    - ``ready=False, fatal_ambiguity=True``: the listing cannot safely disambiguate
      by ``SerialNo`` (e.g. ``count > 1`` or ``require_explicit_identity=True`` with
      legacy ``ld`` lacking ``SerialNo=``, or duplicate matching serials), so polling
      must fail closed immediately.
    """
    clean = strip_ansi_codes(output or "")
    count = parse_rockusb_ld_count(clean)
    if count is None or count <= 0:
        return False, None, False
    devices = parse_rockusb_ld_devices(clean)
    target = (serial or "").strip()
    has_serial_column = bool(_ROCKUSB_SERIAL_FIELD_RE.search(clean))

    # 无串号 MaskROM 合成 ID（maskrom:<location_id|usb_bus_path>）：
    # 直接按 Mode=Maskrom + LocationID 精确定位，使 upgrade_tool -s <LocationID>
    # 闭环可用，同时在多设备场景下保持 fail-closed。
    if target.lower().startswith("maskrom:"):
        target_loc = target[len("maskrom:"):].strip()
        if not target_loc:
            return False, None, True
        loc_matches = [
            row for row in devices
            if row["mode"] == "maskrom" and row["location_id"] == target_loc
        ]
        if len(loc_matches) == 1:
            return True, loc_matches[0]["location_id"], False
        if len(loc_matches) > 1:
            return False, None, True
        if (
            not require_explicit_identity
            and count == 1
            and len(devices) == 1
            and devices[0]["mode"] == "maskrom"
            and "-" in target_loc
        ):
            return True, devices[0]["location_id"] or None, False
        return False, None, count > 1 or require_explicit_identity

    if count == 1 and not require_explicit_identity:
        if len(devices) == 1 and target:
            row_serial = devices[0]["serial"]
            if row_serial and row_serial != target:
                return False, None, False
        return True, None, False

    if not target or not has_serial_column or len(devices) != count:
        return False, None, True
    matches = [row for row in devices if row["serial"] == target and row["mode"] == "loader" and row["location_id"]]
    if len(matches) == 1:
        return True, matches[0]["location_id"], False
    if len(matches) > 1:
        return False, None, True
    return False, None, False


def parse_single_rockusb_location(output: str) -> tuple[str, str] | None:
    """Fail closed on ambiguous, malformed, or serial-less extra devices in ``upgrade_tool ld``."""
    clean = strip_ansi_codes(output or "")
    count = parse_rockusb_ld_count(clean)
    rows = _ROCKUSB_ROW_RE.findall(clean)
    if count != 1 or len(rows) != 1:
        return None
    return rows[0][0], rows[0][1].lower()


def is_rockusb_ld_empty(output: str) -> bool:
    """Return True only when ``upgrade_tool ld`` explicitly reports 0 connected devices."""
    return parse_rockusb_ld_count(output) == 0


def confirm_upgrade_tool_stage_output(stage: str, output: str) -> bool:
    """Verify explicit success text in ``upgrade_tool`` output for destructive flash stages."""
    clean = strip_ansi_codes(output or "")
    if stage == "ERASE_FLASH":
        return bool(_ERASE_FLASH_OK_RE.search(clean))
    if stage in {"UPGRADE_FIRMWARE", "FLASHING"}:
        return bool(_UPGRADE_FIRMWARE_OK_RE.search(clean))
    return True


def format_rockusb_loader_listing_error(
    output: str,
    *,
    ok: bool,
    count: int | None,
) -> str:
    """Preserve raw rkdeveloptool/upgrade_tool listing in loader-count failures."""
    count_label = str(count) if count is not None else "unknown"
    listing = strip_ansi_codes(output or "").strip()[:800]
    return (
        f"expected exactly one RockUSB loader device on Worker "
        f"(count={count_label}, rkdeveloptool_ok={ok}):\n"
        f"{listing or '(no rkdeveloptool output)'}"
    )


def validate_staged_firmware_options(options: Mapping[str, Any], *, gsi: bool = False) -> None:
    if not isinstance(options, Mapping):
        raise ValueError("Firmware options must be an object")
    if "erase_flash" in options and options["erase_flash"] is not False:
        raise ValueError(
            "Staged firmware does not support erase_flash; use the elevated local USB firmware entry"
        )
    if not gsi and GSI_PARTITION_OPTIONS.intersection(options):
        raise ValueError("Staged full-image firmware does not support GSI partition options")


def debug_boot_image_name(gki: bool) -> str:
    """Canonical debug boot image filename for GKI vs non-GKI builds."""
    return "vendor_boot-debug.img" if gki is not False else "boot-debug.img"


def gsi_partition_targets(hashes: Mapping[str, str], gki: bool) -> dict[str, str]:
    """Canonical requested partition names, independent of upload filenames."""
    if type(gki) is not bool or not hashes or set(hashes) - {"system", "vendor"}:
        raise ValueError("Invalid GSI partition identity")
    if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
           for value in hashes.values()):
        raise ValueError("Invalid GSI image digest")
    return {kind: "system" if kind == "system" else ("vendor_boot" if gki else "boot")
            for kind in hashes}


def validate_gsi_execution_receipt(result: Mapping[str, Any], hashes: Mapping[str, str],
                                   gki: bool, serial: str, usb_port: str) -> dict:
    """Validate Worker-observed input bytes and successful partition operation.

    A successful fastboot command is execution evidence, NOT partition readback.
    Keep the distinction explicit in the report and reject old incomplete receipts.
    """
    targets = gsi_partition_targets(hashes, gki)
    receipt = result.get("partition_execution")
    if (not isinstance(receipt, dict) or receipt.get("version") != 1
            or receipt.get("sha256") != hashes or receipt.get("targets") != targets
            or receipt.get("serial") != serial.split(":", 1)[-1]
            or not usb_port or receipt.get("usb_port_path") != usb_port
            or result.get("success") is not True or result.get("exit_code") != 0
            or receipt.get("verification") != "fastboot_exit_confirmed"):
        raise ValueError("GSI Worker execution evidence missing or conflicting")
    from foundation.net.remote_execution import device_result_unconfirmed

    if device_result_unconfirmed(result):
        raise ValueError("GSI Worker exit is unconfirmed")
    return dict(receipt)
