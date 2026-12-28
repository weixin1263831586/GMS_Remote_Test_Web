"""固件烧写的作业记录、异步受理、错误语义与设备锁续租回归。

合并覆盖四组紧耦合的烧写运行时契约：
- 作业记录与登记投射：任务种类契约、终态分类、payload 只写一次；
- 异步烧写受理与状态读取：``POST /api/burn/firmware/async``、属主隔离与启动对账；
- 烧写错误语义：取消等待排空、清理失败不跳过释放、upgrade_tool 失败按 502 返回；
- 设备锁续租：``DeviceClaimKeepalive`` 续租、失锁检测与步骤守卫。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.devices import device_lock_manager
from features.firmware import api, firmware_api, runtime, task_contract
from features.firmware.api_helpers import DeviceClaimKeepalive as _DeviceClaimKeepalive
from foundation.devices.claims import DeviceClaimRegistry
from foundation.proc.command_result import CommandResult
from foundation.storage.database import connect_readonly, connect_sqlite
from foundation.task_runtime.lifecycle import registered_task_kinds, task_kind
from foundation.task_runtime.mirror import bind_task_registry, bound_task_registry
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


class FirmwareBurnContractTests(unittest.TestCase):
    def test_burn_is_registered_and_never_resumable_or_cancellable(self):
        self.assertIn(task_contract.KIND, registered_task_kinds())
        contract = task_kind(task_contract.KIND)
        self.assertTrue(contract.owner_required)
        self.assertEqual(frozenset(), contract.resumable)
        self.assertEqual(frozenset(), contract.cancellable)

    def test_terminal_outcomes_are_final_and_reachable(self):
        contract = task_kind(task_contract.KIND)
        for status in (task_contract.SUCCEEDED, task_contract.PARTIAL, task_contract.FAILED):
            self.assertIn(status, contract.terminal)
            self.assertEqual((), tuple(contract.transitions.get(status, ())))
        self.assertTrue(contract.allows(task_contract.REQUESTED, task_contract.FLASHING))
        self.assertTrue(contract.allows(task_contract.FLASHING, task_contract.PARTIAL))
        # A refused request closes as failed; it can never claim a flash outcome.
        self.assertTrue(contract.allows(task_contract.REQUESTED, task_contract.FAILED))
        self.assertFalse(contract.allows(task_contract.REQUESTED, task_contract.SUCCEEDED))
        self.assertFalse(contract.allows(task_contract.REQUESTED, task_contract.PARTIAL))


class BurnTaskRegistryTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.registry = TaskRegistry(Path(self.directory.name) / "tasks.db")
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)

    def _only_burn(self):
        records = self.registry.list_tasks(owner_id="owner-a", kind=task_contract.KIND)
        self.assertEqual(1, len(records))
        return records[0]

    def test_successful_burn_reaches_succeeded_with_its_request_payload(self):
        burn = task_contract.BurnTask(
            "owner-a", actor_id="agent:t1", devices=["D1", "D2"],
            firmware="update.img", firmware_sha256="a" * 64,
        )
        burn.start()
        burn.mark(task_contract.FLASHING)
        burn.close([{"device": "D1", "success": True}], succeeded=True)

        record = self._only_burn()
        self.assertEqual("owner-a", record.owner_id)
        self.assertEqual("agent:t1", record.actor_id)
        self.assertEqual(task_contract.SUCCEEDED, record.status)
        self.assertTrue(record.terminal)
        self.assertEqual(["D1", "D2"], record.payload["devices"])
        self.assertEqual("update.img", record.payload["firmware"])

    def test_a_batch_that_stopped_after_one_board_is_partial_not_success(self):
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1", "D2"])
        burn.start()
        burn.mark(task_contract.FLASHING)
        burn.close([{"device": "D1", "success": True}, {"device": "D2", "success": False}],
                   succeeded=False)

        record = self._only_burn()
        self.assertEqual(task_contract.PARTIAL, record.status)
        self.assertTrue(record.terminal)

    def test_burn_that_never_reached_a_board_fails(self):
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        burn.start()
        burn.close([], succeeded=False)
        self.assertEqual(task_contract.FAILED, self._only_burn().status)

    def test_success_is_never_recorded_for_a_burn_that_did_not_start_flashing(self):
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        burn.start()
        burn.close([{"device": "D1", "success": True}], succeeded=True)
        record = self._only_burn()
        self.assertEqual(task_contract.FAILED, record.status)
        self.assertTrue(record.terminal)

    def test_a_terminal_write_failure_keeps_the_fence_open_for_reconciliation(self):
        """The record cannot be stranded non-terminal with nobody holding its fence."""
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        burn.start()
        burn.mark(task_contract.FLASHING)
        with patch.object(burn._handle, "mark", side_effect=ApiError.dependency_unavailable("registry gone")):
            burn.close([{"device": "D1", "success": True}], succeeded=True)
        self.assertFalse(burn.outcome_persisted)
        self.assertTrue(burn.active)
        self.assertFalse(self._only_burn().terminal)
        # The same handle can still record the verdict once the registry answers.
        burn.close([{"device": "D1", "success": True}], succeeded=True)
        self.assertTrue(burn.outcome_persisted)
        self.assertTrue(self._only_burn().terminal)

    def test_closing_twice_keeps_the_first_verdict(self):
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        burn.start()
        burn.mark(task_contract.FLASHING)
        burn.close([{"device": "D1", "success": True}], succeeded=True)
        burn.close([], succeeded=False)
        burn.mark(task_contract.SUCCEEDED)
        self.assertEqual(task_contract.SUCCEEDED, self._only_burn().status)

    def test_owner_less_burn_writes_no_record(self):
        burn = task_contract.BurnTask("", actor_id="agent:t1", devices=["D1"])
        with self.assertRaises(ApiError):
            burn.start()
        burn.close([{"device": "D1", "success": True}], succeeded=True)
        self.assertFalse(burn.active)
        self.assertEqual([], self.registry.list_tasks(owner_id="", kind=task_contract.KIND))

    def test_unbound_registry_rejects_burn_before_execution(self):
        bind_task_registry(None)
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        with self.assertRaises(ApiError):
            burn.start()
        with self.assertRaises(ApiError):
            burn.mark(task_contract.FLASHING)
        self.assertFalse(burn.active)

    def test_detached_executor_cannot_enter_flashing(self):
        burn = task_contract.BurnTask("owner-a", actor_id="agent:t1", devices=["D1"])
        burn.start()
        record = self._only_burn()
        with connect_sqlite(self.registry.path) as conn:
            conn.execute(
                "UPDATE tasks SET fence_token=? WHERE task_id=?",
                ("different-executor", record.task_id),
            )
        with self.assertRaises(ApiError):
            burn.mark(task_contract.FLASHING)
        self.assertEqual(self._only_burn().status, task_contract.REQUESTED)

    def test_payload_is_written_once_and_status_updates_do_not_rewrite_it(self):
        burn = task_contract.BurnTask(
            "owner-a", actor_id="agent:t1", devices=["D1"], firmware="first.img",
        )
        burn.start()
        burn.mark(task_contract.FLASHING)
        record = self._only_burn()
        self.assertEqual("first.img", record.payload["firmware"])
        self.assertEqual(task_contract.FLASHING, record.status)


class FakeConfigManager:
    def load_config(self):
        return {"ubuntu_user": "tester", "client_username": "codex"}

    def get_ubuntu_user(self, config):
        return config.get("ubuntu_user", "tester")


class FakeSshManager:
    def __init__(self, file_check_output):
        self.file_check_output = file_check_output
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
            return CommandResult(stdout=self.file_check_output, stderr="", code=0)
        return CommandResult(stdout="", stderr="", code=0)


async def _fake_lock(*_args, **_kwargs):
    return ["D1"], None


async def _fake_release(*_args, **_kwargs):
    return None


async def _async_none(*_args, **_kwargs):
    return None


class ApiBurnRecordTests(unittest.TestCase):
    """The HTTP burn endpoint must leave a durable firmware_burn record."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.registry = TaskRegistry(Path(self.directory.name) / "tasks.db")
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)

        runtime.configure_runtime(
            config_manager=FakeConfigManager(),
            ssh_manager=FakeSshManager("__GMS_REMOTE_FILE_FOUND__\n"),
            global_state=SimpleNamespace(
                firmware_upload_progress={},
                firmware_upload_progress_lock=threading.RLock(),
                websocket_connections={},
                websocket_connections_lock=threading.Lock(),
            ),
            generate_help_or_continue=lambda help, *_args: (
                JSONResponse({"help": True}) if help else None
            ),
            get_client_id_from_request=lambda _request: "codex@127.0.0.1",
            lock_firmware_devices=_fake_lock,
            release_firmware_devices=_fake_release,
            store_notification=lambda *args, **kwargs: None,
            project_root=".",
            firmware_share_store=None,
        )
        app = FastAPI()

        @app.middleware("http")
        async def authenticate_test_request(request, call_next):
            request.state.current_user = CurrentUser(
                id="id-codex", username="codex", role="user"
            )
            return await call_next(request)

        app.include_router(api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_successful_burn_is_recorded_after_it_reached_the_board(self):
        async def fake_batch(**_kwargs):
            return [{"device": "D1", "success": True, "stage": "FLASHING",
                     "exit_code": 0, "error": ""}], None

        async def fake_usbip_routes(_devices):
            return [], None

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                firmware_api, "_prepare_usbip_firmware_routes", new=fake_usbip_routes,
            ))
            stack.enter_context(patch.object(
                firmware_api, "_device_flash_protocols",
                new=lambda *_args: {"D1": "rockusb-loader"},
            ))
            stack.enter_context(patch.object(
                firmware_api, "_run_local_firmware_batch", new=fake_batch,
            ))
            stack.enter_context(patch.object(
                firmware_api, "validate_remote_update_image",
                new=lambda *_args: SimpleNamespace(valid=True, message=""),
            ))
            stack.enter_context(
                patch("features.firmware.upload_transport.upload_via_ssh", return_value=0)
            )
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": "/tmp/update.img"},
            )

        self.assertEqual(response.status_code, 200)
        with connect_readonly(self.registry.path) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE kind=?", (task_contract.KIND,)
            ).fetchall()
        self.assertEqual(1, len(rows))
        self.assertEqual(task_contract.SUCCEEDED, rows[0]["status"])

    def test_registration_failure_blocks_burn_and_releases_claim(self):
        with (
            patch.object(self.registry, "register", side_effect=OSError("registry unavailable")),
            patch.object(firmware_api, "_run_local_firmware_batch") as flash,
            patch.object(runtime, "release_firmware_devices") as release,
        ):
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": "/tmp/update.img"},
            )
        self.assertEqual(response.status_code, 503)
        flash.assert_not_called()
        release.assert_awaited_once()

    def test_failed_burn_leaves_a_terminal_record_for_its_owner(self):
        burn_error = "Download Image... (4%) Download Firmware Fail"

        async def fake_batch(**_kwargs):
            return [{
                "device": "D1", "success": False, "stage": "FLASHING",
                "exit_code": 1, "error": burn_error,
            }], burn_error

        async def fake_usbip_routes(_devices):
            return [], None

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                firmware_api, "_prepare_usbip_firmware_routes", new=fake_usbip_routes,
            ))
            stack.enter_context(patch.object(
                firmware_api, "_device_flash_protocols",
                new=lambda *_args: {"D1": "rockusb-loader"},
            ))
            stack.enter_context(patch.object(
                firmware_api, "_run_local_firmware_batch", new=fake_batch,
            ))
            stack.enter_context(patch.object(
                firmware_api, "validate_remote_update_image",
                new=lambda *_args: SimpleNamespace(valid=True, message=""),
            ))
            stack.enter_context(
                patch("features.firmware.upload_transport.upload_via_ssh", return_value=0)
            )
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": "/tmp/update.img"},
            )

        self.assertEqual(response.status_code, 502)
        with connect_readonly(self.registry.path) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE kind=?", (task_contract.KIND,)
            ).fetchall()
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual(task_contract.FAILED, row["status"])
        self.assertTrue(row["owner_id"])
        self.assertTrue(row["actor_id"])
        self.assertEqual(["D1"], json.loads(row["payload_json"])["devices"])
        self.assertIsNotNone(row["finished_at"])


