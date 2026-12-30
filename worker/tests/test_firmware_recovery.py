"""A successful flash must not mask failed ADB recovery or repeat HID input."""
from unittest.mock import Mock, patch

import pytest

from worker.firmware_recovery import (
    recover_after_flash,
    recovery_options,
    validate_preflash,
    wait_for_boot,
)


def snapshot():
    import hashlib
    import json

    commands = ["home", "sleep 2000"]
    return {"commands": commands, "commands_sha256": hashlib.sha256(json.dumps(
        commands, separators=(",", ":")).encode()).hexdigest(),
        "usb_port_path": "1-6", "wait_adb_seconds": 60, "boot_wait_seconds": 0}


def device(port="1-6", state="usb_only", serial="ABC"):
    return {"serial": serial, "state": state, "transport": "local_usb", "properties": {"usb": port}}


def test_post_flash_recovery_keeps_frozen_hid_mode_and_settle_time():
    frozen = snapshot()
    frozen["metadata"] = {"hid_touch_mode": "direct", "hid_settle_seconds": 4, "hid_session_mode": "per_command"}
    options = recovery_options(frozen)
    assert options["aoa_hid_touch_mode"] == "direct"
    assert options["aoa_hid_settle_seconds"] == 4
    assert options["aoa_hid_session_mode"] == "per_command"
    assert options["aoa_commands"] == frozen["commands"]


def test_post_flash_mapping_reaches_execution_without_adb_metadata_queries():
    from tests.aoa_fixtures import verified_mapping

    mapping = verified_mapping().to_dict()
    frozen = snapshot()
    frozen["metadata"] = {"hid_touch_mode": "direct"}
    frozen["mapping_options"] = {"aoa_touch_mapping": mapping, "aoa_source_touch_mapping": mapping,
                                 "aoa_mapping_policy": "direct_calibrated"}
    execute = Mock(return_value={"success": True, "adb_recovered": True})
    result = recover_after_flash({"success": True}, frozen, ["w:ABC"], Mock(), execute)
    assert result["stage"] == "ADB_READY"
    options = execute.call_args.args[2]
    assert options["aoa_touch_mapping"] == mapping
    assert options["aoa_source_touch_mapping"] == mapping


def test_recovery_requires_authorized_adb_not_just_successful_input():
    execute = Mock(return_value={"success": True, "adb_recovered": False, "adb_state": "unauthorized"})
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), execute)
    assert result["success"] is False and result["flash_success"] is True
    assert result["stage"] == "AOA_RECOVERY_FAILED"
    assert "无需重新烧写" in result["error"]
    assert execute.call_count == 1


def test_successful_recovery_preserves_flash_result_and_fencing():
    validate = Mock()
    execute = Mock(return_value={"success": True, "adb_recovered": True})
    result = recover_after_flash({"success": True, "exit_code": 0}, snapshot(), ["w:ABC"], validate, execute)
    assert result["success"] is True and result["stage"] == "ADB_READY"
    assert result["exit_code"] == 0
    assert execute.call_args.args[2]["_validate_fencing"] is validate


def test_mid_sequence_disconnect_is_never_retried():
    execute = Mock(side_effect=RuntimeError("device vanished; input was not replayed"))
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), execute)
    assert result["reconcile_required"] is False
    assert "device vanished" in result["error"]
    execute.assert_called_once()


def test_recovery_failure_retains_reconcile_when_cleanup_or_usb_restore_failed():
    error = RuntimeError("USB reset failed")
    error.cleanup_errors = [{"step": "reset_usb", "error": "busy"}]
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), Mock(side_effect=error))
    assert result["success"] is False and result["reconcile_required"] is True

    recovered = {"success": False, "adb_recovered": True, "adb_state": "device", "native_mode_restored": False}
    usb_result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), Mock(return_value=recovered))
    assert usb_result["success"] is False and usb_result["reconcile_required"] is True

    timeout_result = recover_after_flash(
        {"success": True}, snapshot(), ["w:ABC"], Mock(), Mock(side_effect=TimeoutError("aoa timed out")),
    )
    assert timeout_result["success"] is False and timeout_result["reconcile_required"] is True


