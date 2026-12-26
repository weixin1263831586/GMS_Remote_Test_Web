import asyncio
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import paramiko

from foundation.proc.command_result import CommandResult
from foundation.web.error_model import ApiError
from tests.support.cluster_doubles import service_double


class WorkerDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.credential = Path(self.temporary_directory.name) / "gts.json"
        self.credential.write_text(
            json.dumps({
                "type": "service_account",
                "client_email": "worker@example.invalid",
                "private_key": (
                    "-----BEGIN PRIVATE KEY-----\nplaceholder\n"
                    "-----END PRIVATE KEY-----\n"
                ),
            }),
            encoding="utf-8",
        )
        self.credential.chmod(0o600)
        self.environment = patch.dict(
            "os.environ",
            {"GMS_GTS_CREDENTIAL_FILE": str(self.credential)},
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temporary_directory.cleanup()

    @staticmethod
    def _body():
        return {
            "worker_id": "worker-1",
            "ssh_host": "user@192.0.2.10",
            "password": "secret",
            "token": "worker-token",
            "controller_url": "https://controller.example",
            "suite_root": "~/GMS-Suite",
        }

    def test_requires_heartbeat_newer_than_completed_installation(self):
        from features.cluster.deployment.api import deploy_worker

        repository = SimpleNamespace(
            get_worker=MagicMock(
                side_effect=[
                    {"last_heartbeat_at": "2026-01-01T00:00:00Z"},
                    {"last_heartbeat_at": "2026-01-01T00:00:02Z"},
                ]
            )
        )
        cluster = service_double(
            repository=repository,
            config=SimpleNamespace(worker_registration_timeout_seconds=2),
        )
        sleep = AsyncMock()
        with patch(
            "features.cluster.deployment.api.asyncio.to_thread",
            new=AsyncMock(return_value={"success": True, "worker_id": "worker-1"}),
        ), patch(
            "features.cluster.deployment.api.asyncio.sleep", new=sleep
        ), patch(
            "features.cluster.deployment.api.service", return_value=cluster
        ), patch(
            "features.cluster.deployment.api.utc_now",
            return_value="2026-01-01T00:00:01Z",
        ):
            result = asyncio.run(deploy_worker(self._body()))

        self.assertTrue(result["registered"])
        self.assertEqual(result["last_heartbeat_at"], "2026-01-01T00:00:02Z")
        sleep.assert_awaited_once_with(1)

    def test_stale_worker_row_does_not_report_deployment_success(self):
        from features.cluster.deployment.api import deploy_worker

        cluster = service_double(
            repository=SimpleNamespace(
                get_worker=lambda _worker_id: {
                    "last_heartbeat_at": "2026-01-01T00:00:00Z"
                }
            ),
            config=SimpleNamespace(worker_registration_timeout_seconds=2),
        )
        with patch(
            "features.cluster.deployment.api.asyncio.to_thread",
            new=AsyncMock(return_value={"success": True, "worker_id": "worker-1"}),
        ), patch(
            "features.cluster.deployment.api.asyncio.sleep", new=AsyncMock()
        ), patch(
            "features.cluster.deployment.api.service", return_value=cluster
        ), patch(
            "features.cluster.deployment.api.utc_now",
            return_value="2026-01-01T00:00:01Z",
        ), self.assertRaises(ApiError) as raised:
            asyncio.run(deploy_worker(self._body()))

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.code, "UPSTREAM_FAILURE")
        self.assertIn("未产生新心跳", raised.exception.message)

    def test_reports_authentication_failure_with_target(self):
        from features.cluster.deployment.api import deploy_worker

        with patch(
            "features.system.ssh_manager.create_connection",
            side_effect=paramiko.AuthenticationException(),
        ), self.assertRaises(ApiError) as raised:
            asyncio.run(deploy_worker(self._body()))

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.code, "UPSTREAM_FAILURE")
        self.assertIn(
            "SSH authentication failed for user@192.0.2.10",
            raised.exception.message,
        )

    def test_installer_expands_quoted_home_relative_suite_root(self):
        script = (
            Path(__file__).resolve().parents[3]
            / "scripts/deployment/worker/install_cluster_worker.sh"
        )
        source = script.read_text(encoding="utf-8")
        start = source.index('case "${SUITE_ROOT}" in')
        normalization = source[start : source.index("esac", start) + 4]

        completed = subprocess.run(
            [
                "bash",
                "-c",
                'set -euo pipefail; HOME=/home/worker; SUITE_ROOT="$1"; '
                + normalization
                + '; printf "%s" "${SUITE_ROOT}"',
                "installer-test",
                "~/GMS-Suite",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        self.assertEqual(completed.stdout, "/home/worker/GMS-Suite")

    def test_bundled_adbproxy_package_is_valid(self):
        from features.cluster.deployment.api import _validated_adbproxy_package

        project_root = Path(__file__).resolve().parents[3]
        package, checksum = _validated_adbproxy_package(project_root)

        self.assertTrue(package.is_file())
        self.assertTrue(checksum.is_file())
        self.assertEqual(
            package.name,
            "adbproxy-rs-linux-x86_64-musl.tar.gz",
        )
        with tarfile.open(package, "r:gz") as archive:
            build_info_file = archive.extractfile("./BUILDINFO")
            self.assertIsNotNone(build_info_file)
            build_info = build_info_file.read().decode("utf-8")
        self.assertIn("version=0.4.5", build_info)
        self.assertIn(
            "source_commit=f2beb4ff1bece8ab8f5d63c04dbfd6bf90aae8ee",
            build_info,
        )

    def test_rejects_tampered_adbproxy_package(self):
        from features.cluster.deployment.api import _validated_adbproxy_package

        with tempfile.TemporaryDirectory() as directory:
            project_root = Path(directory)
            dist = project_root / "tools/adbproxy-rs/dist"
            dist.mkdir(parents=True)
            package = dist / "adbproxy-rs-linux-x86_64-musl.tar.gz"
            package.write_bytes(b"tampered")
            package.with_name(f"{package.name}.sha256").write_text(
                f"{'0' * 64}  {package.name}\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                _validated_adbproxy_package(project_root)

    def test_worker_bundle_contains_adbproxy_installer_package(self):
        from features.cluster.deployment.api import _add_adbproxy_package

        project_root = Path(__file__).resolve().parents[3]
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
            with tarfile.open(archive.name, "w:gz") as bundle:
                bundle.add(
                    project_root / "scripts/native/install_adbproxy_rs.sh",
                    arcname="scripts/native/install_adbproxy_rs.sh",
                )
                _add_adbproxy_package(bundle, project_root)
            with tarfile.open(archive.name, "r:gz") as bundle:
                names = set(bundle.getnames())

        self.assertIn("scripts/native/install_adbproxy_rs.sh", names)
        self.assertIn(
            "tools/adbproxy-rs/dist/"
            "adbproxy-rs-linux-x86_64-musl.tar.gz",
            names,
        )
        self.assertIn(
            "tools/adbproxy-rs/dist/"
            "adbproxy-rs-linux-x86_64-musl.tar.gz.sha256",
            names,
        )

    def test_worker_bundle_contains_all_python_runtime_packages(self):
        from features.cluster.deployment.api import add_worker_python_runtime

        project_root = Path(__file__).resolve().parents[3]
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
            with tarfile.open(archive.name, "w:gz") as bundle:
                add_worker_python_runtime(bundle, project_root)
            with tarfile.open(archive.name, "r:gz") as bundle:
                names = set(bundle.getnames())

        self.assertIn("worker/app.py", names)
        self.assertIn("foundation/__init__.py", names)
        self.assertIn("foundation/net/networking.py", names)
        self.assertIn("foundation/net/transport_contract.py", names)
        self.assertIn("foundation/devices/fastboot_workflow.py", names)
        self.assertNotIn("worker/fastboot_workflow.py", names)

        installer = (
            project_root / "scripts/deployment/worker/install_cluster_worker.sh"
        ).read_text(encoding="utf-8")
        self.assertIn(
            '"${PROJECT_ROOT}/foundation/" "${INSTALL_ROOT}/foundation/"',
            installer,
        )

    def test_worker_bundle_contains_valid_native_runtime(self):
        from features.cluster.deployment.api import add_worker_runtime

        project_root = Path(__file__).resolve().parents[3]
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
            with tarfile.open(archive.name, "w:gz") as bundle:
                add_worker_runtime(bundle, project_root)
            with tarfile.open(archive.name, "r:gz") as bundle:
                names = set(bundle.getnames())

        self.assertIn("scripts/native/install_gms_worker_native.sh", names)
        self.assertIn("worker/app.py", names)
        self.assertIn("foundation/media/native_tools.py", names)
        for name in (
            "SHA256SUMS",
            "gms-process-inventory",
            "gms-usbip-control",
        ):
            self.assertIn(f"tools/gms-worker-native/dist/x86_64/{name}", names)

    def test_compiled_worker_bundle_has_only_native_members(self):
        from features.cluster.deployment.api import add_worker_runtime
        from foundation.media.native_tools import write_compiled_worker_manifest

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "gms-runtime"
            binary.write_bytes(b"native executable")
            binary.chmod(0o755)
            (root / "libworker.so").write_bytes(b"native library")
            write_compiled_worker_manifest(root)
            (root / "configs").mkdir()
            (root / "configs" / "private.json").write_text("private")
            with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
                with (
                    tarfile.open(archive.name, "w:gz") as bundle,
                    patch("features.cluster.deployment.api.add_worker_native_runtime"),
                ):
                    add_worker_runtime(bundle, root)
                with tarfile.open(archive.name, "r:gz") as bundle:
                    self.assertEqual(
                        set(bundle.getnames()),
                        {"compiled-runtime/gms-runtime", "compiled-runtime/libworker.so"},
                    )

    def test_worker_native_bundle_rejects_a_tampered_binary(self):
        from features.cluster.deployment.api import add_worker_native_runtime

        with tempfile.TemporaryDirectory() as directory:
            project_root = Path(directory)
            scripts = project_root / "scripts/native"
            scripts.mkdir(parents=True)
            installer = scripts / "install_gms_worker_native.sh"
            installer.write_text(
                "#!/bin/bash\n",
                encoding="utf-8",
            )
            installer.chmod(0o755)
            dist = project_root / "tools/gms-worker-native/dist/x86_64"
            dist.mkdir(parents=True)
            for name in ("gms-process-inventory", "gms-usbip-control"):
                binary = dist / name
                binary.write_bytes(b"tampered")
                binary.chmod(0o755)
            (dist / "SHA256SUMS").write_text(
                f"{'0' * 64}  gms-process-inventory\n"
                f"{'0' * 64}  gms-usbip-control\n",
                encoding="utf-8",
            )
            with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive, \
                    tarfile.open(archive.name, "w:gz") as bundle, \
                    self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                add_worker_native_runtime(bundle, project_root)

    def test_adbproxy_installer_uses_the_offline_package(self):
        project_root = Path(__file__).resolve().parents[3]
        installer = project_root / "scripts/native/install_adbproxy_rs.sh"
        installer_source = installer.read_text(encoding="utf-8")
        self.assertNotIn("curl ", installer_source)
        self.assertNotIn("github.com", installer_source)
        with tempfile.TemporaryDirectory() as directory:
            install_dir = Path(directory) / "bin"
            environment = dict(os.environ)
            environment["GMS_ADB_PROXY_INSTALL_DIR"] = str(install_dir)
            environment.pop("GMS_ADB_PROXY_ARCHIVE_FILE", None)
            environment.pop("GMS_ADB_PROXY_ARCHIVE_SHA256", None)
            completed = subprocess.run(
                [str(installer)],
                cwd=project_root,
                env=environment,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )

            self.assertIn("0.4.5", completed.stdout)
            for binary_name in ("adb-proxy", "adb-hub", "adb-hubd"):
                self.assertTrue((install_dir / binary_name).is_file())

    def test_manual_deploy_command_uses_shared_bundle_builder(self):
        # 2026-09-30 域拆分后部署命令文本位于 management chunk；断言面
        # 覆盖 page.html 声明的全部脚本（concat 等价旧单文件）。
        ui_dir = Path(__file__).resolve().parents[1] / "ui"
        page_js = "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted(ui_dir.glob("*.js"))
        )

        from features.cluster.deployment.api import WORKER_DEPLOY_FILES

        self.assertIn("bash scripts/deployment/worker/deploy_worker.sh", page_js)
        self.assertNotIn("rsync -azR", page_js)
        for relative in (
            "scripts/native/install_adbproxy_rs.sh",
            "scripts/deployment/worker/configure_worker_software.sh",
            "scripts/deployment/worker/prepare_gms_host_tools.sh",
            "scripts/deployment/worker/configure_gms_host_tools.py",
            "scripts/deployment/worker/extract_zip_preserve_mode.py",
            "scripts/execution/fastboot_common.sh",
        ):
            self.assertIn(relative, WORKER_DEPLOY_FILES)
        self.assertNotIn("tools/scrcpy-linux-x86_64-v3.3.4.tar.gz", WORKER_DEPLOY_FILES)


    def test_source_only_deployment_waits_for_adb_proxy_capability(self):
        from features.cluster.deployment.api import deploy_adb_proxy_source

        worker_id = "adb-source-192-0-2-10-12345678"
        cluster = service_double(
            repository=SimpleNamespace(
                get_worker=lambda _worker_id: {
                    "last_heartbeat_at": "2026-01-01T00:00:02Z",
                    "capabilities": {
                        "adb_proxy": True,
                        "adb_proxy_source_only": True,
                    },
                }
            ),
            config=SimpleNamespace(worker_registration_timeout_seconds=1),
        )
        with patch(
            "features.cluster.deployment.api._adb_proxy_source_worker_id",
            return_value=worker_id,
        ), patch(
            "features.cluster.deployment.api.asyncio.to_thread",
            new=AsyncMock(return_value={
                "success": True,
                "worker_id": worker_id,
                "ssh_host": "user@192.0.2.10",
            }),
        ), patch(
            "features.cluster.deployment.api.service",
            return_value=cluster,
        ), patch(
            "features.cluster.deployment.api.utc_now",
            return_value="2026-01-01T00:00:01Z",
        ):
            result = asyncio.run(deploy_adb_proxy_source({
                "ssh_host": "user@192.0.2.10",
                "password": "secret",
                "controller_url": "https://controller.example",
            }))

        self.assertTrue(result["registered"])
        self.assertEqual(result["worker_id"], worker_id)

    def test_source_only_install_command_passes_token_by_file(self):
        from features.cluster.deployment.api import (
            _adb_proxy_source_install_command,
        )

        command = _adb_proxy_source_install_command(
            worker_id="adb-source-host",
            controller_url="https://controller.example",
            hostname="192.0.2.10",
            remote_archive="/tmp/source.tar.gz",
            remote_token="/tmp/source.token",
            controller_ca_arg="-",
            require_sudo=True,
        )

        self.assertIn("/tmp/source.token", command)
        self.assertNotIn("worker-secret", command)
        self.assertIn("rm -f /tmp/source.tar.gz /tmp/source.token", command)
        self.assertIn("sudo -S -p '' -v;", command)
        self.assertLess(command.index("set -e"), command.index("sudo -S"))
        self.assertLess(command.index("trap cleanup EXIT"), command.index("sudo -S"))
        self.assertLess(command.index("sudo -S"), command.index("tar -xzf"))

    def test_source_only_installer_is_minimal_and_offline(self):
        script = (
            Path(__file__).resolve().parents[3]
            / "scripts/deployment/worker/install_adb_proxy_source_worker.sh"
        ).read_text(encoding="utf-8")

        self.assertIn("install_adbproxy_rs.sh", script)
        self.assertIn("install_gms_worker_native.sh", script)
        self.assertIn("GMS_PROCESS_INVENTORY_BIN", script)
        self.assertIn('"${PROJECT_ROOT}/foundation"', script)
        self.assertIn('"source_only": True', script)
        self.assertNotIn("GTS_CREDENTIAL", script)
        self.assertNotIn("x11vnc", script)
        self.assertNotIn("curl ", script)


class DeploymentFailureMappingTests(unittest.TestCase):
    def test_connect_timeout_is_504_without_exception_text(self):
        from features.cluster.deployment.api import _ssh_connect_error

        raised = _ssh_connect_error(
            TimeoutError("secret-banner"),
            username="user",
            hostname="192.0.2.10",
            ssh_port=22,
        )

        self.assertEqual(raised.status_code, 504)
        self.assertEqual(raised.code, "DEPENDENCY_TIMEOUT")
        self.assertNotIn("secret-banner", raised.message)
        self.assertIn("192.0.2.10", raised.message)

    def test_connect_refused_is_502_without_exception_text(self):
        from features.cluster.deployment.api import _ssh_connect_error

        raised = _ssh_connect_error(
            ConnectionRefusedError(111, "connection refused"),
            username="user",
            hostname="192.0.2.10",
            ssh_port=22,
        )

        self.assertEqual(raised.status_code, 502)
        self.assertEqual(raised.code, "UPSTREAM_FAILURE")
        self.assertNotIn("connection refused", raised.message.lower())

    def test_installer_timeout_and_failure_hide_output(self):
        from features.cluster.deployment.api import _installer_failure
        from foundation.proc.command_result import CommandResult

        timed_out = _installer_failure(CommandResult(
            stdout="token=sekret", stderr="", code=-1, timed_out=True,
        ))
        failed = _installer_failure(CommandResult(
            stdout="token=sekret", stderr="boom", code=1,
        ))

        self.assertEqual(timed_out.status_code, 504)
        self.assertNotIn("sekret", timed_out.message)
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.message, "installer failed")
        self.assertNotIn("sekret", failed.message)

    def test_archive_path_is_not_predictable(self):
        from features.cluster.deployment.api import _staged_credential_path

        first = _staged_credential_path("gms-worker-setup.tar.gz")
        second = _staged_credential_path("gms-worker-setup.tar.gz")

        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("/tmp/gms-worker-setup.tar.gz-"))
        self.assertNotEqual(first, "/tmp/gms-worker-setup.tar.gz")