def _runtime_bindings(snapshot) -> dict:
    return {
        name: getattr(snapshot, name)
        for name in type(snapshot).__dataclass_fields__
    }


class AcceptedBurnTests(unittest.TestCase):
    """受理 → 终态 → 状态读取，全部经真实工作流与共享任务登记表。"""

    def setUp(self):
        self._runtime = runtime.get_runtime()
        runtime.configure_runtime(
            config_manager=FakeConfigManager(),
            ssh_manager=FakeSshManager("__GMS_REMOTE_FILE_MISSING__\n"),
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


class BurnErrorSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.runtime_directory = TemporaryDirectory()
        runtime.configure_runtime(
            config_manager=FakeConfigManager(),
            ssh_manager=FakeSshManager("__GMS_REMOTE_FILE_FOUND__\n"),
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
            generate_help_or_continue=lambda help, *_args: (
                JSONResponse({"help": True}) if help else None
            ),
            get_client_id_from_request=lambda _request: "codex@127.0.0.1",
            lock_firmware_devices=_fake_lock,
            release_firmware_devices=_fake_release,
            project_root=".",
            firmware_share_store=None,
        )
        app = FastAPI()

        @app.middleware("http")
        async def authenticate_test_request(request, call_next):
            request.state.current_user = CurrentUser(
                id="id-codex", username="codex", role="user"
            )
            return await call_next(request)

        app.include_router(api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.runtime_directory.cleanup()

    def test_cancelled_http_waiter_drains_accepted_firmware_operation(self):
        async def run():
            entered = asyncio.Event()
            proceed = asyncio.Event()
            cleaned = asyncio.Event()
            form = {"firmware_path": "/tmp/update.img"}
            request = SimpleNamespace(form=AsyncMock(return_value=form))

            async def accepted(req, parsed, agent_burn, approval_token):
                self.assertIs(req, request)
                self.assertIs(parsed, form)
                self.assertFalse(agent_burn)
                self.assertEqual(approval_token, "")
                entered.set()
                try:
                    await proceed.wait()
                    return JSONResponse({"success": True})
                finally:
                    cleaned.set()

            with (
                patch.object(firmware_api, "get_authenticated_user", return_value=None),
                patch.object(firmware_api, "_burn_firmware", new=accepted),
            ):
                task = asyncio.create_task(firmware_api.burn_firmware(request, help=False))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    self.assertFalse(cleaned.is_set())
                    request.form.assert_awaited_once()
                finally:
                    proceed.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(cleaned.is_set())

        asyncio.run(run())

    def test_cleanup_failure_does_not_skip_later_cleanup(self):
        """A failed earlier cleanup step still runs the device release callback."""
        released = []

        async def track_release(owner, devices, **_kwargs):
            released.append((owner, devices))

        runtime.configure_runtime(
            release_firmware_devices=track_release,
            store_notification=lambda *args, **kwargs: None,
        )

        async def fail_batch(**_kwargs):
            return [{"device": "D1", "success": False, "stage": "FLASHING",
                     "exit_code": 1, "error": "burn failed"}], "burn failed"

        async def no_routes(_devices):
            return [], None

        with (
            patch.object(firmware_api, "_prepare_usbip_firmware_routes", new=no_routes),
            patch.object(firmware_api, "_device_flash_protocols", return_value={"D1": "rockusb-loader"}),
            patch.object(firmware_api, "_run_local_firmware_batch", new=fail_batch),
            patch.object(firmware_api, "validate_remote_update_image",
                         return_value=SimpleNamespace(valid=True, message="")),
            patch("features.firmware.upload_transport.upload_via_ssh", return_value=0),
            patch.object(firmware_api, "release_local_firmware_recovery",
                         side_effect=RuntimeError("cleanup failed")),
        ):
            response = self.client.post("/api/burn/firmware?devices=D1",
                                        data={"firmware_path": "/tmp/update.img"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0][1], ["D1"])

    def test_upgrade_tool_burn_failure_maps_to_upstream_502(self):
        """烧写执行失败（upgrade_tool 输出 Download Firmware Fail）按 502 语义返回。"""
        fake_ssh = FakeSshManager("__GMS_REMOTE_FILE_FOUND__\n")
        runtime.configure_runtime(
            ssh_manager=fake_ssh,
            store_notification=lambda *args, **kwargs: None,
        )
        burn_error = (
            "Download Image... (4%) Download Firmware Fail "
            "Note:Communication issues"
        )

        async def fake_batch(**_kwargs):
            return [{
                "device": "D1", "success": False, "stage": "FLASHING",
                "exit_code": 1, "error": burn_error,
            }], burn_error

        async def fake_usbip_routes(_devices):
            return [], None

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                firmware_api, "_prepare_usbip_firmware_routes",
                new=fake_usbip_routes,
            ))
            stack.enter_context(patch.object(
                firmware_api, "_device_flash_protocols",
                new=lambda *_args: {"D1": "rockusb-loader"},
            ))
            stack.enter_context(patch.object(
                firmware_api, "_run_local_firmware_batch", new=fake_batch,
            ))
            stack.enter_context(patch.object(
                firmware_api, "validate_remote_update_image",
                new=lambda *_args: SimpleNamespace(valid=True, message=""),
            ))
            stack.enter_context(
                patch("features.firmware.upload_transport.upload_via_ssh", return_value=0)
            )
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": "/tmp/update.img"},
            )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["code"], "UPSTREAM_FAILURE")
        self.assertFalse(body["success"])
        self.assertIn("Download Firmware Fail", body["error"])


