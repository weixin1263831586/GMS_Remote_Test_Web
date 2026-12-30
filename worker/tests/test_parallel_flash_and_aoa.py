"""Unit tests for Scheme C: parallel multi-LocationID RockUSB flashing + barrier AOA."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from foundation.aoa.profile import commands_digest
from foundation.proc.command_result import CommandResult
from worker import device_actions, firmware_recovery


def _make_snapshot(port: str, commands: list[str] | None = None, wait_adb: int = 15) -> dict:
    cmds = commands or ["home"]
    return {
        "profile_id": "p1",
        "profile_name": "RK3588 Wizard",
        "profile_revision": "r1",
        "commands": cmds,
        "commands_sha256": commands_digest(cmds),
        "metadata": {"hid_touch_mode": "pointer", "hid_settle_seconds": 0, "hid_session_mode": "continuous"},
        "wait_adb_seconds": wait_adb,
        "boot_wait_seconds": 0,
        "usb_port_path": port,
        "firmware_compatibility": None,
        "mapping_options": {"aoa_mapping_policy": "estimated"},
    }


def test_worker_flash_firmware_parallel_disambiguates_location_ids(tmp_path: Path) -> None:
    fw_dir = tmp_path / "firmware"
    fw_dir.mkdir()
    fw = fw_dir / "update.img"
    fw.write_bytes(b"RKFW-dummy")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    config = SimpleNamespace(data_root=tmp_path)

    flashed_argvs: list[list[str]] = []
    flashed_locations: set[str] = set()
    lock = threading.Lock()
    active = 0
    max_active = 0

    def fake_run_local(argv: list[str], timeout: int = 30) -> CommandResult:
        if argv[1:] == ["SFI", str(fw)]:
            return CommandResult(code=0, stdout="SFI ok")
        if argv[1:] == ["ld"]:
            with lock:
                remaining = []
                if "27" not in flashed_locations:
                    remaining.append("DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=RK3588GMS5")
                if "28" not in flashed_locations:
                    remaining.append("DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=28\tMode=Loader\tSerialNo=RK3588GMS3")
            if not remaining:
                return CommandResult(code=0, stdout="not found any devices!")
            return CommandResult(code=0, stdout=f"List of rockusb connected({len(remaining)})\n" + "\n".join(remaining) + "\n")
        return CommandResult(code=0, stdout="ok")

    def fake_stream(argv: list[str], timeout: int = 1800, on_output=None, use_pty: bool = True) -> CommandResult:
        nonlocal active, max_active
        with lock:
            flashed_argvs.append(list(argv))
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
            if len(argv) >= 3 and argv[1] == "-s":
                flashed_locations.add(argv[2])
        return CommandResult(code=0, stdout="Upgrade firmware ok.")

    attached = [
        {"serial": "RK3588GMS5", "state": "available", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "RK3588GMS3", "state": "available", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    with patch.object(device_actions, "probe_devices", return_value=attached), \
         patch.object(device_actions, "env_get", return_value=str(tool)), \
         patch.object(device_actions, "run_local_command", side_effect=fake_run_local), \
         patch.object(device_actions, "_run_with_output_stream", side_effect=fake_stream):
        result = device_actions.flash_firmware(
            config, fw, ["w1:RK3588GMS5", "w1:RK3588GMS3"],
        )

    assert result["success"] is True
    assert result["execution_mode"] == "parallel-rockusb"
    assert max_active == 2
    assert sorted(argv[1:4] for argv in flashed_argvs) == [
        ["-s", "27", "uf"],
        ["-s", "28", "uf"],
    ]
    assert [row["device"] for row in result["results"]] == ["RK3588GMS5", "RK3588GMS3"]
    assert all(row["success"] for row in result["results"])


def test_worker_flash_firmware_parallel_fails_closed_without_serialno(tmp_path: Path) -> None:
    fw_dir = tmp_path / "firmware"
    fw_dir.mkdir()
    fw = fw_dir / "update.img"
    fw.write_bytes(b"RKFW-dummy")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    config = SimpleNamespace(data_root=tmp_path)

    legacy_ld = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\n"
        "DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=28\tMode=Loader\n"
    )
    stream_called = False

    def fake_run_local(argv: list[str], timeout: int = 30) -> CommandResult:
        if argv[1:] == ["ld"]:
            return CommandResult(code=0, stdout=legacy_ld)
        return CommandResult(code=0, stdout="ok")

    def fake_stream(*_args, **_kwargs):
        nonlocal stream_called
        stream_called = True
        return CommandResult(code=0)

    attached = [
        {"serial": "RK3588GMS5", "state": "rockusb-loader", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "RK3588GMS3", "state": "rockusb-loader", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    with patch.object(device_actions, "probe_devices", return_value=attached), \
         patch.object(device_actions, "env_get", return_value=str(tool)), \
         patch.object(device_actions, "run_local_command", side_effect=fake_run_local), \
         patch.object(device_actions, "_run_with_output_stream", side_effect=fake_stream):
        result = device_actions.flash_firmware(
            config, fw, ["w1:RK3588GMS5", "w1:RK3588GMS3"],
        )

    assert result["success"] is False
    assert stream_called is False


def test_parallel_aoa_enforces_adb_suppression_barrier_and_port_isolation() -> None:
    events: list[tuple[str, str, bool]] = []
    seen_bindings: dict[str, tuple[str, str]] = {}
    suppressed_state = {"active": False}
    lock = threading.Lock()

    class _FakeSession:
        def end(self) -> None:
            with lock:
                suppressed_state["active"] = False
                events.append(("barrier_end", "batch", False))

    def fake_begin_suppression(serial: str = ""):
        with lock:
            suppressed_state["active"] = True
            events.append(("suppress_start", serial or "batch", True))
        return _FakeSession()

    def fake_run_aoa(serial: str, commands: list[str], wait_adb_seconds: int = 0, **kwargs) -> dict:
        assert kwargs.get("defer_adb_wait") is True
        assert kwargs.get("suppress_adb_daemon") is False
        with lock:
            seen_bindings[serial] = (kwargs.get("usb_port_path"), serial)
            events.append(("replay_start", serial, suppressed_state["active"]))
        # D1 finishes much faster than D2; D1 must NOT trigger ADB verify before D2 ends.
        time.sleep(0.01 if serial == "D1" else 0.08)
        with lock:
            events.append(("replay_end", serial, suppressed_state["active"]))
        return {
            "serial": serial,
            "success": True,
            "replay_completed": True,
            "native_mode_restored": True,
            "cleanup_errors": [],
        }

    def fake_verify_adb(serial: str, wait_adb_seconds: int, result: dict | None = None) -> dict:
        with lock:
            events.append(("verify_adb", serial, suppressed_state["active"]))
        assert result is not None
        result["adb_recovered"] = True
        result["success"] = True
        return result

    attached = [
        {"serial": "D1", "state": "usb_only", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "D2", "state": "usb_only", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    options = {
        "suppress_adb_daemon": True,
        "per_device_options": {
            "w1:D1": {"aoa_commands": ["home"], "wait_adb_seconds": 30, "usb_port_path": "1-6"},
            "w1:D2": {"aoa_commands": ["home"], "wait_adb_seconds": 30, "usb_port_path": "1-7"},
        },
    }
    with patch.object(device_actions, "probe_devices", return_value=attached), \
         patch("worker.adb_suppression.begin_suppression", side_effect=fake_begin_suppression), \
         patch("worker.aoa_subprocess.run_aoa_sequence_subprocess", side_effect=fake_run_aoa), \
         patch("worker.aoa_actions.verify_aoa_adb_recovery", side_effect=fake_verify_adb):
        result = device_actions.execute_device_action("aoa_sequence", ["w1:D1", "w1:D2"], options)

    assert result["success"] is True
    assert result["adb_recovered"] is True
    assert result["execution_mode"] == "parallel-barrier-aoa"
    assert seen_bindings == {"D1": ("1-6", "D1"), "D2": ("1-7", "D2")}

    # Verify barrier invariant: every replay_end happens BEFORE barrier_end,
    # and every verify_adb happens AFTER barrier_end with suppression disabled.
    barrier_idx = next(i for i, e in enumerate(events) if e[0] == "barrier_end")
    replay_end_indices = [i for i, e in enumerate(events) if e[0] == "replay_end"]
    verify_indices = [i for i, e in enumerate(events) if e[0] == "verify_adb"]
    assert len(replay_end_indices) == 2 and all(i < barrier_idx for i in replay_end_indices)
    assert len(verify_indices) == 2 and all(i > barrier_idx for i in verify_indices)
    assert all(events[i][2] is False for i in verify_indices)


def test_batch_validate_preflash_and_partial_recover_after_flash() -> None:
    snap_d1 = _make_snapshot("1-6")
    snap_d2 = _make_snapshot("1-7")
    batch_snapshot = {
        "batch": True,
        "per_device": {"w1:D1": snap_d1, "w1:D2": snap_d2},
        "profile_id": "p1",
        "commands": ["home"],
        "commands_sha256": snap_d1["commands_sha256"],
        "wait_adb_seconds": 15,
        "boot_wait_seconds": 0,
    }
    attached = [
        {"serial": "D1", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "D2", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    firmware_recovery.validate_preflash(
        batch_snapshot, ["w1:D1", "w1:D2"], lambda: None, lambda: attached,
    )

    # Port mismatch on D2 must fail closed.
    bad_attached = [
        {"serial": "D1", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "D2", "transport": "usb", "properties": {"usb": "1-9"}},
    ]
    with pytest.raises(ValueError, match="D2"):
        firmware_recovery.validate_preflash(
            batch_snapshot, ["w1:D1", "w1:D2"], lambda: None, lambda: bad_attached,
        )

    # Partial flash success: D1 flashed, D2 failed flashing -> only D1 runs AOA.
    flash_result = {
        "success": False,
        "results": [
            {"device": "D1", "success": True, "stage": "SUCCEEDED"},
            {"device": "D2", "success": False, "stage": "FLASHING", "error": "usb error"},
        ],
    }
    seen_aoa_devices: list[str] = []

    def fake_execute(action: str, devices: list[str], options: dict, **_kwargs) -> dict:
        assert action == "aoa_sequence"
        seen_aoa_devices.extend(devices)
        return {
            "success": True,
            "adb_recovered": True,
            "results": {"D1": {"serial": "D1", "success": True, "adb_recovered": True}},
            "reconcile_devices": [],
        }

    merged = firmware_recovery.recover_after_flash(
        flash_result, batch_snapshot, ["w1:D1", "w1:D2"], lambda: None, fake_execute,
    )
    assert seen_aoa_devices == ["w1:D1"]
    assert merged["success"] is False
    assert merged["results"][0]["stage"] == "ADB_READY"
    assert merged["results"][0]["success"] is True
    assert merged["results"][1]["stage"] == "FLASHING"


def test_local_parallel_firmware_batch_flashes_by_location_id() -> None:
    from features.devices import device_lock_manager
    from features.firmware import local_flash, runtime

    device_lock_manager.lock_devices(["D1", "D2"], "client", source_id="parallel-test", source_type="firmware")
    ld_stdout = (
        "List of rockusb connected(2)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=D1\n"
        "DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=28\tMode=Loader\tSerialNo=D2\n"
    )
    stream_cmds: list[str] = []

    def fake_exec(_ssh, cmd: str, timeout: int = 10) -> CommandResult:
        if cmd.endswith(" ld"):
            return CommandResult(code=0, stdout=ld_stdout)
        return CommandResult(code=0, stdout="ok")

    async def fake_stream(_ssh, cmd: str, on_line, timeout: int = 1800, get_pty: bool = True) -> CommandResult:
        stream_cmds.append(cmd)
        return CommandResult(code=0, stdout="Upgrade firmware ok.")

    try:
        with patch.object(runtime, "ssh_manager", SimpleNamespace(execute_command=fake_exec)), \
             patch("features.firmware.local_flash.begin_remote_execution", return_value=SimpleNamespace(execution_id="exec-1")), \
             patch("features.firmware.local_flash.observe_remote_execution", side_effect=lambda ex, _res: ex), \
             patch("features.firmware.local_flash.public_remote_execution", return_value={}), \
             patch("features.firmware.local_flash.wait_for_rockusb_loader_exit", new=AsyncMock(return_value=(True, ""))), \
             patch("foundation.ssh_runtime.executor.ssh_executor.run_stream", new=fake_stream):
            results, err = asyncio.run(local_flash.run_local_firmware_batch(
                ssh=object(), devices=["D1", "D2"],
                protocols={"D1": "adb", "D2": "adb"},
                suite_dir="/suite", remote_tool="/suite/upgrade_tool",
                remote_firmware="/suite/update.img", client_id="client",
                authorize=lambda: None, parallel=True,
            ))
    finally:
        for dev in ("D1", "D2"):
            device_lock_manager.unlock_device(dev, "client")

    assert err is None
    assert [r["device"] for r in results] == ["D1", "D2"]
    assert [r["location_id"] for r in results] == ["27", "28"]
    assert all(r["success"] for r in results)
    assert any("-s 27 uf" in c for c in stream_cmds)
    assert any("-s 28 uf" in c for c in stream_cmds)


def test_staggered_loader_without_serial_column_fails_closed() -> None:
    """When D1 enters Loader first without SerialNo=, D2 must fail closed."""
    from foundation.devices.firmware_flash_policy import resolve_rockusb_target_location

    staggered_no_serial = (
        "List of rockusb connected(1)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\n"
    )
    # Single-device default stays backward compatible.
    assert resolve_rockusb_target_location(staggered_no_serial, serial="D1") == (True, None, False)
    # Multi-device explicit identity MUST fail closed even when count == 1.
    assert resolve_rockusb_target_location(
        staggered_no_serial, serial="D1", require_explicit_identity=True,
    ) == (False, None, True)
    assert resolve_rockusb_target_location(
        staggered_no_serial, serial="D2", require_explicit_identity=True,
    ) == (False, None, True)

    # With SerialNo=D1 present, D1 resolves LocationID=27 while D2 keeps waiting (not fatal).
    staggered_with_serial = (
        "List of rockusb connected(1)\n"
        "DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=D1\n"
    )
    assert resolve_rockusb_target_location(
        staggered_with_serial, serial="D1", require_explicit_identity=True,
    ) == (True, "27", False)
    assert resolve_rockusb_target_location(
        staggered_with_serial, serial="D2", require_explicit_identity=True,
    ) == (False, None, False)


def test_wait_for_boot_batch_isolates_boot_timeout_and_rejects_semantic_plan() -> None:
    """One device timing out in boot does not abort healthy sibling AOA; semantic plan fails closed."""
    from worker import device_actions, firmware_recovery

    snapshot = {
        "batch": True,
        "per_device": {
            "w1:D1": {"usb_port_path": "1-1", "commands": ["sleep 1"], "wait_adb_seconds": 5, "boot_wait_seconds": 1},
            "w1:D2": {"usb_port_path": "1-2", "commands": ["sleep 1"], "wait_adb_seconds": 5, "boot_wait_seconds": 1},
        },
    }

    def fake_wait_for_boot(sub, devs, *_args, **_kwargs):
        if devs[0].endswith("D2"):
            raise RuntimeError("boot timeout on D2")

    with patch.object(firmware_recovery, "wait_for_boot", side_effect=fake_wait_for_boot):
        boot_errors = firmware_recovery.wait_for_boot_batch(
            snapshot, ["w1:D1", "w1:D2"], lambda: None, lambda: [],
        )
    assert boot_errors == {"D2": "boot timeout on D2"}

    # Semantic plan is explicitly rejected in parallel AOA rather than silently degraded.
    attached = {
        "D1": {"serial": "D1", "transport": "usb", "properties": {"usb": "1-1"}},
        "D2": {"serial": "D2", "transport": "usb", "properties": {"usb": "1-2"}},
    }
    res = device_actions._execute_parallel_aoa_sequence(
        ["w1:D1", "w1:D2"],
        ["D1", "D2"],
        attached,
        {
            "suppress_adb_daemon": False,
            "per_device_options": {
                "w1:D1": {"usb_port_path": "1-1", "aoa_commands": ["click 1 1"], "aoa_semantic_plan": {"steps": []}},
            },
        },
        boot_errors={"D2": "boot timeout on D2"},
    )
    assert res["success"] is False
    assert "semantic observation plans" in res["results"]["D1"]["error"]
    assert res["results"]["D2"]["error"] == "boot timeout on D2"


def test_recover_after_burn_filters_out_failed_flash_devices() -> None:
    """Local burn partial failure only sends flashed-ok devices to AOA recovery."""
    from features.firmware import local_flash, runtime

    captured: dict[str, Any] = {}

    async def fake_run_recovery(prepared, on_event=None, *, target_devices=None):
        captured["target_devices"] = target_devices
        return {
            "success": True,
            "command_id": "cmd-1",
            "result": {"success": True, "results": {"D1": {"success": True, "adb_recovered": True, "replay_completed": True}}},
            "error": "",
            "replay_completed": True,
            "reconcile_required": False,
            "reconcile_devices": [],
        }

    prepared = {"batch": True, "devices": ["w1:D1", "w1:D2"], "device_id": "w1:D1"}
    results = [
        {"device": "D1", "success": True, "stage": "SUCCEEDED"},
        {"device": "D2", "success": False, "stage": "ENTER_LOADER", "error": "adb offline"},
    ]
    with patch("features.firmware.local_flash.run_local_firmware_recovery", side_effect=fake_run_recovery), \
         patch.object(runtime, "safe_websocket_send", new=AsyncMock()), \
         patch.object(runtime, "store_notification"):
        outcome = asyncio.run(local_flash.recover_after_burn(prepared, "client", results))

    assert captured["target_devices"] == ["D1"]
    assert outcome["success"] is True
    assert results[0]["stage"] == "ADB_READY"
    assert results[1]["stage"] == "ENTER_LOADER"


def test_finalize_burn_cleanup_isolates_failed_aoa_and_releases_healthy_aliases() -> None:
    """Partial flash failure + AOA reconcile isolates D1 and still releases D2's alias claims."""
    from features.firmware import burn_pipeline

    isolated_groups: list[list[tuple[str, str, int]]] = []
    released_devices_calls: list[list[str]] = []
    released_recovery_calls: list[set[str] | None] = []

    fake_api = SimpleNamespace(
        logger=SimpleNamespace(warning=lambda *a, **k: None, exception=lambda *a, **k: None),
        device_lock_manager=SimpleNamespace(
            registry=SimpleNamespace(
                isolate_recorded_group=lambda group, reason="": (isolated_groups.append(list(group)) or True),
            )
        ),
        runtime=SimpleNamespace(
            release_firmware_devices=AsyncMock(side_effect=lambda _o, devs, **_k: released_devices_calls.append(list(devs))),
            usbip_watchdog=SimpleNamespace(resume_hosts=lambda _h: None),
        ),
        release_local_firmware_recovery=lambda _prep, exclude_devices=None: released_recovery_calls.append(exclude_devices),
        _resume_usbip_reconnect=lambda **_k: None,
    )
    state = burn_pipeline.BurnRunState(
        burn_succeeded=False,  # D2 failed flash (non-timeout)
        aoa_recovery_confirmed=False,
        aoa_reconcile_required=True,
        aoa_reconcile_devices={"D1"},
        results=[
            {"device": "D1", "flash_success": True, "success": False},
            {"device": "D2", "success": False, "stage": "ENTER_LOADER"},
        ],
    )
    aoa_recovery = {
        "batch": True,
        "devices": ["w1:D1", "w1:D2"],
        "per_device_lease_tokens": {
            "w1:D1": [{"device_id": "w1:D1", "lease_id": "L1", "generation": 1}],
            "w1:D2": [{"device_id": "w1:D2", "lease_id": "L2", "generation": 1}],
        },
        "lease_tokens": [
            {"device_id": "w1:D1", "lease_id": "L1", "generation": 1},
            {"device_id": "w1:D2", "lease_id": "L2", "generation": 1},
        ],
    }
    keepalive = SimpleNamespace(stop=AsyncMock(), source_id="burn-1", anchors=[])

    asyncio.run(burn_pipeline.finalize_burn_cleanup(
        fake_api,
        state=state,
        devices=["D1", "D2"],
        locked_devices=["D1", "D2"],
        lock_owner_id="owner-1",
        usbip_flash_routes=[],
        claim_keepalive=keepalive,
        burn=None,
        pending_burn=None,
        aoa_recovery=aoa_recovery,
    ))

    # D1 MUST be isolated even though burn_succeeded is False.
    assert isolated_groups == [[("w1:D1", "L1", 1)]]
    # Healthy/failed-early D2 is unlocked.
    assert released_devices_calls == [["D2"]]
    # Alias claims for non-isolated D2 are released with exclude_devices={"D1"}.
    assert released_recovery_calls == [{"D1"}]