def test_interrupted_recovery_keeps_failed_step_and_authorization_state():
    error = RuntimeError("AOA step 63 failed; ADB unauthorized")
    error.aoa_result = {"success": False, "failed_index": 63, "commands_executed": 62,
                        "adb_state": "unauthorized", "adb_recovered": False}
    execute = Mock(side_effect=error)
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), execute)
    assert result["flash_success"] is True and result["success"] is False
    assert result["aoa_recovery"] == error.aoa_result
    assert result["stage"] == "AOA_RECOVERY_FAILED"
    execute.assert_called_once()


def test_completed_input_retains_adb_failure_details():
    recovered = {"success": False, "adb_recovered": False, "adb_state": "unauthorized",
                 "adb_hint": "请确认电脑 RSA 授权弹框"}
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(),
                                  Mock(return_value=recovered))
    assert result["aoa_recovery"] == recovered
    assert "RSA" in result["error"] and "无需重新烧写" in result["error"]
    assert result["stage"] == "AOA_RECOVERY_FAILED"


def test_replay_done_with_dead_adbd_is_not_reported_as_input_failure():
    """69 步输入已全部执行、仅 ADB 未恢复时：如实区分，不再笼统报恢复失败。"""
    recovered = {"success": False, "adb_recovered": False, "replay_completed": True,
                 "adb_state": "io_dead",
                 "adb_hint": "ADB 显示 device 但 I/O 无响应（adbd 半死）；请重启设备后再验证"}
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(),
                                  Mock(return_value=recovered))
    assert result["success"] is False and result["flash_success"] is True
    assert result["stage"] == "REPLAY_DONE_ADB_UNAVAILABLE"
    assert result["replay_completed"] is True
    assert "回放均已完成" in result["error"] and "无需重新烧写或回放" in result["error"]
    assert "io_dead" in result["error"] or "adbd 半死" in result["error"]


def test_connected_adb_with_failed_usb_restore_is_not_reported_as_missing_adb():
    recovered = {"success": False, "adb_recovered": True, "adb_state": "device", "native_mode_restored": False}
    execute = Mock(return_value=recovered)
    result = recover_after_flash({"success": True}, snapshot(), ["w:ABC"], Mock(), execute)
    assert result["success"] is False and result["flash_success"] is True
    assert "ADB 已连接" in result["error"] and "USB" in result["error"]
    assert "尚未恢复或尚未授权" not in result["error"]
    execute.assert_called_once()


def test_failed_flash_never_sends_hid():
    execute = Mock()
    result = recover_after_flash({"success": False}, snapshot(), ["w:ABC"], Mock(), execute)
    assert result == {"success": False}
    execute.assert_not_called()


def test_changed_snapshot_rejected_before_any_input():
    changed = snapshot()
    changed["commands"].append("home")
    with pytest.raises(ValueError, match="snapshot changed"):
        recovery_options(changed)