def _lock(owner: str, serial: str, *, source: str) -> tuple[bool, list[dict]]:
    return device_lock_manager.lock_devices(
        [serial], owner, owner, source_id=source,
        source_type="firmware", allow_existing_source=False,
    )


def test_claim_keepalive_extends_a_claim_past_its_ttl():
    from datetime import timedelta

    from foundation.observability.timestamps import utc_iso, utc_now

    locked, _ = _lock("owner-a", "RK3572", source="firmware:owner-a")
    assert locked

    # Rewind the claim to a fraction of its TTL, as a long burn would find it.
    registry = device_lock_manager.registry
    near_expiry = utc_iso(utc_now() + timedelta(seconds=30))
    with registry._lock:
        conn = registry._connect()
        try:
            conn.execute(
                "UPDATE device_claims SET expires_at=?"
                " WHERE source_id='firmware:owner-a'",
                (near_expiry,),
            )
            conn.commit()
        finally:
            registry._close(conn)

    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    assert keepalive.renew() is True

    claims = registry.list_by_source("firmware:owner-a")
    assert [row["device_key"] for row in claims] == ["ats-worker-controller:RK3572"]
    # The renewal granted a full TTL again, not the near-expiry stamp.
    assert claims[0]["expires_at"] > near_expiry
    # And another owner is still refused.
    still_blocked, _ = _lock("owner-b", "RK3572", source="firmware:owner-b")
    assert still_blocked is False


