"""burn_gsi 锁与执行边界回归。

本文件锁定三条回归护栏：
1. 锁获取后的 USB/IP 路由预检抛异常时必须释放设备锁（不再占用到锁 TTL）；
2. partition_devices_by_flash_state 抛出的 ApiError(502) 原样返回信封，
   不被兜底 except 吞成 500；
3. 烧写执行经 ssh_executor.run_stream 的 deadline 收口：远端 fastboot
   卡死时按 timed_out 返回失败结果，请求不会永挂。
"""

import asyncio
import contextlib
import json
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from features.auth import CurrentUser
from features.devices import device_lock_manager
from features.firmware import api, gsi_burn, runtime, task_contract
from foundation.proc.command_result import CommandResult
from foundation.storage.database import connect_readonly
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


class FakeConfigManager:
    def load_config(self):
        return {"ubuntu_user": "tester", "client_username": "codex"}


class FakeSshManager:
    @asynccontextmanager
    async def async_optional_connection(self, _config):
        yield self

    def execute_command(self, _ssh, _cmd, timeout=None):
        return CommandResult(stdout="", stderr="", code=0)


class LockTracker:
    """锁流量记录器，租约建立在 conftest 绑定的隔离 DeviceClaimRegistry 上。

    不可逆烧写执行会先校验活租约（begin_remote_execution →
    registry.claim_is_active），因此 hook 必须真实 acquire 产生可校验的
    lease_id/generation，而不是返回伪 id；locked/released 保留断言用的
    调用历史。
    """

    def __init__(self):
        self.manager = device_lock_manager
        self.locked: list[tuple] = []
        self.released: list[tuple] = []

    def _device_keys(self, devices) -> list[str]:
        return [f"{self.manager.local_worker_id}:{d}" for d in devices]

    async def lock(self, *, client_id, devices, source_id, **_kwargs):
        locked, records = self.manager.lock_devices(
            list(devices),
            client_id,
            client_id,
            source_id=source_id,
            source_type="firmware",
            allow_existing_source=False,
        )
        if not locked:
            raise AssertionError(f"fixture devices are not free: {records}")
        self.locked.append((client_id, list(devices)))
        return list(devices), None

    async def release(self, client_id, devices, *, source_id, anchors):
        self.released.append((client_id, list(devices)))
        keys = set(self._device_keys(devices))
        if keys:
            assert self.manager.registry.release_source_if_current(
                source_id, [item for item in anchors if item[0] in keys],
            )

    def get_lock_status(self, device: str):
        return self.manager.get_lock_status(device)


def _ok_partition(_ssh, devices):
    return list(devices), []


async def _noop_async(*_args, **_kwargs):
    return None


async def _ok_usbip_routes(_devices):
    return [], None


class BurnGsiLockAndDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.locks = LockTracker()
        self.runtime_directory = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.runtime_directory.name) / "tasks.db")
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)
        runtime.configure_runtime(
            config_manager=FakeConfigManager(),
            ssh_manager=FakeSshManager(),
            global_state=SimpleNamespace(
                apk_analysis_tasks={},
                apk_analysis_tasks_lock=threading.RLock(),
                apk_upload_locks={},
                apk_upload_locks_lock=threading.RLock(),
                firmware_upload_progress={},
                firmware_upload_progress_lock=threading.RLock(),
                websocket_connections={},
                websocket_connections_lock=threading.Lock(),
            ),
            generate_help_or_continue=lambda help, *_args: None,
            get_client_id_from_request=lambda _request: "codex@127.0.0.1",
            lock_firmware_devices=self.locks.lock,
            release_firmware_devices=self.locks.release,
            project_root=".",
            firmware_share_store=None,
            store_notification=lambda *args, **kwargs: None,
        )
        app = FastAPI()

        @app.middleware("http")
        async def authenticate_test_request(request, call_next):
            request.state.current_user = CurrentUser(
                id="id-codex", username="codex", role="user"
            )
            request.state.auth_method = "session"
            # These business-flow fixtures represent a verified operator grant;
            # authentication and denied elevation have dedicated boundary tests.
            request.state.is_elevated = True
            return await call_next(request)

        app.include_router(api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.runtime_directory.cleanup()

    def _post_burn(self):
        return self.client.post(
            "/api/burn/gsi",
            json={
                "devices": ["D1"],
                "script_path": "/tmp/run_GSI_Burn.sh",
                "system_img": "/tmp/system.img",
            },
        )

    def _patch_common(self, stack, *, usbip_routes=None, partition=None):
        stack.enter_context(patch.object(
            gsi_burn, "_partition_devices_by_flash_state",
            new=partition or _ok_partition,
        ))
        stack.enter_context(patch.object(
            gsi_burn, "_notify_skip", new=_noop_async,
        ))
        stack.enter_context(patch.object(
            gsi_burn, "_prepare_usbip_firmware_routes",
            new=usbip_routes or _ok_usbip_routes,
        ))
        stack.enter_context(patch.object(
            gsi_burn, "get_default_suites_path",
            new=lambda _config: "/suites",
        ))
        stack.enter_context(patch.object(
            gsi_burn, "upload_gsi_assets",
            new=lambda **_kwargs: ("/remote/run.sh", "/remote/misc.img"),
        ))
        stack.enter_context(patch.object(
            gsi_burn, "_resolve_gsi_remote_image",
            new=lambda *_args: ("/remote/system.img", None),
        ))
        stack.enter_context(patch.object(
            gsi_burn, "device_lock_manager",
            new=self.locks,
        ))

    def test_exception_after_lock_releases_device_locks(self):
        async def exploding_routes(_devices):
            raise RuntimeError("usbip auto-bind policy boom")

        with contextlib.ExitStack() as stack:
            self._patch_common(stack, usbip_routes=exploding_routes)
            response = self._post_burn()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["code"], "INTERNAL_ERROR")
        self.assertEqual(self.locks.released, [("id-codex", ["D1"])])

    def test_cancelled_http_waiter_does_not_release_live_burn_lock(self):
        async def run():
            entered = asyncio.Event()
            proceed = asyncio.Event()

            async def slow_stream(*_args, **_kwargs):
                entered.set()
                await proceed.wait()
                return CommandResult(stdout="", stderr="", code=0)

            request = StarletteRequest({
                "type": "http", "method": "POST", "path": "/api/burn/gsi",
                "headers": [], "query_string": b"",
            })
            # 该用例直接驱动协程（不经过鉴权中间件），因此显式给出调用主体，
            # 让设备 claim 属主解析与真实请求一致。
            request.state.current_user = CurrentUser(
                id="id-codex", username="codex", role="user"
            )
            req = gsi_burn.GSIBurnRequest(
                devices=["D1"], script_path="/tmp/run.sh", system_img="/tmp/system.img"
            )
            with contextlib.ExitStack() as stack:
                self._patch_common(stack)
                stack.enter_context(patch.object(gsi_burn, "_adb_proxy_devices", return_value=[]))
                async def lock_devices(_request, client, devices, *, source_id):
                    return await self.locks.lock(client_id=client, devices=devices, source_id=source_id)

                stack.enter_context(patch.object(gsi_burn, "_lock_devices", new=lock_devices))
                stack.enter_context(patch.object(gsi_burn, "prepare_gsi_command", return_value="/remote/run.sh"))
                stack.enter_context(patch.object(gsi_burn, "_schedule_usbip_mode_reconnect"))
                stack.enter_context(patch.object(gsi_burn, "ssh_executor",
                                                new=SimpleNamespace(run_stream=slow_stream)))
                task = asyncio.create_task(gsi_burn.burn_gsi(req, request))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    self.assertEqual(self.locks.released, [])
                finally:
                    proceed.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(self.locks.released, [("id-codex", ["D1"])])

        asyncio.run(run())

    def test_api_error_before_lock_returns_502_envelope(self):
        def failing_partition(_ssh, _devices):
            raise ApiError.upstream_failure(
                "无法在测试主机上探测 ADB/Fastboot（设备协议识别失败）",
                details={"adb_exit_code": 1, "fastboot_exit_code": 0},
            )

        with contextlib.ExitStack() as stack:
            self._patch_common(stack, partition=failing_partition)
            response = self._post_burn()

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["code"], "UPSTREAM_FAILURE")
        # 探测失败发生在锁获取之前：不得占用锁，也不得误释放。
        self.assertEqual(self.locks.locked, [])
        self.assertEqual(self.locks.released, [])

    def test_remote_fastboot_hang_returns_timeout_failure_not_forever(self):
        async def timed_out_run_stream(_ssh, _cmd, _cb, timeout=300, **_kwargs):
            return CommandResult(
                stdout="",
                stderr=f"SSH command timed out after {timeout} seconds",
                code=-1,
                timed_out=True,
            )

        with contextlib.ExitStack() as stack:
            self._patch_common(stack)
            stack.enter_context(patch.object(
                gsi_burn, "prepare_gsi_command",
                new=lambda **_kwargs: "/remote/run.sh --device D1",
            ))
            stack.enter_context(patch.object(
                gsi_burn, "ssh_executor",
                new=SimpleNamespace(run_stream=timed_out_run_stream),
            ))
            response = self._post_burn()

        self.assertEqual(response.status_code, 504)
        body = response.json()
        self.assertIn("部分设备烧写失败", body["error"])
        self.assertIn("timed out", body["results"][0]["error"])
        self.assertFalse(body["results"][0]["success"])
        # 超时没有观察到远端退出，设备锁保留到租约过期，不交给下一个任务。
        released_devices = [device for _client, devices in self.locks.released for device in devices]
        self.assertNotIn("D1", released_devices)

    def test_remote_fastboot_failure_returns_502_envelope(self):
        async def failed_run_stream(*_args, **_kwargs):
            return CommandResult(stdout='', stderr='remote fastboot failed', code=1)

        with contextlib.ExitStack() as stack:
            self._patch_common(stack)
            stack.enter_context(patch.object(gsi_burn, 'prepare_gsi_command', return_value='/remote/run.sh'))
            stack.enter_context(patch.object(gsi_burn, 'ssh_executor',
                                            new=SimpleNamespace(run_stream=failed_run_stream)))
            response = self._post_burn()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'UPSTREAM_FAILURE')
        self.assertIn('部分设备烧写失败', response.json()['error'])

    def test_gsi_burn_shares_the_firmware_burn_task_record(self):
        async def failed_run_stream(*_args, **_kwargs):
            return CommandResult(stdout='', stderr='remote fastboot failed', code=1)

        with contextlib.ExitStack() as stack:
            self._patch_common(stack)
            stack.enter_context(patch.object(gsi_burn, 'prepare_gsi_command', return_value='/remote/run.sh'))
            stack.enter_context(patch.object(gsi_burn, 'ssh_executor',
                                            new=SimpleNamespace(run_stream=failed_run_stream)))
            self._post_burn()

        with connect_readonly(self.registry.path) as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE kind=?", (task_contract.KIND,)).fetchall()
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual(task_contract.FAILED, row['status'])
        # 归属与固件烧写一致：资源属主（设备 claim 身份）+ 认证的执行主体。
        # 浏览器 client_id 只是传输句柄，不能当作审计主体。
        self.assertEqual('id-codex', row['owner_id'])
        self.assertEqual('id-codex', row['actor_id'])
        self.assertEqual(['D1'], json.loads(row['payload_json'])['devices'])

    def test_shell_metacharacter_device_serial_rejected_before_remote_work(self):
        """设备序列号先过 sanitize_device_ids：注入串直接 400，不触远端。"""
        with contextlib.ExitStack() as stack:
            partition = stack.enter_context(patch.object(
                gsi_burn, "_partition_devices_by_flash_state",
                return_value=(["D1"], []),
            ))
            response = self.client.post(
                "/api/burn/gsi",
                json={
                    "devices": ["D1;reboot"],
                    "script_path": "/tmp/run_GSI_Burn.sh",
                    "system_img": "/tmp/system.img",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "MALFORMED_REQUEST")
        self.assertIn("Invalid device serial", response.json()["error"])
        partition.assert_not_called()
        self.assertEqual(self.locks.locked, [])

    def test_devices_are_deduplicated_before_partition(self):
        """重复/空设备项归一去重后才进入远端探测。"""
        captured: list[list[str]] = []

        def recording_partition(_ssh, devices):
            captured.append(list(devices))
            return [], list(devices)

        with contextlib.ExitStack() as stack:
            self._patch_common(stack, partition=recording_partition)
            response = self.client.post(
                "/api/burn/gsi",
                json={
                    "devices": ["D1", "D1", "", "D2"],
                    "script_path": "/tmp/run_GSI_Burn.sh",
                    "system_img": "/tmp/system.img",
                },
            )
        self.assertEqual(captured, [["D1", "D2"]])
        # 探测后无可烧写设备：409 冲突信封（不再是无状态码的 500）。
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "STATE_CONFLICT")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
