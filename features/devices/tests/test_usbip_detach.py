"""USB/IP detach confirmation semantics tests.

detach_ubuntu_usbip_ports historically reported a port as detached even when
``sudo usbip detach`` failed, misleading callers into attaching over a port
that was never released.
"""

from __future__ import annotations

import contextlib
import os
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.devices.usbip import install_api as usbip_install_api
from features.devices.usbip import manager as usbip
from foundation.proc.command_result import CommandResult


def _fake_ssh_manager(commands: dict[str, tuple[str, str, int]]):
    """Return a usbip_manager-like stub answering fixed command results.

    commands 的 value 仍按历史 ``(stdout, stderr, code)`` tuple 书写，
    在此统一转成 :class:`CommandResult`。
    """
    results = {
        cmd: CommandResult(stdout=out, stderr=err, code=code)
        for cmd, (out, err, code) in commands.items()
    }
    _default = CommandResult(stdout="", stderr="", code=0)
    manager = MagicMock()
    manager.ssh_manager.execute_command.side_effect = (
        lambda ssh, cmd, timeout=None: results.get(cmd, _default)
    )
    return manager


PORT_LISTING = (
    "List of attached gadgets\n"
    "Port 00: <Port in Use>\n"
    "    1-2 | 05ac:12a8 | Remix Mini | Remote USB/IP host 10.0.0.5\n"
)


class ParseUsbipPortEntriesTests(unittest.TestCase):
    """结构化解析：host/busid 全等匹配，杜绝 substring 误 detach。"""

    MULTI_HOST_LISTING = (
        "List of attached gadgets\n"
        "Port 00: <Port in Use>\n"
        "    1-2 | 05ac:12a8 | Remix Mini | Remote USB/IP host 10.10.10.1\n"
        "Port 01: <Port in Use>\n"
        "    1-21 | 05ac:12a8 | Other Dev | Remote USB/IP host 10.10.10.10\n"
        "Port 02: <Port in Use>\n"
        "    2-1 | 18d1:4ee7 | Nexus | Remote USB/IP host 10.10.10.1\n"
    )

    def test_parses_entries_structurally(self):
        entries = usbip.parse_usbip_port_entries(self.MULTI_HOST_LISTING)
        self.assertEqual(entries, [
            {"port": "00", "busid": "1-2", "host": "10.10.10.1", "local_busid": ""},
            {"port": "01", "busid": "1-21", "host": "10.10.10.10", "local_busid": ""},
            {"port": "02", "busid": "2-1", "host": "10.10.10.1", "local_busid": ""},
        ])

    def test_parses_standard_linux_usbip_url_format(self):
        listing = (
            "Port 03: <Port in Use> at High Speed(480Mbps)\n"
            "       Google Inc. : Pixel (18d1:4ee7)\n"
            "       2-1 -> usbip://10.0.0.5:3240/1-2\n"
            "           -> remote bus/dev 001/002\n"
        )
        self.assertEqual(
            usbip.parse_usbip_port_entries(listing),
            [{"port": "03", "busid": "1-2", "host": "10.0.0.5", "local_busid": "2-1"}],
        )

    def test_host_prefix_does_not_match_longer_host(self):
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (self.MULTI_HOST_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "", 0),
            "sudo usbip detach -p 01": ("", "", 0),
            "sudo usbip detach -p 02": ("", "", 0),
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.10.10.10"
            )
        # 10.10.10.1 是 10.10.10.10 的前缀但不是同一主机，不能误删。
        self.assertEqual(detached, ["01"])

    def test_busid_prefix_does_not_match_longer_busid(self):
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (self.MULTI_HOST_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "", 0),
            "sudo usbip detach -p 02": ("", "", 0),
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.10.10.1", busids=["1-2"]
            )
        # 1-21 含子串 "1-2"，但 busid 全等匹配时不能命中。
        self.assertEqual(detached, ["00"])

    def test_unparseable_device_lines_are_never_detached_selectively(self):
        listing = (
            "List of attached gadgets\n"
            "Port 03: <Port in Use>\n"
            "    unrecognised future format 10.0.0.5\n"
        )
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (listing, "", 0)
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.0.0.5"
            )
        # 解析不出结构化 host 时宁可漏 detach，也不对未知格式做 substring 猜测。
        self.assertEqual(detached, [])

