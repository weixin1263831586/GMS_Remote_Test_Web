"""AOA 回放过程控制注册表（worker.aoa_control）单测。

覆盖：pause→resume 门控语义、cancel 唤醒暂停等待并抛异常、
预置请求（控制先于注册到达）、TTL 兜底清理。
"""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from foundation.aoa.profile import parse_profile_commands
from worker import aoa_actions, aoa_control
from worker.aoa_control import AoaPlaybackCancelledError
from worker.aoa_session import debug_steps, run_step_sessions
from worker.tests.test_aoa_actions import _stall_device_factory, _stall_usb


class _Clock:
    """可手动推进的单调钟 + 记录型 sleep。"""

    def __init__(self):
        self.now = 100.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class AoAControlTests(unittest.TestCase):
    def setUp(self):
        aoa_control._CONTROLS.clear()

    def tearDown(self):
        aoa_control._CONTROLS.clear()

    def test_pause_resume_gate_blocks_until_resumed(self):
        clock = _Clock()
        events: list[dict] = []
        aoa_control.register("ctl-1")
        aoa_control.request("ctl-1", "pause")
        # 模拟另一线程在两次 poll 之后发出 resume。
        original_sleep = clock.sleep

        def resume_midway(seconds: float) -> None:
            original_sleep(seconds)
            if len(clock.sleeps) == 2:
                aoa_control.request("ctl-1", "resume")

        clock.sleep = resume_midway
        paused_for = aoa_control.wait_if_paused(
            "ctl-1", index=3, total=10, sleep=clock.sleep,
            poll_seconds=0.5,
            on_event=lambda e: events.append(e["event_type"]))
        self.assertGreater(paused_for, 0)
        self.assertEqual(events, ["paused", "resumed"])
        clock.sleeps.clear()
        self.assertEqual(aoa_control.wait_if_paused(
            "ctl-1", index=4, total=10, sleep=clock.sleep), 0.0)
        self.assertEqual(clock.sleeps, [])

    def test_cancel_wakes_paused_wait_and_raises(self):
        clock = _Clock()
        aoa_control.register("ctl-2")
        aoa_control.request("ctl-2", "pause")
        # 模拟另一线程在两次 poll 之间发出 cancel。
        original_sleep = clock.sleep

        def cancel_midway(seconds: float) -> None:
            original_sleep(seconds)
            if len(clock.sleeps) == 2:
                aoa_control.request("ctl-2", "cancel")

        clock.sleep = cancel_midway
        with self.assertRaises(AoaPlaybackCancelledError) as ctx:
            aoa_control.wait_if_paused("ctl-2", index=5, total=10,
                                       sleep=clock.sleep, poll_seconds=0.5)
        self.assertEqual(ctx.exception.index, 5)
        self.assertEqual(ctx.exception.total, 10)

    def test_cancel_before_gate_raises_immediately(self):
        clock = _Clock()
        aoa_control.request("ctl-3", "cancel")  # 预置：先于注册到达
        with self.assertRaises(AoaPlaybackCancelledError):
            aoa_control.wait_if_paused("ctl-3", index=1, total=2,
                                       sleep=clock.sleep)
        # 预置请求同样支持 pause 预置（第一步即暂停）。
        aoa_control.request("ctl-4", "pause")
        self.assertEqual(aoa_control.status("ctl-4"), {"paused": True,
                                                       "cancelled": False})

    def test_unsupported_action_rejected(self):
        with self.assertRaises(ValueError):
            aoa_control.request("ctl-5", "rewind")

    def test_ttl_purges_stale_entries(self):
        aoa_control.register("ctl-6")
        control = aoa_control._CONTROLS["ctl-6"]
        control.created_at = time.monotonic() - (aoa_control._CONTROL_TTL_SECONDS + 10)
        self.assertIsNone(aoa_control.status("ctl-6"))
        # 下一次 request 重新登记（旧的已清理）。
        aoa_control.request("ctl-6", "pause")
        self.assertTrue(aoa_control.status("ctl-6")["paused"])


