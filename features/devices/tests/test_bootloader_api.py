from __future__ import annotations

import contextlib
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from features.devices import bootloader_api, device_lock_manager
from foundation.net.remote_execution import load_remote_execution
from foundation.proc.command_result import CommandResult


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
    monkeypatch.setattr(bootloader_api, "time", SimpleNamespace(
        monotonic=itertools.count(step=20).__next__, sleep=lambda *_args: None,
    ))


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
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3562GMS1"],
            "lock",
            tokens=_lease_tokens(records),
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
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3588GMS2"],
            "unlock",
            tokens=_lease_tokens(records),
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
    assert results[0]["reconcile_required"] is True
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


@pytest.mark.parametrize("shell_result", [
    CommandResult(stderr="error: closed", code=1),
    CommandResult(stdout="ready\n", remote_exit_confirmed=False),
])
def test_registered_adbd_without_a_usable_shell_is_not_ready(
    monkeypatch, tmp_path, shell_result,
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
                return shell_result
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
    try:
        response = bootloader_api._run_bootloader_lock_block(
            {},
            ["RK3588GMS2"],
            "unlock",
            tokens=_lease_tokens(records),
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

# ==================== 精确租约与退出确认回归 ====================


class _ReadyAndroidManager(_RecordingSSHManager):
    """脚本成功且设备快速回到 Android（get-state/shell 就绪）。"""

    def execute_command(self, _ssh, cmd, timeout=0):
        self.commands.append(cmd)
        if cmd.startswith("bash "):
            return self.script_result
        if cmd == "fastboot devices":
            return CommandResult(stdout=self.fastboot_listing, code=0)
        if cmd.endswith("get-state"):
            return CommandResult(stdout="device\n", code=0)
        if "shell echo ready" in cmd:
            return CommandResult(stdout="ready\n", code=0)
        return CommandResult(code=0)


def _lease_tokens(records):
    """生产形态的租约 token：device_id 是 device_key（worker:serial）。"""
    return [
        {
            "device_id": row["device_key"],
            "lease_id": str(row["id"]),
            "generation": int(row["generation"]),
        }
        for row in records
    ]


@contextlib.contextmanager
def _locked(source, serials):
    """acquire 后交给用例，退出时按 device_key 精确释放本 source。"""
    locked, records = device_lock_manager.lock_devices(
        serials, "fixture-owner", "fixture-owner",
        source_id=source, source_type="firmware",
    )
    assert locked, records
    try:
        yield records
    finally:
        device_lock_manager.registry.release(
            source, device_keys=[row["device_key"] for row in records],
        )


def _run_lock_block(manager, monkeypatch, tmp_path, devices, tokens, source):
    _patch_lock_runtime(monkeypatch, tmp_path, manager)
    holder: dict = {}
    response = bootloader_api._run_bootloader_lock_block(
        {}, devices, "lock", tokens=tokens, source_id=source, result_holder=holder,
    )
    return response, holder


def _execution_receipt(item, claim):
    """结果带出的执行收据必须绑定该设备自己的精确租约。"""
    assert item["claim_id"] == str(claim["id"])
    assert item["claim_generation"] == int(claim["generation"])
    execution = load_remote_execution(str(item["execution_id"]))
    assert execution is not None
    assert execution.claim_id == str(claim["id"])
    assert execution.claim_generation == int(claim["generation"])
    return execution


def test_each_device_is_executed_under_its_own_lease(monkeypatch, tmp_path) -> None:
    """两台设备各自以自己的租约执行并登记，第二台不得沿用第一台的 token。"""
    manager = _ReadyAndroidManager(
        script_result=CommandResult(code=0),
        fastboot_listing="RK3562GMS1\tfastboot\nRK3588GMS2\tfastboot\n",
    )
    source = "bootloader-own-lease:fixture"
    with _locked(source, ["RK3562GMS1", "RK3588GMS2"]) as records:
        response, _holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["RK3562GMS1", "RK3588GMS2"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)

    assert payload["success"] is True, payload
    by_device = {item["device"]: item for item in payload["data"]["results"]}
    for row in records:
        execution = _execution_receipt(by_device[row["serial"]], row)
        assert execution.exit_confirmed and execution.exit_code == 0
    assert any(" oem " in cmd and "RK3588GMS2" in cmd for cmd in manager.commands)


@pytest.mark.parametrize("mode", ["stale_generation", "forged_device"])
def test_refused_second_device_token_spares_that_device(
    monkeypatch, tmp_path, mode,
) -> None:
    """第二台 token 失效（旧 generation）或错标他机（携带他机活租约）时：
    该设备不被触碰、无执行收据、不保留锁；第一台仍按自己的租约完成。"""
    manager = _ReadyAndroidManager(
        script_result=CommandResult(code=0),
        fastboot_listing="RK3562GMS1\tfastboot\nRK3588GMS2\tfastboot\n",
    )
    source = "bootloader-refused-token:fixture"
    with _locked(source, ["RK3562GMS1", "RK3588GMS2"]) as records:
        first, second = records
        tokens = _lease_tokens(records)
        takeover_key = f"{source}:takeover"
        if mode == "stale_generation":
            # 模拟接管：第二台以新 source 重新取得，generation 前进，旧 token 失效。
            device_lock_manager.registry.release(
                source, device_keys=[second["device_key"]],
            )
            relocked, takeover = device_lock_manager.registry.acquire(
                [{
                    "device_key": second["device_key"],
                    "worker_id": second["worker_id"],
                    "serial": second["serial"],
                }],
                owner_id="fixture-owner", username="fixture-owner",
                source_type="firmware", source_id=takeover_key, ttl_seconds=600,
            )
            assert relocked, takeover
            assert int(takeover[0]["generation"]) > int(second["generation"])
        else:
            tokens[1] = {
                "device_id": f"{device_lock_manager.local_worker_id}:RK9999GMS9",
                "lease_id": str(first["id"]),
                "generation": int(first["generation"]),
            }
        try:
            response, holder = _run_lock_block(
                manager, monkeypatch, tmp_path,
                ["RK3562GMS1", "RK3588GMS2"], tokens, source,
            )
        finally:
            device_lock_manager.registry.release(
                takeover_key, device_keys=[second["device_key"]],
            )
    payload = json.loads(response.body)
    results = {item["device"]: item for item in payload["details"]["results"]}

    assert results["RK3562GMS1"]["success"] is True
    _execution_receipt(results["RK3562GMS1"], first)
    refused = results["RK3588GMS2"]
    assert refused["success"] is False
    assert "设备锁" in refused["error"]
    assert "execution_id" not in refused
    assert holder == {}
    assert not any(
        "RK3588GMS2" in cmd
        and (" oem " in cmd or "reboot" in cmd or cmd.startswith("bash "))
        for cmd in manager.commands
    ), manager.commands
    # 混合结果语义：仅对确认未生效的设备单独重试。
    assert response.status_code == 502
    assert "RK3588GMS2" in payload["error"]
    assert any("单独重试" in item["action"] for item in payload["next_actions"])


@pytest.mark.parametrize(
    "stage, expected_kind, pending, bash_count",
    [
        ("oem", "bootloader_lock", False, 0),
        ("script", "bootloader_reboot_script", True, 1),
    ],
)
def test_unconfirmed_exit_retains_lock_and_stops_the_chain(
    monkeypatch, tmp_path, stage, expected_kind, pending, bash_count,
) -> None:
    """退出码 0 但未观察到退出确认：保留锁并停在原地；后续（兜备选 oem、
    脚本、状态轮询、恢复重启）一律不下发。"""
    class _UnconfirmedManager(_RecordingSSHManager):
        def execute_command(self, _ssh, cmd, timeout=0):
            self.commands.append(cmd)
            hit = (" oem " in cmd) if stage == "oem" else cmd.startswith("bash ")
            if hit:
                return CommandResult(code=0, remote_exit_confirmed=False)
            if cmd == "fastboot devices":
                return CommandResult(stdout=self.fastboot_listing, code=0)
            return CommandResult(code=0)

    manager = _UnconfirmedManager(
        script_result=CommandResult(code=0),
        fastboot_listing="RK3562GMS1\tfastboot\n",
    )
    source = f"bootloader-unconfirmed-{stage}:fixture"
    with _locked(source, ["RK3562GMS1"]) as records:
        claim = records[0]
        response, holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["RK3562GMS1"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)
    item = payload["details"]["results"][0]

    assert item["retain_lock"] is True
    assert bool(item.get("applied_pending_boot")) is pending
    assert item["remote_confirmation"] == "unconfirmed"
    execution = _execution_receipt(item, claim)
    assert not execution.exit_confirmed and execution.disconnected
    assert execution.kind == expected_kind
    assert holder == {"retain_lock": True}
    # 链条停止：oem 恰一次（无兜备选）；未确认之后的命令不再下发。
    assert sum(" oem " in cmd for cmd in manager.commands) == 1
    assert sum(cmd.startswith("bash ") for cmd in manager.commands) == bash_count
    assert not any(
        "get-state" in cmd or "reboot" in cmd for cmd in manager.commands
    ), manager.commands
    assert response.status_code == 502
    assert "remote command exit could not be confirmed" in payload["error"]


class _UserBuildLockManager(_RecordingSSHManager):
    """Simulate a user/release-keys RK3588 device starting in ADB mode."""

    def __init__(
        self,
        *,
        stays_in_fastboot: bool = False,
        post_reboot_adb_state: str = "error: device 'rk3588tablet' not found",
        post_reboot_adb_code: int = 1,
    ) -> None:
        super().__init__(
            script_result=CommandResult(code=0),
            fastboot_listing="rk3588tablet\tfastboot\n",
        )
        self.stays_in_fastboot = stays_in_fastboot
        self.post_reboot_adb_state = post_reboot_adb_state
        self.post_reboot_adb_code = post_reboot_adb_code
        self.in_fastboot = False
        self.script_ran = False

    def execute_command(self, _ssh, cmd, timeout=0):
        self.commands.append(cmd)
        if cmd == "fastboot devices":
            if self.in_fastboot and (not self.script_ran or self.stays_in_fastboot):
                return CommandResult(stdout=self.fastboot_listing, code=0)
            return CommandResult(stdout="", code=0)
        if "getprop ro.board.platform" in cmd:
            return CommandResult(stdout="rk3588\n", code=0)
        if "getprop ro.vendor.api_level" in cmd:
            return CommandResult(stdout="202604\n", code=0)
        if "getprop ro.build.type" in cmd:
            return CommandResult(stdout="user\n", code=0)
        if "reboot bootloader" in cmd:
            self.in_fastboot = True
            return CommandResult(code=0)
        if "getvar is-userspace" in cmd:
            return CommandResult(stdout="is-userspace: no\n", code=0)
        if "getvar product" in cmd:
            return CommandResult(stdout="product: rk3588_a17\n", code=0)
        if " oem " in cmd:
            return CommandResult(stdout="OKAY [ 0.011s]\n", code=0)
        if cmd.startswith("bash "):
            self.script_ran = True
            return CommandResult(code=0)
        if cmd.endswith("get-state"):
            return CommandResult(
                stdout=f"{self.post_reboot_adb_state}\n" if self.post_reboot_adb_code == 0 else "",
                stderr="" if self.post_reboot_adb_code == 0 else self.post_reboot_adb_state,
                code=self.post_reboot_adb_code,
            )
        return CommandResult(code=0)


def test_user_build_lock_succeeds_after_leaving_fastboot_without_adb(
    monkeypatch, tmp_path,
) -> None:
    """user 固件锁定擦除后关闭 USB 调试，离开 fastboot 即视为生效成功，不误报 502/保留锁。"""
    manager = _UserBuildLockManager()
    source = "bootloader-user-lock:fixture"
    with _locked(source, ["rk3588tablet"]) as records:
        response, holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["rk3588tablet"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)

    assert response.status_code == 200, payload
    assert payload["success"] is True
    assert holder == {}
    results = payload["data"]["results"]
    assert results[0]["success"] is True
    assert "user 固件" in results[0]["output"]
    assert any("oem board:lock" in cmd for cmd in manager.commands)


@pytest.mark.parametrize(
    "kwargs, expected_fragment",
    [
        ({"stays_in_fastboot": True}, "Fastboot"),
        ({"post_reboot_adb_state": "recovery", "post_reboot_adb_code": 0}, "recovery"),
    ],
)
def test_user_build_lock_still_flags_pending_when_stuck_in_fastboot_or_recovery(
    monkeypatch, tmp_path, kwargs, expected_fragment,
) -> None:
    """user 固件若仍停在 fastboot 或落入 recovery，仍必须按 applied_pending_boot 告警并保留锁。"""
    manager = _UserBuildLockManager(**kwargs)
    source = "bootloader-user-stuck:fixture"
    with _locked(source, ["rk3588tablet"]) as records:
        response, holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["rk3588tablet"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)
    item = payload["details"]["results"][0]

    assert response.status_code == 502
    assert item["success"] is False
    assert item["applied_pending_boot"] is True
    assert expected_fragment in item["error"]
    assert holder == {"retain_lock": True}


def test_bootloader_lock_prefers_resolved_platform_tools_fastboot(
    monkeypatch, tmp_path,
) -> None:
    """非交互 SSH 探测到 platform-tools fastboot 时，Python 侧 fastboot 命令统一走该二进制。"""
    resolved_bin = "/home/hcq/Software/platform-tools/fastboot"

    class _ResolvedFastbootManager(_UserBuildLockManager):
        def execute_command(self, _ssh, cmd, timeout=0):
            if cmd == bootloader_api._REMOTE_FASTBOOT_RESOLVE_CMD:
                self.commands.append(cmd)
                return CommandResult(stdout=f"{resolved_bin}\n", code=0)
            if cmd == f"{resolved_bin} devices":
                self.commands.append(cmd)
                if self.in_fastboot and (not self.script_ran or self.stays_in_fastboot):
                    return CommandResult(stdout="rk3588tablet\tfastboot\n", code=0)
                return CommandResult(stdout="", code=0)
            return super().execute_command(_ssh, cmd, timeout=timeout)

    manager = _ResolvedFastbootManager()
    source = "bootloader-pt-fastboot:fixture"
    with _locked(source, ["rk3588tablet"]) as records:
        response, _holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["rk3588tablet"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)

    assert response.status_code == 200, payload
    assert any(
        cmd.startswith(f"{resolved_bin} -s rk3588tablet oem board:lock")
        for cmd in manager.commands
    ), manager.commands
    assert f"{resolved_bin} devices" in manager.commands


def test_user_build_lock_catches_delayed_recovery_during_watch_window(
    monkeypatch, tmp_path,
) -> None:
    """user 固件离开 fastboot 后延迟掉入 recovery（如 init_user0_failed）必须被捕获，不能误报 200。"""

    class _DelayedRecoveryManager(_UserBuildLockManager):
        def __init__(self) -> None:
            super().__init__()
            self.get_state_calls = 0

        def execute_command(self, _ssh, cmd, timeout=0):
            if cmd.endswith("get-state"):
                self.commands.append(cmd)
                self.get_state_calls += 1
                if self.get_state_calls < 3:
                    return CommandResult(
                        stderr="error: device 'rk3588tablet' not found", code=1
                    )
                return CommandResult(stdout="recovery\n", code=0)
            return super().execute_command(_ssh, cmd, timeout=timeout)

    manager = _DelayedRecoveryManager()
    source = "bootloader-user-delayed-recovery:fixture"
    with _locked(source, ["rk3588tablet"]) as records:
        response, holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["rk3588tablet"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)
    item = payload["details"]["results"][0]

    assert response.status_code == 502
    assert item["success"] is False
    assert item["applied_pending_boot"] is True
    assert "recovery" in item["error"]
    assert holder == {"retain_lock": True}
    assert manager.get_state_calls == 3


def test_bootloader_lock_skips_fastbootd_script_when_device_auto_reboots_after_oem(
    monkeypatch, tmp_path,
) -> None:
    """部分设备（如 rk3572_tablet）在 oem 后立即离开 fastboot，不得再跑 reboot fastboot 导致 180s 超时。"""

    class _AutoRebootAfterOemManager(_UserBuildLockManager):
        def __init__(self) -> None:
            super().__init__()
            self.oem_ran = False

        def execute_command(self, _ssh, cmd, timeout=0):
            if " oem " in cmd:
                self.oem_ran = True
                self.in_fastboot = False
            elif cmd == "fastboot devices" and self.oem_ran:
                self.commands.append(cmd)
                return CommandResult(stdout="", code=0)
            return super().execute_command(_ssh, cmd, timeout=timeout)

    manager = _AutoRebootAfterOemManager()
    source = "bootloader-auto-reboot:fixture"
    with _locked(source, ["rk3588tablet"]) as records:
        response, holder = _run_lock_block(
            manager, monkeypatch, tmp_path,
            ["rk3588tablet"], _lease_tokens(records), source,
        )
    payload = json.loads(response.body)

    assert response.status_code == 200, payload
    assert payload["success"] is True
    assert holder == {}
    assert manager.script_ran is False
    assert not any(cmd.startswith("bash ") for cmd in manager.commands)
