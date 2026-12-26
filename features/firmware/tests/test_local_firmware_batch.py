from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from features.devices import device_lock_manager
from features.firmware import firmware_api, runtime
from foundation.proc.command_result import CommandResult
from foundation.web.error_model import ApiError


@pytest.fixture(autouse=True)
def _hold_local_flash_device_locks():
    ok, _ = device_lock_manager.lock_devices(
        ["D1", "D2"],
        "client",
        source_id="local-flash-test",
        source_type="firmware",
    )
    assert ok


@pytest.fixture
def _minimal_notification_state():
    """on_line 读取全局 websocket 注册表；隔离运行时也须装配最小状态。"""
    previous = runtime.global_state
    runtime.configure_runtime(global_state=SimpleNamespace(
        websocket_connections={},
        websocket_connections_lock=threading.Lock(),
    ))
    yield
    runtime.configure_runtime(global_state=previous)


def test_local_batch_flashes_each_device_and_returns_per_device_results():
    commands: list[str] = []

    def execute(_ssh, command, timeout=None):
        commands.append(command)
        return CommandResult(code=0)

    async def run_stream(*_args, **_kwargs):
        return CommandResult(stdout="Upgrade firmware ok.", code=0)

    with patch.object(runtime, "ssh_manager", SimpleNamespace(execute_command=execute)), patch(
        "features.firmware.local_flash.wait_for_single_rockusb_loader",
        new=AsyncMock(return_value=(True, "")),
        ), patch(
        "features.firmware.local_flash.wait_for_rockusb_loader_exit",
        new=AsyncMock(return_value=(True, "")),
    ), patch(
        "foundation.ssh_runtime.executor.ssh_executor.run_stream",
        new=run_stream,
    ):
        results, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1", "D2"],
            protocols={"D1": "adb", "D2": "adb"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=lambda: None,
        ))

    assert error is None
    assert [item["device"] for item in results] == ["D1", "D2"]
    assert all(item["success"] for item in results)
    assert commands == ["adb -s D1 reboot loader", "adb -s D2 reboot loader"]


def test_local_batch_marks_remaining_devices_skipped_after_failure():
    calls = 0

    async def run_stream(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return CommandResult(stderr="tool failed", code=7)

    with patch.object(runtime, "ssh_manager", SimpleNamespace(
        execute_command=lambda *_args, **_kwargs: CommandResult(code=0),
    )), patch(
        "features.firmware.local_flash.wait_for_single_rockusb_loader",
        new=AsyncMock(return_value=(True, "")),
        ), patch(
        "features.firmware.local_flash.wait_for_rockusb_loader_exit",
        new=AsyncMock(return_value=(True, "")),
    ), patch(
        "foundation.ssh_runtime.executor.ssh_executor.run_stream",
        new=run_stream,
    ):
        results, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1", "D2"],
            protocols={"D1": "adb", "D2": "adb"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=lambda: None,
        ))

    assert calls == 1
    assert error == "tool failed"
    assert results[0]["stage"] == "FLASHING"
    assert results[0]["retain_lock"] is False
    assert results[1] == {
        "device": "D2", "success": False, "stage": "SKIPPED",
        "error": "previous device failed",
    }


def test_local_batch_keeps_the_lock_when_remote_exit_is_unconfirmed():
    async def run_stream(*_args, **_kwargs):
        return CommandResult(code=-1, stderr="timed out", timed_out=True, remote_exit_confirmed=False)

    with patch.object(runtime, "ssh_manager", SimpleNamespace(
        execute_command=lambda *_args, **_kwargs: CommandResult(code=0),
    )), patch(
        "features.firmware.local_flash.wait_for_single_rockusb_loader",
        new=AsyncMock(return_value=(True, "")),
    ), patch(
        "foundation.ssh_runtime.executor.ssh_executor.run_stream",
        new=run_stream,
    ):
        results, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1", "D2"],
            protocols={"D1": "adb", "D2": "adb"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=lambda: None,
        ))

    assert results[0]["retain_lock"] is True
    assert results[0]["timed_out"] is True
    assert results[0]["stage"] == "FLASHING"
    assert results[1]["stage"] == "SKIPPED"
    assert error


def test_local_batch_wait_loader_failure_distinguishes_returned_adb():
    """快照过期：设备未停留 Loader 而是已恢复 ADB 时给出区分性错误。"""
    with patch.object(runtime, "ssh_manager", SimpleNamespace(
        execute_command=lambda *_args, **_kwargs: CommandResult(
            stdout="List of devices attached\nD1\tdevice\n", code=0,
        ),
    )), patch(
        "features.firmware.local_flash.wait_for_single_rockusb_loader",
        new=AsyncMock(return_value=(False, "")),
        ), patch(
        "features.firmware.local_flash.wait_for_rockusb_loader_exit",
        new=AsyncMock(return_value=(True, "")),
    ):
        results, _error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1", "D2"],
            protocols={"D1": "rockusb-loader", "D2": "rockusb-loader"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=lambda: None,
        ))

    assert results[0]["stage"] == "WAIT_LOADER"
    assert "已恢复 ADB" in results[0]["error"]
    assert results[1]["stage"] == "SKIPPED"


