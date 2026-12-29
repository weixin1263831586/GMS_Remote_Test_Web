"""Unit tests for unified USB classification, full-protocol USBMonitor, and event diffusion."""

from __future__ import annotations

from pathlib import Path

from foundation.devices.usb_classification import (
    ROCKUSB_HEALTHY_FUNCTION_PIDS,
    is_maskrom_synthetic_id,
    is_rockusb_flash_active,
    is_rockusb_loader_usb,
    normalize_protocol_state,
    parse_maskrom_synthetic_id,
    probe_maskrom_upgrade_tool,
    probe_sysfs_usb_devices,
    rockusb_flash_guard,
    rockusb_loader_vid_pids,
)
from foundation.devices.usb_monitor import (
    USBMonitor,
    diff_device_snapshots,
    normalize_device_snapshot,
)


def _write_usb_node(
    root: Path,
    name: str,
    *,
    vendor: str,
    product: str,
    serial: str = "",
    product_name: str = "",
    interface_class: str = "",
) -> None:
    node = root / name
    node.mkdir(parents=True, exist_ok=True)
    (node / "idVendor").write_text(vendor, encoding="utf-8")
    (node / "idProduct").write_text(product, encoding="utf-8")
    if serial:
        (node / "serial").write_text(serial, encoding="utf-8")
    if product_name:
        (node / "product").write_text(product_name, encoding="utf-8")
    if interface_class:
        iface = root / f"{name}:1.0"
        iface.mkdir(parents=True, exist_ok=True)
        (iface / "bInterfaceClass").write_text(interface_class, encoding="utf-8")


def test_rockusb_loader_pids_include_rk3572_and_rk3576_and_exclude_healthy() -> None:
    default_pids = rockusb_loader_vid_pids({})
    assert "351a" in default_pids
    assert "350e" in default_pids
    assert "0006" not in default_pids
    assert is_rockusb_loader_usb("2207", "350e", "") is True
    assert is_rockusb_loader_usb("2207", "351a", "") is True
    for healthy in ROCKUSB_HEALTHY_FUNCTION_PIDS:
        assert is_rockusb_loader_usb("2207", healthy, "USB download gadget") is False


def test_worker_and_controller_share_same_rockusb_classifier(tmp_path: Path) -> None:
    from features.devices import rockusb as controller_rockusb
    from worker import device_actions as worker_actions

    assert worker_actions.probe_sysfs_usb_devices is probe_sysfs_usb_devices
    assert controller_rockusb.rockusb_loader_vid_pids is rockusb_loader_vid_pids
    _write_usb_node(tmp_path, "1-9", vendor="2207", product="350e", serial="RK3576_SHARED")
    found = worker_actions._probe_usb_only_devices(set(), sysfs_root=tmp_path)
    assert len(found) == 1
    assert found[0]["serial"] == "RK3576_SHARED"
    assert found[0]["state"] == "rockusb-loader"


def test_probe_sysfs_detects_loader_usb_only_and_serialless_maskrom(tmp_path: Path) -> None:
    # 1. RK3576 Loader with serial (PID 350e, no product string)
    _write_usb_node(tmp_path, "1-2", vendor="2207", product="350e", serial="RK3576LOADER")
    # 2. Serial-less MaskROM blank board
    _write_usb_node(tmp_path, "1-3", vendor="2207", product="351a", product_name="MaskROM")
    # 3. Android USB-only AOA candidate
    _write_usb_node(
        tmp_path, "1-4", vendor="18d1", product="4ee1",
        serial="AOA001", interface_class="ff",
    )
    # 4. FTDI UART dongle must be excluded
    _write_usb_node(
        tmp_path, "1-5", vendor="0403", product="6001",
        serial="FTDI001", interface_class="ff",
    )
    # 5. Already known ADB serial must be excluded
    _write_usb_node(tmp_path, "1-6", vendor="2207", product="0006", serial="KNOWN_ADB")

    found = probe_sysfs_usb_devices(
        known_serials={"KNOWN_ADB"},
        sysfs_root=tmp_path,
        include_maskrom_without_serial=True,
        maskrom_probe=lambda: [{"location_id": "103", "mode": "maskrom", "serial": ""}],
    )
    by_serial = {item["serial"]: item for item in found}

    assert set(by_serial) == {"RK3576LOADER", "maskrom:103", "AOA001"}
    assert by_serial["RK3576LOADER"]["state"] == "rockusb-loader"
    assert by_serial["maskrom:103"]["state"] == "rockusb-maskrom"
    assert is_maskrom_synthetic_id("maskrom:103") is True
    assert by_serial["maskrom:103"]["properties"]["location_id"] == "103"
    assert by_serial["AOA001"]["state"] == "usb_only"


