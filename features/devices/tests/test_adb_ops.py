import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from features.auth import CurrentUser
from features.devices import manager as device_manager_module
from features.devices.adb import api as adb_forward_api
from features.devices.adb.operations import (
    fastboot_reboot_with_runner,
    reboot_with_runner,
)
from features.devices.manager import (
    DeviceManager,
    _blocked_adb_from_ps,
    has_blocked_adb_process,
)
from foundation.proc.command_result import CommandResult


class RecordingRunner:
    """按命令记录调用并返回预设结果的 adb/fastboot runner。

    adb runner 以 (device_id, args, timeout) 调用，fastboot runner 以
    (args, timeout) 调用，命令名都位于倒数第二个位置参数。
    """

    def __init__(self, results):
        self.results = dict(results)
        self.calls = []

    def __call__(self, *call_args):
        self.calls.append(call_args)
        return self.results[call_args[-2]]


class FastbootRebootRunnerTests(unittest.TestCase):
    def test_fastboot_reboot_waits_for_adb_device_state(self):
        run_adb = RecordingRunner({'get-state': ('device', 0)})
        run_fastboot = RecordingRunner({'reboot': ('Rebooting', 0)})

        result = fastboot_reboot_with_runner(
            run_fastboot, run_adb, 'FB001', wait_for_online=True,
        )

        self.assertTrue(result.success)
        self.assertTrue(result.back_online)
        self.assertEqual(run_fastboot.calls, [('reboot', 30)])

    def test_fastboot_reboot_failure_reports_command_output(self):
        run_adb = RecordingRunner({})
        run_fastboot = RecordingRunner({'reboot': ("< waiting for any device >", 1)})

        result = fastboot_reboot_with_runner(
            run_fastboot, run_adb, 'FB001', wait_for_online=True,
        )

        self.assertFalse(result.success)
        self.assertFalse(result.back_online)
        self.assertEqual(run_adb.calls, [])

    def test_fastboot_reboot_without_wait_returns_immediately(self):
        run_adb = RecordingRunner({})
        run_fastboot = RecordingRunner({'reboot': ('Rebooting', 0)})

        result = fastboot_reboot_with_runner(
            run_fastboot, run_adb, 'FB001', wait_for_online=False,
        )

        self.assertTrue(result.success)
        self.assertFalse(result.back_online)
        self.assertEqual(run_adb.calls, [])

    def test_adb_error_text_does_not_count_as_online(self):
        # 设备未枚举时 adb 报错文本含 "device" 字样，不能误判为已上线。
        run_adb = RecordingRunner(
            {"get-state": ("adb: device 'FB001' not found", 1)},
        )
        run_fastboot = RecordingRunner({'reboot': ('Rebooting', 0)})

        result = fastboot_reboot_with_runner(
            run_fastboot, run_adb, 'FB001',
            wait_for_online=True, wait_timeout=0, poll_interval=0.01,
        )

        self.assertTrue(result.success)
        self.assertFalse(result.back_online)

    def test_adb_reboot_still_waits_for_online(self):
        run_adb = RecordingRunner({'reboot': ('', 0), 'get-state': ('device', 0)})

        result = reboot_with_runner(run_adb, 'ADB001', wait_for_online=True)

        self.assertTrue(result.success)
        self.assertTrue(result.back_online)


class _FakeSshManager:
    def __init__(self, outputs, on_command=None):
        self.outputs = dict(outputs)
        self.commands = []
        # 命令下发后回调，用于在流程中途翻转占用/网络等外部状态。
        self.on_command = on_command

    def get_connection(self, _config):
        return object()

    def return_connection(self, _ssh):
        pass

    def execute_command(self, _ssh, command, timeout=None):
        self.commands.append(command)
        if self.on_command is not None:
            self.on_command(command)
        default = CommandResult(stdout='', stderr='', code=0)
        result = self.outputs.get(command, default)
        if isinstance(result, tuple):
            stdout, stderr, code = result
            result = CommandResult(stdout=stdout, stderr=stderr, code=code)
        return result


class _FakeConfigManager:
    def load_config(self):
        return {'ubuntu_host': '192.0.2.10'}