def test_local_batch_aborts_when_loader_uniqueness_reverify_fails():
    """门禁通过后、烧写启动前的复核失败必须中止而不是继续烧写。"""
    async def run_stream(*_args, **_kwargs):
        raise AssertionError("upgrade_tool must not run after a failed reverify")

    gate = AsyncMock(side_effect=[(True, ""), (False, "")])
    with patch.object(runtime, "ssh_manager", SimpleNamespace(
        execute_command=lambda *_args, **_kwargs: CommandResult(code=0),
    )), patch(
        "features.firmware.local_flash.wait_for_single_rockusb_loader",
        new=gate,
        ), patch(
        "features.firmware.local_flash.wait_for_rockusb_loader_exit",
        new=AsyncMock(return_value=(True, "")),
    ), patch(
        "foundation.ssh_runtime.executor.ssh_executor.run_stream",
        new=run_stream,
    ):
        results, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1"],
            protocols={"D1": "rockusb-loader"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=lambda: None,
        ))

    assert results[0]["stage"] == "RECONFIRM_LOADER"
    assert not results[0]["success"]
    assert "其他设备同时处于 Loader" in results[0]["error"]
    assert error is not None

def test_local_batch_rechecks_lease_after_loader_verification():
    checks = 0

    def authorize():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise ApiError.dependency_unavailable("lease lost")

    with (
        patch.object(runtime, "ssh_manager", SimpleNamespace(
            execute_command=lambda *_args, **_kwargs: CommandResult(code=0),
        )),
        patch("features.firmware.local_flash.wait_for_single_rockusb_loader",
              new=AsyncMock(return_value=(True, ""))),
        patch("foundation.ssh_runtime.executor.ssh_executor.run_stream", new_callable=AsyncMock) as flash,
    ):
        results, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1", "D2"], protocols={"D1": "adb", "D2": "adb"},
            suite_dir="/suite", remote_tool="/suite/.tool",
            remote_firmware="/suite/update.img", client_id="client", authorize=authorize,
        ))
    flash.assert_not_awaited()
    assert error == "lease lost"
    assert results[0]["stage"] == "EXECUTION_LEASE"
    assert results[1]["stage"] == "SKIPPED"



@pytest.mark.parametrize("erase_ok", [True, False])
def test_local_erase_flash_pins_location_and_stops_on_erase_failure(
    erase_ok, _minimal_notification_state,
):
    from features.firmware.local_flash import _single_rockusb_location

    def snapshot(mode):
        if mode is None:
            return CommandResult(code=0, stdout="List of rockusb connected(0)")
        return CommandResult(code=0, stdout=(
            "List of rockusb connected(1)\n"
            f"DevNo=1 Vid=0x2207,Pid=0x110b,LocationID=110 Mode={mode}\n"
        ))

    assert _single_rockusb_location(snapshot("Loader").stdout) == ("110", "loader")
    assert _single_rockusb_location(snapshot("Loader").stdout.replace("(1)", "(2)")) is None
    mode = "Loader"
    commands = []

    def execute(_ssh, command, timeout=None):
        return snapshot(mode)

    async def stream(_ssh, command, *_args, **_kwargs):
        nonlocal mode
        commands.append(command)
        if command.endswith("rd 3"):
            mode = "Maskrom"
            return CommandResult(code=0)
        if " ef " in command:
            return CommandResult(code=0, stdout="Erase flash ok." if erase_ok else "Erase failed")
        mode = None
        return CommandResult(code=0, stdout="Upgrade firmware ok.")

    with (
        patch.object(runtime, "ssh_manager", SimpleNamespace(execute_command=execute)),
        patch("features.firmware.local_flash.wait_for_single_rockusb_loader",
              new=AsyncMock(return_value=(True, ""))),
        patch("features.firmware.local_flash.wait_for_rockusb_loader_exit",
              new=AsyncMock(return_value=(True, ""))),
        patch("foundation.ssh_runtime.executor.ssh_executor.run_stream", new=stream),
    ):
        rows, error = asyncio.run(firmware_api._run_local_firmware_batch(
            ssh=object(), devices=["D1"], protocols={"D1": "rockusb-loader"},
            suite_dir="/suite", remote_tool="/suite/.tool", remote_firmware="/suite/update.img",
            client_id="client", authorize=lambda: None, erase_flash=True,
        ))
    assert commands[:2] == [
        "cd /suite && /suite/.tool -s 110 rd 3",
        "cd /suite && /suite/.tool -s 110 ef /suite/update.img",
    ]
    if erase_ok:
        assert commands[2:] == ["cd /suite && /suite/.tool -s 110 uf /suite/update.img"]
        assert rows[0]["erase_verified"] and error is None
    else:
        assert len(commands) == 2
        assert rows[0]["stage"] == "ERASE_FLASH" and error