def test_remote_cluster_partial_claim_release_isolates_only_reconcile_devices() -> None:
    """Cluster operation_guards releases healthy remote siblings while isolating reconcile_devices."""
    from features.cluster.operation_guards import release_current_operation_claim

    active = {
        "w1:D1": {"id": "L1", "generation": 1, "source_id": "operation:op1"},
        "w1:D2": {"id": "L2", "generation": 1, "source_id": "operation:op1"},
        "usb:w1:1-2": {"id": "L2A", "generation": 1, "source_id": "operation:op1"},
    }
    isolated: list[tuple[str, str, int]] = []
    released: list[tuple[str, str, int, str, str]] = []

    fake_repo = SimpleNamespace(
        claims=SimpleNamespace(
            active_claim=lambda key: active.get(key),
            isolate_recorded_group=lambda rows, reason="": isolated.extend(rows) or True,
            release_lease_if_current=lambda key, lid, gen, src, status="": released.append((key, lid, gen, src, status)) or True,
        ),
        alias_claim_targets=lambda _wid, dev_key: (
            [{"device_key": "usb:w1:1-2"}] if dev_key == "w1:D2" else []
        ),
    )
    payload = {
        "claim_source_id": "operation:op1",
        "release_claim_fences": [
            {"device_id": "w1:D1", "lease_id": "L1", "generation": 1},
            {"device_id": "w1:D2", "lease_id": "L2", "generation": 1},
            {"device_id": "usb:w1:1-2", "lease_id": "L2A", "generation": 1},
        ],
    }
    release_current_operation_claim(fake_repo, payload, status="failed", exclude_devices={"D2"})

    assert isolated == [("w1:D2", "L2", 1), ("usb:w1:1-2", "L2A", 1)]
    assert released == [("w1:D1", "L1", 1, "operation:op1", "failed")]