class RebootDeviceFastbootPathTests(unittest.TestCase):
    def test_reboot_device_uses_fastboot_channel_for_fastbootd_device(self):
        ssh_manager = _FakeSshManager({
            'fastboot -s rk3572test reboot': ('Rebooting', '', 0),
            'adb -s rk3572test get-state': ('device', '', 0),
        })
        manager = DeviceManager(
            ssh_manager=ssh_manager,
            config_manager=_FakeConfigManager(),
        )

        with patch.object(
            DeviceManager, 'get_fastboot_devices', return_value=['rk3572test'],
        ):
            result = manager.reboot_device('rk3572test', wait_for_online=True)

        self.assertTrue(result['success'])
        self.assertTrue(result['back_online'])
        self.assertEqual(
            ssh_manager.commands,
            ['fastboot -s rk3572test reboot', 'adb -s rk3572test get-state'],
        )

    def test_reboot_device_keeps_adb_channel_for_online_device(self):
        ssh_manager = _FakeSshManager({
            'adb -s ADB001 reboot': ('', '', 0),
            'adb -s ADB001 get-state': ('device', '', 0),
        })
        manager = DeviceManager(
            ssh_manager=ssh_manager,
            config_manager=_FakeConfigManager(),
        )

        with (
            patch.object(DeviceManager, 'get_fastboot_devices', return_value=[]),
            patch.object(DeviceManager, 'get_rockusb_loader_devices', return_value=[]),
        ):
            result = manager.reboot_device('ADB001', wait_for_online=True)

        self.assertTrue(result['success'])
        self.assertTrue(result['back_online'])
        self.assertEqual(
            ssh_manager.commands,
            ['adb -s ADB001 reboot', 'adb -s ADB001 get-state'],
        )

    def test_factory_reset_refuses_without_claim_or_journal_before_ssh(self):
        from foundation.net.remote_execution import bind_remote_execution_journal
        from foundation.web.error_model import ApiError

        ssh_manager = _FakeSshManager({})
        manager = DeviceManager(
            ssh_manager=ssh_manager,
            config_manager=_FakeConfigManager(),
        )
        with self.assertRaises(ApiError) as missing_claim:
            manager.factory_reset_device('ADB001')
        self.assertEqual(missing_claim.exception.status_code, 409)
        self.assertEqual(ssh_manager.commands, [])

        bind_remote_execution_journal(None)
        with self.assertRaises(ApiError) as unbound:
            manager.factory_reset_device(
                'ADB001',
                claim={'lease_id': 'lease-1', 'generation': 1, 'source_id': 'op-1'},
            )
        self.assertEqual(unbound.exception.status_code, 503)
        self.assertEqual(ssh_manager.commands, [])


class FactoryResetDeviceWorkflowTests(unittest.TestCase):
    """直连恢复出厂与 Worker 共用 foundation 的 fastbootd 工作流。"""

    def setUp(self):
        import tempfile
        from pathlib import Path

        from foundation.net.remote_execution import (
            bind_remote_claim_verifier,
            bind_remote_execution_journal,
        )

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(bind_remote_claim_verifier, None)
        self.addCleanup(bind_remote_execution_journal, None)
        bind_remote_execution_journal(
            Path(directory.name) / 'remote_executions.sqlite3',
        )
        self.bind_verifier = bind_remote_claim_verifier
        self.claim = {'lease_id': 'lease-1', 'generation': 1, 'source_id': 'op-1'}

    def _manager(self, outputs, on_command=None):
        return DeviceManager(
            ssh_manager=_FakeSshManager(outputs, on_command=on_command),
            config_manager=_FakeConfigManager(),
        )

    def test_factory_reset_stops_after_unconfirmed_format_exit(self):
        """format:f2fs 退出未确认：不再下发 ext4/erase/cache/reboot 并保留锁。"""
        self.bind_verifier(lambda _lease, _generation: True)
        manager = self._manager({
            'fastboot devices': ('ADB001\tfastboot', '', 0),
            'fastboot -s ADB001 getvar is-userspace': ('is-userspace: yes', '', 0),
            'fastboot -s ADB001 format:f2fs userdata': CommandResult(
                stdout='OKAY', timed_out=True, remote_exit_confirmed=False,
            ),
        })

        result = manager.factory_reset_device('ADB001', claim=self.claim)

        self.assertFalse(result['success'])
        self.assertTrue(result['retain_lock'])
        self.assertEqual(result['remote_confirmation'], 'unconfirmed')
        # 副作用不得重发：记录的最后一条即失败的那一笔。
        self.assertEqual(
            manager.ssh_manager.commands,
            [
                'adb -s ADB001 reboot bootloader',
                'fastboot devices',
                'fastboot -s ADB001 reboot fastboot',
                'fastboot -s ADB001 getvar is-userspace',
                'fastboot -s ADB001 format:f2fs userdata',
            ],
        )

    def test_factory_reset_stops_before_erase_when_claim_is_superseded(self):
        """占用在 fastbootd 后被接管：禁止继续擦除，按 409 冲突中止。"""
        from foundation.web.error_model import ApiError

        fencing = {'current': True}

        def supersede(command):
            if command == 'fastboot -s ADB001 reboot fastboot':
                fencing['current'] = False

        self.bind_verifier(lambda _lease, _generation: fencing['current'])
        manager = self._manager({
            'fastboot devices': ('ADB001\tfastboot', '', 0),
            'fastboot -s ADB001 getvar is-userspace': ('is-userspace: yes', '', 0),
        }, on_command=supersede)

        with self.assertRaises(ApiError) as lost:
            manager.factory_reset_device('ADB001', claim=self.claim)

        self.assertEqual(lost.exception.status_code, 409)
        self.assertEqual(
            manager.ssh_manager.commands,
            [
                'adb -s ADB001 reboot bootloader',
                'fastboot devices',
                'fastboot -s ADB001 reboot fastboot',
                'fastboot -s ADB001 getvar is-userspace',
            ],
        )