class LocalSoftwareReconfigurationTests(unittest.TestCase):
    def setUp(self):
        import features.cluster.deployment.api as deployment

        with deployment._LOCAL_SOFTWARE_LOCK:
            deployment._LOCAL_SOFTWARE_TASKS.clear()
            deployment._LOCAL_SOFTWARE_ACTIVE_TASK = ""

    def test_rejects_option_shaped_local_service_name(self):
        from features.cluster.deployment.api import _local_software_service_name

        with patch.dict("os.environ", {"GMS_SERVICE_NAME": "--bad"}), self.assertRaises(RuntimeError):
            _local_software_service_name()

    def test_starts_the_restricted_local_software_unit(self):
        from features.cluster.deployment.api import _reconfigure_local_software

        loaded = CommandResult(stdout='loaded\n')
        completed = CommandResult(stdout='configured')
        with patch(
            'features.cluster.deployment.api.run_local_command',
            side_effect=[loaded, completed],
        ) as run:
            output = _reconfigure_local_software()

        self.assertEqual(output, "configured")
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[0], "sudo")
        self.assertEqual(command[-2:], ["start", "gms-web-app-local-software.service"])

    def test_runs_local_script_when_unit_is_not_installed(self):
        from features.cluster.deployment.api import _reconfigure_local_software

        missing = CommandResult(code=1, stdout='not-found\n')
        completed = CommandResult(stdout='configured')
        with patch(
            'features.cluster.deployment.api.run_local_command',
            side_effect=[missing, completed],
        ) as run:
            output = _reconfigure_local_software()

        self.assertEqual(output, "configured")
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[0], "/bin/bash")
        self.assertTrue(command[1].endswith("configure_worker_software.sh"))

    def test_reconfigures_software_when_local_worker_is_idle(self):
        from features.cluster.deployment.api import (
            reconfigure_local_worker_software,
        )

        cluster = service_double(
            config=SimpleNamespace(local_worker_id="ats-worker-controller"),
            repository=SimpleNamespace(
                get_worker=MagicMock(return_value={"running_jobs": 0})
            ),
        )
        thread = MagicMock()
        with patch(
            "features.cluster.deployment.api.service", return_value=cluster
        ), patch(
            "features.cluster.deployment.api._local_worker_has_active_tests",
            return_value=False,
        ), patch(
            "features.cluster.deployment.api.threading.Thread",
            return_value=thread,
        ):
            result = asyncio.run(reconfigure_local_worker_software())

        self.assertTrue(result["success"])
        self.assertTrue(result["accepted"])
        self.assertEqual(result["task"]["worker_id"], "ats-worker-controller")
        thread.start.assert_called_once_with()

    def test_rejects_reconfiguration_while_local_test_is_running(self):
        from features.cluster.deployment.api import (
            reconfigure_local_worker_software,
        )

        cluster = service_double(
            config=SimpleNamespace(local_worker_id="ats-worker-controller"),
            repository=SimpleNamespace(
                get_worker=MagicMock(return_value={"running_jobs": 1})
            ),
        )
        with patch(
            "features.cluster.deployment.api.service", return_value=cluster
        ), patch(
            "features.cluster.deployment.api._local_worker_has_active_tests",
            return_value=True,
        ), self.assertRaises(ApiError) as raised:
            asyncio.run(reconfigure_local_worker_software())

        self.assertEqual(raised.exception.status_code, 409)

    def test_reuses_the_active_software_task(self):
        import features.cluster.deployment.api as deployment

        cluster = service_double(
            config=SimpleNamespace(local_worker_id="ats-worker-controller"),
            repository=SimpleNamespace(
                get_worker=MagicMock(return_value={"running_jobs": 0})
            ),
        )
        thread = MagicMock()
        with patch.object(deployment, "service", return_value=cluster), patch.object(
            deployment, "_local_worker_has_active_tests", return_value=False
        ), patch.object(deployment.threading, "Thread", return_value=thread):
            first = asyncio.run(deployment.reconfigure_local_worker_software())
            second = asyncio.run(deployment.reconfigure_local_worker_software())

        self.assertEqual(second["task"]["id"], first["task"]["id"])
        self.assertTrue(second["already_running"])
        thread.start.assert_called_once_with()