class PlaybackSequenceControlTests(unittest.TestCase):
    """run_aoa_sequence 控制门接线：预置 cancel 在第一步抛异常。"""

    def test_preset_cancel_fails_sequence_at_first_step(self):
        clock = _Clock()
        aoa_control._CONTROLS.clear()

        # 门控协议即 sequence 每条命令前的调用：预置 cancel 在第一步抛。
        aoa_control.request("seq-1", "cancel")  # 预置：先于注册到达
        with self.assertRaises(AoaPlaybackCancelledError):
            aoa_control.wait_if_paused(
                "seq-1", index=1, total=2, sleep=clock.sleep)

        # 预置 pause：第一步门内等待，模拟另一线程两次 poll 后 resume。
        aoa_control.request("seq-2", "pause")
        original_sleep = clock.sleep

        def resume_midway(seconds: float) -> None:
            original_sleep(seconds)
            if len(clock.sleeps) == 2:
                aoa_control.request("seq-2", "resume")

        clock.sleep = resume_midway
        self.assertGreater(aoa_control.wait_if_paused(
            "seq-2", index=1, total=2, sleep=clock.sleep,
            poll_seconds=0.5), 0)
        clock.sleeps.clear()
        self.assertEqual(aoa_control.wait_if_paused(
            "seq-2", index=2, total=2, sleep=clock.sleep), 0.0)
        self.assertEqual(clock.sleeps, [])
        aoa_control._CONTROLS.clear()


def test_stale_pause_cannot_override_newer_resume():
    aoa_control.request("ordered", "resume", revision=2)
    aoa_control.request("ordered", "pause", revision=1)
    assert aoa_control.status("ordered")["paused"] is False
    aoa_control.unregister("ordered")


def test_paused_playback_stops_when_lease_is_revoked():
    aoa_control.request("revoked", "pause")
    checks = []

    def validate():
        checks.append(True)
        if len(checks) > 1:
            raise RuntimeError("lease revoked")

    with pytest.raises(RuntimeError, match="lease revoked"):
        aoa_control.wait_if_paused("revoked", index=2, total=3, sleep=lambda _: None, on_tick=validate)
    aoa_control.unregister("revoked")


def test_pause_resume_does_not_replay_completed_input(monkeypatch):
    state = {"registered": [], "events": []}
    _stall_usb(monkeypatch, state, stall_channels=set())
    phases = []
    control_id = "resume-sequence"

    def event(value):
        phases.append((value["phase"], value["index"]))
        if phases[-1] == ("completed", 1):
            aoa_control.request(control_id, "pause")

    def sleep(seconds):
        if seconds == 0.2:
            aoa_control.request(control_id, "resume")

    result = aoa_actions.run_aoa_sequence("partial-hid-device", ["click 10 10", "click 20 20"],
        sleep=sleep, control_id=control_id, on_event=event)
    assert result["commands_executed"] == 2
    assert phases == [("running", 1), ("completed", 1), ("paused", 2), ("resumed", 2), ("running", 2), ("completed", 2)]
    downs = [data for hid, data in state["events"] if hid == 3 and data[0] == 3]
    assert len(downs) == 2


