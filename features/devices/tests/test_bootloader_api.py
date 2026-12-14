from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

from features.devices import bootloader_api, device_lock_manager
from foundation.command_result import CommandResult


class _RecordingSSHManager:
    """SSH manager fake: the uploaded script fails with a fixed result."""

    def __init__(
        self,
        script_result: CommandResult,
        fastboot_listing: str,
    ) -> None:
        self.script_result = script_result
        self.fastboot_listing = fastboot_listing
        self.commands: list[str] = []

    @contextlib.contextmanager
    def connection(self, _config):
        @contextlib.contextmanager
        def _sftp():
            yield SimpleNamespace(put=lambda local, remote: None)

        yield SimpleNamespace(open_sftp=lambda: _sftp())

    def execute_command(self, _ssh, cmd, timeout=0):
        self.commands.append(cmd)
        if cmd.startswith("bash "):
            return self.script_result
        if cmd == "fastboot devices":
            return CommandResult(stdout=self.fastboot_listing, code=0)
        return CommandResult(code=0)


def _patch_lock_runtime(monkeypatch, tmp_path: Path, manager) -> None:
    runtime_obj = bootloader_api.runtime.get_runtime()
    repo_root = Path(bootloader_api.__file__).resolve().parents[2]
    monkeypatch.setattr(runtime_obj, "ssh_manager", manager)
    monkeypatch.setattr(
        runtime_obj,
        "config_manager",
        SimpleNamespace(
            load_config=lambda: {},
            get_ubuntu_user=lambda config: "",
        ),
    )
    monkeypatch.setattr(runtime_obj, "project_root", repo_root)
    monkeypatch.setattr(
        bootloader_api,
        "default_suites_path",
        lambda config, user: str(tmp_path),
    )
    monkeypatch.setattr("time.sleep", lambda *_args: None)


def test_failed_lock_script_records_failure_and_recovers_device(
    monkeypatch, tmp_path,
) -> None:
    """脚本失败时必须产生失败记录（历史 bug：结果被静默丢弃、误报成功），
    并尽力把滞留在 fastboot 的设备重启回系统。"""
    manager = _RecordingSSHManager(
        script_result=CommandResult(
            stderr="设备 RK3562GMS1 未在 60s 内进入 fastbootd", code=1,
        ),
        fastboot_listing="RK3562GMS1\tfastboot\n",
    )
    _patch_lock_runtime(monkeypatch, tmp_path, manager)

    # bootloader_* 属不可逆执行：begin_remote_execution 在 conftest 绑定的
    # 隔离 DeviceClaimRegistry 上校验活租约，tokens 必须携带真实
    # acquire 出的 lease id/generation，测试结束再 release。
    locked, records = device_lock_manager.lock_devices(
        ["RK3562GMS1"],
        "fixture-owner",
        "fixture-owner",
        source_id="bootloader-lock:fixture",
        source_type="firmware",
    )
    assert locked, records
    claim = records[0]
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3562GMS1"],
            "lock",
            tokens=[{
                "device_id": "RK3562GMS1",
                "lease_id": str(claim["id"]),
                "generation": int(claim["generation"]),
            }],
        )
    finally:
        device_lock_manager.registry.release(
            "bootloader-lock:fixture",
            device_keys=[f"{device_lock_manager.local_worker_id}:RK3562GMS1"],
        )
    payload = json.loads(response.body)

    assert payload["success"] is False
    results = payload["details"]["results"]
    assert [item["success"] for item in results] == [False]
    assert "RK3562GMS1" in results[0]["error"]
    # oem 命令在 Python 侧执行（版本未知走旧命令）。
    assert any(
        "oem at-lock-vboot" in cmd for cmd in manager.commands
    ), manager.commands
    # 失败后设备被尽力重启回系统，而不是留在 fastboot“无法开机”。
    assert "fastboot -s RK3562GMS1 reboot" in manager.commands


def test_unlock_that_leaves_the_device_in_recovery_is_reported_as_applied(
    monkeypatch, tmp_path,
) -> None:
    """端到端：脚本成功、oem 命令成功，但设备始终停在 recovery。

    这正是真实故障现场（RK3588GMS2 解锁后 dm-verity 仍 enforcing，落回
    recovery）。命令已生效，绝不能报成 unlock failed。
    """
    manager = _RecordingSSHManager(
        script_result=CommandResult(code=0),
        fastboot_listing="RK3588GMS2\tfastboot\n",
    )
    _patch_lock_runtime(monkeypatch, tmp_path, manager)
    # 设备在 fastboot 阶段；解锁后 adb 一直报 recovery，永远不会变 device。
    monkeypatch.setattr(
        manager, "execute_command",
        lambda _ssh, cmd, timeout=0: (
            manager.commands.append(cmd),
            CommandResult(stdout="recovery\n", code=0)
            if cmd.endswith("get-state")
            else (
                CommandResult(stdout=manager.fastboot_listing, code=0)
                if cmd == "fastboot devices"
                else CommandResult(code=0)
            ),
        )[-1],
    )

    locked, records = device_lock_manager.lock_devices(
        ["RK3588GMS2"],
        "fixture-owner",
        "fixture-owner",
        source_id="bootloader-unlock:fixture",
        source_type="firmware",
    )
    assert locked, records
    claim = records[0]
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3588GMS2"],
            "unlock",
            tokens=[{
                "device_id": "RK3588GMS2",
                "lease_id": str(claim["id"]),
                "generation": int(claim["generation"]),
            }],
        )
    finally:
        device_lock_manager.registry.release(
            "bootloader-unlock:fixture",
            device_keys=[f"{device_lock_manager.local_worker_id}:RK3588GMS2"],
        )
    payload = json.loads(response.body)

    results = payload["details"]["results"]
    assert results[0]["applied_pending_boot"] is True
    assert results[0]["success"] is False
    assert "已生效" in results[0]["error"]
    assert "recovery" in results[0]["error"]
    # 响应语义：已生效 + 设备未启动，而不是命令失败。
    assert "applied but the device did not reach Android" in payload["error"]
    assert "unlock failed" not in payload["error"]


