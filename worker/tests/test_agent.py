from __future__ import annotations

import hashlib
import math
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from foundation.net.remote_execution import begin_remote_execution, load_remote_execution
from foundation.observability.log_setup import request_correlation
from foundation.proc.command_result import CommandResult
from worker.app import WorkerAgent, manage_local_vnc, restart_local_vnc
from worker.client import ControllerClient
from worker.config import WorkerConfig
from worker.runtime import WorkerRuntime


def worker_config(tmp_path):
    return WorkerConfig(
        worker_id="worker-test",
        controller_url="https://controller",
        token="token",
        data_root=tmp_path / "data",
        suite_roots=[tmp_path / "suites"],
    )


def test_worker_entrypoint_imports_without_web_dependencies():
    project_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-E", "-S", "-c", "import worker.entrypoint"],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_registration_only_advertises_novnc_when_both_ports_are_ready(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))

    with patch("worker.app.shutil.which", return_value="/bin/tool"), patch(
        "worker.app._port_listening", return_value=False,
    ), patch(
        "worker.app._rfb_handshake_ok", return_value=False,
    ):
        capabilities = agent.registration()["capabilities"]

    assert capabilities["adb"] is True
    assert capabilities["adb_proxy_logs"] is True
    assert "aoa_record_input_v1" in capabilities
    assert "aoa_usb_hid_v1" in capabilities
    assert "novnc_port" not in capabilities


def test_registration_reports_tradefed_families_from_suite_roots(tmp_path):
    """无套件盘的 Worker 不再谎报 cts/gts/vts/sts=True；有启动器时如实上报。"""
    suites_root = tmp_path / "suites"
    tools_dir = suites_root / "android-cts" / "android-cts" / "tools"
    tools_dir.mkdir(parents=True)
    launcher = tools_dir / "cts-tradefed"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)

    agent = WorkerAgent(worker_config(tmp_path))
    with patch("worker.app.shutil.which", return_value="/bin/tool"), patch(
        "worker.app._port_listening", return_value=False,
    ), patch(
        "worker.app._rfb_handshake_ok", return_value=False,
    ):
        capabilities = agent.registration()["capabilities"]

    assert capabilities["cts"] is True
    assert capabilities["gts"] is False
    assert capabilities["vts"] is False
    assert capabilities["sts"] is False
    assert capabilities["tradefed"] is True

    # 无套件盘：全部 False（旧行为恒为 True，Controller 会派发必败任务）。
    empty = WorkerAgent(worker_config(tmp_path / "missing"))
    with patch("worker.app.shutil.which", return_value="/bin/tool"), patch(
        "worker.app._port_listening", return_value=False,
    ), patch(
        "worker.app._rfb_handshake_ok", return_value=False,
    ):
        empty_capabilities = empty.registration()["capabilities"]
    assert empty_capabilities["tradefed"] is False
    assert empty_capabilities["cts"] is False


def test_tradefed_launcher_detection_requires_exec_bit(tmp_path):
    """存在文件但无执行位的启动器不算可用能力（与 scan_suites 的
    available 判定一致）。"""
    from worker.suite_actions import tradefed_launcher_families

    suites_root = tmp_path / "suites"
    tools_dir = suites_root / "tools"
    tools_dir.mkdir(parents=True)
    launcher = tools_dir / "gts-tradefed"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o644)

    assert tradefed_launcher_families([suites_root]) == set()

    launcher.chmod(0o755)
    assert tradefed_launcher_families([suites_root]) == {"gts"}


def test_registration_advertises_novnc_when_rfb_handshake_succeeds(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))

    with patch("worker.app.shutil.which", return_value="/bin/tool"), patch(
        "worker.app._port_listening", return_value=True,
    ), patch(
        "worker.app._rfb_handshake_ok", return_value=True,
    ):
        capabilities = agent.registration()["capabilities"]

    assert capabilities["novnc_port"] == 6080


def test_source_only_registration_disables_test_host_capabilities(tmp_path):
    config = worker_config(tmp_path)
    config.source_only = True
    agent = WorkerAgent(config)

    with patch(
        "worker.app.adb_proxy_capability_status",
        return_value={"installed": True, "version": "adb-proxy 0.4.5"},
    ), patch(
        "worker.app.shutil.which",
        side_effect=lambda name: f"/usr/bin/{name}" if name == "adb" else None,
    ):
        capabilities = agent.registration()["capabilities"]

    assert capabilities["adb"] is True
    assert capabilities["adb_proxy"] is True
    assert capabilities["adb_proxy_source_only"] is True
    assert capabilities["tradefed"] is False
    assert capabilities["fastboot"] is False
    assert capabilities["usbip_client"] is False


