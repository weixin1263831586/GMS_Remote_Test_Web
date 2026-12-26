"""固件烧写的作业记录回归：归属、终态分类与登记投射。

烧写不产生可续租的长任务，但必须留下「谁发起、烧了哪些设备、最终结果」
的持久记录。本文件覆盖三件事：任务种类契约不提供续租/取消、批次结果按
真实逐台结果分类（不得把部分成功报成成功或失败）、以及登记表里只写一次
请求描述（payload），状态推进不重写它。
"""

from __future__ import annotations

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
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.firmware import api, firmware_api, runtime, task_contract
from foundation.proc.command_result import CommandResult
from foundation.storage.database import connect_readonly, connect_sqlite
from foundation.task_runtime.lifecycle import registered_task_kinds, task_kind
from foundation.task_runtime.mirror import bind_task_registry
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
        if "test -f" in cmd:
            return CommandResult(stdout=self.file_check_output, stderr="", code=0)
        return CommandResult(stdout="", stderr="", code=0)


class ApiBurnRecordTests(unittest.TestCase):
    """The HTTP burn endpoint must leave a durable firmware_burn record."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.registry = TaskRegistry(Path(self.directory.name) / "tasks.db")
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)
        async def fake_lock_firmware_devices(**_kwargs):
            return ["D1"], None

        async def fake_release_firmware_devices(*_args, **_kwargs):
            return None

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
            lock_firmware_devices=fake_lock_firmware_devices,
            release_firmware_devices=fake_release_firmware_devices,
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


if __name__ == "__main__":
    unittest.main()
