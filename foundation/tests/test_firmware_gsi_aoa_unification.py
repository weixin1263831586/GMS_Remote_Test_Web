"""Unit tests for unified firmware, GSI, and AOA recovery foundation helpers."""

from __future__ import annotations

from foundation.aoa.recovery_policy import (
    AOA_CORE_WORKER_CAPABILITIES,
    check_worker_aoa_base_capabilities,
    check_worker_aoa_profile_capabilities,
    classify_post_burn_aoa_stage,
    extract_device_aoa_context,
    format_post_burn_aoa_failure,
)
from foundation.devices.fastboot_workflow import (
    build_gsi_burn_argv,
    diagnose_gsi_burn_failure,
)
from foundation.devices.firmware_flash_policy import (
    confirm_upgrade_tool_stage_output,
    format_rockusb_loader_listing_error,
    is_rockusb_ld_empty,
    parse_rockusb_ld_count,
    parse_rockusb_ld_devices,
    parse_single_rockusb_location,
    resolve_rockusb_target_location,
)


def test_rockusb_ld_parsers_handle_ansi_counts_and_fail_closed() -> None:
    single = (
        "\x1b[32mList of rockusb connected(1)\x1b[0m\n"
        "DevNo=1\tVid=0x2207,Pid=0x351a,LocationID=110\tMode=Loader\n"
    )
    assert parse_rockusb_ld_count(single) == 1
    assert parse_single_rockusb_location(single) == ("110", "loader")
    assert not is_rockusb_ld_empty(single)

    empty = "List of rockusb connected(0)\n"
    assert parse_rockusb_ld_count(empty) == 0
    assert is_rockusb_ld_empty(empty)
    assert parse_single_rockusb_location(empty) is None

    ambiguous = single.replace("(1)", "(2)")
    assert parse_rockusb_ld_count(ambiguous) == 2
    assert parse_single_rockusb_location(ambiguous) is None


def test_resolve_rockusb_target_location_disambiguates_serial_and_fails_closed() -> None:
    mixed = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=RK3588GMS1\n"
        "DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=16\tMode=Maskrom\tSerialNo=\n"
    )
    assert parse_rockusb_ld_devices(mixed) == [
        {"location_id": "27", "mode": "loader", "serial": "RK3588GMS1"},
        {"location_id": "16", "mode": "maskrom", "serial": ""},
    ]
    assert resolve_rockusb_target_location(mixed, serial="RK3588GMS1") == (True, "27", False)
    assert resolve_rockusb_target_location(mixed, serial="OTHER") == (False, None, False)

    no_serial_multi = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350a,LocationID=101\tMode=Loader\n"
        "DevNo=2\tVid=0x2207,Pid=0x350a,LocationID=102\tMode=Loader\n"
    )
    assert resolve_rockusb_target_location(no_serial_multi, serial="RK3588GMS1") == (False, None, True)

    wrong_single = (
        "List of rockusb connected(1)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=RK3588GMS2\n"
    )
    assert resolve_rockusb_target_location(wrong_single, serial="RK3588GMS1") == (False, None, False)


def test_upgrade_tool_stage_output_and_listing_error() -> None:
    assert confirm_upgrade_tool_stage_output("ERASE_FLASH", "Erase flash ok.")
    assert not confirm_upgrade_tool_stage_output("ERASE_FLASH", "Erase flash failed.")
    assert confirm_upgrade_tool_stage_output("UPGRADE_FIRMWARE", "Upgrade firmware ok.")
    assert not confirm_upgrade_tool_stage_output("UPGRADE_FIRMWARE", "Download failed")

    msg = format_rockusb_loader_listing_error("List of rockusb connected(2)", ok=True, count=2)
    assert "count=2" in msg
    assert "rkdeveloptool_ok=True" in msg
    assert "List of rockusb connected(2)" in msg