def test_usb_monitor_detects_in_place_protocol_transitions() -> None:
    snapshots = [
        {"DEV1": "adb"},
        {"DEV1": "fastboot"},
        {"DEV1": "fastboot"},
        {"DEV1": "rockusb-loader"},
        {"DEV1": "rockusb-loader"},
    ]
    idx = {"i": 0}

    def getter():
        val = snapshots[min(idx["i"], len(snapshots) - 1)]
        idx["i"] += 1
        return val

    events: list[tuple[dict[str, str], dict]] = []
    monitor = USBMonitor(
        device_getter=getter,
        on_snapshot_changed=lambda snap, diff: events.append((snap, diff)),
        use_udev=False,
        debounce_count=2,
        min_check_interval=0.0,
    )
    monitor._current_snapshot = normalize_device_snapshot(getter())  # DEV1: adb

    # First observation of fastboot is debounced (1/2)
    assert monitor._check_and_notify_devices(force=True) is False
    assert events == []
    # Second observation confirms fastboot transition (2/2)
    assert monitor._check_and_notify_devices(force=True) is True
    assert len(events) == 1
    assert events[0][0] == {"DEV1": "fastboot"}
    assert events[0][1]["state_changed"] == {"DEV1": {"from": "adb", "to": "fastboot"}}
    assert events[0][1]["connected"] == []
    assert events[0][1]["disconnected"] == []

    # Transition fastboot -> rockusb-loader
    assert monitor._check_and_notify_devices(force=True) is False
    assert monitor._check_and_notify_devices(force=True) is True
    assert events[1][1]["state_changed"] == {"DEV1": {"from": "fastboot", "to": "rockusb-loader"}}


def test_diff_device_snapshots_and_worker_list_normalization() -> None:
    snap = normalize_device_snapshot([
        {"serial": "A1", "state": "available"},
        {"serial": "B2", "state": "loader"},
        {"serial": "C3", "state": "usb-only"},
    ])
    assert snap == {"A1": "adb", "B2": "rockusb-loader", "C3": "usb_only"}
    diff = diff_device_snapshots({"A1": "adb"}, snap)
    assert diff == {
        "connected": ["B2", "C3"],
        "disconnected": [],
        "state_changed": {},
        "changed": True,
    }


def test_normalize_protocol_state_collapses_business_occupancy() -> None:
    for adb_alias in ("adb", "device", "online", "available", "allocated", "busy"):
        assert normalize_protocol_state(adb_alias) == "adb"
    assert normalize_protocol_state("fastboot") == "fastboot"
    assert normalize_protocol_state("loader") == "rockusb-loader"
    assert normalize_protocol_state("rockusb-loader") == "rockusb-loader"
    assert normalize_protocol_state("maskrom") == "rockusb-maskrom"
    assert normalize_protocol_state("rockusb-maskrom") == "rockusb-maskrom"
    assert normalize_protocol_state("usb-only") == "usb_only"
    assert normalize_protocol_state("usb_only") == "usb_only"
    assert parse_maskrom_synthetic_id("maskrom:112") == "112"
    assert parse_maskrom_synthetic_id("DEV123") is None


def test_rockusb_flash_guard_suppresses_upgrade_tool_ld_probe(monkeypatch) -> None:
    import foundation.devices.usb_classification as mod

    called = {"count": 0}

    def _boom(*_args, **_kwargs):
        called["count"] += 1
        raise AssertionError("upgrade_tool ld must not run while rockusb_flash_guard is active")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/upgrade_tool")
    assert is_rockusb_flash_active() is False
    with rockusb_flash_guard():
        assert is_rockusb_flash_active() is True
        probe_maskrom_upgrade_tool(cache_ttl=0.0)
    assert is_rockusb_flash_active() is False
    assert called["count"] == 0


