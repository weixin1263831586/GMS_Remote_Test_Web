import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import app
from features.auth import CurrentUser
from features.devices.configuration import config_explorer
from features.devices.configuration import config_explorer_api as api
from foundation.config import APK_MAX_FILE_SIZE
from foundation.proc.command_result import CommandResult
from tests.contract.snapshot_tools import read_shell_bundle


class ConfigExplorerTests(unittest.TestCase):
    def test_installed_package_detail_keeps_user_permission_boundaries(self):
        output = """Packages:
  Package [com.example.app] (123):
    codePath=/data/app/example
    versionCode=42 minSdk=23 targetSdk=35
    versionName=2.4
    requested permissions:
      android.permission.CAMERA
      android.permission.INTERNET
    install permissions:
      android.permission.INTERNET: granted=true
    User 0: installed=true
      runtime permissions:
        android.permission.CAMERA: granted=true, flags=[ USER_SET ]
    User 10: installed=false
      runtime permissions:
        android.permission.CAMERA: granted=false
Hidden system packages:
  Package [com.example.app] (321):
    versionCode=1
"""
        completed = CommandResult(code=0, stdout=output, stderr='')
        with patch.object(config_explorer, '_adb_argv', return_value=completed) as adb:
            result = config_explorer.installed_package_detail('SERIAL', 'com.example.app')
        self.assertEqual(result['version_code'], 42)
        self.assertEqual(result['version_name'], '2.4')
        self.assertEqual(result['install_permissions'], {'android.permission.INTERNET': True})
        self.assertEqual(result['users']['0']['runtime_permissions'], {'android.permission.CAMERA': True})
        self.assertEqual(result['users']['10']['runtime_permissions'], {'android.permission.CAMERA': False})
        self.assertFalse(result['users']['10']['installed'])
        self.assertEqual(adb.call_args.args[:3], ('SERIAL', 'shell', 'dumpsys'))

    def test_installed_package_detail_rejects_nonexact_or_unsafe_package(self):
        completed = CommandResult(
            code=0, stdout='Packages:\n  Package [com.example.other] (123):\n    versionCode=1\n', stderr=''
        )
        with patch.object(config_explorer, '_adb_argv', return_value=completed) as adb:
            with self.assertRaises(ValueError):
                config_explorer.installed_package_detail('SERIAL', 'com.example;id')
            adb.assert_not_called()
            with self.assertRaises(LookupError):
                config_explorer.installed_package_detail('SERIAL', 'com.example')

    def test_aapt2_path_accepts_separate_build_tools_config(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "aapt2"
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)
            with patch.dict(
                "os.environ", {"GMS_AAPT2_PATH": str(binary)}, clear=False
            ):
                self.assertEqual(config_explorer._aapt2_path(), str(binary))

    def test_resource_parse_cache_returns_independent_entries(self):
        output = """
resource 0x01040000 bool/config_example
  () true
"""
        completed = CommandResult(code=0, stdout=output, stderr="")
        config_explorer._parse_apk_resource_records.cache_clear()
        with patch.object(
            config_explorer, "_aapt2_path", return_value="aapt2"
        ), patch.object(
            config_explorer, "run_checked_command", return_value=completed
        ) as run:
            first = config_explorer.parse_apk_resources("/tmp/content-key.apk")
            first[0].default_value = "mutated"
            second = config_explorer.parse_apk_resources("/tmp/content-key.apk")

        self.assertEqual(run.call_count, 1)
        self.assertEqual(second[0].default_value, "true")
        config_explorer._parse_apk_resource_records.cache_clear()

    def test_apk_cache_is_scoped_to_device_build_and_remote_file(self):
        pulls = []

        def run_command(command, timeout):
            if command[-3:] == ["shell", "getprop", "ro.build.fingerprint"]:
                fingerprint = "build-a" if "device-a" in command else "build-b"
                return CommandResult(stdout=fingerprint, stderr="", code=0)
            if command[3:5] == ["shell", "stat"]:
                return CommandResult(stdout="4096:1700000000", stderr="", code=0)
            if "pull" in command:
                destination = command[-1]
                Path(destination).write_bytes(b"apk")
                pulls.append(command)
                return CommandResult(stdout="pulled", stderr="", code=0)
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            config_explorer, "_APK_CACHE_DIR", directory
        ), patch.object(config_explorer, "_adb_path", return_value="adb"), patch.object(
            config_explorer, "run_local_command", side_effect=run_command
        ):
            first = config_explorer._pull_apk(
                "device-a", "/system/framework/framework-res.apk", "android"
            )
            second = config_explorer._pull_apk(
                "device-b", "/system/framework/framework-res.apk", "android"
            )
            repeated = config_explorer._pull_apk(
                "device-a", "/system/framework/framework-res.apk", "android"
            )

        self.assertNotEqual(first, second)
        self.assertEqual(first, repeated)
        self.assertEqual(len(pulls), 2)

    def test_failed_apk_pull_does_not_publish_partial_cache_file(self):
        attempts = 0

        def run_command(command, timeout):
            nonlocal attempts
            if command[-3:] == ["shell", "getprop", "ro.build.fingerprint"]:
                return CommandResult(stdout="build-a", stderr="", code=0)
            if command[3:5] == ["shell", "stat"]:
                return CommandResult(stdout="4096:1700000000", stderr="", code=0)
            if "pull" in command:
                attempts += 1
                destination = command[-1]
                Path(destination).write_bytes(
                    b"partial" if attempts == 1 else b"complete-apk"
                )
                return (
                    CommandResult(stdout="", stderr="transfer interrupted", code=1)
                    if attempts == 1 else CommandResult(stdout="pulled", stderr="", code=0)
                )
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            config_explorer, "_APK_CACHE_DIR", directory
        ), patch.object(config_explorer, "_adb_path", return_value="adb"), patch.object(
            config_explorer, "run_local_command", side_effect=run_command
        ):
            with self.assertRaisesRegex(RuntimeError, "transfer interrupted"):
                config_explorer._pull_apk(
                    "device-a", "/system/framework/framework-res.apk", "android"
                )
            self.assertEqual(list(Path(directory).iterdir()), [])
            cached = config_explorer._pull_apk(
                "device-a", "/system/framework/framework-res.apk", "android"
            )
            self.assertEqual(Path(cached).read_bytes(), b"complete-apk")
            self.assertEqual(attempts, 2)

    def test_enabled_overlays_are_grouped_by_target_package(self):
        overlay_output = """
com.android.networkstack
[x] com.rockchip.overlay.networkstack.aosp

android
[x] com.rockchip.overlay.framework.res.common
[ ] com.android.internal.systemui.navbar.threebutton

com.android.phone
[x] com.android.phone.auto_generated_characteristics_rro
"""

        with patch.object(config_explorer, "_adb_path", return_value="adb"), patch.object(
            config_explorer, "run_local_command",
            return_value=CommandResult(stdout=overlay_output, stderr="", code=0),
        ):
            grouped = config_explorer._enabled_overlays_by_target(None)

        self.assertEqual(
            grouped,
            {
                "com.android.networkstack": ["com.rockchip.overlay.networkstack.aosp"],
                "android": ["com.rockchip.overlay.framework.res.common"],
                "com.android.phone": ["com.android.phone.auto_generated_characteristics_rro"],
            },
        )

    def test_pull_keeps_paths_and_serial_as_literal_argv_elements(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = str(Path(directory) / 'download folder' / 'target.apk')
            remote = "/sdcard/file name';&literal.apk"

            def pull(argv, timeout):
                Path(argv[-1]).write_bytes(b'complete-apk')
                return CommandResult(stdout='pulled', stderr='', code=0)

            with patch.object(config_explorer, '_adb_path', return_value='/opt/android sdk/adb'), patch.object(
                config_explorer, 'run_local_command', side_effect=pull,
            ) as run:
                config_explorer.pull_device_file('serial with spaces', remote, destination, timeout=10)

            run.assert_called_once_with([
                '/opt/android sdk/adb', '-s', 'serial with spaces', 'pull', remote, destination,
            ], timeout=10)

    def test_file_size_preserves_device_shell_quoting(self):
        remote = "/sdcard/file name';literal.apk"
        with patch.object(config_explorer, '_adb_path', return_value='adb'), patch.object(
            config_explorer, 'run_local_command', return_value=CommandResult(stdout='123', stderr='', code=0),
        ) as run:
            self.assertEqual(config_explorer.device_file_size('serial', remote), 123)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:7], ['adb', '-s', 'serial', 'shell', 'stat', '-c', '%s'])
        self.assertEqual(argv[-1], "'/sdcard/file name'\\'';literal.apk'")