def test_touch_recovery_requires_bound_firmware_before_flash():
    import hashlib
    import json

    from tests.aoa_fixtures import firmware_declaration, verified_mapping

    frozen = snapshot()
    mapping = verified_mapping().to_dict()
    frozen["commands"] = ["click 180 320"]
    frozen["commands_sha256"] = hashlib.sha256(json.dumps(frozen["commands"], separators=(",", ":")).encode()).hexdigest()
    declaration = firmware_declaration()
    frozen.update({"metadata": {"hid_touch_mode": "direct", "firmware_compatibility": declaration},
                   "firmware_compatibility": declaration,
                   "mapping_options": {"aoa_touch_mapping": mapping, "aoa_source_touch_mapping": mapping,
                                       "aoa_mapping_policy": "direct_calibrated"}})
    validate_preflash(frozen, ["w:ABC"], Mock(), lambda: [device()], firmware_sha256="a" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        validate_preflash(frozen, ["w:ABC"], Mock(), lambda: [device()], firmware_sha256="b" * 64)
    frozen["metadata"] = {"hid_touch_mode": "direct"}
    # 声明已是可选强化；但已冻结的声明不得在冻结后被移除（篡改检测仍在）。
    with pytest.raises(ValueError, match="snapshot changed"):
        recovery_options(frozen)


def test_preflash_port_change_rejected():
    with pytest.raises(ValueError, match="identity changed"):
        validate_preflash(snapshot(), ["w:ABC"], Mock(), lambda: [device("1-7")])


def test_boot_wait_rejects_wrong_port_without_sending_input():
    with pytest.raises(RuntimeError, match="identity changed"):
        wait_for_boot(snapshot(), ["w:ABC"], Mock(), lambda: [device("1-7")])


def test_boot_wait_requires_android_on_original_serial_and_port():
    validate = Mock()
    probe = Mock(side_effect=[[device(state="fastboot")], [], [device(serial="OTHER")], [device()]])
    events = []
    with patch("worker.firmware_recovery.time.sleep"):
        wait_for_boot(snapshot(), ["w:ABC"], validate, probe, events.append)
    assert probe.call_count == 4
    assert validate.call_count == 4
    assert events[0]["phase"] == "waiting_boot"


def test_expired_claim_stops_boot_wait_immediately():
    validate = Mock(side_effect=RuntimeError("claim changed"))
    probe = Mock()
    with pytest.raises(RuntimeError, match="claim changed"):
        wait_for_boot(snapshot(), ["w:ABC"], validate, probe)
    probe.assert_not_called()


def test_boot_wait_timeout_is_bounded():
    with patch("worker.firmware_recovery.time.monotonic", side_effect=[0, 181]), pytest.raises(
        RuntimeError, match="未等到原 USB 端口的 Android 设备"):
        wait_for_boot(snapshot(), ["w:ABC"], Mock(), lambda: [])


def test_boot_wait_kicks_half_dead_adbd_and_reports_blocker():
    """半死态放行但趁 settle 窗口踢腿：settle（60s）内首踢，settle 满即回放。"""
    kick = Mock()
    events = []
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 0, 0, 30, 30, 30, 31, 31, 31, 60, 60, 60])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(),
                      lambda: [device(state="unresponsive")], events.append, kick=kick)
    assert kick.call_count == 1
    commands = [event["command"] for event in events]
    assert any("adb reconnect（第 1/3 次）" in command for command in commands)
    assert any("回放不依赖 adbd" in command for command in commands)


def test_boot_wait_passes_half_dead_adbd_without_kick():
    """无踢腿能力（如 adb daemon 被抑制）时半死态也放行：不抛未就绪超时。"""
    probe = Mock(side_effect=lambda: [device(state="unresponsive")])
    with patch("worker.firmware_recovery.time.sleep"):
        wait_for_boot(snapshot(), ["w:ABC"], Mock(), probe, None, kick=None)
    probe.assert_called_once()


def test_boot_wait_intercepts_ghost_adb_entry_on_other_port():
    """同 serial 的 adb 缓存幽灵条目不在冻结端口上：拦截，绝不能回放到别的设备。"""
    ghost = device(port="1-7", state="device")
    with pytest.raises(RuntimeError, match="identity changed"):
        wait_for_boot(snapshot(), ["w:ABC"], Mock(), lambda: [ghost])


def test_boot_wait_tolerates_transitional_entry_without_usb_port():
    """烧写后重启窗口内 offline/fastboot 条目常缺失 usb 端口字段，应继续等待而非误判端口变化。"""
    validate = Mock()
    probe = Mock(side_effect=[
        [{"serial": "ABC", "transport": "local_usb", "state": "fastboot", "properties": {}}],
        [{"serial": "ABC", "transport": "local_usb", "state": "offline", "properties": {}}],
        [device(state="available")],
    ])
    with patch("worker.firmware_recovery.time.sleep"):
        wait_for_boot(snapshot(), ["w:ABC"], validate, probe)
    assert probe.call_count == 3


def test_boot_wait_reports_failed_kick_dispatch():
    """adb server 不可用导致 reconnect 下发失败时，踢腿事件必须可见。"""
    kick = Mock(return_value=False)
    events = []
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 0, 0, 30, 30, 30, 31, 31, 31, 60, 60, 60])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(),
                      lambda: [device(state="unresponsive")], events.append, kick=kick)
    assert any("下发失败" in event["command"] for event in events)


def test_boot_wait_does_not_kick_when_device_absent():
    """设备未回原端口时不做 adb reconnect（踢腿只针对 adbd 半死态）。"""
    kick = Mock()
    with patch("worker.firmware_recovery.time.monotonic", side_effect=[0, 181]), pytest.raises(
        RuntimeError, match="未等到原 USB 端口的 Android 设备"):
        wait_for_boot(snapshot(), ["w:ABC"], Mock(), lambda: [], None, kick=kick)
    kick.assert_not_called()