class DetachUbuntuUsbipPortsTests(unittest.TestCase):
    def test_failed_detach_is_not_reported_as_detached(self):
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (PORT_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "usbip: error", 1),
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.0.0.5"
            )

        self.assertEqual(detached, [])

    def test_successful_detach_is_reported(self):
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (PORT_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "", 0),
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.0.0.5"
            )

        self.assertEqual(detached, ["00"])

    def test_unparsed_port_is_not_mistaken_for_gone_after_failed_detach(self):
        listing = (
            "Port 03: <Port in Use>\n"
            "    future output format\n"
        )
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (listing, "", 0),
            "sudo usbip detach -p 03": ("", "usbip: error", 1),
        })
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), detach_all=True
            )
        self.assertEqual(detached, [])

    def test_failed_detach_confirmed_gone_still_counts(self):
        """Detach 非零退出但端口确实消失（并发释放）时仍视为成功。"""
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (PORT_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "no such port", 1),
        })
        # The re-check listing after the failed detach shows no attached ports.
        listings = iter([
            CommandResult(stdout=PORT_LISTING, stderr="", code=0),
            CommandResult(stdout="List of attached gadgets\n", stderr="", code=0),
            CommandResult(stdout="List of attached gadgets\n", stderr="", code=0),
        ])
        manager.ssh_manager.execute_command.side_effect = (
            lambda ssh, cmd, timeout=None: next(listings)
            if cmd == "sudo -n /usr/bin/usbip port"
            else CommandResult(stdout="", stderr="no such port", code=1)
        )
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.0.0.5"
            )

        self.assertEqual(detached, ["00"])

    def test_failed_detach_with_failed_confirmation_is_not_detached(self):
        """When both the detach and the follow-up port listing fail,
        the port state is unknown — it must NOT be reported as detached."""
        manager = _fake_ssh_manager({
            "sudo -n /usr/bin/usbip port": (PORT_LISTING, "", 0),
            "sudo usbip detach -p 00": ("", "detach failed", 1),
        })
        # After the failed detach, the confirmation listing ALSO fails.
        listings = iter([
            CommandResult(stdout=PORT_LISTING, stderr="", code=0),
            CommandResult(stdout="", stderr="port query failed", code=1),
            CommandResult(stdout="", stderr="port query failed", code=1),
        ])
        manager.ssh_manager.execute_command.side_effect = (
            lambda ssh, cmd, timeout=None: next(listings)
            if cmd == "sudo -n /usr/bin/usbip port"
            else CommandResult(stdout="", stderr="detach failed", code=1)
        )
        with patch.object(usbip.usbip_manager, "ssh_manager", manager.ssh_manager), patch(
            "features.devices.usbip.manager.time.sleep"
        ):
            detached = usbip.detach_ubuntu_usbip_ports(
                MagicMock(), remote_host="10.0.0.5"
            )

        self.assertEqual(detached, [])

    def test_usbip_attached_ports_returns_none_on_query_failure(self):
        """A failed listing is 'unknown', not 'no ports attached'."""
        from features.devices.usbip.transaction import usbip_attached_ports

        ssh_manager = MagicMock()
        ssh_manager.execute_command.return_value = CommandResult(
            stdout="", stderr="usbip: error", code=1
        )
        self.assertIsNone(usbip_attached_ports(ssh_manager, MagicMock()))


