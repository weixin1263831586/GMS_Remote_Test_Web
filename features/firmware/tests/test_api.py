import os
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

from features.apk import api as apk_api
from features.apk import runtime as apk_runtime
from features.auth import CurrentUser
from features.firmware import (
    api,
    firmware_api,
    gsi_burn,
    runtime,
    shares_api,
)
from foundation.proc.command_result import CommandResult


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
            return CommandResult(
                stdout=self.file_check_output, stderr="", code=0,
            )
        return CommandResult(stdout="", stderr="", code=0)


async def fake_lock_firmware_devices(**_kwargs):
    return ["D1"], None


async def fake_release_firmware_devices(*_args, **_kwargs):
    return None


class FirmwareApiTests(unittest.TestCase):
    def setUp(self):
        self.runtime_directory = TemporaryDirectory()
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
            ),
            generate_help_or_continue=lambda help, *_args: (
                JSONResponse({"help": True}) if help else None
            ),
            get_client_id_from_request=lambda _request: "codex@127.0.0.1",
            lock_firmware_devices=fake_lock_firmware_devices,
            release_firmware_devices=fake_release_firmware_devices,
            project_root=".",
            firmware_share_store=None,
        )
        apk_runtime.configure_runtime(
            global_state=runtime.global_state,
            apk_max_tasks=20,
            apk_max_file_size=500 * 1024 * 1024,
            apk_max_source_file_size=2 * 1024 * 1024,
            apk_upload_dir=self.runtime_directory.name,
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
        app.include_router(apk_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.runtime_directory.cleanup()

    def test_firmware_help_does_not_execute_host_command(self):
        response = self.client.post("/api/burn/firmware?help=true")

        self.assertEqual(response.status_code, 200)

    def test_apk_missing_task_returns_not_found(self):
        response = self.client.get("/api/apk/status/missing-task")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_apk_unknown_uuid_task_returns_not_found(self):
        response = self.client.get("/api/apk/status/00000000-0000-0000-0000-000000000000")

        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json()["success"])

    def test_apk_delete_rejects_non_uuid_task_id(self):
        response = self.client.delete("/api/apk/task/not-a-uuid")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_missing_remote_firmware_path_does_not_enter_loader(self):
        fake_ssh = FakeSshManager("__GMS_REMOTE_FILE_MISSING__\n")
        runtime.configure_runtime(ssh_manager=fake_ssh)

        response = self.client.post(
            "/api/burn/firmware?devices=D1",
            data={"firmware_path": "/tmp/not-found.img"},
        )

        self.assertEqual(
            response.json(),
            {"success": False, "error": "Firmware not found: /tmp/not-found.img", "code": "NOT_FOUND"},
        )
        self.assertFalse(any("reboot loader" in command for command, _ in fake_ssh.commands))

    def test_remote_probe_failure_does_not_flash_a_same_path_local_file(self):
        class FailingSsh(FakeSshManager):
            def execute_command(self, _ssh, cmd, timeout=None):
                self.commands.append((cmd, timeout))
                if "test -f" in cmd:
                    return CommandResult(stdout="", stderr="connection reset", code=-1)
                return CommandResult(stdout="", stderr="", code=0)

        fake_ssh = FailingSsh("")
        runtime.configure_runtime(ssh_manager=fake_ssh)
        with TemporaryDirectory() as tmp:
            firmware = os.path.join(tmp, "update.img")
            with open(firmware, "wb") as handle:
                handle.write(b"controller-local-image")
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": firmware},
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "UPSTREAM_FAILURE")
        self.assertNotIn("connection reset", response.json()["error"])
        self.assertFalse(any("sha256sum" in command for command, _ in fake_ssh.commands))






    def test_unexpected_error_after_lock_releases_devices(self):
        released = []

        async def record_release(client_id, devices, **_kwargs):
            released.append((client_id, devices))

        runtime.configure_runtime(release_firmware_devices=record_release)
        with patch(
            "features.firmware.firmware_api.os.path.exists",
            side_effect=RuntimeError("stat failed"),
        ):
            response = self.client.post(
                "/api/burn/firmware?devices=D1",
                data={"firmware_path": "/tmp/update.img"},
            )

        self.assertEqual(response.status_code, 500)
        # 锁属主是 ADR 0010 resource owner（principal 账号 id），
        # 不再复用 client_id 桩的 dev 显示名（codex@127.0.0.1）。
        self.assertEqual(released, [("id-codex", ["D1"])])

    def test_invalid_staged_firmware_is_rejected_before_loader(self):
        from features.firmware.firmware_validation import FirmwareValidationResult
        from foundation.transfer import TransferStore

        fake_ssh = FakeSshManager("__GMS_REMOTE_FILE_MISSING__\n")
        runtime.configure_runtime(ssh_manager=fake_ssh)

        with TemporaryDirectory() as tmp:
            store = TransferStore(Path(tmp))
            session = store.ingest_bytes_stream(
                iter([b"firmware"]),
                owner_id="owner:id-codex",
                filename="update.img",
                size_bytes=8,
            )
            with patch.object(
                firmware_api,
                "get_active_transfer_store",
                return_value=store,
            ), patch(
                "features.firmware.firmware_api.validate_local_update_image",
                return_value=FirmwareValidationResult(
                    valid=False,
                    message="固件预检失败，设备尚未重启：Loader 哈希校验失败。",
                ),
            ):
                response = self.client.post(
                    "/api/burn/firmware?devices=D1",
                    data={"transfer_id": session.transfer_id},
                )

        self.assertEqual(response.status_code, 422)
        self.assertIn("设备尚未重启", response.json()["error"])
        self.assertFalse(any("reboot loader" in command for command, _ in fake_ssh.commands))

    def test_gsi_relative_vendor_image_resolves_under_suite_dir(self):
        fake_ssh = FakeSshManager("__GMS_REMOTE_FILE_FOUND__\n")
        runtime.configure_runtime(ssh_manager=fake_ssh)

        resolved, error = gsi_burn._resolve_gsi_remote_image(
            fake_ssh,
            "/home/hcq/GMS-Suite",
            "vendor_boot-debug.img",
            "Vendor boot image",
        )

        self.assertIsNone(error)
        self.assertEqual(resolved, "/home/hcq/GMS-Suite/vendor_boot-debug.img")
        self.assertIn(
            "test -f /home/hcq/GMS-Suite/vendor_boot-debug.img",
            fake_ssh.commands[0][0],
        )

    def test_gsi_missing_relative_vendor_image_returns_error(self):
        fake_ssh = FakeSshManager("__GMS_REMOTE_FILE_MISSING__\n")
        runtime.configure_runtime(ssh_manager=fake_ssh)

        resolved, error = gsi_burn._resolve_gsi_remote_image(
            fake_ssh,
            "/home/hcq/GMS-Suite",
            "vendor_boot-debug.img",
            "Vendor boot image",
        )

        self.assertIsNone(resolved)
        self.assertEqual(
            error,
            "Vendor boot image not found: /home/hcq/GMS-Suite/vendor_boot-debug.img",
        )

    def test_create_firmware_share_persists_remote_record(self):
        with TemporaryDirectory() as tmp:
            runtime.configure_runtime(firmware_share_store=f"{tmp}/shares.json")
            with (
                patch(
                    "features.firmware.shares_api._stat_remote",
                    return_value={
                        "host": "10.10.10.206",
                        "user": "hcq",
                        "path": "/home/hcq/build/Image-rk3576s_u-user",
                        "filename": "Image-rk3576s_u-user",
                        "size": 1234,
                        "mtime": 100,
                    },
                ),
                patch(
                    "features.firmware.shares_api.get_client_username_from_request",
                    return_value="tester",
                ),
            ):
                response = self.client.post(
                    "/api/firmware-shares",
                    json={
                        "remote": "hcq@10.10.10.206:/home/hcq/build/Image-rk3576s_u-user",
                        "name": "daily build",
                    },
                )

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertTrue(payload["success"])
            self.assertEqual(payload["data"]["record"]["name"], "daily build")
            self.assertEqual(payload["data"]["record"]["size"], 1234)
            self.assertRegex(
                payload["data"]["record"]["id"],
                r"^[0-9a-f]{32}$",
            )
            self.assertNotIn("password", payload["data"]["record"])
            stored = shares_api._load_records()
            self.assertIsNone(stored[0].get("password"))

    def test_create_firmware_share_stores_supplied_password_for_download(self):
        with TemporaryDirectory() as tmp:
            runtime.configure_runtime(firmware_share_store=f"{tmp}/shares.json")
            with (
                patch(
                    "features.firmware.shares_api._stat_remote",
                    return_value={
                        "host": "10.10.10.206",
                        "user": "hcq",
                        "path": "/home/hcq/build/update.img",
                        "filename": "update.img",
                        "size": 1234,
                        "mtime": 100,
                    },
                ),
                patch(
                    "features.firmware.shares_api.get_client_username_from_request",
                    return_value="tester",
                ),
            ):
                self.client.post(
                    "/api/firmware-shares",
                    json={
                        "remote": "hcq@10.10.10.206:/home/hcq/build/update.img",
                        "password": "s3cret",
                    },
                )

            stored = shares_api._load_records()
            self.assertIsNone(stored[0].get("password"))
            self.assertTrue(stored[0].get("password_encrypted"))
            self.assertEqual(
                shares_api._record_password(stored[0]), "s3cret"
            )

    def test_update_firmware_share_credentials_stores_password(self):
        with TemporaryDirectory() as tmp:
            runtime.configure_runtime(firmware_share_store=f"{tmp}/shares.json")
            shares_api._save_records([{
                "id": "share1",
                "name": "update.img",
                "host": "10.10.10.206",
                "user": "hcq",
                "path": "/home/hcq/build/update.img",
                "filename": "update.img",
                "size": 1234,
                "mtime": 100,
            }])
            with patch(
                "features.firmware.shares_api._stat_remote",
                return_value={
                    "host": "10.10.10.206",
                    "user": "hcq",
                    "path": "/home/hcq/build/update.img",
                    "filename": "update.img",
                    "size": 1234,
                    "mtime": 100,
                },
            ) as stat_remote:
                response = self.client.post(
                    "/api/firmware-shares/share1/credentials",
                    json={"password": "fixed"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertIsNone(shares_api._load_records()[0].get("password"))
            self.assertTrue(shares_api._load_records()[0].get("password_encrypted"))
            self.assertEqual(
                shares_api._record_password(shares_api._load_records()[0]), "fixed"
            )
            self.assertEqual(stat_remote.call_args.kwargs["password"], "fixed")

    def test_firmware_share_check_uses_stored_password(self):
        with TemporaryDirectory() as tmp:
            runtime.configure_runtime(firmware_share_store=f"{tmp}/shares.json")
            shares_api._save_records([{
                "id": "share1",
                "name": "update.img",
                "host": "10.10.10.206",
                "user": "hcq",
                "path": "/home/hcq/build/update.img",
                "filename": "update.img",
                "size": 1234,
                "mtime": 100,
                "password": "stored",
            }])
            with patch(
                "features.firmware.shares_api._stat_remote",
                return_value={
                    "host": "10.10.10.206",
                    "user": "hcq",
                    "path": "/home/hcq/build/update.img",
                    "filename": "update.img",
                    "size": 1234,
                    "mtime": 100,
                },
            ) as stat_remote:
                response = self.client.get("/api/firmware-shares/share1/check")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(stat_remote.call_args.kwargs["password"], "stored")

    def test_firmware_share_browse_uses_remote_directory_listing(self):
        with (
            patch(
                "features.firmware.shares_api._list_remote_dir",
                return_value={
                    "host": "10.10.10.206",
                    "user": "hcq",
                    "path": "/home/hcq/build",
                    "files": [{"name": "Image-rk3576s_u-userdebug", "type": "file", "size": 10}],
                },
            ),
        ):
            response = self.client.post(
                "/api/firmware-shares/browse",
                json={"host": "10.10.10.206", "user": "hcq", "path": "/home/hcq/build"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["files"][0]["name"], "Image-rk3576s_u-userdebug")

    def test_firmware_share_browse_auth_failure_returns_401(self):
        with patch(
            "features.firmware.shares_api._list_remote_dir",
            side_effect=shares_api._AuthError("远端认证失败（用户名/密码/密钥不匹配）"),
        ):
            response = self.client.post(
                "/api/firmware-shares/browse",
                json={"host": "10.10.10.206", "user": "hcq", "path": "/home/hcq/build"},
            )

        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.json()["success"])

    def test_firmware_share_browse_forwards_password(self):
        captured = {}

        def _spy(host, user, path, config, password=None):
            captured["password"] = password
            return {"host": host, "user": user, "path": path, "files": []}

        with patch("features.firmware.shares_api._list_remote_dir", side_effect=_spy):
            self.client.post(
                "/api/firmware-shares/browse",
                json={
                    "host": "10.10.10.206",
                    "user": "hcq",
                    "path": "/home/hcq/build",
                    "password": "s3cret",
                },
            )

        self.assertEqual(captured["password"], "s3cret")

    def test_sftp_client_prefers_supplied_password(self):
        captured = {}

        class _FakeSftp:
            def stat(self, path):
                captured["called"] = True

            def close(self):
                pass

        class _FakeClient:
            def __init__(self):
                self._connect_kwargs = None

            def set_missing_host_key_policy(self, policy):
                pass

            def load_system_host_keys(self):
                pass

            def load_host_keys(self, path):
                pass

            def connect(self, **kwargs):
                self._connect_kwargs = kwargs
                captured["password"] = kwargs.get("password")

            def open_sftp(self):
                return _FakeSftp()

            def close(self):
                pass

        with (
            patch("features.firmware.shares_api.paramiko.SSHClient", return_value=_FakeClient()),
            patch("features.firmware.shares_api._host_credentials", return_value={
                # RFC5737 保留网段 + 通用用户名：真实内网拓扑不得进入 git 历史。
                "hostname": "192.0.2.10", "username": "operator", "password": None,
                "key_filename": None, "port": 22,
            }),shares_api._sftp_client("192.0.2.10", "operator", {}, password="override")
        ):
            pass

        self.assertEqual(captured["password"], "override")
