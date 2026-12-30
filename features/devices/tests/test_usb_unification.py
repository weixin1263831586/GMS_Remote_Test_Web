"""Unit tests for unified USB classification, full-protocol USBMonitor, and event diffusion."""

from __future__ import annotations

from pathlib import Path

from foundation.devices.usb_classification import (
    ROCKUSB_HEALTHY_FUNCTION_PIDS,
    invalidate_maskrom_cache,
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

    monkeypatch.setattr(mod, "run_local_command", _boom)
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


def test_rockusb_loader_pids_cover_rk3588_and_serialless_maskrom_without_product(tmp_path: Path) -> None:
    default_pids = rockusb_loader_vid_pids({})
    for expected in ("350b", "350a", "350c", "350d", "330c", "320c"):
        assert expected in default_pids

    # Hardware-key RK3588 MaskROM often exposes neither iSerial nor iProduct.
    _write_usb_node(tmp_path, "1-8", vendor="2207", product="350b")
    found = probe_sysfs_usb_devices(
        known_serials=set(),
        sysfs_root=tmp_path,
        include_maskrom_without_serial=True,
        maskrom_probe=lambda: [],
    )
    assert len(found) == 1
    assert found[0]["serial"] == "maskrom:1-8"
    assert found[0]["state"] == "rockusb-maskrom"


def test_probe_maskrom_upgrade_tool_uses_bundled_binary_and_skips_empty_cache(monkeypatch) -> None:
    import foundation.devices.usb_classification as mod
    from foundation.proc.command_result import CommandResult

    invalidate_maskrom_cache()
    responses = [
        CommandResult(stdout="Did not find any rockusb device, please plug device in!\n", stderr="", code=0),
        CommandResult(
            stdout="List of rockusb connected(1)\nDevNo=1\tVid=0x2207,Pid=0x350b,LocationID=108\tMode=Maskrom\n",
            stderr="",
            code=0,
        ),
    ]
    calls = {"count": 0}

    def _fake_run(argv, timeout=3.0):
        assert argv[0].endswith("tools/upgrade_tool")
        assert argv[1:] == ["ld"]
        res = responses[min(calls["count"], len(responses) - 1)]
        calls["count"] += 1
        return res

    monkeypatch.setattr(mod, "run_local_command", _fake_run)
    # First probe returns empty — must NOT poison the 10s cache.
    assert probe_maskrom_upgrade_tool(cache_ttl=10.0) == []
    # Second probe immediately observes the newly enumerated MaskROM device.
    second = probe_maskrom_upgrade_tool(cache_ttl=10.0)
    assert calls["count"] == 2
    assert second == [{"location_id": "108", "mode": "maskrom", "serial": ""}]
    # Positive result IS cached within TTL until invalidated.
    assert probe_maskrom_upgrade_tool(cache_ttl=10.0) == second
    assert calls["count"] == 2
    invalidate_maskrom_cache()


def test_controller_and_worker_snapshots_prefer_sysfs_rockusb_over_ghost_adb(monkeypatch) -> None:
    from features.devices.manager import DeviceManager
    from worker import device_actions as worker_actions

    class _LocalCfg:
        def load_config(self):
            return {"ubuntu_host": ""}

    mgr = DeviceManager(config_manager=_LocalCfg())
    monkeypatch.setattr("features.devices.manager.is_local_execution_channel", lambda *_a, **_kw: True)
    monkeypatch.setattr(mgr, "get_connected_devices", lambda force_refresh=False: ["RK3588_GHOST"])
    monkeypatch.setattr(mgr, "get_fastboot_devices", lambda: [])
    monkeypatch.setattr(
        mgr,
        "get_local_usb_sysfs_devices",
        lambda exclude_serials=None: [
            {"serial": "RK3588_GHOST", "state": "rockusb-loader", "transport": "local_usb", "properties": {}},
        ],
    )
    assert mgr.get_protocol_snapshot() == {"RK3588_GHOST": "rockusb-loader"}

    monkeypatch.setattr(worker_actions, "_adb_daemon_suppressed", lambda: False)
    monkeypatch.setattr(
        worker_actions,
        "_run",
        lambda argv, env=None: (
            "List of devices attached\nRK3588_GHOST\tdevice usb:1-3\n"
            if argv[:2] == ["adb", "devices"]
            else ""
        ),
    )
    monkeypatch.setattr(
        worker_actions,
        "_probe_usb_only_devices",
        lambda _known: [
            {
                "serial": "RK3588_GHOST",
                "transport": "local_usb",
                "state": "rockusb-loader",
                "properties": {"usb": "1-3", "protocol": "rockusb-loader"},
            }
        ],
    )
    monkeypatch.setattr(worker_actions, "_remember_adb_probes", lambda _devs: None)
    probed = worker_actions.probe_devices(include_details=False, check_liveness=False)
    by_serial = {item["serial"]: item for item in probed}
    assert by_serial["RK3588_GHOST"]["state"] == "rockusb-loader"


def test_usb_monitor_check_until_stable_exits_early_after_confirmed_diff() -> None:
    calls = {"count": 0}

    def getter():
        calls["count"] += 1
        return {"DEV1": "rockusb-loader"}

    events = []
    monitor = USBMonitor(
        device_getter=getter,
        on_snapshot_changed=lambda snap, diff: events.append((snap, diff)),
        use_udev=False,
        debounce_count=2,
        min_check_interval=0.0,
    )
    monitor._running = True
    monitor._current_snapshot = {"DEV1": "adb"}
    monitor._check_until_stable(attempts=5, delay=0.01)

    assert len(events) == 1
    assert events[0][1]["state_changed"] == {"DEV1": {"from": "adb", "to": "rockusb-loader"}}
    # Confirmed on 2nd observation and exited early instead of running all 5 attempts.
    assert calls["count"] == 2


def test_usb_monitor_check_until_stable_bypasses_min_check_interval() -> None:
    calls = {"count": 0}

    def getter():
        calls["count"] += 1
        return {"DEV_LOADER": "rockusb-loader"}

    events = []
    monitor = USBMonitor(
        device_getter=getter,
        on_snapshot_changed=lambda snap, diff: events.append((snap, diff)),
        use_udev=False,
        debounce_count=2,
        min_check_interval=10.0,
    )
    monitor._running = True
    monitor._current_snapshot = {}
    # Simulate a check that just happened (within min_check_interval=10s).
    import time

    monitor._last_check_time = time.monotonic()
    monitor._check_until_stable(attempts=3, delay=0.01)

    assert len(events) == 1
    assert events[0][0] == {"DEV_LOADER": "rockusb-loader"}
    assert calls["count"] == 2


def test_probe_sysfs_distinguishes_serial_maskrom_and_serialless_loader(tmp_path: Path) -> None:
    # MaskROM with serial + product marker must report rockusb-maskrom.
    _write_usb_node(
        tmp_path, "1-7", vendor="2207", product="350b",
        serial="SN_MASKROM", product_name="MaskROM",
    )
    # Serial-less Loader device must report rockusb-loader when upgrade_tool says Mode=Loader.
    _write_usb_node(
        tmp_path, "1-8", vendor="2207", product="350e",
        product_name="USB download gadget",
    )
    found = probe_sysfs_usb_devices(
        known_serials=(),
        sysfs_root=tmp_path,
        include_maskrom_without_serial=True,
        maskrom_probe=lambda: [{"location_id": "108", "mode": "loader", "serial": ""}],
    )
    by_serial = {item["serial"]: item for item in found}
    assert by_serial["SN_MASKROM"]["state"] == "rockusb-maskrom"
    assert by_serial["SN_MASKROM"]["properties"]["protocol"] == "rockusb-maskrom"
    assert by_serial["maskrom:108"]["state"] == "rockusb-loader"
    assert by_serial["maskrom:108"]["properties"]["protocol"] == "rockusb-loader"


def test_worker_device_snapshot_excludes_offline_rows() -> None:
    import sqlite3

    from features.cluster.repository.inventory import ClusterInventoryRepositoryMixin

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE cluster_worker_devices (worker_id TEXT, serial TEXT, state TEXT)"
    )
    conn.executemany(
        "INSERT INTO cluster_worker_devices VALUES (?, ?, ?)",
        [
            ("w1", "OLD_OFFLINE", "offline"),
            ("w1", "LIVE_LOADER", "rockusb-loader"),
            ("w1", "LIVE_ADB", "available"),
        ],
    )
    snapshot = ClusterInventoryRepositoryMixin._worker_device_snapshot(conn, "w1")
    assert snapshot == {"LIVE_LOADER": "rockusb-loader", "LIVE_ADB": "adb"}