class DisconnectPreemptsReconnectTests(unittest.TestCase):
    """手动/强制断开必须抢占后台自动重连，而非直接返回 409 Conflict。"""

    def test_disconnect_preempts_reconnect_gate_and_succeeds(self):
        import asyncio
        import tempfile
        import threading
        import time
        from types import SimpleNamespace

        from features.devices.usbip.operations import (
            USBIPOperationGate,
            serialize_usbip_operation,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            gate = USBIPOperationGate(lock_dir=tmp_dir)
            host = "hcq@172.16.14.66"
            self.assertTrue(gate.try_acquire(host, owner="reconnect"))

            called = {"executed": False}

            @serialize_usbip_operation(
                gate=gate,
                preempt_reconnect=True,
                reconnect_wait_seconds=2.0,
                reconnect_poll_interval=0.02,
            )
            async def fake_disconnect(req=None):
                called["executed"] = True
                return {"success": True, "host": req.device_host}

            def release_later():
                time.sleep(0.06)
                gate.release(host)

            releaser = threading.Thread(target=release_later, daemon=True)
            releaser.start()
            try:
                with (
                    patch("features.devices.reconnect.suppress_usbip_reconnect") as suppress_mock,
                    patch("features.devices.reconnect.stop_usbip_reconnect_for_host") as stop_mock,
                    patch("features.devices.reconnect.is_usbip_reconnect_running", return_value=True),
                ):
                    result = asyncio.run(
                        fake_disconnect(req=SimpleNamespace(device_host=host))
                    )
            finally:
                releaser.join(timeout=2)

            self.assertTrue(called["executed"])
            self.assertEqual(result, {"success": True, "host": host})
            suppress_mock.assert_called_once_with(host)
            stop_mock.assert_called_once_with(host, timeout=0)

    def test_disconnect_still_rejects_concurrent_http_operation_immediately(self):
        import asyncio
        import tempfile
        import time
        from types import SimpleNamespace

        from features.devices.usbip.operations import (
            USBIPOperationGate,
            serialize_usbip_operation,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            gate = USBIPOperationGate(lock_dir=tmp_dir)
            host = "hcq@172.16.14.66"
            self.assertTrue(gate.try_acquire(host, owner="http"))

            @serialize_usbip_operation(
                gate=gate,
                preempt_reconnect=True,
                reconnect_wait_seconds=2.0,
                reconnect_poll_interval=0.02,
            )
            async def fake_disconnect(req=None):
                return {"success": True}

            started = time.monotonic()
            try:
                with (
                    patch("features.devices.reconnect.suppress_usbip_reconnect"),
                    patch("features.devices.reconnect.stop_usbip_reconnect_for_host"),
                    patch("features.devices.reconnect.is_usbip_reconnect_running", return_value=False),
                ):
                    response = asyncio.run(
                        fake_disconnect(req=SimpleNamespace(device_host=host))
                    )
            finally:
                gate.release(host)

            elapsed = time.monotonic() - started
            self.assertEqual(response.status_code, 409)
            self.assertLess(elapsed, 0.5)

    def test_reconcile_observed_usbip_devices_stops_running_reconnect_worker(self):
        import threading
        from types import SimpleNamespace

        from features.devices import reconnect

        host = "hcq@172.16.14.66"
        stop_event = threading.Event()
        fake_global_state = SimpleNamespace(
            usbip_states_lock=threading.Lock(),
            usbip_states={
                host: {
                    "connected": True,
                    "reconnecting": True,
                    "expected_devices": ["RK3588GMS1"],
                }
            },
        )
        fake_runtime = SimpleNamespace(global_state=fake_global_state)
        with reconnect._tasks_lock:
            prev_event = reconnect._stop_events.get(host)
            reconnect._stop_events[host] = stop_event
        try:
            with (
                patch.object(reconnect, "runtime", fake_runtime),
                patch.object(
                    reconnect,
                    "classify_local_usb_attachment",
                    return_value={"RK3588GMS1": "vhci"},
                ),
                patch.object(reconnect, "_record_reconnected_devices") as record_mock,
            ):
                restored = reconnect.reconcile_observed_usbip_devices(["RK3588GMS1"])
            self.assertEqual(restored, {host: ["RK3588GMS1"]})
            record_mock.assert_called_once()
            self.assertTrue(stop_event.is_set())
        finally:
            with reconnect._tasks_lock:
                if prev_event is None:
                    reconnect._stop_events.pop(host, None)
                else:
                    reconnect._stop_events[host] = prev_event


class PhysicalUnplugReconnectTests(unittest.TestCase):
    """来源主机 SSH 正常但设备连续缺失超过重启窗口时，自动判定物理拔出并终止重连。"""

    def _make_fake_runtime(self):
        import threading
        from types import SimpleNamespace

        fake_global_state = SimpleNamespace(
            usbip_states_lock=threading.Lock(),
            usbip_states={},
            usbip_devices_source_lock=threading.Lock(),
            usbip_devices_source={},
            device_cache=SimpleNamespace(invalidate=lambda *_a, **_kw: None),
        )
        fake_config_manager = SimpleNamespace(
            load_config=lambda force_reload=False: {"device_pswd": "secret"},
            get_runtime_config=lambda: {
                "usbip_cluster_assignments": {
                    "hcq@172.16.14.66|1-5": {
                        "device_host": "hcq@172.16.14.66",
                        "busid": "1-5",
                        "device_serials": ["RK3588GMS1"],
                        "status": "attached",
                    }
                }
            },
        )
        return SimpleNamespace(
            global_state=fake_global_state,
            config_manager=fake_config_manager,
        )

    def test_reconnect_stops_when_device_absent_on_reachable_source_past_window(self):
        import threading

        from features.devices import reconnect

        host = "hcq@172.16.14.66"
        fake_runtime = self._make_fake_runtime()
        fake_manager = MagicMock()
        fake_manager.list_source_devices.return_value = {
            "success": True,
            "source_os": "windows",
            "devices": [],
        }

        with (
            patch.object(reconnect, "runtime", fake_runtime),
            patch.object(reconnect, "usbip_manager", fake_manager),
            patch.object(reconnect, "USBIP_RECONNECT_ATTEMPTS", 10),
            patch.object(reconnect, "USBIP_RECONNECT_INTERVAL_SECONDS", 0.0),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS", 3),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_MIN_SECONDS", 0.0),
            patch.object(reconnect, "has_blocked_adb_process", return_value=False),
            patch.object(reconnect, "is_usbip_reconnect_suppressed", return_value=False),
            patch.object(reconnect, "_reconnect_paused_for_devices", return_value=False),
            patch.object(reconnect, "_device_host_has_remote_assignment", return_value=False),
            patch.object(reconnect, "probe_existing_local_usbip_transport", return_value=None),
            patch.object(reconnect, "_resolved_busids_for_devices", return_value=["1-5"]),
            patch.object(reconnect, "find_device_host_password", return_value="secret"),
            patch.object(reconnect, "_invalidate_device_cache"),
        ):
            reconnect._reconnect_worker(
                host,
                reason="USB/IP device removed: RK3588GMS1",
                stop_event=threading.Event(),
                expected_devices=["RK3588GMS1"],
            )

        # 3 次确认缺失后直接退出，不浪费 10 次重试，也从不调用 start_usbip 占锁。
        self.assertEqual(fake_manager.list_source_devices.call_count, 3)
        fake_manager.start_usbip.assert_not_called()
        state = fake_runtime.global_state.usbip_states[host]
        self.assertTrue(state["physically_unplugged"])
        self.assertFalse(state["reconnecting"])
        self.assertFalse(state["connected"])
        self.assertEqual(state["protocol_status"], {"mode": "physically_unplugged"})

    def test_reconnect_does_not_mark_unplugged_on_ssh_failure(self):
        import threading

        from features.devices import reconnect

        host = "hcq@172.16.14.66"
        fake_runtime = self._make_fake_runtime()
        fake_manager = MagicMock()
        fake_manager.list_source_devices.return_value = {
            "success": False,
            "error": "SSH connection timed out",
        }
        fake_manager.start_usbip.return_value = {
            "success": False,
            "error": "SSH connection timed out",
        }

        with (
            patch.object(reconnect, "runtime", fake_runtime),
            patch.object(reconnect, "usbip_manager", fake_manager),
            patch.object(reconnect, "USBIP_RECONNECT_ATTEMPTS", 4),
            patch.object(reconnect, "USBIP_RECONNECT_INTERVAL_SECONDS", 0.0),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS", 2),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_MIN_SECONDS", 0.0),
            patch.object(reconnect, "has_blocked_adb_process", return_value=False),
            patch.object(reconnect, "is_usbip_reconnect_suppressed", return_value=False),
            patch.object(reconnect, "_reconnect_paused_for_devices", return_value=False),
            patch.object(reconnect, "_device_host_has_remote_assignment", return_value=False),
            patch.object(reconnect, "probe_existing_local_usbip_transport", return_value=None),
            patch.object(reconnect, "_resolved_busids_for_devices", return_value=["1-5"]),
            patch.object(reconnect, "find_device_host_password", return_value="secret"),
        ):
            reconnect._reconnect_worker(
                host,
                reason="network blip",
                stop_event=threading.Event(),
                expected_devices=["RK3588GMS1"],
            )

        # SSH 失败不能误判物理拔出：完整跑完 4 次重试且未写 physically_unplugged。
        self.assertEqual(fake_manager.start_usbip.call_count, 4)
        self.assertNotIn(host, fake_runtime.global_state.usbip_states)

    def test_reconnect_resumes_when_device_returns_after_reboot(self):
        import threading

        from features.devices import reconnect

        host = "hcq@172.16.14.66"
        fake_runtime = self._make_fake_runtime()
        fake_manager = MagicMock()
        fake_manager.list_source_devices.side_effect = [
            {"success": True, "source_os": "windows", "devices": []},
            {"success": True, "source_os": "windows", "devices": []},
            {
                "success": True,
                "source_os": "windows",
                "devices": [{"busid": "1-5", "serial": "RK3588GMS1"}],
            },
        ]
        fake_manager.start_usbip.return_value = {
            "success": True,
            "transport_connected": True,
            "device_list": ["RK3588GMS1"],
        }

        with (
            patch.object(reconnect, "runtime", fake_runtime),
            patch.object(reconnect, "usbip_manager", fake_manager),
            patch.object(reconnect, "USBIP_RECONNECT_ATTEMPTS", 10),
            patch.object(reconnect, "USBIP_RECONNECT_INTERVAL_SECONDS", 0.0),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_CHECKS", 5),
            patch.object(reconnect, "USBIP_RECONNECT_PHYSICAL_UNPLUG_MIN_SECONDS", 0.0),
            patch.object(reconnect, "has_blocked_adb_process", return_value=False),
            patch.object(reconnect, "is_usbip_reconnect_suppressed", return_value=False),
            patch.object(reconnect, "_reconnect_paused_for_devices", return_value=False),
            patch.object(reconnect, "_device_host_has_remote_assignment", return_value=False),
            patch.object(reconnect, "probe_existing_local_usbip_transport", return_value=None),
            patch.object(reconnect, "_resolved_busids_for_devices", return_value=["1-5"]),
            patch.object(reconnect, "find_device_host_password", return_value="secret"),
            patch.object(reconnect, "_usbip_devices_stable", return_value=True),
            patch.object(reconnect, "_record_reconnected_devices") as record_mock,
        ):
            reconnect._reconnect_worker(
                host,
                reason="device reboot",
                stop_event=threading.Event(),
                expected_devices=["RK3588GMS1"],
            )

        # 前两次重启期间缺失跳过 attach，第 3 次设备重新出现后成功回连。
        self.assertEqual(fake_manager.list_source_devices.call_count, 3)
        fake_manager.start_usbip.assert_called_once()
        record_mock.assert_called_once()


