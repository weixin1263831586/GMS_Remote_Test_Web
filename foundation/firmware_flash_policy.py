"""Shared admission rules for persisted Cluster firmware commands.

An elevated interactive local USB erase is not interchangeable with a staged
firmware upgrade. Persisted commands must reject unsupported intent before
downloading an image or dispatching any destructive device operation.
"""

from collections.abc import Mapping
from typing import Any


GSI_PARTITION_OPTIONS = frozenset({"gki", "vendor_img", "vendor_partition", "system_img", "misc_img"})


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
    import re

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
    from foundation.remote_execution import device_result_unconfirmed

    if device_result_unconfirmed(result):
        raise ValueError("GSI Worker exit is unconfirmed")
    return dict(receipt)