def test_claim_keepalive_reports_a_claim_it_no_longer_holds():
    """A release elsewhere is not silently ignored by the renewal loop."""
    assert _lock("owner-a", "RK3572", source="firmware:owner-a")[0]
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    assert keepalive.lost is False

    from foundation.devices.locks import device_lock_manager as manager

    released, _ = manager.unlock_device(
        "RK3572", "owner-a", source_id="firmware:owner-a",
    )
    assert released
    # renewal cannot resurrect the released claim
    assert keepalive.renew() is False


@pytest.mark.asyncio
async def test_claim_keepalive_marks_loss_and_stops(monkeypatch):
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a", interval=30,
    )
    monkeypatch.setattr(keepalive, "renew", lambda: False)
    keepalive.interval = 0.01
    keepalive.start()
    await asyncio.sleep(0.1)
    assert keepalive.lost is True
    await keepalive.stop()
    assert keepalive._task is None


@pytest.mark.asyncio
async def test_claim_keepalive_is_inert_without_devices():
    keepalive = _DeviceClaimKeepalive(
        "owner-a", [], source_id="firmware:owner-a",
    )
    keepalive.start()
    assert keepalive._task is None
    await keepalive.stop()


def test_ats_reservation_and_burn_claim_exclude_each_other():
    """Both orchestrations share one claim registry, in either order."""
    assert _lock("owner-a", "RK3572", source="firmware:owner-a")[0]
    registry = DeviceClaimRegistry(device_lock_manager.db_path)
    acquired, records = registry.acquire(
        [{"device_key": "ats-worker-controller:RK3572",
          "worker_id": "ats-worker-controller", "serial": "RK3572"}],
        owner_id="owner-b", username="owner-b",
        source_type="cluster-reservation", source_id="reservation:r1",
        ttl_seconds=600,
    )
    assert acquired is False
    assert records[0]["source_type"] == "firmware"


def test_lost_claim_refuses_the_next_physical_step():
    """Losing the claim aborts the burn instead of only logging it."""
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    keepalive.authorize()  # held: no raise
    keepalive.lost = True
    with pytest.raises(ApiError) as rejected:
        keepalive.authorize()
    assert rejected.value.status_code == 409
    assert "烧写已中止" in str(rejected.value)


def test_composed_step_guard_checks_lease_and_claim():
    """The dispatch guard refuses when either witness is gone."""
    from features.firmware.firmware_api import _authorize_step

    calls: list[str] = []

    class _Burn:
        def check_execution(self) -> None:
            calls.append("lease")

    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    guard = _authorize_step(_Burn(), keepalive)
    guard()
    assert calls == ["lease"]

    keepalive.lost = True
    with pytest.raises(ApiError):
        guard()


if __name__ == "__main__":
    unittest.main()