def test_restart_vnc_command_kills_and_restarts(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    command = {"id": "cmd-vnc", "command_type": "restart_vnc", "payload": {}}
    with patch("worker.app.threading.Thread") as thread, patch(
        "worker.app.restart_local_vnc", return_value={"rfb_ok": True}
    ) as mock_fn:
        agent.handle(command)
        mock_fn.assert_not_called()
        assert agent.client.ack.call_args.args[1] == "running"
        thread.return_value.start.assert_called_once()
        agent.run_slow_command(command)
    mock_fn.assert_called_once()
    assert agent.client.ack.call_args.args[1] == "completed"


def test_usbip_command_runs_in_background_so_heartbeats_are_not_blocked(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    thread = MagicMock()
    command = {
        "id": "cmd-usbip",
        "command_type": "usbip_attach",
        "payload": {"source_host": "192.0.2.10", "busids": ["1-1"]},
    }

    with patch("worker.app.threading.Thread", return_value=thread) as thread_cls, \
            patch("worker.app.execute_usbip_action") as execute:
        agent.handle(command)

    execute.assert_not_called()
    thread_cls.assert_called_once_with(
        target=agent.run_usbip_action,
        args=(command,),
        name="USBIP-cmd-usbip",
        daemon=True,
    )
    thread.start.assert_called_once_with()
    assert agent.runtime.previous_command("cmd-usbip")["status"] == "running"
    agent.client.ack.assert_called_once_with("cmd-usbip", "running", {}, "")


def test_slow_commands_run_in_background_so_heartbeats_are_not_blocked(tmp_path):
    """device_action / connect_vpn 同步执行可到 60-180s，会饿死主循环心跳
    （Controller 默认 45s 判 worker_lost，打断运行中任务），必须后台化。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    thread = MagicMock()
    vpn_command = {
        "id": "cmd-vpn",
        "command_type": "connect_vpn",
        "payload": {"vpn_name": "office"},
    }
    action_command = {
        "id": "cmd-dev",
        "command_type": "device_action",
        "payload": {"action": "reboot", "devices": []},
    }

    with patch("worker.app.threading.Thread", return_value=thread) as thread_cls, \
            patch("worker.app.execute_device_action") as execute, \
            patch("worker.app.run_checked_command") as run:
        agent.handle(vpn_command)
        agent.handle(action_command)

    execute.assert_not_called()
    run.assert_not_called()
    assert thread_cls.call_count == 2
    assert agent.runtime.previous_command("cmd-vpn")["status"] == "running"
    assert agent.runtime.previous_command("cmd-dev")["status"] == "running"


def test_background_slow_command_reports_completion(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {
        "id": "cmd-dev",
        "trace_id": "web-trace",
        "command_type": "device_action",
        "payload": {"action": "reboot", "devices": []},
    }
    result = {"rebooted": ["serial-1"]}

    def execute(*args, **kwargs):
        assert request_correlation.get() == ("cmd-dev", "web-trace")
        return result

    with patch("worker.app.execute_device_action", side_effect=execute):
        agent.run_slow_command(command)

    assert request_correlation.get() is None
    saved = agent.runtime.previous_command("cmd-dev")
    assert saved["status"] == "completed"
    agent.client.ack.assert_called_once()
    ack_args = agent.client.ack.call_args.args
    assert ack_args[:2] == ("cmd-dev", "completed")
    assert ack_args[2]["rebooted"] == ["serial-1"]
    assert ack_args[2]["remote_confirmation"] == "completed"
    assert ack_args[2]["task_id"] == "cmd-dev"
    assert ack_args[2]["execution_id"]
    assert ack_args[3] == ""


def test_background_slow_command_reports_failure(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {
        "id": "cmd-vpn",
        "command_type": "connect_vpn",
        "payload": {"vpn_name": "missing"},
    }

    with patch("worker.app.run_checked_command",
               side_effect=OSError("nmcli missing")):
        agent.run_slow_command(command)

    saved = agent.runtime.previous_command("cmd-vpn")
    assert saved["status"] == "failed"
    assert agent.client.ack.call_args.args[1] == "failed"


def test_background_aoa_failure_keeps_step_and_adb_evidence(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {"id": "cmd-aoa-failed", "command_type": "device_action",
               "payload": {"action": "aoa_sequence", "devices": ["ABC"]}}
    error = RuntimeError("USB reconnect failed before step 63")
    error.aoa_result = {"failed_index": 63, "commands_executed": 62,
                        "adb_state": "unauthorized", "adb_recovered": False}
    error.cleanup_errors = [{"step": "reset_usb", "error": "device vanished"}]
    with patch("worker.app.execute_device_action", side_effect=error), patch(
        "worker.app.discover_tradefed_processes", return_value=[]), patch(
        "worker.app._adb_proxy_imports_active", return_value=False):
        agent.run_slow_command(command)
    saved = agent.runtime.previous_command(command["id"])
    assert saved["status"] == "failed"
    result = agent.client.ack.call_args.args[2]
    assert result["failed_index"] == 63 and result["adb_state"] == "unauthorized"
    assert result["success"] is False and result["reconcile_required"] is True
    assert result["cleanup_errors"] == error.cleanup_errors


def test_ack_delivery_failure_preserves_completed_command(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    agent.client.ack.side_effect = ConnectionError("controller unavailable")
    command = {
        "id": "cmd-completed-but-unsynced",
        "command_type": "device_action",
        "payload": {"action": "reboot", "devices": []},
    }

    with patch("worker.app.execute_device_action", return_value={"ok": True}):
        agent.run_slow_command(command)

    saved = agent.runtime.previous_command(command["id"])
    assert saved["status"] == "completed"
    assert saved["controller_synced"] == 0


def test_background_usbip_command_reports_completion(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {
        "id": "cmd-usbip",
        "command_type": "usbip_attach",
        "payload": {"source_host": "192.0.2.10", "busids": ["1-1"]},
    }
    result = {"attached_busids": ["1-1"]}

    with patch("worker.app.execute_usbip_action", return_value=result):
        agent.run_usbip_action(command)

    saved = agent.runtime.previous_command("cmd-usbip")
    assert saved["status"] == "completed"
    assert saved["result"] == result
    agent.client.ack.assert_called_once_with(
        "cmd-usbip", "completed", result, ""
    )
    assert [
        (item["source_host"], item["busid"], item["adb_server_socket"])
        for item in agent.runtime.usbip_assignments()
    ] == [("192.0.2.10", "1-1", "")]
    assert math.isfinite(agent.next_usbip_recovery_at)


def test_background_usbip_detach_disables_recovery_after_last_assignment(
    tmp_path,
):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    agent.runtime.remember_usbip_assignments(
        "192.0.2.10", ["1-1"], "tcp:127.0.0.1:5039"
    )
    command = {
        "id": "cmd-usbip-detach",
        "command_type": "usbip_detach",
        "payload": {"source_host": "192.0.2.10", "busids": ["1-1"]},
    }

    with patch(
        "worker.app.execute_usbip_action",
        return_value={"detached_busids": ["1-1"]},
    ):
        agent.run_usbip_action(command)

    assert agent.runtime.usbip_assignments() == []
    assert math.isinf(agent.next_usbip_recovery_at)


def test_usbip_assignment_survives_runtime_restart_and_detach_clears_it(tmp_path):
    config = worker_config(tmp_path)
    runtime = WorkerRuntime(config)
    runtime.remember_usbip_assignments(
        "192.0.2.10", ["1-1", "1-2"], "tcp:127.0.0.1:5039"
    )

    restarted = WorkerRuntime(config)
    assert [
        (item["source_host"], item["busid"], item["adb_server_socket"])
        for item in restarted.usbip_assignments()
    ] == [
        ("192.0.2.10", "1-1", "tcp:127.0.0.1:5039"),
        ("192.0.2.10", "1-2", "tcp:127.0.0.1:5039"),
    ]

    restarted.forget_usbip_assignments("192.0.2.10", ["1-1"])
    assert [
        item["busid"] for item in restarted.usbip_assignments()
    ] == ["1-2"]


def test_runtime_rebuilds_cleared_database_at_the_same_path(tmp_path):
    """A long-lived Worker whose data/ is cleared or restored under it must
    recreate the schema on the next connect() instead of failing every query
    with "no such table" (same contract as features.devices stores)."""
    config = worker_config(tmp_path)
    runtime = WorkerRuntime(config)
    runtime.save_command("cmd-1", "completed", {"count": 1})

    # Same-inode truncation keeps the identity of the restored file.
    runtime.db_path.write_bytes(b"")
    assert runtime.usbip_assignments() == []

    runtime.save_command("cmd-2", "completed", {})
    assert [item["id"] for item in runtime.unsynced_commands()] == ["cmd-2"]


def test_worker_recovers_persisted_usbip_with_proxy_side_adb(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.runtime.remember_usbip_assignments(
        "192.0.2.10", ["1-1", "1-2"], "tcp:127.0.0.1:5039"
    )

    with patch(
        "worker.app.execute_usbip_action",
        return_value={"attached_busids": ["1-1", "1-2"]},
    ) as execute:
        result = agent.recover_usbip_assignments()

    assert result == {
        "recovered": ["192.0.2.10:1-1", "192.0.2.10:1-2"],
        "errors": [],
    }
    execute.assert_called_once_with(
        "attach",
        "192.0.2.10",
        ["1-1", "1-2"],
        "tcp:127.0.0.1:5039",
    )


def test_worker_recovers_usbip_assignments_with_their_own_generation(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.runtime.remember_usbip_assignments(
        "192.0.2.10", ["1-1"], "tcp:127.0.0.1:5039", 4
    )
    agent.runtime.remember_usbip_assignments(
        "192.0.2.10", ["1-2"], "tcp:127.0.0.1:5039", 7
    )
    agent.runtime.remember_usbip_assignments(
        "192.0.2.11", ["2-1"], "", 9
    )

    with patch(
        "worker.app.execute_usbip_action",
        return_value={"attached_busids": []},
    ) as execute:
        result = agent.recover_usbip_assignments()

    assert result["errors"] == []
    assert [item.args for item in execute.call_args_list] == [
        ("attach", "192.0.2.10", ["1-1"], "tcp:127.0.0.1:5039", 4),
        ("attach", "192.0.2.10", ["1-2"], "tcp:127.0.0.1:5039", 7),
        ("attach", "192.0.2.11", ["2-1"], None, 9),
    ]


def test_uninstall_agent_acks_before_stopping_services(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    with patch("worker.app.stop_local_worker_services") as stop:
        agent.handle({"id": "cmd-uninstall", "command_type": "uninstall_agent", "payload": {}})
        stop.assert_called_once()

    agent.client.ack.assert_called_once()
    assert agent.client.ack.call_args.args[1] == "completed"


def test_worker_config_update_is_applied_without_agent_restart(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"max_jobs": 1}', encoding="utf-8")
    agent = WorkerAgent(worker_config(tmp_path))

    with patch.dict("os.environ", {"GMS_WORKER_CONFIG": str(config_path)}), patch(
        "worker.app.subprocess.Popen"
    ) as restart:
        result = agent.update_worker_config({"max_jobs": 4})

    assert result == {
        "updated": {"max_jobs": 4},
        "applied": True,
        "restarted": False,
    }
    assert agent.config.max_jobs == 4
    restart.assert_not_called()


def test_restart_vnc_uses_managed_headless_units_when_installed(tmp_path):
    unit_root = tmp_path / ".config/systemd/user"
    unit_root.mkdir(parents=True)
    for name in (
        "gms-worker-xvfb.service",
        "gms-worker-x11vnc.service",
        "gms-worker-novnc.service",
    ):
        (unit_root / name).write_text("[Unit]\n", encoding="utf-8")

    completed = CommandResult(code=0)
    with patch("worker.app.Path.home", return_value=tmp_path), patch(
        "worker.app.run_checked_command", return_value=completed
    ) as runner, patch("worker.app.time.sleep"), patch(
        "worker.app._rfb_handshake_ok", return_value=True
    ), patch("worker.app._managed_novnc_healthy", return_value=True):
        result = restart_local_vnc()

    assert result["rfb_ok"] is True
    assert runner.call_args.args[0] == [
        "systemctl", "--user", "restart",
        "gms-worker-xvfb.service",
        "gms-worker-x11vnc.service",
        "gms-worker-novnc.service",
    ]


@pytest.mark.parametrize("rfb,web,expected", [
    ([True], [True], []),
    ([False, True, True], [False, True, True], ["start"]),
    ([True] * 6, [False] * 5 + [True], ["start", "restart"]),
    ([False] * 5 + [True], [True] * 6, ["start", "restart"]),
])
def test_ensure_vnc_preserves_healthy_components(tmp_path, rfb, web, expected):
    unit_root = tmp_path / ".config/systemd/user"
    unit_root.mkdir(parents=True)
    units = ("gms-worker-xvfb.service", "gms-worker-x11vnc.service", "gms-worker-novnc.service")
    for unit in units:
        (unit_root / unit).touch()
    completed = CommandResult(code=0)
    with patch("worker.app.Path.home", return_value=tmp_path), patch(
        "worker.app.run_checked_command", return_value=completed
    ) as run, patch("worker.app.time.sleep"), patch(
        "worker.app._rfb_handshake_ok", side_effect=rfb
    ), patch("worker.app._managed_novnc_healthy", side_effect=web):
        result = manage_local_vnc()
    assert result["rfb_ok"] and result["websockify_listening"]
    assert [call.args[0][2] for call in run.call_args_list] == expected
    if len(expected) == 2:
        assert run.call_args.args[0][3:] == [units[1] if not rfb[1] else units[2]]


def test_ensure_vnc_command_uses_non_disruptive_path(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {"id": "ensure-vnc", "command_type": "ensure_vnc", "payload": {}}
    with patch("worker.app.threading.Thread") as thread, patch(
        "worker.app.manage_local_vnc", return_value={"rfb_ok": True}
    ) as ensure:
        agent.handle(command)
        ensure.assert_not_called()
        thread.return_value.start.assert_called_once()
        agent.run_slow_command(command)
    ensure.assert_called_once_with()
    assert agent.client.ack.call_args.args[1] == "completed"


def test_worker_novnc_health_probes_private_listener_from_allowed_loopback(tmp_path):
    import socket

    from worker.app import _managed_novnc_healthy

    unit_file = tmp_path / "gms-worker-novnc.service"
    unit_file.write_text("ExecStart=/usr/bin/websockify --web=/srv/novnc worker.test:6080\n")
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 6080)),
                 (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::8", 6080, 0, 0))]
    with patch("worker.app.socket.getaddrinfo", return_value=addresses), patch(
        "worker.app.novnc_http_ready", side_effect=[False, True],
    ) as probe:
        assert _managed_novnc_healthy(unit_file)
    assert [entry.args for entry in probe.call_args_list] == [("10.0.0.8", 6080), ("fd00::8", 6080)]
    assert [entry.kwargs["source_address"] for entry in probe.call_args_list] == [("127.0.0.1", 0), ("::1", 0)]


def test_redelivered_running_command_is_acknowledged_without_reexecution(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    agent.runtime.save_command("cmd-1", "running", {"worker_job_id": "wj-1"})

    agent.handle({"id": "cmd-1", "command_type": "start_test", "payload": {}})

    agent.client.ack.assert_called_once_with(
        "cmd-1", "running", {"worker_job_id": "wj-1"}, ""
    )


def test_restart_fails_interrupted_background_command_but_preserves_managed_job(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    runtime.save_command("cmd-flash", "running", {})
    runtime.save_command("cmd-test", "running", {"worker_job_id": "wj-1"})
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-1','job-1','attempt-1',?,?,'running','[]',?,NULL,'','cmd-test')""",
            (os.getpid(), os.getpgid(0), str(work_dir)),
        )

    interrupted = runtime.fail_interrupted_commands()

    assert [item["id"] for item in interrupted] == ["cmd-flash"]
    assert runtime.previous_command("cmd-flash")["status"] == "failed"
    assert runtime.previous_command("cmd-flash")["result"]["reconcile_required"] is True
    assert runtime.previous_command("cmd-flash")["result"]["remote_confirmation"] == "unconfirmed"
    assert runtime.previous_command("cmd-test")["status"] == "running"


def test_restart_reports_the_device_execution_without_confirming_exit(tmp_path):
    config = worker_config(tmp_path)
    agent = WorkerAgent(config)
    agent.client = MagicMock()
    command = {
        "id": "cmd-aoa",
        "command_type": "device_action",
        "payload": {"action": "aoa_sequence", "remote_execution_id": "aoa-exec"},
    }
    with patch("worker.app.threading.Thread"), patch("worker.app.execute_device_action") as execute:
        agent.handle(command)
        execute.assert_not_called()
    assert agent.runtime.previous_command("cmd-aoa")["result"] == {"execution_id": "aoa-exec"}
    begin_remote_execution("aoa_remote", execution_id="aoa-exec", task_id="cmd-aoa")

    restarted = WorkerAgent(config)
    interrupted, = restarted.runtime.fail_interrupted_commands()
    assert interrupted["result"] == {
        "success": False, "reconcile_required": True,
        "remote_confirmation": "unconfirmed", "execution_id": "aoa-exec",
    }
    assert restarted.runtime.unsynced_commands() == [interrupted]
    execution = load_remote_execution("aoa-exec")
    assert execution is not None and execution.disconnected and not execution.exit_confirmed


def test_unsynced_command_result_survives_restart_until_controller_accepts_it(tmp_path):
    config = worker_config(tmp_path)
    runtime = WorkerRuntime(config)
    runtime.save_command("cmd-1", "completed", {"count": 1})

    restarted = WorkerRuntime(config)
    assert restarted.unsynced_commands() == [{
        "id": "cmd-1", "status": "completed", "result": {"count": 1}, "error": "",
    }]
    restarted.mark_commands_synced(restarted.unsynced_commands())
    assert restarted.unsynced_commands() == []


def test_late_ack_preserves_unsent_terminal_result(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.runtime.save_command("cmd-delay", "running")

    def finish_before_response(*args):
        agent.runtime.save_command("cmd-delay", "completed", {"count": 2})

    agent.client = MagicMock()
    agent.client.ack.side_effect = finish_before_response
    assert agent._ack_command("cmd-delay", "running", {})
    assert agent.runtime.unsynced_commands() == [
        {"id": "cmd-delay", "status": "completed", "result": {"count": 2}, "error": ""},
    ]


def test_worker_rejects_stale_device_fencing_generation(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    current = {
        "payload": {"lease_tokens": [{
            "device_id": "worker-test:ABC", "lease_id": "lease-2",
            "attempt_id": "attempt-2", "generation": 2,
        }]}
    }
    runtime.validate_fencing(current)
    runtime.validate_fencing(current)

    with pytest.raises(ValueError, match="stale fencing token"):
        runtime.validate_fencing({
            "payload": {"lease_tokens": [{
                "device_id": "worker-test:ABC", "lease_id": "lease-1",
                "attempt_id": "attempt-1", "generation": 1,
            }]}
        })


def test_worker_rejects_device_command_without_fencing_token(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))

    with pytest.raises(ValueError, match="requires a valid device fencing token"):
        runtime.validate_fencing({
            "command_type": "device_action",
            "payload": {"devices": ["worker-test:ABC"], "action": "reboot"},
        })


def test_worker_rejects_usbip_detach_without_fencing_token(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))

    with pytest.raises(ValueError, match="requires a valid device fencing token"):
        runtime.validate_fencing({
            "command_type": "usbip_detach",
            "payload": {
                "devices": ["worker-test:USBIP001"],
                "source_host": "192.0.2.10",
                "busids": ["1-1"],
            },
        })


def test_new_fencing_generation_revokes_previous_attempt(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    runtime.validate_fencing({
        "command_type": "device_action",
        "payload": {
            "devices": ["worker-test:ABC"],
            "lease_tokens": [{
                "device_id": "worker-test:ABC", "lease_id": "claim-1",
                "attempt_id": "attempt-old", "generation": 1,
            }],
        },
    })

    with patch.object(runtime, "revoke_attempt") as revoke:
        runtime.validate_fencing({
            "command_type": "device_action",
            "payload": {
                "devices": ["worker-test:ABC"],
                "lease_tokens": [{
                    "device_id": "worker-test:ABC", "lease_id": "claim-2",
                    "attempt_id": "operation-new", "generation": 2,
                }],
            },
        })

    revoke.assert_called_once_with(
        "attempt-old", "superseded by a newer device fencing generation"
    )


def test_completed_device_action_releases_its_fencing_generation(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    completed = {
        "command_type": "device_action",
        "payload": {
            "devices": ["worker-test:ABC"],
            "lease_tokens": [{
                "device_id": "worker-test:ABC", "lease_id": "claim-2",
                "attempt_id": "operation-done", "generation": 2,
            }],
        },
    }
    runtime.validate_fencing(completed)

    assert runtime.release_fencing(completed) == 1

    runtime.validate_fencing({
        "command_type": "device_action",
        "payload": {
            "devices": ["worker-test:ABC"],
            "lease_tokens": [{
                "device_id": "worker-test:ABC", "lease_id": "claim-1",
                "attempt_id": "operation-new", "generation": 1,
            }],
        },
    })


@pytest.mark.parametrize("finishes_in_flight", [False, True])
def test_heartbeat_replays_unsynced_command_state_after_reconnect(tmp_path, finishes_in_flight):
    agent = WorkerAgent(worker_config(tmp_path))
    sent_status = "running" if finishes_in_flight else "completed"
    agent.runtime.save_command("cmd-1", sent_status, {"worker_job_id": "wj-1"})
    agent.client = MagicMock()
    agent.client.session_id = "session-1"
    agent.client.connection_generation = 3
    response = {
        "success": True,
        "reconciled_command_ids": ["cmd-1"],
        "revoked_attempt_ids": ["attempt-old"],
    }
    def reconcile(payload):
        assert payload["command_states"][0]["status"] == sent_status
        if finishes_in_flight:
            agent.runtime.save_command("cmd-1", "completed", {"worker_job_id": "wj-1"})
        return response

    agent.client.heartbeat.side_effect = reconcile
    agent.suites = [{"suite_key": "CTS:17"}]
    agent.last_suite_scan = float("inf")

    with patch.object(agent.runtime, "revoke_attempt") as revoke, patch(
        "worker.app.host_metrics", return_value={}
    ), patch(
        "worker.app.probe_devices", return_value=[]
    ), patch(
        "worker.app.recover_adb_proxy_state",
        return_value={"recovered": [], "errors": []},
    ), patch("worker.app.discover_tradefed_processes", return_value=[]):
        agent.heartbeat()

    payload = agent.client.heartbeat.call_args.args[0]
    assert payload["session_id"] == "session-1"
    assert payload["connection_generation"] == 3
    assert payload["command_states"][0]["id"] == "cmd-1"
    pending = agent.runtime.unsynced_commands()
    if finishes_in_flight:
        assert pending == [{"id": "cmd-1", "status": "completed", "result": {"worker_job_id": "wj-1"}, "error": ""}]
    else:
        assert pending == []
    revoke.assert_called_once()


def test_registration_forces_cached_suite_inventory_into_first_heartbeat(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.suites = [{"suite_key": "CTS:17", "tools_path": "/suite/tools"}]
    agent.last_suite_scan = float("inf")
    agent.client = MagicMock()
    agent.client.session_id = "session-1"
    agent.client.connection_generation = 1
    agent.client.heartbeat.side_effect = KeyboardInterrupt

    with patch.object(agent, "registration", return_value={"worker_id": "worker-test"}), patch(
        "worker.app.scan_suites", return_value=agent.suites
    ), patch(
        "worker.app.host_metrics", return_value={}
    ), patch(
        "worker.app.probe_devices", return_value=[]
    ), patch(
        "worker.app.discover_tradefed_processes", return_value=[]
    ), patch.object(
        agent.runtime, "recoverable_jobs", return_value=[]
    ), patch.object(
        agent.runtime, "fail_interrupted_commands", return_value=[]
    ):
        agent.run()

    payload = agent.client.heartbeat.call_args.args[0]
    assert payload["suites"] == agent.suites


def test_first_heartbeat_includes_suites_on_freshly_booted_host(tmp_path):
    """刚开机主机的 monotonic 时钟小于 suite_scan_interval 时，注册后的
    首次心跳仍必须携带 suites（回归：CI 容器开机 ~40s < 300s 间隔，
    ``now - 0.0 >= interval`` 不成立导致 KeyError: 'suites'）。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.suites = [{"suite_key": "CTS:17", "tools_path": "/suite/tools"}]
    agent.last_suite_scan = float("inf")
    agent.client = MagicMock()
    agent.client.session_id = "session-1"
    agent.client.connection_generation = 1
    agent.client.heartbeat.side_effect = KeyboardInterrupt

    with patch.object(agent, "registration", return_value={"worker_id": "worker-test"}), patch(
        "worker.app.scan_suites", return_value=agent.suites
    ), patch(
        "worker.app.host_metrics", return_value={}
    ), patch(
        "worker.app.probe_devices", return_value=[]
    ), patch(
        "worker.app.discover_tradefed_processes", return_value=[]
    ), patch.object(
        agent.runtime, "recoverable_jobs", return_value=[]
    ), patch.object(
        agent.runtime, "fail_interrupted_commands", return_value=[]
    ), patch(
        # 模拟刚开机 42 秒的主机：monotonic(42) < suite_scan_interval(300)。
        "worker.app.time.monotonic", side_effect=lambda: 42.0,
    ):
        agent.run()

    payload = agent.client.heartbeat.call_args.args[0]
    assert payload["suites"] == agent.suites


def test_suite_failure_keeps_original_error_when_ack_is_retried(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    with patch("worker.app.execute_suite_action", side_effect=RuntimeError("extract failed")):
        agent.run_suite_action({"id": "cmd-suite", "payload": {}})

    saved = agent.runtime.previous_command("cmd-suite")
    assert saved is not None
    assert saved["status"] == "failed"
    assert saved["error"] == "extract failed"
    agent.client.ack.assert_called_once_with(
        "cmd-suite", "failed", error="extract failed"
    )


def test_firmware_failure_cleans_worker_staging_directory(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    agent.client.download.side_effect = RuntimeError("download failed")
    stage_id = "fw-" + "a" * 32
    command = {
        "id": "cmd-firmware",
        "command_type": "flash_firmware",
        "payload": {
            "stage_id": stage_id,
            "filename": "update.img",
            "size_bytes": 10,
            "sha256": "0" * 64,
            "devices": ["worker-test:ABC"],
        },
    }

    agent.run_firmware_flash(command)

    assert not (agent.config.data_root / "firmware" / stage_id).exists()
    agent.client.ack.assert_called_once_with(
        "cmd-firmware", "failed", error="download failed"
    )


def test_firmware_flash_rejects_path_traversal_stage_id(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {
        "id": "cmd-stage-traversal",
        "command_type": "flash_firmware",
        "payload": {
            "stage_id": "../../etc",
            "filename": "update.img",
            "size_bytes": 1,
            "sha256": "0" * 64,
            "devices": [],
        },
    }

    agent.run_firmware_flash(command)

    agent.client.download.assert_not_called()
    saved = agent.runtime.previous_command("cmd-stage-traversal")
    assert saved["status"] == "failed"
    assert "invalid firmware staging id" in saved["error"]


def test_file_transfer_uploads_worker_local_file(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    # 只允许 Worker 数据根/套件根下的文件外传，用例沿用合法来源。
    source = tmp_path / "data" / "images" / "system.img"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"system-image")

    agent.run_file_transfer({
        "id": "cmd-transfer",
        "payload": {"transfer_id": "transfer-1", "source_path": str(source)},
    })

    agent.client.upload_transfer.assert_called_once()
    assert agent.client.upload_transfer.call_args.args[0] == "transfer-1"
    assert agent.client.upload_transfer.call_args.args[1] == source.resolve()
    assert agent.client.upload_transfer.call_args.kwargs["source"].closed
    saved = agent.runtime.previous_command("cmd-transfer")
    assert saved["status"] == "completed"


def test_file_transfer_rejects_paths_outside_allowed_roots(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    outside = tmp_path / "secrets" / "worker.token"
    outside.parent.mkdir(parents=True)
    outside.write_text("token")

    agent.run_file_transfer({
        "id": "cmd-transfer-escape",
        "payload": {"transfer_id": "transfer-2", "source_path": str(outside)},
    })

    agent.client.upload_transfer.assert_not_called()
    saved = agent.runtime.previous_command("cmd-transfer-escape")
    assert saved["status"] == "failed"
    assert "outside Worker-allowed roots" in saved["error"]


def test_firmware_flash_local_sources_copy_images_into_staging(tmp_path):
    """Worker 目录来源的 GSI 镜像应拷贝进本机 staging 后直接烧写。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    # local_sources 与 file_transfer 同一信任边界：来源必须位于
    # 数据根/套件根之内（此处取套件根下的 images 目录）。
    source = tmp_path / "suites" / "images" / "gsi_arm64.img"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"system-image")
    stage_id = "fw-" + "c" * 32
    command = {
        "id": "cmd-gsi",
        "command_type": "flash_gsi",
        "payload": {
            "stage_id": stage_id,
            "files": [],
            "local_sources": [{"kind": "system", "path": str(source)}],
            "devices": ["worker-test:ABC"],
        },
    }

    with patch("worker.app.flash_gsi", return_value={"success": True}) as flash:
        agent.run_firmware_flash(command)

    system_arg = Path(flash.call_args.args[1])
    assert system_arg == agent.config.data_root / "firmware" / stage_id / "system.img"
    saved = agent.runtime.previous_command("cmd-gsi")
    assert saved["status"] == "completed"
    # 烧写结束后 staging 目录被清理。
    assert not system_arg.exists()


def test_firmware_flash_local_sources_reject_paths_outside_allowed_roots(tmp_path):
    """local_sources 不得成为读取 staging 之外任意本地文件的通道。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    outside = tmp_path / "secrets" / "root.key"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"secret")
    command = {
        "id": "cmd-gsi-escape",
        "command_type": "flash_gsi",
        "payload": {
            "stage_id": "fw-" + "d" * 32,
            "files": [],
            "local_sources": [{"kind": "system", "path": str(outside)}],
            "devices": ["worker-test:ABC"],
        },
    }

    with patch("worker.app.flash_gsi") as flash:
        agent.run_firmware_flash(command)

    flash.assert_not_called()
    saved = agent.runtime.previous_command("cmd-gsi-escape")
    assert saved["status"] == "failed"
    assert "outside Worker-allowed roots" in saved["error"]


def test_start_process_closes_parent_log_descriptors(tmp_path):
    config = worker_config(tmp_path)
    executable = config.suite_roots[0] / "android-cts" / "tools" / "cts-tradefed"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    runtime = WorkerRuntime(config)
    process = MagicMock(pid=1234)

    with patch("worker.runtime.open_process_group", return_value=process) as popen, patch(
        "worker.runtime.os.getpgid", return_value=1234
    ):
        runtime.start_process({
            "id": "cmd-process",
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "payload": {"argv": [str(executable), "list", "devices"]},
        })

    assert popen.call_args.kwargs["stdout"].closed is True
    assert popen.call_args.kwargs["stderr"].closed is True


def test_start_process_kills_child_when_job_persistence_fails(tmp_path):
    config = worker_config(tmp_path)
    executable = config.suite_roots[0] / "android-cts" / "tools" / "cts-tradefed"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    runtime = WorkerRuntime(config)
    process = MagicMock(pid=1234)
    process.wait.return_value = -signal.SIGKILL

    with patch(
        "worker.runtime.open_process_group", return_value=process
    ), patch(
        "worker.runtime.os.getpgid", return_value=1234
    ), patch(
        "worker.runtime.os.killpg"
    ) as killpg, patch.object(
        runtime, "connect", side_effect=RuntimeError("database unavailable")
    ), pytest.raises(RuntimeError, match="database unavailable"):
        runtime.start_process({
            "id": "cmd-process",
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "payload": {"argv": [str(executable), "list", "devices"]},
        })

    killpg.assert_called_once_with(1234, signal.SIGKILL)
    process.wait.assert_called_once_with(timeout=5)
    assert "wj-cmd-process" not in runtime._processes


def test_stop_process_escalates_and_persists_cancellation_after_exit(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-1','job-1','attempt-1',1234,1234,'running','[]',?,NULL,'','cmd-1')""",
            (str(work_dir),),
        )
    process = MagicMock(pid=1234)
    process.wait.side_effect = [
        subprocess.TimeoutExpired("worker", 0.1),
        -signal.SIGKILL,
    ]
    runtime._processes["wj-1"] = process

    with patch.dict(
        "os.environ",
        {
            "GMS_WORKER_STOP_GRACE_SECONDS": "0.1",
            "GMS_WORKER_KILL_WAIT_SECONDS": "0.1",
        },
    ), patch("worker.runtime.os.killpg") as killpg:
        result = runtime.stop_process("wj-1")

    assert result == {"worker_job_id": "wj-1", "status": "cancelled"}
    assert killpg.call_args_list[0].args == (1234, signal.SIGINT)
    assert killpg.call_args_list[1].args == (1234, signal.SIGKILL)
    assert process.wait.call_count == 2
    with runtime.connect() as conn:
        row = conn.execute(
            "SELECT status,exit_code FROM jobs WHERE worker_job_id='wj-1'"
        ).fetchone()
    assert row["status"] == "cancelled"
    assert row["exit_code"] == -signal.SIGKILL
    assert "wj-1" not in runtime._processes


def test_stop_process_does_not_overwrite_a_finalized_job(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-1','job-1','attempt-1',1234,1234,'running','[]',?,NULL,'','cmd-1')""",
            (str(work_dir),),
        )
    process = MagicMock(pid=1234)

    def finalize(*_args, **_kwargs):
        with runtime.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status='completed', exit_code=0 WHERE worker_job_id='wj-1'"
            )
        return 0

    process.wait.side_effect = finalize
    runtime._processes["wj-1"] = process

    with patch("worker.runtime.os.killpg"):
        result = runtime.stop_process("wj-1")

    assert result["status"] == "completed"
    assert "wj-1" in runtime._processes
    with runtime.connect() as conn:
        row = conn.execute(
            "SELECT status,exit_code FROM jobs WHERE worker_job_id='wj-1'"
        ).fetchone()
    assert row["status"] == "completed"
    assert row["exit_code"] == 0


def test_missing_process_reports_stored_terminal_status(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-1','job-1','attempt-1',1234,1234,'cancelled','[]',?,-9,'','cmd-1')""",
            (str(work_dir),),
        )

    assert runtime.process_poll("wj-1") == -9
    waited = runtime.wait_process("wj-1")
    assert waited["status"] == "cancelled"
    assert waited["exit_code"] == -9

    with runtime.connect() as conn:
        conn.execute("UPDATE jobs SET status='running', exit_code=NULL WHERE worker_job_id='wj-1'")
    with pytest.raises(ValueError, match="not attached"):
        runtime.process_poll("wj-1")
    with pytest.raises(ValueError, match="not attached"):
        runtime.wait_process("wj-1")


def test_recoverable_jobs_finalizes_missing_stopping_process(tmp_path):
    runtime = WorkerRuntime(worker_config(tmp_path))
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-stop','job-1','attempt-1',1234,1234,'stopping',
                      '[]',?,NULL,'','cmd-stop')""",
            (str(work_dir),),
        )

    with patch.object(runtime, "pid_alive", return_value=False):
        assert runtime.recoverable_jobs() == []

    with runtime.connect() as conn:
        row = conn.execute(
            "SELECT status,error FROM jobs WHERE worker_job_id='wj-stop'"
        ).fetchone()
    assert row["status"] == "cancelled"
    assert "restarting" in row["error"]


@pytest.mark.parametrize("exit_marker", ["0", None])
def test_finish_recovered_stopping_job_requires_exit_evidence(tmp_path, exit_marker):
    runtime = WorkerRuntime(worker_config(tmp_path))
    work_dir = runtime.config.data_root / "jobs" / "job-1" / "attempt-1"
    work_dir.mkdir(parents=True)
    if exit_marker is not None:
        (work_dir / "exit_code").write_text(exit_marker, encoding="utf-8")
    with runtime.connect() as conn:
        conn.execute(
            """INSERT INTO jobs
               (worker_job_id,job_id,attempt_id,pid,pgid,status,devices_json,
                work_dir,exit_code,error,command_id)
               VALUES('wj-stop','job-1','attempt-1',1234,1234,'stopping',
                      '[]',?,NULL,'','cmd-stop')""",
            (str(work_dir),),
        )

    with patch.object(runtime, "pid_alive", return_value=exit_marker is None):
        recovered = runtime.recoverable_jobs()
    assert [job["worker_job_id"] for job in recovered] == ["wj-stop"]
    result = runtime.finish_recovered_job("wj-stop")
    if exit_marker is None:
        assert result["status"] == "failed"
        assert result["exit_code"] is None
        assert result["remote_exit_confirmed"] is False
        return
    assert result["remote_exit_confirmed"] is True
    assert result["status"] == "cancelled"


def test_artifact_upload_uses_resumable_bounded_chunks(tmp_path):
    path = tmp_path / "report.zip"
    path.write_bytes(b"abcdefghij")
    client = ControllerClient(worker_config(tmp_path))

    with patch.object(
        client,
        "_request_with_worker_header",
        side_effect=[
            {"success": True, "upload": {"id": "upload-1", "status": "uploading"},
             "uploaded_chunks": []},
            {"success": True},
            {"success": True, "artifact": {"id": "artifact-1"}},
        ],
    ) as request:
        client.upload_artifact("job-1", "attempt-1", path)

    assert request.call_count == 3
    chunk_call = request.call_args_list[1]
    assert chunk_call.args[0] == "PUT"
    assert chunk_call.args[2] == b"abcdefghij"
    assert chunk_call.kwargs["timeout"] == 300
    assert chunk_call.kwargs["extra_headers"]["X-Chunk-SHA256"] == hashlib.sha256(b"abcdefghij").hexdigest()


def test_start_process_rebuilds_argv_from_execution_spec_not_payload(tmp_path):
    """Worker 不得信任 Controller 下发的 argv：以 spec 重建的 argv 为准。"""
    config = worker_config(tmp_path)
    suite_root = config.suite_roots[0] / "GMS-Suite" / "android-cts" / "tools"
    suite_root.mkdir(parents=True)
    script = config.suite_roots[0] / "GMS-Suite" / "run_GMS_Test_Auto.sh"
    script.write_text("#!/bin/sh\necho stale-launcher\n", encoding="utf-8")
    script.chmod(0o755)
    runtime = WorkerRuntime(config)
    process = MagicMock(pid=1234)
    spec = {
        "test_type": "cts",
        "suite_path": str(suite_root),
        "module": "CtsSecurityTestCases",
        "devices": ["ABC"],
    }
    tampered = [str(script), "cts", "CtsEvilTestCases"]

    with patch("worker.runtime.open_process_group", return_value=process) as popen, patch(
        "worker.runtime.os.getpgid", return_value=1234
    ):
        runtime.start_process({
            "id": "cmd-process",
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "payload": {"argv": tampered, "execution_spec": spec,
                        "worker_job_id": "wj-job-1"},
        })

    launched = popen.call_args.args[0]
    assert "CtsSecurityTestCases" in launched
    assert "CtsEvilTestCases" not in launched
    packaged_script = Path(__file__).resolve().parents[2] / "scripts/execution" / "run_GMS_Test_Auto.sh"
    assert script.read_bytes() == packaged_script.read_bytes()
    assert script.stat().st_mode & 0o111


def test_start_process_rejects_invalid_execution_spec(tmp_path):
    config = worker_config(tmp_path)
    runtime = WorkerRuntime(config)
    spec = {
        "test_type": "cts",
        "suite_path": "/srv/GMS-Suite/android-cts/tools",
        # test_case without module is invalid per the shared spec builder.
        "test_case": "Case#test",
        "devices": ["ABC"],
    }

    with pytest.raises(ValueError, match="invalid execution_spec"):
        runtime.start_process({
            "id": "cmd-process",
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "payload": {"argv": ["/bin/true"], "execution_spec": spec},
        })


def test_upload_tradefed_results_tolerates_sqlite_row_without_result_dir(tmp_path):
    """No-result stdout must not crash on sqlite3.Row (regression: row.get)."""
    agent = WorkerAgent(worker_config(tmp_path))
    with WorkerRuntime.connect(agent.runtime) as conn:
        conn.execute(
            """INSERT INTO jobs(worker_job_id,job_id,attempt_id,pid,pgid,
               status,devices_json,work_dir,exit_code,error,command_id)
               VALUES('wj-1','job-1','1',0,0,'completed','[]',?,0,'','')""",
            (str(tmp_path),),
        )
        row = conn.execute(
            "SELECT job_id,attempt_id,work_dir FROM jobs WHERE worker_job_id='wj-1'"
        ).fetchone()
    work_dir = tmp_path / "jobs" / "job-1" / "1"
    work_dir.mkdir(parents=True)
    # stdout without RESULT DIRECTORY -> upload path returns before row access
    (work_dir / "stdout.log").write_text("No matched tradefed modules\n", encoding="utf-8")
    agent._upload_tradefed_results(row, work_dir)


def test_start_process_rejects_unsafe_job_path_segments(tmp_path):
    """job_id/attempt_id 直接拼 work_dir 路径，必须按白名单校验。"""
    config = worker_config(tmp_path)
    executable = config.suite_roots[0] / "android-cts" / "tools" / "cts-tradefed"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    runtime = WorkerRuntime(config)

    for bad_job_id in ("../../escape", "..", "job/1", "a" * 129, "job:1"):
        with pytest.raises(ValueError, match="invalid job_id"):
            runtime.start_process({
                "id": "cmd-process",
                "job_id": bad_job_id,
                "attempt_id": "attempt-1",
                "payload": {"argv": [str(executable), "list", "devices"]},
            })
    with pytest.raises(ValueError, match="invalid attempt_id"):
        runtime.start_process({
            "id": "cmd-process",
            "job_id": "job-1",
            "attempt_id": "../escape",
            "payload": {"argv": [str(executable), "list", "devices"]},
        })
    assert not (config.data_root / "escape").exists()


def test_file_browse_is_confined_to_configured_roots(tmp_path):
    """远程文件浏览限制在套件根/数据根之内，不得探测任意主机路径。"""
    suites = tmp_path / "suites"
    suites.mkdir()
    (suites / "android-cts").mkdir()
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    agent.handle({"id": "cmd-browse-ok", "command_type": "file_browse",
                  "payload": {"path": str(suites)}})
    saved = agent.runtime.previous_command("cmd-browse-ok")
    assert saved["status"] == "completed"
    assert saved["result"]["path"] == str(suites.resolve())

    agent.handle({"id": "cmd-browse-escape", "command_type": "file_browse",
                  "payload": {"path": str(secrets)}})
    saved = agent.runtime.previous_command("cmd-browse-escape")
    assert saved["status"] == "failed"
    assert "outside Worker-allowed browse roots" in saved["error"]

    extra_root = tmp_path / "extra"
    extra_root.mkdir()
    with patch.dict("os.environ", {"GMS_WORKER_FILE_BROWSE_EXTRA_ROOTS": str(extra_root)}):
        agent.handle({"id": "cmd-browse-extra", "command_type": "file_browse",
                      "payload": {"path": str(extra_root)}})
    assert agent.runtime.previous_command("cmd-browse-extra")["status"] == "completed"


def test_update_worker_config_persists_private_permissions(tmp_path):
    """配置临时文件必须 0600 后再原子替换，避免世界可读窗口。"""
    import stat as stat_module

    config_path = tmp_path / "config.json"
    config_path.write_text('{"max_jobs": 1}', encoding="utf-8")
    agent = WorkerAgent(worker_config(tmp_path))

    with patch.dict("os.environ", {"GMS_WORKER_CONFIG": str(config_path)}):
        agent.update_worker_config({"max_jobs": 4})

    assert stat_module.S_IMODE(config_path.stat().st_mode) == 0o600
    assert config_path.read_text(encoding="utf-8") == '{\n  "max_jobs": 4\n}'
    assert not list(tmp_path.glob("*.tmp-*"))


def test_runtime_config_update_preserves_other_fields_and_rejects_bad_values(tmp_path):
    """Controller 与 Worker 共用同一读写实现：保留无关字段，非法值不落盘。"""
    import json
    import stat as stat_module

    from worker.config import read_runtime_config, update_runtime_config

    config_path = tmp_path / "gms-worker" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        '{"worker_id": "w1", "controller_url": "https://c", "max_jobs": 2}',
        encoding="utf-8",
    )
    assert read_runtime_config(config_path) == {"max_jobs": 2}
    with pytest.raises(ValueError, match="invalid value for max_jobs"):
        update_runtime_config({"max_jobs": "many"}, config_path)
    assert json.loads(config_path.read_text(encoding="utf-8"))["max_jobs"] == 2
    assert update_runtime_config({"max_jobs": 3, "unknown": 1}, config_path) == {"max_jobs": 3}
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert stored == {"worker_id": "w1", "controller_url": "https://c", "max_jobs": 3}
    assert stat_module.S_IMODE(config_path.stat().st_mode) == 0o600
    # A missing file reads as empty and is created only when a field changes.
    assert read_runtime_config(tmp_path / "absent.json") == {"max_jobs": None}
    assert update_runtime_config({"other": 1}, tmp_path / "absent.json") == {}
    assert not (tmp_path / "absent.json").exists()


def _getaddrinfo_response(address):
    import socket

    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


def test_usbip_preflight_rejects_local_source_host(tmp_path):
    """预检不得成为探测 Worker 本机/链路本地（含元数据）服务的通道。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    for address in ("169.254.169.254", "127.0.0.1"):
        with patch(
            "socket.getaddrinfo",
            return_value=_getaddrinfo_response(address),
        ):
            agent.handle({"id": f"cmd-preflight-{address}",
                          "command_type": "usbip_preflight",
                          "payload": {"source_host": "metadata.internal"}})

        saved = agent.runtime.previous_command(f"cmd-preflight-{address}")
        assert saved["status"] == "failed"
        assert "forbidden local address" in saved["error"]