def test_operation_without_per_device_results_is_not_success() -> None:
    response = bootloader_api._bootloader_operation_response([], "lock")
    payload = json.loads(response.body)

    assert response.status_code == 502
    assert payload["success"] is False
    assert payload["code"] == "UPSTREAM_FAILURE"
    assert payload["details"]["summary"]["total"] == 0
    assert payload["next_actions"]


def test_adb_ready_requires_exact_successful_device_state() -> None:
    assert bootloader_api._adb_state_is_ready("device\n", 0)
    assert not bootloader_api._adb_state_is_ready("error: device not found\n", 0)
    assert not bootloader_api._adb_state_is_ready("device\n", 1)


def test_registered_adbd_without_a_usable_shell_is_not_ready(
    monkeypatch, tmp_path,
) -> None:
    """get-state=device 但 shell 连接即关闭时不能判定为解锁完成。

    开机过程中 adbd 会先注册、shell 稍后才可用；若只信 get-state 就会把
    "还在开机"误报成操作成功，掩盖设备其实没起来。
    """
    class _ShellClosedManager(_RecordingSSHManager):
        def execute_command(self, _ssh, cmd, timeout=0):
            self.commands.append(cmd)
            if cmd.startswith("bash "):
                return CommandResult(code=0)
            if cmd == "fastboot devices":
                return CommandResult(stdout="RK3588GMS2\tfastboot\n", code=0)
            if cmd.endswith("get-state"):
                return CommandResult(stdout="device\n", code=0)
            if "shell echo ready" in cmd:
                return CommandResult(stderr="error: closed", code=1)
            return CommandResult(code=0)

    manager = _ShellClosedManager(
        script_result=CommandResult(code=0),
        fastboot_listing="RK3588GMS2\tfastboot\n",
    )
    _patch_lock_runtime(monkeypatch, tmp_path, manager)

    locked, records = device_lock_manager.lock_devices(
        ["RK3588GMS2"],
        "fixture-owner",
        "fixture-owner",
        source_id="bootloader-shell-closed:fixture",
        source_type="firmware",
    )
    assert locked, records
    claim = records[0]
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3588GMS2"],
            "unlock",
            tokens=[{
                "device_id": "RK3588GMS2",
                "lease_id": str(claim["id"]),
                "generation": int(claim["generation"]),
            }],
        )
    finally:
        device_lock_manager.registry.release(
            "bootloader-shell-closed:fixture",
            device_keys=[f"{device_lock_manager.local_worker_id}:RK3588GMS2"],
        )
    results = json.loads(response.body)["details"]["results"]

    assert results[0]["success"] is False
    assert results[0]["applied_pending_boot"] is True
    assert any("shell echo ready" in cmd for cmd in manager.commands)


def test_failed_bootloader_result_is_not_reported_as_success() -> None:
    response = bootloader_api._bootloader_operation_response(
        [
            {
                "device": "RK3572GMS1",
                "success": False,
                "error": "Bootloader remains locked",
            }
        ],
        "unlock",
    )
    payload = json.loads(response.body)

    assert response.status_code == 502
    assert payload["success"] is False
    assert payload["code"] == "UPSTREAM_FAILURE"
    assert payload["details"]["summary"]["failed"] == 1
    assert "Bootloader remains locked" in payload["error"]


def test_applied_but_unbooted_result_is_not_reported_as_a_failed_command() -> None:
    """命令已生效、设备没回 Android 时不能报成 unlock failed。

    设备可能停在 recovery（例如解锁后 dm-verity 仍 enforcing）。报 failed 会
    让调用方重复下发解锁这一高风险操作，而设备状态早已改变。
    """
    response = bootloader_api._bootloader_operation_response(
        [
            {
                "device": "RK3588GMS2",
                "success": False,
                "applied_pending_boot": True,
                "error": "设备操作命令已生效，但设备未在 60 秒内启动到 Android"
                         "（当前 adb 状态: recovery）",
            }
        ],
        "unlock",
    )
    payload = json.loads(response.body)

    assert response.status_code == 502
    assert payload["success"] is False
    assert "applied but the device did not reach Android" in payload["error"]
    # 不允许出现"命令失败"的措辞，否则会诱导重复执行不可逆操作。
    assert "unlock failed" not in payload["error"]
    assert "recovery" in payload["error"]
    actions = " ".join(item["action"] for item in payload["next_actions"])
    assert "不要重复执行" in actions


def test_mixed_failures_keep_the_plain_failed_semantics() -> None:
    """只有全部失败记录都是"已生效未启动"时才能改变语义。"""
    response = bootloader_api._bootloader_operation_response(
        [
            {
                "device": "RK3588GMS2",
                "success": False,
                "applied_pending_boot": True,
                "error": "命令已生效但设备未启动到 Android",
            },
            {
                "device": "RK3562GMS1",
                "success": False,
                "error": "fastboot: device not found",
            },
        ],
        "unlock",
    )
    payload = json.loads(response.body)

    assert "unlock failed" in payload["error"]
    assert "fastboot: device not found" in payload["error"]