class ForceDisconnectClaimReleaseTests(unittest.TestCase):
    """409 租约冲突时，普通断开保持拦截，管理员 force=True 强释放租约并写审计。"""

    def test_force_release_conflicting_claims_releases_and_audits(self):
        from features.devices.operations import claims

        request = MagicMock()
        records = [
            {
                "id": "lease-1",
                "device_key": "ats-worker-controller:RK3588GMS1",
                "serial": "RK3588GMS1",
                "generation": 3,
                "owner_id": "user-1",
                "username": "hcq",
                "source_id": "local-gsi-flash:1",
                "source_type": "local-gsi-flash",
            },
            # 同一 device_key 重复条目应去重，避免重复释放。
            {
                "id": "lease-1",
                "device_key": "ats-worker-controller:RK3588GMS1",
                "serial": "RK3588GMS1",
                "generation": 3,
                "owner_id": "user-1",
                "username": "hcq",
                "source_id": "local-gsi-flash:1",
                "source_type": "local-gsi-flash",
            },
        ]
        with (
            patch.object(
                claims.device_lock_manager.registry,
                "force_release",
                return_value=records[0],
            ) as force_release_mock,
            patch.object(claims, "audit_device_operation") as audit_mock,
        ):
            released = claims.force_release_conflicting_claims(
                request,
                records,
                reason="usbip force disconnect (hcq@10.99.99.99)",
            )

        force_release_mock.assert_called_once_with(
            "ats-worker-controller:RK3588GMS1",
            expected_claim=records[0],
        )
        audit_mock.assert_called_once_with(
            request,
            "usbip-force-disconnect-release",
            [records[0]],
            200,
            error="usbip force disconnect (hcq@10.99.99.99)",
        )
        self.assertEqual(
            released,
            [{
                "device_id": "RK3588GMS1",
                "source_type": "local-gsi-flash",
                "username": "hcq",
            }],
        )

    def test_stop_usbip_returns_409_without_force_and_releases_with_force(self):
        import asyncio
        import json
        from types import SimpleNamespace

        from fastapi.responses import JSONResponse

        from features.devices.models import USBIPDisconnectRequest
        from features.devices.usbip import connection_api

        host = "hcq@10.99.99.99"
        conflict_records = [{
            "id": "lease-9",
            "device_key": "ats-worker-controller:RK3588GMS1",
            "serial": "RK3588GMS1",
            "generation": 2,
            "owner_id": "user-1",
            "username": "hcq",
            "source_type": "local-gsi-flash",
        }]
        conflict_response = JSONResponse(
            content={
                "success": False,
                "error": "Device is reserved by an active operation",
                "conflicts": [{
                    "device_id": "RK3588GMS1",
                    "source_type": "local-gsi-flash",
                    "username": "hcq",
                }],
            },
            status_code=409,
        )
        fake_runtime = SimpleNamespace(
            config_manager=SimpleNamespace(load_config=lambda: {"device_host": host, "device_pswd": ""}),
            get_client_id_from_request=lambda _req: host,
            ssh_manager=SimpleNamespace(get_connection=lambda _cfg: None),
        )
        fake_assignments = {
            f"{host}|1-5": {
                "device_host": host,
                "worker_id": "ats-worker-controller",
                "busid": "1-5",
                "device_serials": ["RK3588GMS1"],
                "status": "unknown",
            }
        }
        fake_request = SimpleNamespace(headers={}, client=None)

        # 1) force=False：保留 409 拦截，不强释放租约。
        with (
            patch.object(connection_api, "runtime", fake_runtime),
            patch.object(connection_api, "enforce_usbip_host_access"),
            patch.object(connection_api, "_usbip_assignments", return_value=fake_assignments),
            patch.object(connection_api, "_usbip_devices_for_host", return_value=["RK3588GMS1"]),
            patch.object(
                connection_api,
                "acquire_device_operation_claim",
                return_value=("", conflict_records, conflict_response),
            ),
            patch.object(connection_api, "force_release_conflicting_claims") as force_mock,
            patch("features.devices.reconnect.suppress_usbip_reconnect"),
            patch("features.devices.reconnect.stop_usbip_reconnect_for_host"),
        ):
            resp_normal = asyncio.run(
                connection_api.stop_usbip(
                    request=fake_request,
                    req=USBIPDisconnectRequest(device_host=host, busids=["1-5"], force=False),
                    _elevated=None,
                )
            )
        self.assertEqual(resp_normal.status_code, 409)
        force_mock.assert_not_called()

        # 2) force=True：强释放冲突租约并写审计，然后重新申请租约并完成断开。
        async def _noop_notify(*_a, **_kw):
            return None

        with (
            patch.object(connection_api, "runtime", fake_runtime),
            patch.object(connection_api, "enforce_usbip_host_access"),
            patch.object(connection_api, "_usbip_assignments", return_value=fake_assignments),
            patch.object(connection_api, "_usbip_devices_for_host", return_value=["RK3588GMS1"]),
            patch.object(
                connection_api,
                "acquire_device_operation_claim",
                side_effect=[
                    ("", conflict_records, conflict_response),
                    ("operation:usbip-disconnect:new", [{"id": "lease-10", "device_key": "ats-worker-controller:RK3588GMS1", "generation": 3}], None),
                ],
            ),
            patch.object(
                connection_api,
                "force_release_conflicting_claims",
                return_value=[{
                    "device_id": "RK3588GMS1",
                    "source_type": "local-gsi-flash",
                    "username": "hcq",
                }],
            ) as force_mock,
            patch.object(connection_api, "DeviceSSHConnection") as ssh_ctx,
            patch.object(connection_api, "_clear_usbip_device_sources"),
            patch.object(connection_api, "_mark_usbip_source_disconnected"),
            patch.object(connection_api, "_invalidate_device_cache"),
            patch.object(connection_api, "notify_device_change", side_effect=_noop_notify),
            patch.object(connection_api, "audit_device_operation"),
            patch.object(connection_api, "release_device_operation_claim"),
            patch.object(connection_api.asyncio, "sleep", side_effect=_noop_notify),
            patch("features.devices.reconnect.suppress_usbip_reconnect"),
            patch("features.devices.reconnect.stop_usbip_reconnect_for_host"),
        ):
            ssh_ctx.return_value.__enter__.return_value = None
            resp_force = asyncio.run(
                connection_api.stop_usbip(
                    request=fake_request,
                    req=USBIPDisconnectRequest(device_host=host, busids=["1-5"], force=True),
                    _elevated=None,
                )
            )
        self.assertEqual(resp_force.status_code, 200)
        force_mock.assert_called_once()
        body_force = json.loads(resp_force.body.decode("utf-8"))
        self.assertTrue(body_force["success"])
        self.assertEqual(
            body_force["forced_released_conflicts"],
            [{
                "device_id": "RK3588GMS1",
                "source_type": "local-gsi-flash",
                "username": "hcq",
            }],
        )