# --- Merged from test_adb_health.py ---

def _ps(*rows: str) -> str:
    header = "STAT     ELAPSED COMMAND"
    return "\n".join((header, *rows))


class BlockedAdbFromPsTests(unittest.TestCase):
    def setUp(self):
        device_manager_module._blocked_adb_cache = (0.0, False)

    def test_resident_adb_clients_are_healthy(self):
        output = _ps(
            "Ssl   266574 adb -L tcp:5037 fork-server server --reply-fd 4",
            "S      11568 adb track-devices --proto-text",
            "S      10531 adb track-devices --proto-text",
            "S+       986 adb -s 66df75a34ebde4a4 shell logcat -b all -v threadtime,uid",
        )
        self.assertFalse(_blocked_adb_from_ps(output))

    def test_d_state_adb_is_blocked(self):
        output = _ps("D        120 adb devices")
        self.assertTrue(_blocked_adb_from_ps(output))

    def test_long_running_one_shot_queries_are_blocked(self):
        output = _ps(
            "S         42 adb devices",
            "S         37 /usr/bin/adb devices",
        )
        self.assertTrue(_blocked_adb_from_ps(output))

    def test_single_transient_query_is_not_blocked(self):
        output = _ps("S          1 adb devices")
        self.assertFalse(_blocked_adb_from_ps(output))

    def test_per_device_shell_commands_are_ignored(self):
        output = _ps(
            "S          1 adb -s RK3326GMS1 shell getprop ro.build.version.release",
            "S         90 adb -s RK3566EVB2GMS01 devices",
        )
        self.assertFalse(_blocked_adb_from_ps(output))

    def test_non_adb_processes_are_ignored(self):
        output = _ps("D          9 /opt/tools/adb_helper devices", "S 5 bash -c ps")
        self.assertFalse(_blocked_adb_from_ps(output))

    def test_has_blocked_adb_process_reads_ps(self):
        healthy = CommandResult(stdout=_ps('S 11568 adb track-devices --proto-text'))
        with patch('features.devices.manager.run_local_command', return_value=healthy):
            self.assertFalse(has_blocked_adb_process())

        device_manager_module._blocked_adb_cache = (0.0, False)
        blocked = CommandResult(stdout=_ps('D 120 adb devices'))
        with patch('features.devices.manager.run_local_command', return_value=blocked):
            self.assertTrue(has_blocked_adb_process())

    def test_ps_scan_is_reused_within_cache_window(self):
        healthy = CommandResult(stdout=_ps('S 11568 adb track-devices --proto-text'))
        with patch('features.devices.manager.run_local_command', return_value=healthy) as run:
            for _ in range(5):
                has_blocked_adb_process()
        self.assertEqual(run.call_count, 1)

    def test_ps_failure_degrades_to_healthy(self):
        device_manager_module._blocked_adb_cache = (0.0, False)
        with patch('features.devices.manager.run_local_command', return_value=CommandResult(code=-1)):
            self.assertFalse(has_blocked_adb_process())


# --- Merged from test_adb_forward_authorization.py ---