def test_boot_wait_reports_situation_transitions_immediately():
    """去抖后的状态迁移上报：持续在位满 5s 报就绪，持续消失满 3s 报重枚举，缺席不打 0 秒噪音。"""
    events = []
    states = iter([
        [],
        [device(state="unresponsive")],
        [device(state="unresponsive")],
        [],
        [],
        [device(state="unresponsive")],
        [device(state="unresponsive")],
        [device(state="unresponsive")],
    ])
    probe = Mock(side_effect=lambda: next(states))
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 0, 5, 10, 11, 15, 20, 26, 90])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(), probe, events.append, kick=Mock())
    commands = [event["command"] for event in events]
    assert not any("已等待 0 秒" in command for command in commands)
    assert any("消失（重枚举中）" in command for command in commands)
    assert sum("adbd 半死" in command for command in commands) == 2


def test_boot_wait_debounces_transient_reenumeration_and_grace_window():
    """烧写初期 1~2s USB 闪现不刷假就绪，就绪后 1~2s 瞬时抖动不清空稳定计时。"""
    events = []
    states = iter([
        [device(state="device")],       # t=3: 闪现 1s
        [],                             # t=4: 重枚举消失（进入宽限）
        [],                             # t=7: 持续缺席满 3s，清掉未确认的 ready_since 且不刷消失日志
        [device(state="device")],       # t=32: 真正稳定出现
        [device(state="device")],       # t=37: 稳定满 5s -> 首次上报就绪
        [],                             # t=38: 1s 瞬时抖动（在 3s 宽限期内）
        [device(state="unresponsive")], # t=39: 回到半死态，不重置 ready_since=32
        [device(state="unresponsive")], # t=60: elapsed=60>=60 且 settled=28>=20 -> 直接放行
    ])
    probe = Mock(side_effect=lambda: next(states))
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 3, 4, 7, 32, 37, 38, 39, 60])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(), probe, events.append, kick=Mock())
    commands = [event["command"] for event in events]
    assert not any("消失（重枚举中）" in command for command in commands)
    assert sum("Android 已就绪" in command for command in commands) == 1
    assert sum("adbd 半死" in command for command in commands) == 1


def test_boot_wait_exits_early_after_boot_completed_on_adb_device():
    """ADB 可用态探测到 sys.boot_completed=1 后，短稳 8s 即可提前开始回放。"""
    events = []
    boot_completed = Mock(side_effect=[False, True])
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 10, 15, 23])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(), lambda: [device(state="device")],
                      events.append, kick=Mock(), boot_completed=boot_completed)
    assert boot_completed.call_count == 2
    assert any("sys.boot_completed=1" in event["command"] for event in events)