def test_resolve_rockusb_target_location_supports_maskrom_synthetic_id() -> None:
    from foundation.devices.firmware_flash_policy import resolve_rockusb_target_location

    ld_multi = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350e,LocationID=101\tMode=Loader\tSerialNo=SER1\n"
        "DevNo=2\tVid=0x2207,Pid=0x351a,LocationID=205\tMode=Maskrom\n"
    )
    ready, loc, fatal = resolve_rockusb_target_location(ld_multi, "maskrom:205")
    assert (ready, loc, fatal) == (True, "205", False)

    ready2, loc2, fatal2 = resolve_rockusb_target_location(ld_multi, "maskrom:999")
    assert (ready2, loc2, fatal2) == (False, None, True)


def test_remote_protocol_snapshot_uses_single_ssh_roundtrip() -> None:
    from features.devices.manager import DeviceManager
    from foundation.proc.command_result import CommandResult

    commands: list[str] = []

    class FakeSSH:
        def get_connection(self, _cfg):
            return object()

        def execute_command(self, _ssh, cmd, timeout=10):
            commands.append(cmd)
            stdout = (
                "__ADB__\n"
                "List of devices attached\n"
                "ADB001\tdevice\n"
                "\n__FASTBOOT__\n"
                "FB002\tfastboot\n"
                "\n__ROCKUSB__\n"
                "350e\tRK003\tUSB download gadget\n"
            )
            return CommandResult(stdout=stdout, stderr="", code=0)

        def return_connection(self, _ssh):
            pass

    class FakeConfig:
        def load_config(self):
            return {"ubuntu_host": "10.0.0.99"}

    mgr = DeviceManager(ssh_manager=FakeSSH(), config_manager=FakeConfig())
    snap = mgr.get_protocol_snapshot()
    assert len(commands) == 1
    assert snap == {
        "ADB001": "adb",
        "FB002": "fastboot",
        "RK003": "rockusb-loader",
    }


def test_remote_protocol_snapshot_fails_closed_on_nonzero_adb_rc() -> None:
    from features.devices.manager import DeviceManager
    from foundation.proc.command_result import CommandResult

    responses = [
        (
            "__ADB__\n"
            "List of devices attached\n"
            "ADB001\tdevice\n"
            "\n__ADB_RC__=0\n"
            "__FASTBOOT__\n"
            "\n__ROCKUSB__\n"
        ),
        (
            "__ADB__\n"
            "\n__ADB_RC__=1\n"
            "__FASTBOOT__\n"
            "\n__ROCKUSB__\n"
            "350e\tADB001\tUSB download gadget\n"
        ),
    ]
    idx = {"i": 0}

    class FakeSSH:
        def get_connection(self, _cfg):
            return object()

        def execute_command(self, _ssh, _cmd, timeout=10):
            stdout = responses[idx["i"]]
            idx["i"] += 1
            return CommandResult(stdout=stdout, stderr="", code=0)

        def return_connection(self, _ssh):
            pass

    class FakeConfig:
        def load_config(self):
            return {"ubuntu_host": "10.0.0.99"}

    mgr = DeviceManager(ssh_manager=FakeSSH(), config_manager=FakeConfig())
    assert mgr.get_protocol_snapshot() == {"ADB001": "adb"}
    # Non-zero __ADB_RC__ must keep last known snapshot instead of clearing or misclassifying as loader.
    assert mgr.get_protocol_snapshot() == {"ADB001": "adb"}


def test_usbip_device_flash_protocols_supports_maskrom_synthetic_id(monkeypatch) -> None:
    from features.firmware import usbip_transport
    from foundation.proc.command_result import CommandResult

    class _FakeSSHManager:
        def execute_command(self, _ssh, _cmd, timeout=8):
            return CommandResult(stdout="", stderr="", code=0)

    monkeypatch.setattr(usbip_transport.runtime.get_runtime(), "ssh_manager", _FakeSSHManager())
    monkeypatch.setattr(
        usbip_transport,
        "probe_rockusb_sysfs",
        lambda _mgr, _ssh, timeout=15: CommandResult(stdout="", stderr="", code=0),
    )
    monkeypatch.setattr(
        "foundation.devices.usb_classification.probe_sysfs_usb_devices",
        lambda **_kw: [{"serial": "maskrom:205", "state": "rockusb-maskrom"}],
    )
    protocols = usbip_transport.device_flash_protocols(object(), ["maskrom:205", "maskrom:999"])
    assert protocols == {"maskrom:205": "rockusb-maskrom", "maskrom:999": ""}