# --- Merged from test_usbip_adb_readiness.py ---

class _StubSSHManager:
    def __init__(self, results):
        self._results = list(results)
        self.commands = []

    def execute_command(self, ssh, command, timeout=30, get_pty=False):
        self.commands.append(command)
        return self._results.pop(0)


class WaitForAdbSerialReadyTests(unittest.TestCase):
    def test_returns_ready_when_adb_reports_device(self):
        stub = _StubSSHManager([
            CommandResult(),
            CommandResult(stdout="device\n", code=0),
            CommandResult(stdout="ready\n", code=0),
        ])
        manager = types.SimpleNamespace(ssh_manager=stub)
        with patch.object(usbip, "usbip_manager", manager):
            result = usbip.wait_for_adb_serial_ready(object(), "RK3562GMS7", timeout=10)

        self.assertEqual(result, {"ready": True})
        self.assertEqual(stub.commands[1], "adb -s RK3562GMS7 get-state")

    def test_reports_state_and_devices_when_not_ready(self):
        stub = _StubSSHManager([
            CommandResult(),
            CommandResult(stdout="offline\n", code=1),
        ])
        manager = types.SimpleNamespace(ssh_manager=stub)
        with patch.object(usbip, "usbip_manager", manager):
            result = usbip.wait_for_adb_serial_ready(object(), "RK3562GMS7", timeout=0)

        self.assertFalse(result["ready"])
        self.assertEqual(result["state"], "")
        self.assertEqual(result["devices"], "offline")