def test_usbip_preflight_rejects_unauthorized_private_peer(tmp_path):
    """未列入 GMS_WORKER_USBIP_ALLOWED_HOSTS 的私网对等机同样拒绝。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    with patch(
        "socket.getaddrinfo",
        return_value=_getaddrinfo_response("10.1.2.3"),
    ):
        agent.handle({"id": "cmd-preflight-private", "command_type": "usbip_preflight",
                      "payload": {"source_host": "peer.lab"}})

    saved = agent.runtime.previous_command("cmd-preflight-private")
    assert saved["status"] == "failed"
    assert "forbidden local address" in saved["error"]


def test_usbip_preflight_probes_authorized_peer_at_pinned_ip(tmp_path):
    """授权私网对等机预检照常执行，且探测固定到已验证 IP（防 DNS 重绑定）。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()

    with patch.dict(
        "os.environ", {"GMS_WORKER_USBIP_ALLOWED_HOSTS": "peer.lab"}
    ), patch(
        "socket.getaddrinfo",
        return_value=_getaddrinfo_response("10.1.2.3"),
    ), patch(
        "worker.app.probe_tcp_quality",
        return_value={"rating": "good"},
    ) as probe:
        agent.handle({"id": "cmd-preflight-ok", "command_type": "usbip_preflight",
                      "payload": {"source_host": "peer.lab"}})

    assert agent.runtime.previous_command("cmd-preflight-ok")["status"] == "completed"
    probe.assert_called_once_with("10.1.2.3", 3240)