def test_boot_wait_resumes_when_adbd_becomes_ready():
    """半死态自行恢复且未浪费踢腿：settle 从首次就绪起算，满 60s 回放。"""
    states = iter(["unresponsive", "device", "device"])
    probe = Mock(side_effect=lambda: [device(state=next(states))])
    kick = Mock()
    snap = snapshot()
    snap["boot_wait_seconds"] = 60
    clock = iter([0, 0, 31, 62])
    with patch("worker.firmware_recovery.time.monotonic",
               side_effect=lambda: next(clock)), patch(
        "worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(), probe, None, kick=kick)
    assert probe.call_count == 3
    kick.assert_not_called()


@pytest.mark.parametrize("recovery_fails", [False, True])
def test_worker_runs_flash_then_aoa_before_ack_and_fence_release(tmp_path, recovery_fails):
    import hashlib
    from unittest.mock import MagicMock

    from worker.app import WorkerAgent
    from worker.config import WorkerConfig

    agent = WorkerAgent(WorkerConfig(worker_id="w", controller_url="https://controller",
                                    token="test", data_root=tmp_path / "worker", suite_roots=[]))
    agent.client = MagicMock()
    agent.runtime = Mock()
    agent.heartbeat = Mock()  # 恢复后的终态清单强制上报不真发心跳
    image = b"firmware"
    agent.client.download.side_effect = lambda endpoint, target, **_kw: target.write_bytes(image)
    calls = []
    command = {"id": "cmd", "command_type": "flash_firmware", "payload": {
        "stage_id": "fw-" + "b" * 32, "filename": "update.img", "size_bytes": len(image),
        "sha256": hashlib.sha256(image).hexdigest(), "devices": ["w:ABC"],
        "lease_tokens": [{"lease_id": "claim", "device_id": "w:ABC", "generation": 1, "attempt_id": "stage"}],
        "aoa_recovery": snapshot()}}

    def flash(*args, **kwargs):
        calls.append("flash")
        return {"success": True, "output": "upgrade ok"}

    def execute(*args, **kwargs):
        calls.append("aoa")
        agent.runtime.release_fencing.assert_not_called()
        if recovery_fails:
            raise RuntimeError("USB vanished")
        return {"success": True, "adb_recovered": True}

    with patch("worker.app.flash_firmware", side_effect=flash), patch(
        "worker.app.execute_device_action", side_effect=execute), patch(
        "worker.app.probe_devices", return_value=[device()]), patch("worker.app.CommandEventUploader"):
        agent.run_firmware_flash(command)
    assert calls == ["flash", "aoa"]
    args = agent.runtime.save_command.call_args.args
    assert args[1] == ("failed" if recovery_fails else "completed")
    assert args[2]["flash_success"] is True
    agent.heartbeat.assert_called_once()  # 终态清单随命令收尾强制上报
    agent.runtime.release_fencing.assert_called_once_with(command)


def test_recover_after_flash_passes_gate_through_to_aoa():
    """恢复链路把门控原样透传给 aoa_sequence，供武装瞬间重查并发。"""
    captured = {}

    def execute(action, devices, options, **kwargs):
        captured.update(options)
        return {"success": True, "adb_recovered": True}

    def gate():
        return False

    result = recover_after_flash({"success": True, "output": "ok"}, snapshot(), ["w:ABC"],
                                 Mock(), execute,
                                 suppress_adb_daemon=True, suppress_adb_daemon_gate=gate)
    assert result["success"] is True
    assert captured["suppress_adb_daemon"] is True
    assert captured["suppress_adb_daemon_gate"] is gate


def test_manual_gsi_preflash_rejects_changed_base_fingerprint():
    from worker.firmware_recovery import validate_manual_gsi_preflash

    frozen = snapshot()
    declaration = {
        "version": 1, "base_sha256": "a" * 64, "sha256": {"system": "b" * 64},
        "gki": True, "system_fingerprint": "gsi", "validated_by": "test",
        "validated_at": "2026-12-15T00:00:00+00:00", "evidence": "unit test",
    }
    frozen.update({"metadata": {"recovery_scene": "gsi_launcher", "gsi_compatibility": declaration},
                   "gsi_compatibility": declaration,
                   "base_image_evidence": {"sha256": "a" * 64, "serial": "ABC",
                                           "usb_port_path": "1-6", "fingerprint": "base"}})
    with pytest.raises(ValueError, match="Current base firmware fingerprint"):
        validate_manual_gsi_preflash(frozen, ["w:ABC"], Mock(), lambda: [device()],
                                     {"system": "b" * 64}, True,
                                     Mock(return_value=Mock(ok=True, stdout="changed")))


def test_manual_gsi_skips_replay_when_fingerprint_is_confirmed():
    from worker.firmware_recovery import recover_manual_gsi

    frozen = snapshot()
    frozen["gsi_compatibility"] = {"system_fingerprint": "gsi"}
    execute = Mock()
    with patch("worker.firmware_recovery.wait_for_boot"), patch(
        "worker.device_actions.probe_devices", return_value=[device()]), patch(
        "foundation.proc.processes.run_local_command", return_value=Mock(ok=True, stdout="gsi")):
        result = recover_manual_gsi({"success": True}, frozen, ["w:ABC"], Mock(), execute)
    assert result["success"] is True
    assert result["aoa_recovery"]["replay_skipped"] is True
    assert result["system_fingerprint"] == "gsi"
    execute.assert_not_called()


def test_aoa_recovery_flash_logs_suppress_completed_duplicates(tmp_path):
    import hashlib
    from unittest.mock import MagicMock

    from foundation.aoa.recovery_policy import format_aoa_recovery_log_line
    from worker.app import WorkerAgent
    from worker.config import WorkerConfig

    assert format_aoa_recovery_log_line({
        "phase": "running", "index": 51, "total": 69, "command": "swipe 180 500 1200 180 100",
    }) is None
    assert format_aoa_recovery_log_line({
        "phase": "completed", "index": 51, "total": 69, "command": "swipe 180 500 1200 180 100",
    }) == "AOA completed 51/69 swipe 180 500 1200 180 100"
    assert format_aoa_recovery_log_line({
        "phase": "failed", "index": 52, "total": 69, "command": "sleep 1000",
    }) == "AOA failed 52/69 sleep 1000"

    agent = WorkerAgent(WorkerConfig(worker_id="w", controller_url="https://controller",
                                    token="test", data_root=tmp_path / "worker", suite_roots=[]))
    agent.client = MagicMock()
    agent.runtime = Mock()
    agent.heartbeat = Mock()
    image = b"firmware"
    agent.client.download.side_effect = lambda endpoint, target, **_kw: target.write_bytes(image)
    emitted = []
    uploader = MagicMock()
    uploader.submit.side_effect = lambda entry: emitted.append(entry["message"])
    command = {"id": "cmd-log", "command_type": "flash_firmware", "payload": {
        "stage_id": "fw-" + "c" * 32, "filename": "update.img", "size_bytes": len(image),
        "sha256": hashlib.sha256(image).hexdigest(), "devices": ["w:ABC"],
        "lease_tokens": [{"lease_id": "claim", "device_id": "w:ABC", "generation": 1, "attempt_id": "stage"}],
        "aoa_recovery": snapshot(),
    }}

    def execute(_action, _devices, _options, progress_event_callback=None, **_kwargs):
        progress_event_callback({"phase": "running", "index": 51, "total": 69, "command": "swipe 180 500 1200 180 100"})
        progress_event_callback({"phase": "completed", "index": 51, "total": 69, "command": "swipe 180 500 1200 180 100"})
        progress_event_callback({"phase": "running", "index": 52, "total": 69, "command": "sleep 1000"})
        progress_event_callback({"phase": "completed", "index": 52, "total": 69, "command": "sleep 1000"})
        return {"success": True, "adb_recovered": True}

    with patch("worker.app.flash_firmware", return_value={"success": True, "output": "upgrade ok"}), \
         patch("worker.app.execute_device_action", side_effect=execute), \
         patch("worker.app.probe_devices", return_value=[device()]), \
         patch("worker.app.CommandEventUploader", return_value=uploader):
        agent.run_firmware_flash(command)

    aoa_lines = [line for line in emitted if line.startswith("AOA ")]
    assert aoa_lines == [
        "AOA completed 51/69 swipe 180 500 1200 180 100",
        "AOA completed 52/69 sleep 1000",
    ]


def test_same_physical_usb_port_matches_xhci_companion_peer(tmp_path):
    from worker.aoa_usb import same_physical_usb_port

    pci = tmp_path / "pci0000:00" / "0000:00:14.0"
    usb1_port7 = pci / "usb1" / "1-0:1.0" / "usb1-port7"
    usb2_port7 = pci / "usb2" / "2-0:1.0" / "usb2-port7"
    usb1_port8 = pci / "usb1" / "1-0:1.0" / "usb1-port8"
    usb1_port7.mkdir(parents=True)
    usb2_port7.mkdir(parents=True)
    usb1_port8.mkdir(parents=True)
    (usb2_port7 / "peer").symlink_to(usb1_port7)
    (usb1_port7 / "peer").symlink_to(usb2_port7)
    sysfs = tmp_path / "sys_usb_devices"
    sysfs.mkdir()
    (sysfs / "usb1").symlink_to(pci / "usb1")
    (sysfs / "usb2").symlink_to(pci / "usb2")

    assert same_physical_usb_port("2-7", "1-7", sysfs_root=sysfs) is True
    assert same_physical_usb_port("2-7", "usb:1-7", sysfs_root=sysfs) is True
    assert same_physical_usb_port("2-7.2", "1-7.2", sysfs_root=sysfs) is True
    assert same_physical_usb_port("2-7", "1-8", sysfs_root=sysfs) is False
    assert same_physical_usb_port("1-6", "1-7", sysfs_root=sysfs) is False
    assert same_physical_usb_port("2-7.2", "1-7.3", sysfs_root=sysfs) is False


def test_boot_wait_accepts_xhci_companion_port_transition():
    snap = snapshot()
    snap["usb_port_path"] = "2-7"
    probe = Mock(return_value=[device(port="1-7", state="usb_only")])
    with patch("worker.firmware_recovery.same_physical_usb_port", return_value=True), \
         patch("worker.firmware_recovery.time.sleep"):
        wait_for_boot(snap, ["w:ABC"], Mock(), probe)
    probe.assert_called_once()