def test_legacy_config_usbip_vid_pids_never_drops_builtin_rockusb_loader_pids() -> None:
    legacy_cfg = {"usbip_vid_pids": ["2207:0006", "18d1:4d00", "2207:351a", "2207:350e"]}
    pids = rockusb_loader_vid_pids(legacy_cfg)
    assert "350b" in pids  # RK3588
    assert "350a" in pids  # RK3568
    assert "351a" in pids
    assert "350e" in pids
    assert "0006" not in pids


def test_usb_monitor_check_until_stable_confirms_late_loader_on_last_attempt() -> None:
    # Device only appears in Loader on the 5th (final) attempt; extra debounce
    # confirmation probe must confirm it instead of stranding at counter=1.
    observations = [{}, {}, {}, {}, {"RK3588_LATE": "rockusb-loader"}, {"RK3588_LATE": "rockusb-loader"}]
    calls = {"index": 0}

    def getter():
        idx = min(calls["index"], len(observations) - 1)
        calls["index"] += 1
        return observations[idx]

    events = []
    monitor = USBMonitor(
        device_getter=getter,
        on_snapshot_changed=lambda snap, diff: events.append((snap, diff)),
        use_udev=False,
        debounce_count=2,
        min_check_interval=0.0,
    )
    monitor._running = True
    monitor._current_snapshot = {}
    monitor._check_until_stable(attempts=5, delay=0.01)

    assert len(events) == 1
    assert events[0][0] == {"RK3588_LATE": "rockusb-loader"}
    assert events[0][1]["connected"] == ["RK3588_LATE"]


def test_management_merge_protocols_allows_sysfs_loader_override_over_adb_ghost() -> None:
    from features.devices import management_api

    devices, protocols = management_api._merge_device_protocols(
        ["RK3588_GHOST", "RK3588_OK"],
        [],
        [
            {"serial": "RK3588_GHOST", "state": "rockusb-loader"},
            {"serial": "RK3588_OK", "state": "usb_only"},
            {"serial": "maskrom:1d", "state": "rockusb-maskrom"},
        ],
    )
    assert protocols["RK3588_GHOST"] == "rockusb-loader"
    assert protocols["RK3588_OK"] == "adb"
    assert protocols["maskrom:1d"] == "rockusb-maskrom"
    assert set(devices) == {"RK3588_GHOST", "RK3588_OK", "maskrom:1d"}