def test_firmware_recovery_preflight_schema_accepts_multiple_devices() -> None:
    """Preflight Pydantic schema allows multi-device parallel firmware burn lists (up to 32)."""
    from features.cluster.models import FirmwareRecoveryPreflight

    model = FirmwareRecoveryPreflight(
        worker_id="ats-worker-controller",
        devices=["RK3588GMS3", "RK3588GMS9"],
        aoa_profile_id="GMS_RK3588_evb1_A17_dpi320_usb-debug",
        aoa_boot_wait_seconds=60,
    )
    assert model.devices == ["RK3588GMS3", "RK3588GMS9"]


def test_single_survivor_batch_aoa_routes_through_parallel_dispatcher() -> None:
    """F-01: Partial flash with 1 survivor must still dispatch per_device_options via parallel AOA."""
    snap_d1 = _make_snapshot("1-6", commands=["click 10 20"])
    snap_d2 = _make_snapshot("1-7", commands=["click 30 40"])
    batch_snapshot = {
        "batch": True,
        "per_device": {"w1:D1": snap_d1, "w1:D2": snap_d2},
        "profile_id": "p1",
        "commands": ["home"],
        "commands_sha256": snap_d1["commands_sha256"],
        "wait_adb_seconds": 15,
        "boot_wait_seconds": 0,
    }
    flash_result = {
        "success": False,
        "results": [
            {"device": "D1", "success": True, "stage": "SUCCEEDED"},
            {"device": "D2", "success": False, "stage": "FLASHING", "error": "usb timeout", "remote_exit_confirmed": False},
        ],
        "reconcile_devices": ["D2"],
        "remote_exit_confirmed": False,
    }
    seen_commands: list[list[str]] = []

    def fake_run_aoa(serial: str, commands: list[str], _wait_adb: int = 0, **_kwargs) -> dict:
        seen_commands.append(list(commands))
        return {
            "serial": serial,
            "success": True,
            "replay_completed": True,
            "native_mode_restored": True,
            "cleanup_errors": [],
        }

    def fake_verify(serial: str, _wait_adb: int, result: dict | None = None) -> dict:
        assert result is not None
        result["adb_recovered"] = True
        result["success"] = True
        return result

    attached = [
        {"serial": "D1", "state": "usb_only", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "D2", "state": "usb_only", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    with patch.object(device_actions, "probe_devices", return_value=attached), \
         patch("worker.aoa_subprocess.run_aoa_sequence_subprocess", side_effect=fake_run_aoa), \
         patch("worker.aoa_actions.verify_aoa_adb_recovery", side_effect=fake_verify):
        merged = firmware_recovery.recover_after_flash(
            flash_result,
            batch_snapshot,
            ["w1:D1", "w1:D2"],
            lambda: None,
            device_actions.execute_device_action,
        )

    assert seen_commands == [["click 10 20"]]
    assert merged["results"][0]["stage"] == "ADB_READY"
    assert merged["results"][0]["success"] is True
    assert merged["results"][1]["stage"] == "FLASHING"
    # F-03: flash-stage unconfirmed device D2 is preserved in reconcile_devices.
    assert merged["reconcile_devices"] == ["D2"]
    assert merged["reconcile_required"] is True


def test_parallel_flash_surfaces_unconfirmed_reconcile_devices(tmp_path: Path) -> None:
    """F-03: _flash_firmware_parallel aggregates per-device remote_exit_confirmed=False."""
    fw_dir = tmp_path / "firmware"
    fw_dir.mkdir()
    fw = fw_dir / "update.img"
    fw.write_bytes(b"RKFW-dummy")
    tool = tmp_path / "upgrade_tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    config = SimpleNamespace(data_root=tmp_path)

    flashed: set[str] = set()
    lock = threading.Lock()

    def fake_run_local(argv: list[str], timeout: int = 30) -> CommandResult:
        if argv[1:] == ["SFI", str(fw)]:
            return CommandResult(code=0, stdout="SFI ok")
        if argv[1:] == ["ld"]:
            with lock:
                rows = []
                if "27" not in flashed:
                    rows.append("DevNo=1\tVid=0x2207,Pid=0x350b,LocationID=27\tMode=Loader\tSerialNo=D1")
                if "28" not in flashed:
                    rows.append("DevNo=2\tVid=0x2207,Pid=0x350b,LocationID=28\tMode=Loader\tSerialNo=D2")
            return CommandResult(code=0, stdout=f"List of rockusb connected({len(rows)})\n" + "\n".join(rows) + "\n")
        return CommandResult(code=0, stdout="ok")

    def fake_stream(argv: list[str], **_kwargs) -> CommandResult:
        loc = argv[2]
        if loc == "27":
            with lock:
                flashed.add("27")
            return CommandResult(code=0, stdout="Upgrade firmware ok.")
        return CommandResult(code=-1, stdout="", stderr="timeout", timed_out=True)

    attached = [
        {"serial": "D1", "state": "available", "transport": "usb", "properties": {"usb": "1-6"}},
        {"serial": "D2", "state": "available", "transport": "usb", "properties": {"usb": "1-7"}},
    ]
    with patch.object(device_actions, "probe_devices", return_value=attached), \
         patch.object(device_actions, "env_get", return_value=str(tool)), \
         patch.object(device_actions, "run_local_command", side_effect=fake_run_local), \
         patch.object(device_actions, "_run_with_output_stream", side_effect=fake_stream):
        result = device_actions.flash_firmware(config, fw, ["w1:D1", "w1:D2"])

    assert result["success"] is False
    assert result["reconcile_devices"] == ["D2"]
    assert result["remote_exit_confirmed"] is False


def test_local_recovery_single_non_first_survivor_uses_own_mapping_options() -> None:
    """F-02: Single non-first survivor must not have its mapping_options overwritten by first device."""
    from features.cluster import firmware_recovery as cluster_recovery

    snap_d1 = _make_snapshot("1-6", commands=["home"])
    snap_d1["mapping_options"] = {"aoa_mapping_policy": "estimated"}
    snap_d2 = _make_snapshot("1-7", commands=["back"])
    snap_d2["metadata"]["hid_touch_mode"] = "direct"
    snap_d2["mapping_options"] = {"aoa_mapping_policy": "direct_unverified"}
    batch_snapshot = {
        "batch": True,
        "per_device": {"w1:D1": snap_d1, "w1:D2": snap_d2},
        "commands": snap_d1["commands"],
        "metadata": snap_d1["metadata"],
        "wait_adb_seconds": 15,
        "mapping_options": snap_d1["mapping_options"],
    }
    prepared = {
        "batch": True,
        "worker_id": "w1",
        "device_id": "w1:D1",
        "devices": ["w1:D1", "w1:D2"],
        "snapshot": batch_snapshot,
        "owner_id": "owner-1",
        "actor_id": "actor-1",
        "claim_source_id": "src-1",
        "per_device_lease_tokens": {"w1:D1": [{"device_id": "w1:D1"}], "w1:D2": [{"device_id": "w1:D2"}]},
        "lease_tokens": [{"device_id": "w1:D1"}, {"device_id": "w1:D2"}],
        "operation_id": "op-1",
    }
    captured_payload: dict[str, Any] = {}

    class _FakeRepo:
        def create_command(self, data: dict) -> dict:
            captured_payload.update(data["payload"])
            return {"id": "cmd-1", **data}

        def start_local_command(self, _cid: str) -> dict:
            return {"id": "cmd-1"}

        def get_command(self, _cid: str) -> dict:
            return {"id": "cmd-1", "status": "completed", "result": {"success": True, "adb_recovered": True}}

        def refresh_worker_devices(self, _wid: str, _devs: list) -> None:
            return None

    fake_svc = SimpleNamespace(repository=_FakeRepo())
    with patch("foundation.ports.cluster.get_cluster_service", return_value=fake_svc), \
         patch("features.devices.validate_owned_semantic"), \
         patch("features.cluster.device_operations.execution.fenced_local_payload"), \
         patch("features.cluster.device_operations.execution.request_digest", return_value="sha"), \
         patch("features.cluster.device_operations.execution.execute_local_operation", return_value=None):
        res = asyncio.run(cluster_recovery.run_local_firmware_recovery(prepared, target_devices=["D2"]))

    assert res["success"] is True
    assert captured_payload["devices"] == ["w1:D2"]
    assert captured_payload["aoa_mapping_policy"] == "direct_unverified"


def test_aoa_subprocess_isolates_crash_streams_events_and_enforces_fencing() -> None:
    """Subprocess isolation keeps Worker Agent alive on child crash, streams events, and aborts on fencing loss."""
    import sys

    from worker import aoa_subprocess

    # 1. Child streams live progress events + final result.
    streamed: list[dict] = []
    ok_script = (
        "import json, sys; "
        "payload = json.loads(sys.stdin.read()); "
        "print(json.dumps({'type': 'event', 'event': {'phase': 'running', 'index': 1, 'total': 1, 'command': 'home'}}), flush=True); "
        "print(json.dumps({'type': 'result', 'result': {'serial': payload['serial'], 'success': True, 'replay_completed': True}}), flush=True)"
    )
    res = aoa_subprocess.run_aoa_sequence_subprocess(
        "D1", ["home"], usb_port_path="1-6",
        on_event=streamed.append,
        argv=[sys.executable, "-c", ok_script],
    )
    assert res["success"] is True
    assert res["serial"] == "D1"
    assert streamed == [{"phase": "running", "index": 1, "total": 1, "command": "home"}]

    # 2. Child crash (e.g. SIGSEGV/abort) is converted into reconcile_required failure without crashing parent.
    crash_script = "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"
    crashed = aoa_subprocess.run_aoa_sequence_subprocess(
        "D2", ["home"], usb_port_path="1-7",
        argv=[sys.executable, "-c", crash_script],
    )
    assert crashed["success"] is False
    assert crashed["replay_completed"] is False
    assert crashed["reconcile_required"] is True
    assert "unexpectedly" in crashed["error"]

    # 3. Fencing failure aborts the child process group promptly.
    checks = 0

    def lost_fencing() -> None:
        nonlocal checks
        checks += 1
        if checks >= 2:
            raise ValueError("lease lost")

    sleep_script = "import time; time.sleep(30)"
    with pytest.raises(ValueError, match="lease lost"):
        aoa_subprocess.run_aoa_sequence_subprocess(
            "D3", ["home"], usb_port_path="1-8",
            validate_fencing=lost_fencing,
            argv=[sys.executable, "-c", sleep_script],
        )


def test_aoa_subprocess_module_entrypoint_and_concurrent_pyusb_lock() -> None:
    """Real `python -m worker.aoa_subprocess` binds USB port cleanly and concurrent _usb() calls are serialized."""
    from concurrent.futures import ThreadPoolExecutor

    from worker import aoa_actions, aoa_subprocess

    # Concurrent _usb() + _open_device calls under PYUSB_LOCK must not race.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _i: aoa_actions._usb(), range(8)))
    assert len(results) == 8

    # Real child module validates options, binds USB port, and returns structured AoaError cleanly.
    with pytest.raises(aoa_actions.AoaError, match=r"HID|pointer|touch_mode|unsupported"):
        aoa_subprocess.run_aoa_sequence_subprocess(
            "D1",
            ["sleep 10"],
            usb_port_path="1-6",
            touch_mode="invalid-touch-mode",
            timeout_seconds=10,
        )

