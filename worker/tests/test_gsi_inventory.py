from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from foundation.proc.command_result import CommandResult
from worker.android_inspection import _product_mount_is_rw, validate_export_path
from worker.device_actions import browse_directory, copy_image_into, flash_gsi
from worker.suite_actions import scan_suites, suite_details


def test_browse_directory_lists_entries_with_metadata(tmp_path: Path) -> None:
    (tmp_path / "images" / "nested").mkdir(parents=True)
    (tmp_path / "images" / "gsi.img").write_bytes(b"abc")

    result = browse_directory(str(tmp_path / "images"))

    assert result["path"] == str((tmp_path / "images").resolve())
    assert [(item["name"], item["type"]) for item in result["files"]] == [
        ("nested", "directory"),
        ("gsi.img", "file"),
    ]


def test_browse_directory_defaults_to_suite_root(tmp_path: Path) -> None:
    suite_root = tmp_path / "GMS-Suite"
    suite_root.mkdir()
    (suite_root / "android-cts").mkdir()

    result = browse_directory("", default_path=suite_root)

    assert result["path"] == str(suite_root.resolve())
    assert [item["name"] for item in result["files"]] == ["android-cts"]


def test_browse_directory_falls_back_to_home_without_default(tmp_path: Path) -> None:
    with patch("worker.device_actions.Path.home", return_value=tmp_path):
        result = browse_directory("")

    assert result["path"] == str(tmp_path.resolve())


def test_copy_image_into_reports_size_and_sha256(tmp_path: Path) -> None:
    source = tmp_path / "a.img"
    source.write_bytes(b"12345")
    target = tmp_path / "staging" / "system.img"
    target.parent.mkdir(parents=True)

    staged = copy_image_into(source, target, 1024)

    assert staged["size_bytes"] == 5
    assert staged["sha256"] == hashlib.sha256(b"12345").hexdigest()
    assert target.read_bytes() == b"12345"


def test_copy_image_into_enforces_size_limit(tmp_path: Path) -> None:
    source = tmp_path / "big.img"
    source.write_bytes(b"0" * 16)
    with pytest.raises(ValueError, match="staging limit"):
        copy_image_into(source, tmp_path / "out.img", 8)


def test_suite_detection_covers_verifier_launcher() -> None:
    """CTS Verifier 的主机端启动器也应被识别为可部署套件。"""
    verifier = Path(
        "/suites/android-cts-verifier-17_r1/android-cts-verifier/"
        "android-cts-v-host/tools/cts-v-host-tradefed"
    )
    assert suite_details(verifier) == ("CTS_V", "17_r1")
    regular = Path("/suites/android-cts-17_r1/android-cts/tools/cts-tradefed")
    assert suite_details(regular) == ("CTS", "17_r1")


def test_scan_suites_reports_verifier_launcher(tmp_path: Path) -> None:
    tools = tmp_path / "android-cts-verifier-17_r1" / "android-cts-verifier" / "android-cts-v-host" / "tools"
    tools.mkdir(parents=True)
    launcher = tools / "cts-v-host-tradefed"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    config = SimpleNamespace(suite_roots=[tmp_path])
    suites = scan_suites(config)
    assert [(s["suite_type"], s["suite_version"], s["available"]) for s in suites] == [
        ("CTS_V", "17_r1", True)
    ]


def test_scan_suites_prunes_results_logs_testcases_and_jdk(tmp_path: Path) -> None:
    from worker.suite_actions import tradefed_launcher_families

    suite_dir = tmp_path / "android-cts-17_r3" / "android-cts"
    tools = suite_dir / "tools"
    tools.mkdir(parents=True)
    launcher = tools / "cts-tradefed"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)

    for pruned in ("results", "logs", "testcases", "jdk"):
        decoy_dir = suite_dir / pruned / "2026.12.25_run"
        decoy_dir.mkdir(parents=True)
        decoy = decoy_dir / "gts-tradefed"
        decoy.write_text("#!/bin/sh\n", encoding="utf-8")
        decoy.chmod(0o755)

    config = SimpleNamespace(suite_roots=[tmp_path])
    suites = scan_suites(config)
    assert [(s["suite_type"], s["suite_version"]) for s in suites] == [("CTS", "17_r3")]
    assert tradefed_launcher_families([tmp_path]) == {"cts"}


def test_worker_gsi_uses_python_preparation_and_thin_script(tmp_path: Path) -> None:
    firmware_dir = tmp_path / "firmware"
    firmware_dir.mkdir()
    system_img = firmware_dir / "system.img"
    vendor_img = firmware_dir / "vendor.img"
    system_img.write_bytes(b"system")
    vendor_img.write_bytes(b"vendor")
    config = SimpleNamespace(data_root=tmp_path)
    prepared = SimpleNamespace(oem_argument=lambda action: "board:unlock")
    completed = CommandResult(stdout="done")

    with (
        patch(
            "worker.device_actions.probe_devices",
            return_value=[{"serial": "RK3572GMS1"}],
        ),
        patch("worker.device_actions.FastbootPreparer") as preparer,
        patch(
            "worker.device_actions.run_local_command",
            return_value=completed,
        ) as run,
    ):
        preparer.return_value.prepare_gsi_fastbootd.return_value = prepared
        result = flash_gsi(
            config,
            system_img,
            vendor_img,
            ["RK3572GMS1"],
            gki=False,
        )

    argv = run.call_args.args[0]
    assert argv[1:5] == [
        "RK3572GMS1",
        "board:unlock",
        str(system_img),
        str(Path("tools/misc.img").resolve()),
    ]
    assert argv[5:] == ["boot", str(vendor_img)]
    assert result["success"] is True


