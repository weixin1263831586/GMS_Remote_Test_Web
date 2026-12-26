"""AOA 会话期 adb daemon 抑制（adb_suppression）的单元测试。

不执行真实 ``adb kill-server``：通过 monkeypatch 替换模块级 _kill_adb_server
观察调用；跨进程 flag 走独立临时目录，测试间互不污染。
"""

from __future__ import annotations

import time

import pytest

from worker import adb_suppression


@pytest.fixture()
def suppression_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    monkeypatch.setattr(adb_suppression, "_SESSIONS", 0)
    monkeypatch.setattr(adb_suppression, "_SESSION_SERIALS", [])
    killed: list[int] = []
    monkeypatch.setattr(adb_suppression, "_kill_adb_server", lambda: killed.append(1))
    return tmp_path, killed


def test_first_session_kills_daemon_and_sets_flag(suppression_env, monkeypatch):
    _tmp, killed = suppression_env
    assert adb_suppression.adb_daemon_suppressed() is False

    session = adb_suppression.begin_suppression()
    try:
        assert killed == [1]
        assert adb_suppression.adb_daemon_suppressed() is True
    finally:
        session.end()

    assert adb_suppression.adb_daemon_suppressed() is False


def test_concurrent_sessions_kill_once_and_restore_on_last(suppression_env):
    _tmp, killed = suppression_env
    first = adb_suppression.begin_suppression()
    second = adb_suppression.begin_suppression()
    assert killed == [1]
    first.end()
    # 还有活动会话：守护进程保持被抑制，flag 仍在。
    assert adb_suppression.adb_daemon_suppressed() is True
    second.end()
    assert adb_suppression.adb_daemon_suppressed() is False


def test_double_end_is_idempotent(suppression_env):
    session = adb_suppression.begin_suppression()
    session.end()
    session.end()
    assert adb_suppression.adb_daemon_suppressed() is False


def test_stale_flag_from_crashed_session_expires(suppression_env, monkeypatch):
    stale_time = time.time() - (adb_suppression.FLAG_TTL_SECONDS + 60)
    flag = adb_suppression._flag_path()
    flag.write_text('{"pid": 999, "serials": []}', encoding="utf-8")
    import os

    os.utime(flag, (stale_time, stale_time))
    assert adb_suppression.adb_daemon_suppressed() is False

    # 会话重开会覆盖 stale flag（时间戳刷新），TTL 只在无存活会话时兜底。
    session = adb_suppression.begin_suppression()
    try:
        assert adb_suppression.adb_daemon_suppressed() is True
    finally:
        session.end()


def test_probe_devices_skips_adb_enumeration_while_suppressed(
    tmp_path, monkeypatch,
):
    """probe_devices 在抑制窗口内不产生 adb 枚举输出，fastboot/usb_only 照常。"""
    from worker import device_actions

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    monkeypatch.setattr(adb_suppression, "_SESSIONS", 0)
    monkeypatch.setattr(adb_suppression, "_kill_adb_server", lambda: None)
    monkeypatch.setattr(
        device_actions, "_adb_daemon_suppressed", lambda: True)

    calls: list[list[str]] = []

    def fake_run(argv, timeout=10, env=None):
        calls.append(list(argv))
        if argv[:1] == ["adb"]:
            return "List of devices attached\nSERIAL\tdevice usb:1-6\n"
        if argv[:1] == ["fastboot"]:
            return "FASTSERIAL\tfastboot\n"
        return ""

    monkeypatch.setattr(device_actions, "_run", fake_run)
    monkeypatch.setattr(
        device_actions, "_probe_usb_only_devices", lambda known: [])

    devices = device_actions.probe_devices()

    assert not any(argv[:1] == ["adb"] for argv in calls)
    assert [item["serial"] for item in devices] == ["FASTSERIAL"]
    assert devices[0]["state"] == "fastboot"


def test_probe_devices_enumerates_adb_when_not_suppressed(tmp_path, monkeypatch):
    from worker import device_actions

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    monkeypatch.setattr(
        device_actions, "_adb_daemon_suppressed", lambda: False)

    def fake_run(argv, timeout=10, env=None):
        if argv[:1] == ["adb"]:
            return "List of devices attached\nRK3576GMS1\tdevice usb:1-6\n"
        return ""

    monkeypatch.setattr(device_actions, "_run", fake_run)
    # liveness 往返与宿主机 adb 解耦（同 test_inventory 的 autouse 夹具）。
    monkeypatch.setattr(
        device_actions, "_adb_transport_alive", lambda *_a, **_k: True)
    monkeypatch.setattr(
        device_actions, "_probe_usb_only_devices", lambda known: [])

    devices = device_actions.probe_devices()
    assert [item["serial"] for item in devices] == ["RK3576GMS1"]
    assert devices[0]["state"] == "available"