class DecompileBoundaryTests(unittest.TestCase):
    def setUp(self):
        upload = tempfile.TemporaryDirectory()
        self.addCleanup(upload.cleanup)
        self.upload_dir = Path(upload.name)
        dependencies = patch.multiple(
            api,
            APK_UPLOAD_DIR=upload.name,
            _generate_help_or_continue=lambda *_args: None,
            _create_apk_task_fn=lambda *_args: None,
            _normalize_apk_filename_fn=lambda name: name,
            _safe_join_fn=os.path.join,
            _cleanup_files_fn=lambda files: [Path(path).unlink(missing_ok=True) for path in files],
        )
        dependencies.start()
        self.addCleanup(dependencies.stop)
        self.app = FastAPI()

        @self.app.middleware("http")
        async def authenticate(request, call_next):
            request.state.current_user = CurrentUser(id="tester", username="tester", role="user")
            request.state.auth_method = "session"
            return await call_next(request)

        self.app.include_router(api.router)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        locks = patch.object(api, "device_lock_manager")
        locks_mock = locks.start()
        locks_mock.get_lock_status.return_value = None
        self.addCleanup(locks.stop)

    def test_package_detail_uses_device_read_boundary(self):
        endpoint = '/api/config-explorer/packages-with-path'
        with patch.object(api, 'installed_package_detail', return_value={'package': 'com.example'}) as detail:
            response = self.client.get(endpoint, params={'device_id': 'SERIAL', 'package': 'com.example'})
            self.assertEqual(response.status_code, 200, response.text)
            detail.assert_called_once_with('SERIAL', 'com.example')
            detail.reset_mock()
            api.device_lock_manager.get_lock_status.return_value = {'client_id': 'another-owner'}
            response = self.client.get(endpoint, params={'device_id': 'SERIAL', 'package': 'com.example'})
            self.assertEqual(response.status_code, 409, response.text)
            detail.assert_not_called()

    def post(self, path):
        return self.client.post(
            "/api/config-explorer/decompile",
            json={"device_id": "SERIAL", "path": path},
        )

    def test_rejects_files_without_apk_or_jar_suffix(self):
        with patch.object(api, "device_file_size") as size, patch.object(api, "pull_device_file") as pull:
            response = self.post("/data/local/tmp/payload.bin")
        self.assertEqual(response.status_code, 400)
        self.assertIn("apk", response.json()["error"])
        size.assert_not_called()
        pull.assert_not_called()

    def test_rejects_oversized_file_before_any_bytes_move(self):
        with patch.object(api, "device_file_size", return_value=APK_MAX_FILE_SIZE + 1) as size, \
                patch.object(api, "pull_device_file") as pull:
            response = self.post("/data/app/~~abc/base.apk")
        self.assertEqual(response.status_code, 400)
        self.assertIn("文件过大", response.json()["error"])
        size.assert_called_once()
        pull.assert_not_called()
        self.assertEqual(list(self.upload_dir.iterdir()), [])

    def test_reports_unreadable_device_size_as_client_error(self):
        with patch.object(api, "device_file_size", side_effect=RuntimeError("stat failed")), \
                patch.object(api, "pull_device_file") as pull:
            response = self.post("/data/app/~~abc/base.apk")
        self.assertEqual(response.status_code, 400)
        pull.assert_not_called()
        self.assertEqual(list(self.upload_dir.iterdir()), [])

    def test_in_range_file_is_pulled_and_registered(self):
        with patch.object(api, "device_file_size", return_value=4096), \
                patch.object(api, "pull_device_file",
                             side_effect=lambda _device, _remote, local: Path(local).write_bytes(b"x" * 4096)) as pull, \
                patch.object(api, "_create_apk_task_fn") as task:
            response = self.post("/data/app/~~abc/base.apk")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["size"], 4096)
        pull.assert_called_once()
        task.assert_called_once()
        self.assertEqual(task.call_args.args[-1], "tester")

    def test_incomplete_transfer_removes_staging_directory(self):
        def incomplete_pull(_device, _remote, local):
            Path(local).write_bytes(b"partial")
            raise RuntimeError("transfer failed")

        with patch.object(api, "device_file_size", return_value=4096), \
                patch.object(api, "pull_device_file", side_effect=incomplete_pull):
            response = self.post("/data/app/~~abc/base.apk")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(list(self.upload_dir.iterdir()), [])