class GtsCredentialResolutionTests(unittest.TestCase):
    """GTS credentials must be supplied via GMS_GTS_CREDENTIAL_FILE; the
    repository tree never ships a fallback credential."""

    def _write_service_account(self, path: Path) -> None:
        path.write_text(
            json.dumps({
                "type": "service_account",
                "client_email": "worker@example.invalid",
                "private_key": (
                    "-----BEGIN PRIVATE KEY-----\nplaceholder\n"
                    "-----END PRIVATE KEY-----\n"
                ),
            }),
            encoding="utf-8",
        )
        path.chmod(0o600)

    def test_explicit_env_takes_precedence(self):
        from features.cluster.deployment.api import _resolve_gts_credential

        with tempfile.TemporaryDirectory() as directory:
            explicit = Path(directory) / "explicit-gts.json"
            self._write_service_account(explicit)
            with patch.dict(
                "os.environ",
                {"GMS_GTS_CREDENTIAL_FILE": str(explicit)},
            ):
                result = _resolve_gts_credential()
            self.assertEqual(result, explicit.resolve())

    def test_missing_env_is_rejected_even_if_repo_file_exists(self):
        from features.cluster.deployment.api import _resolve_gts_credential

        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("GMS_GTS_CREDENTIAL_FILE", None)
            with self.assertRaises(ValueError):
                _resolve_gts_credential()