def test_per_pid_flags_survive_other_process_session_end(tmp_path, monkeypatch):
    """跨进程：A 进程结束只删自己的 flag，B 进程的抑制不受影响。"""
    import os

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    pid_holder = {"pid": 100}
    monkeypatch.setattr(os, "getpid", lambda: pid_holder["pid"])
    # flag 归属的 PID 是伪造值，存活探测在本测试里恒为真：这里只验证
    # 每个进程只清理自己的 flag。
    monkeypatch.setattr(
        "foundation.adb.suppression._pid_exists", lambda _pid: True)
    stopped_pids = []
    monkeypatch.setattr(adb_suppression, "_kill_adb_server",
                        lambda: stopped_pids.append(pid_holder["pid"]))

    uid = getattr(os, "getuid", lambda: 0)()
    flag_a = tmp_path / f"gms-aoa-adb-suppression-{uid}-100.flag"
    flag_b = tmp_path / f"gms-aoa-adb-suppression-{uid}-200.flag"

    # 进程 A 开会话（写 pid-100 flag）
    adb_suppression._SESSIONS = 0
    adb_suppression._SESSION_SERIALS = []
    session_a = adb_suppression.begin_suppression("A-1")
    assert flag_a.exists()
    assert adb_suppression.adb_daemon_suppressed() is True

    # 进程 B 开会话（独立计数、写 pid-200 flag）
    pid_holder["pid"] = 200
    adb_suppression._SESSIONS = 0
    adb_suppression._SESSION_SERIALS = []
    session_b = adb_suppression.begin_suppression("B-1")
    assert flag_b.exists()

    # 进程 A 结束自己的会话：只删 pid-100，B 的抑制必须存活
    pid_holder["pid"] = 100
    adb_suppression._SESSIONS = 1
    session_a.end()
    assert not flag_a.exists()
    assert flag_b.exists()
    assert adb_suppression.adb_daemon_suppressed() is True

    # 进程 B 结束：目录清空，抑制解除
    pid_holder["pid"] = 200
    adb_suppression._SESSIONS = 1
    session_b.end()
    assert not flag_b.exists()
    assert adb_suppression.adb_daemon_suppressed() is False
    assert stopped_pids == [100, 200]


def test_flag_publishes_serials_under_replay(suppression_env):
    """跨进程读者要能区分「这台在回放」和「adb 不可用」。"""
    from foundation.adb import suppression as shared

    session = adb_suppression.begin_suppression("RK3588-1")
    try:
        assert shared.active_serials() == {"RK3588-1"}
        assert adb_suppression.active_replay_serials() == {"RK3588-1"}
    finally:
        session.end()

    assert shared.active_serials() == set()
    assert adb_suppression.adb_daemon_suppressed() is False


def test_concurrent_sessions_track_each_serial(suppression_env):
    """同进程并发回放两台：结束任意一台都不影响另一台的序列记录。"""
    from foundation.adb import suppression as shared

    first = adb_suppression.begin_suppression("A-1")
    second = adb_suppression.begin_suppression("B-2")
    try:
        assert shared.active_serials() == {"A-1", "B-2"}
        first.end()
        assert shared.active_serials() == {"B-2"}
    finally:
        second.end()

    assert shared.active_serials() == set()