class DeviceConfigExplorerMigrationTests(unittest.TestCase):
    def test_config_explorer_routes_are_registered(self):
        from foundation.web.routing_introspection import flatten_app_routes

        paths = {route.path for route in flatten_app_routes(app)}

        self.assertIn("/api/config-explorer", paths)
        self.assertIn("/api/config-explorer/packages-with-path", paths)
        self.assertIn("/api/config-explorer/features", paths)
        self.assertIn("/api/config-explorer/props", paths)
        self.assertIn("/api/config-explorer/decompile", paths)

    def test_device_management_ui_exposes_device_info_modal(self):
        shell = read_shell_bundle()
        navigation = Path("web/static/js/navigation.js").read_text(encoding="utf-8")
        combined = shell + "\n" + navigation

        self.assertIn('id="device-config-modal"', shell)
        self.assertIn('const actionDeviceId = String(device.device_id || serialNo)', combined)
        self.assertIn('const serialAttr = escapeIconAttr(actionDeviceId)', combined)
        self.assertIn('data-serial="${serialAttr}"', combined)
        self.assertIn(
            'data-click="openDeviceConfigExplorer"', combined
        )
        self.assertIn('data-r0="dataset.serial"', combined)
        presentation = Path("web/static/js/shell/device-presentation.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("const {escape: text, icon, badge} = GmsUi", presentation)
        for field in ("serial_no", "source_host", "model", "soc_model",
                      "android_version", "locked_by"):
            self.assertIn(f"device.{field}", presentation)
        self.assertIn("${text(serial)}", presentation)
        self.assertIn("${text(hostLabel(device))}", presentation)
        self.assertIn("function openDeviceConfigExplorer", combined)
        self.assertIn("/api/config-explorer/packages-with-path", combined)
        self.assertIn("/api/config-explorer/decompile", combined)


if __name__ == "__main__":
    unittest.main()