# --- Merged from test_usbip_install_authorization.py ---

class UsbipInstallAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.manager = MagicMock()
        self.manager.install_usbipd.return_value = {"success": True, "running": True}
        self.app = FastAPI()

        @self.app.middleware("http")
        async def authenticate(request, call_next):
            if self.role:
                request.state.current_user = CurrentUser(
                    id="test", username="test", role=self.role,
                    extra_permissions=frozenset({"devices.lease"}),
                )
                request.state.auth_method = self.method
                request.state.is_elevated = self.elevated
            return await call_next(request)

        self.role = None
        self.method = "session"
        self.elevated = False
        self.app.include_router(usbip_install_api.router)
        self.client = TestClient(self.app)

    def _install(self):
        runtime = SimpleNamespace(
            config_manager=SimpleNamespace(load_config=lambda: {"usbip_device_host": "admin@192.0.2.10"}),
            get_client_id_from_request=lambda _request: "client-a",
            resolve_tailscale_device_host=lambda _request, _client: (None, None),
        )
        with patch.object(usbip_install_api, "runtime", runtime), \
                patch.object(usbip_install_api, "usbip_manager", self.manager), \
                patch.object(usbip_install_api, "find_device_host_password", return_value=""), \
                patch.object(usbip_install_api, "DeviceSSHConnection", lambda _config: contextlib.nullcontext(MagicMock())):
            return self.client.post("/api/usbip/install")

    def test_unauthenticated_or_unauthorized_callers_are_rejected(self):
        with patch.dict(os.environ, {"GMS_AUTH_REQUIRED": "true"}):
            for role, method, elevated, expected in (
                (None, "session", False, 401),
                ("user", "session", False, 403),
                ("user", "agent_token", True, 403),
                ("admin", "agent_token", True, 403),
            ):
                with self.subTest(role=role, method=method, elevated=elevated):
                    self.role, self.method, self.elevated = role, method, elevated
                    self.assertEqual(self._install().status_code, expected)
        self.manager.install_usbipd.assert_not_called()

    def test_admin_installs_without_second_elevation_on_the_authorized_host(self):
        self.role, self.method, self.elevated = "admin", "session", False
        response = self._install()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"])
        self.assertEqual(self.manager.install_usbipd.call_count, 1)


if __name__ == "__main__":
    unittest.main()