def test_begin_waits_for_first_daemon_suppression(suppression_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from foundation.adb import suppression as shared

    entered = Event()
    release = Event()
    second_started = Event()
    second_returned = Event()

    def kill():
        entered.set()
        assert release.wait(5)

    def begin_second():
        second_started.set()
        session = adb_suppression.begin_suppression("B")
        second_returned.set()
        return session

    monkeypatch.setattr(adb_suppression, "_kill_adb_server", kill)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(adb_suppression.begin_suppression, "A")
        try:
            assert entered.wait(5)
            second = pool.submit(begin_second)
            assert second_started.wait(5)
            assert not second_returned.wait(0.1)
        finally:
            release.set()
        session_a = first.result(timeout=5)
        session_b = second.result(timeout=5)
        try:
            assert shared.active_serials() == {"A", "B"}
        finally:
            session_a.end()
            session_b.end()
    assert not shared.suppressed()


def test_last_end_cannot_remove_a_new_session_flag(suppression_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from foundation.adb import suppression as shared

    entered = Event()
    release = Event()
    next_started = Event()
    next_returned = Event()
    original_clear = shared.clear_suppressed

    def delayed_clear():
        entered.set()
        assert release.wait(5)
        original_clear()

    def begin_next():
        next_started.set()
        session = adb_suppression.begin_suppression("B")
        next_returned.set()
        return session

    session_a = adb_suppression.begin_suppression("A")
    monkeypatch.setattr(shared, "clear_suppressed", delayed_clear)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ending = pool.submit(session_a.end)
        try:
            assert entered.wait(5)
            beginning = pool.submit(begin_next)
            assert next_started.wait(5)
            assert not next_returned.wait(0.1)
        finally:
            release.set()
        ending.result(timeout=5)
        session_b = beginning.result(timeout=5)
        try:
            assert shared.active_serials() == {"B"}
            assert shared.suppressed()
        finally:
            session_b.end()
    assert not shared.suppressed()


def test_flag_from_dead_owner_stops_suppressing_before_ttl(tmp_path, monkeypatch):
    """崩溃/重启进程留下的 flag 立即失效，不必等 TTL 走完。"""
    from foundation.adb import suppression as shared

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    monkeypatch.setattr(adb_suppression, "_SESSIONS", 0)
    monkeypatch.setattr(adb_suppression, "_SESSION_SERIALS", [])

    dead_pid = _reaped_pid()
    shared.mark_suppressed(["RK3588-1"], pid=dead_pid)
    assert shared.flag_path(dead_pid).exists()

    assert shared.suppressed() is False
    assert shared.active_serials() == set()
    assert adb_suppression.adb_daemon_suppressed() is False


def test_flag_from_live_owner_keeps_suppressing(tmp_path, monkeypatch):
    """存活进程的 flag 仍是抑制依据，不能被存活探测误判。"""
    import os

    from foundation.adb import suppression as shared

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    monkeypatch.setattr(adb_suppression, "_SESSIONS", 0)
    monkeypatch.setattr(adb_suppression, "_SESSION_SERIALS", [])

    shared.mark_suppressed(["RK3588-1"], pid=os.getpid())
    assert shared.suppressed() is True
    assert shared.active_serials() == {"RK3588-1"}


def test_flag_with_unreadable_owner_keeps_ttl_rule(tmp_path, monkeypatch):
    """归属无法解析时保守沿用 TTL，绝不提前解除真实会话。"""
    import os

    from foundation.adb import suppression as shared

    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    uid = getattr(os, "getuid", lambda: 0)()
    flag = tmp_path / f"gms-aoa-adb-suppression-{uid}-unknown.flag"
    flag.write_text('{"pid": 0, "serials": ["RK3588-1"]}', encoding="utf-8")

    assert shared.suppressed() is True
    assert shared.active_serials() == {"RK3588-1"}


def _reaped_pid() -> int:
    """A pid whose process has already exited."""
    import subprocess

    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


@pytest.mark.parametrize("failure", ["timeout", "exit", "missing"])
def test_failed_daemon_stop_does_not_grant_suppression(suppression_env, monkeypatch, failure):
    import subprocess

    from foundation.adb import suppression as shared

    errors = {
        "timeout": subprocess.TimeoutExpired(["adb", "kill-server"], 15),
        "exit": subprocess.CalledProcessError(1, ["adb", "kill-server"]),
        "missing": FileNotFoundError("adb"),
    }

    def failed_stop():
        raise errors[failure]

    monkeypatch.setattr(adb_suppression, "_kill_adb_server", failed_stop)
    with pytest.raises(type(errors[failure])):
        adb_suppression.begin_suppression("A")
    assert not shared.suppressed()
    assert not adb_suppression.adb_daemon_suppressed()
    assert shared.active_serials() == set()

    monkeypatch.setattr(adb_suppression, "_kill_adb_server", lambda: None)
    session = adb_suppression.begin_suppression("B")
    try:
        assert shared.active_serials() == {"B"}
    finally:
        session.end()
    assert not shared.suppressed()