def test_pause_budget_is_bounded_and_local_requests_are_read_during_wait(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(aoa_control, "time", SimpleNamespace(monotonic=lambda: clock.now))
    local = {"action": "pause", "revision": 1}
    reads = []

    def read():
        reads.append(True)
        return local

    try:
        with pytest.raises(RuntimeError, match="pause budget exceeded"):
            aoa_control.wait_if_paused("budget", index=2, total=3, sleep=clock.sleep,
                poll_seconds=10, read_source=read)
        assert len(reads) > 1
    finally:
        aoa_control.unregister("budget")


def test_public_sequence_registers_full_channels_once_and_only_executes_queued_inputs(monkeypatch):
    state = {"registered": [], "events": []}
    _stall_usb(monkeypatch, state, set())
    core, _ = aoa_actions._usb()
    monkeypatch.setattr(aoa_actions, "_usb", lambda: (core, SimpleNamespace(dispose_resources=lambda device: None)))
    clock, events, reads = [0.0], [], [0]
    monkeypatch.setattr(aoa_actions.time, "monotonic", lambda: clock[0])

    def source(*, close=False):
        assert not state.get("reset")  # USB must remain open, including idle polls.
        reads[0] += 1
        if reads[0] == 1:
            return {"sequence": 1, "command": "click 180 525"}
        if reads[0] == 4:
            return {"sequence": 2, "command": "click 180 580"}
        if close:
            assert reads[0] > 4
        return None

    result = aoa_actions.run_aoa_sequence("partial-hid-device", ["click 180 525", "back", "write a"],
        debug_command_source=source, on_event=events.append, sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    assert result["commands_executed"] == 2
    assert state["registered"] == [3, 1, 2]  # Frozen from full batch, including unexecuted commands.
    assert state["reset"] == 1 and result["native_mode_restored"] is True
    assert [(event["phase"], event["debug_sequence"]) for event in events] == [
        ("running", 1), ("completed", 1), ("running", 2), ("completed", 2)]
    assert all(channel == 3 for channel, data in state["events"][:-3])  # Only requested touch inputs, then cleanup.


def test_idle_debug_cancel_cleans_up_without_sending_next_input(monkeypatch):
    state = {"registered": [], "events": []}
    _stall_usb(monkeypatch, state, set())
    core, _ = aoa_actions._usb()
    monkeypatch.setattr(aoa_actions, "_usb", lambda: (core, SimpleNamespace(dispose_resources=lambda device: None)))
    cancelled = [False]

    def source(**kwargs):
        cancelled[0] = True
        return None

    with pytest.raises(aoa_control.AoaPlaybackCancelledError):
        aoa_actions.run_aoa_sequence("partial-hid-device", ["click 180 525"],
            debug_command_source=source, control_id="dbg-cancel", sleep=lambda seconds: None,
            control_source=lambda: {"action": "cancel" if cancelled[0] else "resume", "revision": int(cancelled[0])})
    assert state["reset"] == 1
    assert aoa_control.status("dbg-cancel") is None
    assert len(state["events"]) == 1  # Release touch only; no user input.


def test_new_hid_channel_is_rejected_before_any_input():
    steps = debug_steps(lambda **kwargs: {"sequence": 1, "command": "write abc"},
        parse_profile_commands(["click 180 525"]), tick=lambda: None, sleep=lambda seconds: None,
        clock=lambda: 0, error_type=RuntimeError)
    with pytest.raises(RuntimeError, match="another HID channel"):
        next(steps)


def test_fencing_is_checked_while_waiting_for_user():
    def lost():
        raise RuntimeError("claim changed")
    steps = debug_steps(lambda **kwargs: None, parse_profile_commands(["click 180 525"]),
        tick=lost, sleep=lambda seconds: None, clock=lambda: 0, error_type=RuntimeError)
    with pytest.raises(RuntimeError, match="claim changed"):
        next(steps)


def _clean_step_result():
    return {"success": True, "commands_executed": 1, "native_mode_restored": True,
            "cleanup_errors": [], "usb_reconnections": 0}


def _execute_step_sessions(commands, **kwargs):
    return run_step_sessions("ABC", commands, parse_profile_commands(commands),
        error_type=RuntimeError, sleep=kwargs.pop("sleep", lambda seconds: None),
        validate=kwargs.pop("validate", lambda: None),
        wait_adb=kwargs.pop("wait_adb", lambda *args: {}), **kwargs)


def test_each_input_has_a_clean_session_sleep_runs_with_hid_absent_and_wait_adb_once():
    commands = ["click 180 525", "sleep 2000", "back"]
    sessions, events, order = [], [], []

    def one(text, deadline, report):
        sessions.append(text)
        order.extend([("connect", text), ("input", text), ("cleanup", text)])
        return _clean_step_result()

    wait = Mock(return_value={"adb_recovered": True, "adb_state": "device"})
    result = _execute_step_sessions(commands, run_one=one, on_event=events.append,
        sleep=lambda seconds: order.append(("native_sleep", seconds)), wait_adb=wait, wait_adb_seconds=60)
    assert sessions == ["click 180 525", "back"]
    assert order[2:4] == [("cleanup", "click 180 525"), ("native_sleep", 2)]
    assert [(event["phase"], event["index"], event["total"]) for event in events] == [
        ("running", 1, 3), ("completed", 1, 3), ("running", 2, 3),
        ("completed", 2, 3), ("running", 3, 3), ("completed", 3, 3)]
    assert result["commands_executed"] == 3 and result["success"] is True
    assert result["hid_session_mode"] == "per_command"
    wait.assert_called_once_with("ABC", 60)


def test_uncertain_input_is_not_retried_and_later_steps_never_run():
    one = Mock(side_effect=[_clean_step_result(), RuntimeError("device vanished")])
    with pytest.raises(RuntimeError, match="device vanished"):
        _execute_step_sessions(["click 180 525", "click 180 450", "click 290 320"], run_one=one)
    assert one.call_count == 2
    assert [call.args[0] for call in one.call_args_list] == ["click 180 525", "click 180 450"]


def test_nested_failure_receipt_uses_profile_step_instead_of_single_step_index():
    error = RuntimeError("connection vanished before input")
    error.aoa_result = {"failed_index": 1, "failed_input_state": "not_sent", "failed_reports_sent": 0}
    one = Mock(side_effect=[_clean_step_result(), error])
    with pytest.raises(RuntimeError) as caught:
        _execute_step_sessions(["click 320 320", "sleep 3000", "click 180 280"], run_one=one)
    result = caught.value.aoa_result
    assert result["failed_index"] == 3 and result["commands_executed"] == 2
    assert result["failed_command"] == "click 180 280"
    assert result["failed_input_state"] == "not_sent"
    assert result["last_input_index"] == 1 and result["last_input_command"] == "click 320 320"


@pytest.mark.parametrize("failure", [{"native_mode_restored": False}, {"cleanup_errors": [{"step": "reset_usb"}]}])
def test_unclean_usb_state_stops_before_next_step(failure):
    one = Mock(return_value={**_clean_step_result(), **failure})
    with pytest.raises(RuntimeError, match="clean USB state"):
        _execute_step_sessions(["click 180 525", "back"], run_one=one)
    one.assert_called_once()


def test_cancel_stops_before_next_session_and_unregisters_control():
    one = Mock(return_value=_clean_step_result())
    states = iter([{"action": "resume", "revision": 1}, {"action": "cancel", "revision": 2}])
    with pytest.raises(aoa_control.AoaPlaybackCancelledError):
        _execute_step_sessions(["click 180 525", "back"], run_one=one,
            control_id="pb-step-cancel", control_source=lambda: next(states))
    one.assert_called_once()
    assert aoa_control.status("pb-step-cancel") is None


def test_fencing_is_checked_between_sessions():
    lost = False

    def one(*args):
        nonlocal lost
        lost = True
        return _clean_step_result()

    def validate():
        if lost:
            raise RuntimeError("claim changed")

    with pytest.raises(RuntimeError, match="claim changed"):
        _execute_step_sessions(["click 180 525", "back"], run_one=one, validate=validate)


def test_public_sequence_uses_single_step_engine_and_preserves_its_mode(monkeypatch):
    state = {"registered": [], "events": []}
    _stall_usb(monkeypatch, state, set())
    core, _ = aoa_actions._usb()

    def find(**kwargs):
        device = _stall_device_factory(state, set())
        transfer = device.ctrl_transfer

        def request(request_type, request, value, index, data, timeout):
            if request == 53:  # Accessory START re-enumerates after each native reset.
                state["reset"] = 0
            return transfer(request_type, request, value, index, data, timeout)

        device.ctrl_transfer = request
        return iter([device])

    monkeypatch.setattr(core, "find", find)
    resets = []
    reset = aoa_actions._reset_usb
    monkeypatch.setattr(aoa_actions, "_reset_usb", lambda device: (resets.append(device), reset(device))[-1])
    monkeypatch.setattr(aoa_actions, "_usb", lambda: (core, SimpleNamespace(dispose_resources=lambda device: None)))
    result = aoa_actions.run_aoa_sequence("partial-hid-device", ["click 180 525", "sleep 200", "back"],
        session_mode="per_command", touch_mode="pointer", sleep=lambda seconds: None)
    assert state["registered"] == [3, 2]  # A touch-only session, then a system-key-only session.
    assert len(resets) == 2
    assert result["commands_executed"] == 3 and result["hid_session_mode"] == "per_command"


def test_pause_resume_keeps_global_step_number_and_never_redispatches(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("worker.aoa_session.time.monotonic", lambda: clock[0])
    state = {"action": "pause", "revision": 1}
    events = []

    def sleep(seconds):
        clock[0] += seconds
        state.update(action="resume", revision=2)

    one = Mock(return_value=_clean_step_result())
    result = _execute_step_sessions(["click 180 525", "back"], run_one=one, on_event=events.append,
        sleep=sleep, control_id="pb-step-pause", control_source=lambda: state)
    assert result["success"] is True and one.call_count == 2
    assert [(e["phase"], e["index"]) for e in events][:3] == [("paused", 1), ("resumed", 1), ("running", 1)]


def test_operation_budget_is_checked_before_any_input(monkeypatch):
    ticks = iter([0.0, 1000.0])
    monkeypatch.setattr("worker.aoa_session.time.monotonic", lambda: next(ticks))
    one = Mock()
    with pytest.raises(RuntimeError, match="budget exceeded"):
        _execute_step_sessions(["click 180 525"], run_one=one)
    one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