def test_worker_gsi_accepts_vendor_only_image(tmp_path: Path) -> None:
    firmware_dir = tmp_path / "firmware"
    firmware_dir.mkdir()
    vendor_img = firmware_dir / "vendor_boot.img"
    vendor_img.write_bytes(b"vendor")
    config = SimpleNamespace(data_root=tmp_path)
    prepared = SimpleNamespace(oem_argument=lambda action: "board:unlock")

    with (
        patch(
            "worker.device_actions.probe_devices",
            return_value=[{"serial": "RK3572GMS1"}],
        ),
        patch("worker.device_actions.FastbootPreparer") as preparer,
        patch(
            "worker.device_actions.run_local_command",
            return_value=CommandResult(stdout="done"),
        ) as run,
    ):
        preparer.return_value.prepare_gsi_fastbootd.return_value = prepared
        result = flash_gsi(config, None, vendor_img, ["RK3572GMS1"], gki=True)

    argv = run.call_args.args[0]
    assert argv[3] == ""
    assert argv[5:] == ["vendor_boot", str(vendor_img)]
    assert result["success"] is True


def test_browse_directory_is_confined_to_allowed_roots(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    (allowed / "inner").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    result = browse_directory(str(allowed), allowed_roots=[allowed])
    assert result["path"] == str(allowed.resolve())

    with pytest.raises(ValueError, match="outside Worker-allowed browse roots"):
        browse_directory(str(outside), allowed_roots=[allowed])
    # 未传 default_path 时回落主目录，同样不允许逃出白名单。
    with pytest.raises(ValueError, match="outside Worker-allowed browse roots"):
        browse_directory("", allowed_roots=[allowed])


def test_copy_image_into_rejects_sources_outside_allowed_roots(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    source = allowed / "system.img"
    source.write_bytes(b"12345")

    staged = copy_image_into(source, tmp_path / "out.img", 1024, allowed_roots=[allowed])
    assert staged["size_bytes"] == 5

    secret = tmp_path / "secret.img"
    secret.write_bytes(b"x")
    with pytest.raises(ValueError, match="outside Worker-allowed roots"):
        copy_image_into(secret, tmp_path / "out2.img", 1024, allowed_roots=[allowed])
    assert not (tmp_path / "out2.img").exists()


def test_ats_gsi_execution_receipt_binds_bytes_and_target(tmp_path):
    from foundation.devices.firmware_flash_policy import validate_gsi_execution_receipt

    firmware_dir = tmp_path / "firmware"
    firmware_dir.mkdir()
    vendor = firmware_dir / "vendor.img"
    vendor.write_bytes(b"vendor")
    hashes = {"vendor": hashlib.sha256(b"vendor").hexdigest()}
    prepared = SimpleNamespace(oem_argument=lambda action: "board:unlock")
    with (
        patch("worker.device_actions.probe_devices",
              return_value=[{"serial": "ABC", "properties": {"usb": "1-2"}}]),
        patch("worker.device_actions.FastbootPreparer") as preparer,
        patch("worker.device_actions.run_local_command", return_value=CommandResult(stdout="done")),
    ):
        preparer.return_value.prepare_gsi_fastbootd.return_value = prepared
        result = flash_gsi(SimpleNamespace(data_root=tmp_path), None, vendor, ["w:ABC"], gki=False,
                           usb_port_path="1-2", expected_sha256=hashes, validate_fencing=lambda: None)
    receipt = validate_gsi_execution_receipt(result, hashes, False, "w:ABC", "1-2")
    assert receipt["targets"] == {"vendor": "boot"}
    assert receipt["verification"] == "fastboot_exit_confirmed"
    with pytest.raises(ValueError, match="execution evidence"):
        validate_gsi_execution_receipt(result, hashes, True, "w:ABC", "1-2")
    with pytest.raises(ValueError, match="execution evidence"):
        validate_gsi_execution_receipt(result, hashes, False, "w:ABC", "1-3")


def test_export_path_accepts_canonical_apk_path():
    assert validate_export_path("/system/app/Settings/Settings.apk") == (
        "/system/app/Settings/Settings.apk"
    )


@pytest.mark.parametrize("bad", [
    "/system/app/x;reboot/x.apk",
    "/system/app/$(reboot)/x.apk",
    "/system/app/`id`/x.apk",
    "/system/app/a b/x.apk",
    "/system/app/a|b/x.apk",
    "/system/app/a&b/x.apk",
    "/system/app/a>b/x.apk",
    "/system/app/*.apk",
    "/system/app/it's/x.apk",
])
def test_export_path_rejects_shell_metacharacters(bad):
    with pytest.raises(ValueError):
        validate_export_path(bad)


_MOUNT_OUTPUT_RW = "\n".join([
    "/dev/block/by-name/system on /system type ext4 (ro,seclabel,relatime)",
    "tmpfs on /product type tmpfs (rw,seclabel,relatime,size=...)",
    "/dev/block/by-name/metadata on /metadata type ext4 (rw,seclabel,nosuid,nodev)",
])


def test_product_mount_is_rw_strips_parenthesized_options():
    # 旧实现对 "(rw" 整串做成员判断恒为 False；必须剥括号后精确匹配。
    assert _product_mount_is_rw(_MOUNT_OUTPUT_RW) is True


def test_product_mount_is_rw_false_for_ro_product():
    output = ("/dev/block/by-name/product on /product type ext4 "
              "(ro,seclabel,relatime)")
    assert _product_mount_is_rw(output) is False


def test_product_mount_is_rw_no_product_mount():
    output = "/dev/block/by-name/system on /system type ext4 (rw,seclabel)"
    assert _product_mount_is_rw(output) is False
