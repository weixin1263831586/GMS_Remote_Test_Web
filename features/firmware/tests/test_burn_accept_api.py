"""异步烧写受理与状态读取：生产路径回归。

覆盖四件事：
- ``POST /api/burn/firmware/async`` 立即受理并登记共享任务记录，随后由同一条
  烧写工作流闭合该记录（终态必须可从状态接口读到，不依赖任何本地 PID/日志）；
- ``GET /api/burn/firmware/{operation_id}`` 按属主读取，跨账号与未知 id 同为 404；
- 流式 multipart 上传不属于可异步化的输入（响应返回即关闭），必须显式拒绝；
- Controller 重启后，未闭合的烧写由共享登记表的启动对账收口，不会让调用方
  永久轮询。
"""

from __future__ import annotations

import threading
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.firmware import api, runtime, task_contract
from foundation.proc.command_result import CommandResult
from foundation.task_runtime.mirror import bound_task_registry


class _FakeConfigManager:
    def load_config(self):
        return {"ubuntu_user": "tester", "client_username": "codex"}

    def get_ubuntu_user(self, config):
        return config.get("ubuntu_user", "tester")


class _FakeSshManager:
    """A test host with no such firmware file: the workflow must reject it."""

    def __init__(self):
        self.commands = []

    def optional_connection(self, _config):
        return self

    @asynccontextmanager
    async def async_optional_connection(self, config):
        with self.optional_connection(config) as ssh:
            yield ssh

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get_transport(self):
        return object()

    def execute_command(self, _ssh, cmd, timeout=None):
        self.commands.append((cmd, timeout))
        if "test -f" in cmd:
            return CommandResult(stdout="__GMS_REMOTE_FILE_MISSING__\n", stderr="", code=0)
        return CommandResult(stdout="", stderr="", code=0)


async def _fake_lock(*_args, **_kwargs):
    return ["D1"], None


async def _fake_release(*_args, **_kwargs):
    return None


async def _async_none(*_args, **_kwargs):
    return None