def test_remote_playback_controls_keep_original_execution_and_ignore_stale_pause(tmp_path):
    from worker import aoa_control

    agent = WorkerAgent(worker_config(tmp_path))
    agent.runtime.save_command("original-playback", "running", {})
    control_id = "remote-pause-test"
    try:
        with patch.object(agent, "_ack_command"):
            for suffix, action, revision in [("pause", "pause", 1), ("resume", "resume", 2), ("stale", "pause", 1)]:
                agent.handle({"id": f"control-{suffix}", "command_type": "aoa_playback_control", "payload": {
                    "control_id": control_id, "target_command_id": "original-playback",
                    "action": action, "revision": revision,
                }})
        assert aoa_control.status(control_id)["paused"] is False
        assert agent.runtime.previous_command("original-playback")["status"] == "running"
    finally:
        aoa_control.unregister(control_id)


def test_worker_rejects_unsupported_staged_erase_before_download(tmp_path):
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    for index, kind in enumerate(("flash_firmware", "flash_gsi")):
        command = {
            "id": f"cmd-erase-{index}",
            "command_type": kind,
            "payload": {"stage_id": "fw-" + "a" * 32, "erase_flash": True},
        }
        with patch("worker.app.flash_firmware") as firmware, patch("worker.app.flash_gsi") as gsi:
            agent.run_firmware_flash(command)
        firmware.assert_not_called()
        gsi.assert_not_called()
        saved = agent.runtime.previous_command(command["id"])
        assert saved["status"] == "failed"
        assert "erase_flash" in saved["error"]
    agent.client.download.assert_not_called()


def test_confirmed_aoa_failure_without_cleanup_errors_releases_device(tmp_path):
    """已确认退出且清理正常的 AOA 失败不得标记 reconcile_required，否则设备锁与预约
    会因失败本身被永久持有。"""
    agent = WorkerAgent(worker_config(tmp_path))
    agent.client = MagicMock()
    command = {"id": "cmd-aoa-detached", "command_type": "device_action",
               "payload": {"action": "aoa_sequence", "devices": ["ABC"]}}
    error = RuntimeError("device is not attached to this worker: ABC")
    error.aoa_result = {"adb_state": "device"}
    with patch("worker.app.execute_device_action", side_effect=error), patch(
        "worker.app.discover_tradefed_processes", return_value=[]), patch(
        "worker.app._adb_proxy_imports_active", return_value=False):
        agent.run_slow_command(command)
    result = agent.client.ack.call_args.args[2]
    assert result["success"] is False
    assert result["reconcile_required"] is False
    assert result.get("retain_device_lock") is not True