def test_build_gsi_burn_argv_and_failure_diagnosis() -> None:
    worker_argv = build_gsi_burn_argv(
        "/opt/run_GSI_Burn.sh",
        "RK3572",
        "board:unlock",
        system_img="/tmp/system.img",
        misc_img="/opt/misc.img",
        vendor_img="/tmp/boot.img",
        gki=True,
        defer_reboot=False,
    )
    assert worker_argv == [
        "/opt/run_GSI_Burn.sh",
        "RK3572",
        "board:unlock",
        "/tmp/system.img",
        "/opt/misc.img",
        "vendor_boot",
        "/tmp/boot.img",
    ]

    ssh_argv = build_gsi_burn_argv(
        "/remote/run_GSI_Burn.sh",
        "RK3572",
        "at-unlock-vboot",
        system_img="/remote/system.img",
        misc_img="/remote/misc.img",
        vendor_img="",
        defer_reboot=True,
    )
    assert ssh_argv == [
        "env",
        "GMS_GSI_DEFER_REBOOT=1",
        "/remote/run_GSI_Burn.sh",
        "RK3572",
        "at-unlock-vboot",
        "/remote/system.img",
        "/remote/misc.img",
    ]

    assert "Bootloader" in diagnose_gsi_burn_failure("FAILED (remote: Command not available on locked devices)")
    assert "Fastbootd" in diagnose_gsi_burn_failure("FAILED (remote: partition should be flashed in fastbootd)")


def test_aoa_context_and_post_burn_classification() -> None:
    device = {
        "serial": "ABC",
        "model": "RK3572",
        "properties": {
            "android_version": "15",
            "display": "1920x1080",
            "aoa_context": {"fingerprint": "rk/test"},
        },
    }
    ctx = extract_device_aoa_context(device)
    assert ctx["fingerprint"] == "rk/test"
    assert ctx["model"] == "RK3572"
    assert ctx["release"] == "15"
    assert ctx["display"] == "1920x1080"

    assert classify_post_burn_aoa_stage({"success": True, "replay_completed": True}) == ("ADB_READY", True)
    assert classify_post_burn_aoa_stage({"success": False, "replay_completed": True}) == (
        "REPLAY_DONE_ADB_UNAVAILABLE",
        True,
    )
    assert classify_post_burn_aoa_stage({"success": False, "replay_completed": False}) == (
        "AOA_RECOVERY_FAILED",
        False,
    )
    assert "无需重新烧写或回放" in format_post_burn_aoa_failure("unauthorized", replay_completed=True)
    assert "单独调试 AOA" in format_post_burn_aoa_failure("timeout", replay_completed=False)


def test_worker_aoa_capability_gates_cover_base_and_profile_requirements() -> None:
    base = dict.fromkeys(AOA_CORE_WORKER_CAPABILITIES, True)
    assert check_worker_aoa_base_capabilities(base, locale="en") is None
    assert "firmware AOA recovery" in (
        check_worker_aoa_base_capabilities(base, require_firmware_recovery=True, locale="en") or ""
    )
    assert "staged AOA recovery" in (
        check_worker_aoa_base_capabilities(base, require_staged_recovery=True, locale="en") or ""
    )
    assert "GSI execution evidence" in (
        check_worker_aoa_base_capabilities(base, require_gsi_evidence=True, locale="en") or ""
    )
    assert "Worker" in (
        check_worker_aoa_base_capabilities(
            {**base, "aoa_usb_hid_v1": False}, require_firmware_recovery=True, locale="zh",
        ) or ""
    )

    assert "mapping protocol" in (
        check_worker_aoa_profile_capabilities(
            base, mappings=({"aoa_touch_mapping": {"version": 1}},), locale="en",
        ) or ""
    )
    assert "semantic" in (
        check_worker_aoa_profile_capabilities(
            base, mappings=({"aoa_semantic_plan": {"version": 1}},), locale="en",
        ) or ""
    )
    assert "单条" in (
        check_worker_aoa_profile_capabilities(
            base, hid_options=({"aoa_hid_session_mode": "per_command"},), locale="zh",
        ) or ""
    )
    full = {
        **base,
        "aoa_semantic_v1": True,
        "aoa_affine_mapping_v2": True,
        "aoa_per_command_v1": True,
    }
    assert check_worker_aoa_profile_capabilities(
        full,
        hid_options=({"aoa_hid_session_mode": "per_command"},),
        mappings=({"aoa_semantic_plan": {"version": 1}, "aoa_touch_mapping": {"version": 1}},),
        locale="en",
    ) is None