class AcceptedBurnTests(unittest.TestCase):
    """受理 → 终态 → 状态读取，全部经真实工作流与共享任务登记表。"""

    def setUp(self):
        self._runtime = runtime.get_runtime()
        runtime.configure_runtime(
            config_manager=_FakeConfigManager(),
            ssh_manager=_FakeSshManager(),
            global_state=SimpleNamespace(
                apk_analysis_tasks={},
                apk_analysis_tasks_lock=threading.RLock(),
                apk_upload_locks={},
                apk_upload_locks_lock=threading.RLock(),
                firmware_upload_progress={},
                firmware_upload_progress_lock=threading.RLock(),
                websocket_connections={},
                websocket_connections_lock=threading.Lock(),
                background_tasks=set(),
            ),
            generate_help_or_continue=lambda help, *_args: None,
            get_client_id_from_request=lambda _request: "codex@127.0.0.1",
            lock_firmware_devices=_fake_lock,
            release_firmware_devices=_fake_release,
            safe_websocket_send=lambda *args, **kwargs: _async_none(),
            store_notification=lambda *args, **kwargs: None,
            project_root=".",
            firmware_share_store=None,
        )
        self.addCleanup(runtime.configure_runtime, **_runtime_bindings(self._runtime))

        self.app = FastAPI()
        self.current_user = CurrentUser(
            id="id-admin", username="admin", role="admin", resource_owner_id="acct-a",
        )

        @self.app.middleware("http")
        async def authenticate(request, call_next):
            request.state.current_user = self.current_user
            request.state.auth_method = "session"
            return await call_next(request)

        self.app.include_router(api.router)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def _accept(self, **form):
        payload = {"firmware_path": "/nope/update.img", "devices": "D1", **form}
        return self.client.post("/api/burn/firmware/async", data=payload)

    def _wait_terminal(self, operation_id: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            response = self.client.get(f"/api/burn/firmware/{operation_id}")
            self.assertEqual(200, response.status_code, response.text)
            last = response.json()["data"]
            if last["terminal"]:
                return last
            time.sleep(0.05)
        self.fail(f"burn {operation_id} never reached a terminal status: {last}")

    def test_accept_registers_a_shared_task_before_answering(self):
        response = self._accept()
        self.assertEqual(200, response.status_code, response.text)
        data = response.json()["data"]
        self.assertRegex(data["operation_id"], r"^[a-f0-9]{32}$")
        self.assertEqual(["D1"], data["devices"])
        # 受理即登记：记录在响应返回前已存在，调用方不必等第一次轮询才有 id。
        registry = bound_task_registry()
        self.assertIsNotNone(registry)
        record = registry.get(
            task_contract.burn_task_id(operation_id=data["operation_id"], owner_id="acct-a"),
            owner_id="acct-a",
        )
        self.assertIsNotNone(record)
        self.assertEqual(task_contract.KIND, record.kind)

    def test_rejected_workflow_closes_the_record_with_its_reason(self):
        operation_id = self._accept().json()["data"]["operation_id"]
        record = self._wait_terminal(operation_id)
        # 固件在测试主机上不存在：工作流以业务错误结束，记录必须是终态
        # failed 且带原因，而不是永远停在 requested/flashing。
        self.assertEqual(task_contract.FAILED, record["status"])
        self.assertIn("not found", record["error"].lower())
        self.assertEqual(["D1"], record["devices"])
        # 轮询方要能看出这次烧写已经跑了多久，而不是只能盲等。
        self.assertIsInstance(record["elapsed_seconds"], int)
        self.assertGreaterEqual(record["elapsed_seconds"], 0)

    def test_accepted_erase_option_is_recorded_and_invalid_options_are_rejected(self):
        for options in ({"erase_flash": "invalid"}, {"erase_flash": "true", "devices": "D1,D2"},
                        {"chunk_index": "0"}, {"check_chunks": "1"}):
            response = self._accept(**options)
            self.assertGreaterEqual(response.status_code, 400)
            self.assertLess(response.status_code, 500)
        with patch("features.firmware.firmware_api.usbip_source_host_for_device", return_value=None):
            response = self._accept(erase_flash="true")
            self.assertEqual(200, response.status_code, response.text)
            operation = response.json()["data"]["operation_id"]
            record = self._wait_terminal(operation)
            self.assertIs(record["erase_flash"], True)
            self.assertEqual(task_contract.FAILED, record["status"])

    def test_status_is_owner_scoped(self):
        operation_id = self._accept().json()["data"]["operation_id"]
        self.current_user = CurrentUser(
            id="id-other", username="other", role="admin", resource_owner_id="acct-b",
        )
        response = self.client.get(f"/api/burn/firmware/{operation_id}")
        # 跨账号与不存在不可区分，否则 operation_id 就成了枚举探针。
        self.assertEqual(404, response.status_code)

    def test_unknown_and_malformed_operation_ids(self):
        response = self.client.get("/api/burn/firmware/" + "0" * 32)
        self.assertEqual(404, response.status_code)
        for bad in ("not-an-id", "A" * 32, "../../etc/passwd"):
            response = self.client.get(f"/api/burn/firmware/{bad}")
            self.assertIn(response.status_code, (400, 404), bad)

    def test_streaming_upload_is_rejected_instead_of_pretending_to_be_async(self):
        response = self.client.post(
            "/api/burn/firmware/async",
            data={"devices": "D1"},
            files={"firmware_file": ("update.img", b"firmware-bytes")},
        )
        self.assertEqual(400, response.status_code)
        body = str(response.json())
        self.assertIn("firmware_path", body)

    def test_missing_inputs_are_rejected_before_any_record_exists(self):
        for payload in (
            {"devices": "D1"},
            {"firmware_path": "/x/update.img"},
            {"firmware_path": "/x/update.img", "devices": "bad serial!"},
        ):
            response = self.client.post("/api/burn/firmware/async", data=payload)
            self.assertGreaterEqual(response.status_code, 400, payload)
            self.assertLess(response.status_code, 500, payload)

    def test_restart_reconciliation_closes_an_interrupted_accepted_burn(self):
        """进程消失后无人持有围栏：启动对账必须收口，否则轮询永不结束。"""
        from foundation.task_runtime.lifecycle import startup_recovery_kinds

        # bootstrap 只对声明了启动对账的种类调用 reconcile_interrupted。
        self.assertIn(task_contract.KIND, startup_recovery_kinds())
        registry = bound_task_registry()
        burn = task_contract.BurnTask(
            "acct-a", actor_id="id-admin", devices=["D1"],
            firmware="/nope/update.img", operation_id="b" * 32,
        )
        burn.start()
        self.assertFalse(registry.get(burn.execution_id, owner_id="acct-a").terminal)
        # 模拟新 Controller 实例：原执行进程已不存在。
        with patch(
            "foundation.task_runtime.registry._owner_is_live", return_value=False,
        ):
            closed = registry.reconcile_interrupted(kind=task_contract.KIND)
        self.assertIn(burn.execution_id, closed)
        response = self.client.get("/api/burn/firmware/" + "b" * 32)
        self.assertEqual(200, response.status_code)
        record = response.json()["data"]
        self.assertEqual(task_contract.FAILED, record["status"])
        self.assertIn("restart", record["error"])


def _runtime_bindings(snapshot) -> dict:
    return {
        name: getattr(snapshot, name)
        for name in type(snapshot).__dataclass_fields__
    }


if __name__ == "__main__":
    unittest.main()