@pytest.mark.parametrize('action', ['start', 'stop'])
@pytest.mark.parametrize('role,method,elevated,expected', [
    (None, 'session', False, 401),
    ('user', 'session', False, 400),
    ('admin', 'session', True, 400),
])
def test_legacy_tunnels_without_worker_ids_are_rejected(monkeypatch, action, role, method, elevated, expected):
    monkeypatch.setenv('GMS_AUTH_REQUIRED', 'true')
    service = Mock(connect=AsyncMock(return_value={'success': True}),
                   disconnect=AsyncMock(return_value={'success': True}))
    monkeypatch.setattr(adb_forward_api, 'adb_proxy_service', service)
    app = FastAPI()

    @app.middleware('http')
    async def authenticate(request, call_next):
        if role:
            request.state.current_user = CurrentUser(
                id='test', username='test', role=role, extra_permissions=frozenset({'devices.lease'}),
            )
            request.state.auth_method = method
            request.state.is_elevated = elevated
        return await call_next(request)

    app.include_router(adb_forward_api.router)
    with TestClient(app) as client:
        assert client.post('/api/adb-forward/' + action, json={}).status_code == expected
    service.connect.assert_not_awaited()
    service.disconnect.assert_not_awaited()


@pytest.mark.parametrize('action', ['start', 'stop'])
@pytest.mark.parametrize('auth_method,workers,expected', [
    ('session', '*', 200), ('agent_token', 'source,target', 200), ('agent_token', 'source', 403),
])
def test_worker_tunnel_retains_resource_authorization_without_legacy_elevation(
    monkeypatch, action, auth_method, workers, expected,
):
    service = Mock(connect=AsyncMock(return_value={'success': True}),
                   disconnect=AsyncMock(return_value={'success': True}))
    monkeypatch.setattr(adb_forward_api, 'adb_proxy_service', service)
    request = Request({'type': 'http', 'method': 'POST', 'headers': []})
    request.state.current_user = CurrentUser(id='user', username='user', role='user')
    request.state.auth_method = auth_method
    request.state.agent_token_record = {'allowed_workers': workers}
    request.state.is_elevated = False
    body_type = adb_forward_api.ADBForwardStartRequest if action == 'start' else adb_forward_api.ADBForwardStopRequest
    body = body_type(source_worker_id='source', target_worker_id='target')

    if expected == 403:
        with pytest.raises(HTTPException) as caught:
            asyncio.run(getattr(adb_forward_api, action + '_adb_forward')(request, body))
        assert caught.value.status_code == 403
        service.connect.assert_not_awaited()
        service.disconnect.assert_not_awaited()
    else:
        response = asyncio.run(getattr(adb_forward_api, action + '_adb_forward')(request, body))
        assert response.status_code == 200


# --- Merged from test_adb_forward_status_codes.py ---

class _JSONBody:
    def __init__(self, payload: dict, status_code: int):
        self._payload = payload
        self.status_code = status_code

    @property
    def body(self) -> dict:
        return json.loads(json.dumps(self._payload))


class AdbForwardStartStatusTests(unittest.TestCase):
    def _start(
        self,
        exc: Exception | None = None,
        service_result: dict | None = None,
        *,
        include_workers: bool = True,
    ):
        body = (
            adb_forward_api.ADBForwardStartRequest(
                source_worker_id="worker-src",
                target_worker_id="worker-dst",
                devices=["DEV001"],
            )
            if include_workers
            else adb_forward_api.ADBForwardStartRequest(device_host="127.0.0.1")
        )
        request = Request({"type": "http", "method": "POST", "headers": []})
        request.state.current_user = CurrentUser(id='admin', username='admin', role='admin')
        request.state.auth_method = 'session'
        request.state.is_elevated = True
        connect_mock = AsyncMock(
            side_effect=exc if exc is not None else None,
            return_value=service_result or {"success": True},
        )
        with patch.object(adb_forward_api.adb_proxy_service, "connect", new=connect_mock):
            response = asyncio.run(adb_forward_api.start_adb_forward(request, body))

        if isinstance(response, _JSONBody):
            return response.status_code
        return getattr(response, "status_code", None)

    def test_runtime_error_maps_to_502(self):
        status = self._start(
            exc=RuntimeError(
                "adb-hub 未能在5037端口完成ADB协议初始化: protocol fault"
            )
        )
        self.assertEqual(status, 502)

    def test_missing_worker_ids_returns_400_after_legacy_tunnel_retirement(self):
        status = self._start(include_workers=False)
        self.assertEqual(status, 400)

    def test_unexpected_error_stays_500(self):
        status = self._start(exc=TypeError("'NoneType' object is not subscriptable"))
        self.assertEqual(status, 500)


if __name__ == '__main__':
    unittest.main()
