import io
import json
import stat
import tarfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from features.test_execution import transfers_api
from features.test_execution.models import (
    TestSuiteDownloadRequest as SuiteDownloadRequest,
)
from features.test_execution.models import (
    TestSuiteExtractRequest as SuiteExtractRequest,
)
from features.test_execution.transfers_api import (
    _curl_resolve_arguments,
    _extract_archive_local_with_progress,
    _path_within_suite_root,
    _resolve_suite_download_target,
    _validate_suite_download_url,
    download_test_suite_from_url,
    extract_test_suite_archive,
)
from foundation.net.outbound import ResolvedOutboundTarget
from foundation.proc.command_result import CommandResult


def _dev_request():
    return SimpleNamespace(headers={}, cookies={}, state=SimpleNamespace())


def _creator_process_is_gone():
    """Evidence that the crashed Controller no longer exists.

    Startup recovery may take over a row only once its recorded creator is
    proven gone; these crash tests keep the test process alive, so they inject
    that evidence instead of pretending a live Controller lost its lease.
    """
    from unittest.mock import patch

    return patch(
        "features.test_execution.suite_tasks.process_identity_matches",
        return_value=False,
    )


def _bind_suite_store(testcase):
    from features.test_execution.suite_tasks import SuiteTaskStore

    testcase._store_dir = TemporaryDirectory()
    testcase.addCleanup(testcase._store_dir.cleanup)
    store = SuiteTaskStore(Path(testcase._store_dir.name) / "tasks.sqlite3")
    runtime_instance = transfers_api.runtime.get_runtime()
    testcase._saved_suite_store = runtime_instance.suite_task_store
    testcase._saved_client = runtime_instance.get_client_id_from_request
    runtime_instance.suite_task_store = store
    runtime_instance.get_client_id_from_request = lambda _request: "owner-1"

    def restore():
        current = transfers_api.runtime.get_runtime()
        current.suite_task_store = testcase._saved_suite_store
        current.get_client_id_from_request = testcase._saved_client

    testcase.addCleanup(restore)


class SuiteExtractTests(unittest.TestCase):
    def test_download_rejects_non_http_protocols(self):
        for url in ('file:///etc/passwd', 'ftp://example.com/suite.zip', ''):
            with self.assertRaises(ValueError):
                _validate_suite_download_url(url)
        self.assertEqual(
            _validate_suite_download_url('https://example.com/suite.zip'),
            'https://example.com/suite.zip',
        )
        with self.assertRaises(ValueError):
            _validate_suite_download_url(
                'https://user:password@example.com/suite.zip'
            )

    def test_download_blocks_private_targets_and_pins_resolved_addresses(self):
        with self.assertRaises(ValueError):
            _resolve_suite_download_target('http://127.0.0.1/suite.zip')
        target = ResolvedOutboundTarget(
            url='https://example.com/suite.zip',
            hostname='example.com',
            port=443,
            addresses=('93.184.216.34', '2001:db8::1'),
        )
        self.assertEqual(
            _curl_resolve_arguments(target),
            [
                '--resolve', 'example.com:443:93.184.216.34',
                '--resolve', 'example.com:443:[2001:db8::1]',
            ],
        )

    def test_suite_paths_cannot_escape_configured_root(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / 'suites'
            root.mkdir()
            self.assertEqual(
                _path_within_suite_root(str(root / 'suite.zip'), str(root), 'archive'),
                str(root / 'suite.zip'),
            )
            with self.assertRaises(ValueError):
                _path_within_suite_root(str(root / '../escape.zip'), str(root), 'archive')

    def test_zip_extract_rejects_symbolic_link_member(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'unsafe.zip'
            link = zipfile.ZipInfo('link')
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(archive, 'w') as zf:
                zf.writestr(link, '../escape')

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(
                    str(archive), str(root / 'extract'), ''
                )

    def test_zip_extract_with_target_dir_rejects_symbolic_link_member(self):
        # strip_common_archive_root 分支（指定 target_dir_name）同样必须在
        # 解压前拒绝 zip 符号链接成员。
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'unsafe.zip'
            link = zipfile.ZipInfo('top/link')
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            normal = zipfile.ZipInfo('top/normal.txt')
            normal.create_system = 3
            with zipfile.ZipFile(archive, 'w') as zf:
                zf.writestr(normal, 'ok')
                zf.writestr(link, '../escape')

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(
                    str(archive), str(root / 'extract'), 'suite'
                )
            self.assertFalse((root / 'extract' / 'suite' / 'link').exists())

    def test_zip_extract_without_target_dir_rejects_parent_path(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "unsafe.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../escape.txt", "bad")

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(str(archive), str(root / "extract"), "")

            self.assertFalse((root / "escape.txt").exists())

    def test_tar_renamed_rar_is_detected_by_content_and_extracted_safely(self):
        """tar 改名 .rar 不再落入裸 tar -xf：内容嗅探识别为 tar 后必须
        走 Python 安全解压（路径穿越成员被拒绝）。"""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "payload.rar"
            data = b"evil" * 32
            with tarfile.open(archive, "w") as tf:
                normal = tarfile.TarInfo("normal.txt")
                normal.size = len(b"ok")
                tf.addfile(normal, io.BytesIO(b"ok"))
                escape = tarfile.TarInfo("../escape.txt")
                escape.size = len(data)
                tf.addfile(escape, io.BytesIO(data))

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(
                    str(archive), str(root / "extract"), ""
                )
            extract_dir = root / "extract"
            self.assertTrue((extract_dir / "normal.txt").exists())
            self.assertFalse((root / "escape.txt").exists())

    def test_unknown_content_archive_is_rejected(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "mystery.rar"
            archive.write_bytes(b"definitely not an archive")

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(
                    str(archive), str(root / "extract"), ""
                )

    def test_tar_extract_without_target_dir_rejects_parent_path(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "unsafe.tar"
            payload = b"bad"
            info = tarfile.TarInfo("../escape.txt")
            info.size = len(payload)
            with tarfile.open(archive, "w") as tf:
                tf.addfile(info, io.BytesIO(payload))

            with self.assertRaises(ValueError):
                _extract_archive_local_with_progress(str(archive), str(root / "extract"), "")

            self.assertFalse((root / "escape.txt").exists())


class LocalSuiteExtractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        _bind_suite_store(self)

    async def test_extract_without_a_target_directory_does_not_write_through(self):
        import zipfile
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            (root / "keep.txt").write_bytes(b"keep")
            archive = root / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("payload.txt", "staged")

            class ConfigManager:
                def load_config(self):
                    return {"suites_path": str(root)}

            runtime_instance = transfers_api.runtime.get_runtime()
            old_config = runtime_instance.config_manager
            runtime_instance.config_manager = ConfigManager()
            try:
                with (
                    patch.object(transfers_api, "is_config_host_local", return_value=True),
                    patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                ):
                    response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                        archive_path=str(archive),
                        extract_dir=str(root),
                        target_dir_name="",
                    ))
            finally:
                runtime_instance.config_manager = old_config

            payload = json.loads(response.body)
            self.assertTrue(payload["success"])
            self.assertFalse((root / "payload.txt").exists())
            self.assertEqual((root / "suite" / "payload.txt").read_bytes(), b"staged")
            self.assertEqual((root / "keep.txt").read_bytes(), b"keep")
            self.assertEqual(list(root.glob(".suite-stage-*")), [])
            self.assertTrue(str(payload["extracted_path"]).endswith("/suite"))

    async def test_named_local_extract_does_not_keep_partial_members(self):
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            (root / "cts" / "keep.txt").parent.mkdir()
            (root / "cts" / "keep.txt").write_bytes(b"keep")
            archive = root / "suite.zip"
            archive.write_bytes(b"unused")

            def explode(_archive, dest, name):
                partial = Path(dest) / name / "partial.txt"
                partial.parent.mkdir(parents=True, exist_ok=True)
                partial.write_bytes(b"partial")
                raise OSError("disk full")

            class ConfigManager:
                def load_config(self):
                    return {"suites_path": str(root)}

            runtime_instance = transfers_api.runtime.get_runtime()
            old_config = runtime_instance.config_manager
            runtime_instance.config_manager = ConfigManager()
            try:
                with (
                    patch.object(transfers_api, "is_config_host_local", return_value=True),
                    patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                    patch.object(transfers_api, "_extract_archive_local_with_progress", side_effect=explode),
                ):
                    response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                        archive_path=str(archive),
                        extract_dir=str(root),
                        target_dir_name="cts",
                    ))
            finally:
                runtime_instance.config_manager = old_config

            payload = json.loads(response.body)
            self.assertFalse(payload["success"])
            self.assertEqual(response.status_code, 500)
            self.assertFalse((root / "cts" / "partial.txt").exists())
            self.assertEqual((root / "cts" / "keep.txt").read_bytes(), b"keep")
            self.assertEqual(list(root.glob(".suite-stage-*")), [])

    async def test_sync_extract_crash_during_swap_is_reconciled(self):
        import os
        from unittest.mock import patch

        from features.test_execution.suite_tasks import SuiteTaskStore
        from features.test_execution.transfers_api import recover_suite_tasks
        from foundation.transfer import artifact_commit

        class ControllerDied(BaseException):
            pass

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            (root / "suite").mkdir()
            (root / "suite" / "payload.txt").write_bytes(b"previous")
            archive = root / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("payload.txt", "new")
            store = SuiteTaskStore(Path(tmp) / "tasks.sqlite3")
            runtime_instance = transfers_api.runtime.get_runtime()
            old_store = runtime_instance.suite_task_store
            old_config = runtime_instance.config_manager
            old_client = runtime_instance.get_client_id_from_request

            class ConfigManager:
                def load_config(self):
                    return {"suites_path": str(root)}

            runtime_instance.suite_task_store = store
            runtime_instance.config_manager = ConfigManager()
            runtime_instance.get_client_id_from_request = lambda _request: "owner-1"
            renames = {"count": 0}
            real_rename = artifact_commit.os.rename

            def rename(src, dst):
                renames["count"] += 1
                real_rename(src, dst)
                if renames["count"] == 2:
                    raise ControllerDied()

            real_rmtree = transfers_api.shutil.rmtree

            def keep_stage(path, ignore_errors=False):
                if ".suite-stage-" in str(path):
                    return None
                return real_rmtree(path, ignore_errors=ignore_errors)

            try:
                with (
                    patch.object(transfers_api, "is_config_host_local", return_value=True),
                    patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                    patch.object(artifact_commit.os, "rename", side_effect=rename),
                    patch.object(transfers_api.shutil, "rmtree", side_effect=keep_stage),
                    self.assertRaises(ControllerDied),
                ):
                    await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                        archive_path=str(archive),
                        extract_dir=str(root),
                        target_dir_name="suite",
                    ))
                active = store.list_active()
                self.assertEqual(len(active), 1)
                self.assertTrue(str(active[0].get("stage_dir") or "").startswith(str(root) + os.sep))
                with (
                    patch.object(transfers_api, "is_config_host_local", return_value=True),
                    patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                    _creator_process_is_gone(),
                ):
                    recover_suite_tasks()
            finally:
                runtime_instance.suite_task_store = old_store
                runtime_instance.config_manager = old_config
                runtime_instance.get_client_id_from_request = old_client

            self.assertEqual((root / "suite" / "payload.txt").read_bytes(), b"previous")
            self.assertEqual(list(root.glob(".suite-stage-*")), [])
            self.assertEqual(store.get(active[0]["task_id"], "owner-1")["status"], "interrupted")


class RemoteSuiteExtractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        _bind_suite_store(self)

    async def test_remote_extract_uses_third_ssh_result_as_exit_code(self):
        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                if command.startswith("mkdir"):
                    return CommandResult(stdout="", stderr="", code=0)
                return CommandResult(stdout="extracted", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/cts.zip",
                extract_dir="/srv/suites",
                target_dir_name="cts",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["extracted_path"], "/srv/suites/cts")

    async def test_remote_extract_without_a_target_directory_uses_the_derived_directory(self):
        commands = []

        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                return CommandResult(stdout="", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/suite.zip",
                extract_dir="/srv/suites",
                target_dir_name="",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["extracted_path"], "/srv/suites/suite")
        self.assertFalse(any(command.strip() == "mkdir -p /srv/suites" for command in commands))
        self.assertFalse(any(command.startswith("mkdir -p /srv/suites/suite") for command in commands))
        extracts = [command for command in commands if "suite.zip" in command]
        self.assertEqual(len(extracts), 1)
        self.assertRegex(
            extracts[0],
            r" -d /srv/suites/\.suite-stage-[0-9a-f]{16}/suite 2>&1$",
        )
        self.assertFalse(any(
            command.endswith(" /srv/suites'") or command.endswith(" /srv/suites")
            for command in commands
        ))
        publishes = [
            command for command in commands
            if command.startswith("mv ")
            and ".suite-stage-" in command.split()[1]
            and not command.split()[1].endswith(".previous")
        ]
        self.assertEqual(len(publishes), 1)
        self.assertRegex(
            publishes[0],
            r"^mv /srv/suites/\.suite-stage-[0-9a-f]{16}/suite /srv/suites/suite$",
        )

    async def test_remote_extract_without_a_previous_tree_publishes_the_stage(self):
        commands = []

        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                if command.startswith("test -e "):
                    return CommandResult(stdout="", stderr="", code=1)
                return CommandResult(stdout="", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/suite.zip",
                extract_dir="/srv/suites",
                target_dir_name="",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["extracted_path"], "/srv/suites/suite")
        self.assertTrue(any(
            command.startswith("mkdir -m 700 /srv/suites/.suite-stage-")
            and command.endswith("/suite.publishing")
            for command in commands
        ))
        publishes = [
            command for command in commands
            if command.startswith("mv ") and ".suite-stage-" in command.split()[1]
        ]
        self.assertEqual(len(publishes), 1)
        self.assertRegex(
            publishes[0],
            r"^mv /srv/suites/\.suite-stage-[0-9a-f]{16}/suite /srv/suites/suite$",
        )
        self.assertFalse(any(".previous" in command for command in commands))
        self.assertFalse(any(command.startswith("rm ") for command in commands))

    async def test_failed_remote_extract_removes_only_the_stage(self):
        commands = []

        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                if "suite.zip" in command:
                    return CommandResult(stdout="partial", stderr="", code=1)
                return CommandResult(stdout="", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/suite.zip",
                extract_dir="/srv/suites",
                target_dir_name="",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertFalse(payload["success"])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(payload["code"], "UPSTREAM_FAILURE")
        extracts = [command for command in commands if "suite.zip" in command]
        self.assertEqual(len(extracts), 1)
        self.assertIn(".suite-stage-", extracts[0])
        self.assertNotIn("-d /srv/suites/suite", extracts[0])
        self.assertFalse(extracts[0].rstrip().endswith("-d /srv/suites 2>&1"))
        removals = [command for command in commands if command.startswith("rm ")]
        self.assertEqual(len(removals), 1)
        self.assertRegex(removals[0], r"^rm -rf /srv/suites/\.suite-stage-[0-9a-f]{16}$")
        self.assertFalse(any(command.startswith("mv ") for command in commands))
        self.assertFalse(any(command.startswith("mkdir -p /srv/suites/suite") for command in commands))

    async def test_failed_remote_publish_restores_the_previous_tree(self):
        commands = []

        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                parts = command.split()
                if (
                    len(parts) >= 3
                    and parts[0] == "mv"
                    and ".suite-stage-" in parts[1]
                    and not parts[1].endswith(".previous")
                ):
                    return CommandResult(stdout="", stderr="", code=1)
                return CommandResult(stdout="", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/cts.zip",
                extract_dir="/srv/suites",
                target_dir_name="cts",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertFalse(payload["success"])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(payload["code"], "UPSTREAM_FAILURE")
        extracts = [command for command in commands if "cts.zip" in command]
        self.assertEqual(len(extracts), 1)
        self.assertIn(".suite-stage-", extracts[0])
        self.assertNotIn("-d /srv/suites/cts ", extracts[0])
        restores = [
            command for command in commands
            if command.startswith("mv ") and command.split()[1].endswith(".previous")
        ]
        self.assertEqual(len(restores), 1)
        self.assertRegex(
            restores[0],
            r"^mv /srv/suites/\.suite-stage-[0-9a-f]{16}/cts\.previous /srv/suites/cts$",
        )
        removals = [command for command in commands if command.startswith("rm ")]
        self.assertEqual(len(removals), 1)
        self.assertRegex(removals[0], r"^rm -rf /srv/suites/\.suite-stage-[0-9a-f]{16}$")

    async def test_failed_remote_restore_keeps_the_stage(self):
        commands = []

        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": "/srv/suites"}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                parts = command.split()
                if parts and parts[0] == "mv" and ".suite-stage-" in parts[1]:
                    return CommandResult(stdout="", stderr="", code=1)
                return CommandResult(stdout="", stderr="", code=0)

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        old_ssh = runtime_instance.ssh_manager
        transfers_api.runtime.get_runtime().config_manager = ConfigManager()
        transfers_api.runtime.get_runtime().ssh_manager = SshManager()
        try:
            response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                archive_path="/srv/suites/cts.zip",
                extract_dir="/srv/suites",
                target_dir_name="cts",
            ))
        finally:
            runtime_instance.config_manager = old_config
            runtime_instance.ssh_manager = old_ssh

        payload = json.loads(response.body)
        self.assertFalse(payload["success"])
        self.assertEqual(response.status_code, 502)
        restores = [
            command for command in commands
            if command.startswith("mv ") and command.split()[1].endswith(".previous")
        ]
        self.assertEqual(len(restores), 1)
        self.assertRegex(
            restores[0],
            r"^mv /srv/suites/\.suite-stage-[0-9a-f]{16}/cts\.previous /srv/suites/cts$",
        )
        self.assertFalse(any(command.startswith("rm ") for command in commands))


class RemoteSuiteDownloadTests(unittest.IsolatedAsyncioTestCase):
    """回归：远程套件下载的退出码顺序与事件循环阻塞。"""

    def setUp(self):
        super().setUp()
        _bind_suite_store(self)

    class _FakeRequest:
        def __init__(self):
            self.headers = {}
            self.cookies = {}
            self.state = SimpleNamespace()

    def _install_runtime(self, ssh_manager, suites_path="/srv/suites"):
        class ConfigManager:
            def load_config(self):
                return {"ubuntu_host": "test-host", "ubuntu_user": "tester", "suites_path": suites_path}

            def get_ubuntu_user(self, config):
                return config["ubuntu_user"]

            def is_config_host_local(self, _config):
                return False

        runtime_instance = transfers_api.runtime.get_runtime()
        old = (
            runtime_instance.config_manager,
            runtime_instance.ssh_manager,
            runtime_instance.get_client_id_from_request,
        )

        # 类体里不能直接引用闭包参数（类作用域不做闭包查找），经中间
        # 字典传递。
        captured = {"ssh": ssh_manager}

        class Runtime:
            config_manager = ConfigManager()
            ssh_manager = captured["ssh"]

            @staticmethod
            def get_client_id_from_request(_request):
                return "tester-client"

        transfers_api.runtime.get_runtime().config_manager = Runtime.config_manager
        transfers_api.runtime.get_runtime().ssh_manager = Runtime.ssh_manager
        transfers_api.runtime.get_runtime().get_client_id_from_request = (
            Runtime.get_client_id_from_request
        )
        return old

    async def test_remote_download_reads_third_tuple_element_as_exit_code(self):
        # curl 成功但 stdout 非空（进度输出）：exit_code 必须取元组第三位。
        # 历史代码解包 (output, exit_code, _) —— stderr 被当退出码，
        # 导致成功下载被误判 Download failed。
        class SshManager:
            def __init__(self):
                self.calls = []

            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                self.calls.append(command)
                if command.startswith("curl"):
                    # (stdout, stderr, exit_code)：stdout 带进度文本，
                    # stderr 为空。旧解包会把 "" 当 exit_code != 0。
                    return CommandResult(stdout="100% downloaded\n", stderr="", code=0)
                return CommandResult(stdout="4096", stderr="", code=0)

        ssh_manager = SshManager()
        with TemporaryDirectory() as tmp:
            old = self._install_runtime(ssh_manager, suites_path=tmp)
            try:
                response = await download_test_suite_from_url(
                    self._FakeRequest(),
                    SuiteDownloadRequest(url="https://example.com/suite.zip"),
                )
            finally:
                runtime = transfers_api.runtime.get_runtime()
                runtime.config_manager, runtime.ssh_manager, \
                    runtime.get_client_id_from_request = old

        payload = json.loads(response.body)
        self.assertTrue(payload["success"], payload)
        self.assertEqual(payload.get("download_method"), "ssh")

    async def test_remote_download_failure_reports_stdout_detail(self):
        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                if command.startswith("curl"):
                    return CommandResult(stdout="", stderr="curl: (22) The requested URL returned error: 404", code=22)
                return CommandResult(stdout="0", stderr="", code=0)

        with TemporaryDirectory() as tmp:
            old = self._install_runtime(SshManager(), suites_path=tmp)
            try:
                response = await download_test_suite_from_url(
                    self._FakeRequest(),
                    SuiteDownloadRequest(url="https://example.com/suite.zip"),
                )
            finally:
                runtime = transfers_api.runtime.get_runtime()
                runtime.config_manager, runtime.ssh_manager, \
                    runtime.get_client_id_from_request = old

        # 基础设施失败走错误模型：502（UPSTREAM_FAILURE）+ 策划文案；
        # 远端 curl 输出不可信，不得回显（错误码表语义）。
        self.assertEqual(response.status_code, 502)
        payload = json.loads(response.body)
        self.assertEqual(payload.get("code"), "UPSTREAM_FAILURE")
        self.assertIn("套件压缩包下载失败", payload.get("error", ""))
        self.assertNotIn("404", payload.get("error", ""))

    async def test_sync_download_crash_during_swap_is_reconciled(self):
        from contextlib import contextmanager

        from features.test_execution.suite_tasks import SuiteTaskStore
        from features.test_execution.transfers_api import recover_suite_tasks

        class ControllerDied(BaseException):
            pass

        commands = []
        remote = {"target": True, "backup": False, "staged": False, "pending": False}

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            @contextmanager
            def optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                parts = command.split()
                if command.startswith("curl"):
                    remote["staged"] = True
                    return CommandResult(stdout="", stderr="", code=0)
                if command.startswith("test -e ") and parts:
                    path = parts[-1]
                    if path.endswith(".previous"):
                        present = remote["backup"]
                    elif path.endswith(".publishing"):
                        present = remote["pending"]
                    elif ".suite-stage-" in path:
                        present = remote["staged"]
                    else:
                        present = remote["target"]
                    return CommandResult(stdout="", stderr="", code=0 if present else 1)
                if len(parts) >= 3 and parts[0] == "mv":
                    src, dst = parts[1], parts[2]
                    if ".suite-stage-" in src and not src.endswith(".previous"):
                        raise ControllerDied()
                    if src.endswith(".previous"):
                        remote["backup"] = False
                        remote["target"] = True
                    elif dst.endswith(".previous"):
                        remote["target"] = False
                        remote["backup"] = True
                    return CommandResult(stdout="", stderr="", code=0)
                if command.startswith("rm -rf ") and ".suite-stage-" in command:
                    remote["staged"] = False
                    remote["backup"] = False
                    remote["pending"] = False
                return CommandResult(stdout="", stderr="", code=0)

        store = SuiteTaskStore(Path(self._store_dir.name) / "download-tasks.sqlite3") if hasattr(self, "_store_dir") else None
        runtime_instance = transfers_api.runtime.get_runtime()
        old_store = runtime_instance.suite_task_store
        if store is None:
            from tempfile import TemporaryDirectory as _Tmp
            hold = _Tmp()
            store = SuiteTaskStore(Path(hold.name) / "download-tasks.sqlite3")
            self.addCleanup(hold.cleanup)
        runtime_instance.suite_task_store = store
        ssh_manager = SshManager()
        old = self._install_runtime(ssh_manager, suites_path="/srv/suites")
        try:
            with self.assertRaises(ControllerDied):
                await download_test_suite_from_url(
                    self._FakeRequest(),
                    SuiteDownloadRequest(url="https://example.com/suite.zip"),
                )
            active = store.list_active()
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0].get("transport"), "ssh")
            self.assertTrue(str(active[0].get("stage_dir") or "").startswith("/srv/suites/.suite-stage-"))
            with _creator_process_is_gone():
                recover_suite_tasks()
        finally:
            runtime = transfers_api.runtime.get_runtime()
            runtime.config_manager, runtime.ssh_manager, runtime.get_client_id_from_request = old
            runtime.suite_task_store = old_store

        restores = [
            command for command in commands
            if command.startswith("mv ") and command.split()[1].endswith(".previous")
        ]
        self.assertEqual(len(restores), 1)
        self.assertRegex(
            restores[0],
            r"^mv /srv/suites/\.suite-stage-[0-9a-f]{16}/suite\.zip\.previous /srv/suites/suite\.zip$",
        )
        self.assertEqual(store.get(active[0]["task_id"], "tester-client")["status"], "interrupted")

    async def test_sync_download_crash_after_commit_keeps_the_new_archive(self):
        from contextlib import contextmanager

        from features.test_execution.suite_tasks import SuiteTaskStore
        from features.test_execution.transfers_api import recover_suite_tasks

        class ControllerDied(BaseException):
            pass

        commands = []
        remote = {"target": True, "backup": False, "staged": False, "pending": False}

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            @contextmanager
            def optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                parts = command.split()
                if command.startswith("curl"):
                    remote["staged"] = True
                    return CommandResult(stdout="", stderr="", code=0)
                if command.startswith("test -e ") and parts:
                    path = parts[-1]
                    if path.endswith(".previous"):
                        present = remote["backup"]
                    elif path.endswith(".publishing"):
                        present = remote["pending"]
                    elif ".suite-stage-" in path:
                        present = remote["staged"]
                    else:
                        present = remote["target"]
                    return CommandResult(stdout="", stderr="", code=0 if present else 1)
                if len(parts) >= 3 and parts[0] == "mv":
                    src, dst = parts[1], parts[2]
                    if src.endswith(".previous"):
                        remote["backup"] = False
                        remote["target"] = True
                    elif dst.endswith(".previous"):
                        remote["target"] = False
                        remote["backup"] = True
                    elif ".suite-stage-" in src:
                        remote["staged"] = False
                        remote["target"] = True
                    return CommandResult(stdout="", stderr="", code=0)
                if command.startswith("rm -rf ") and command.endswith(".previous"):
                    remote["backup"] = False
                    return CommandResult(stdout="", stderr="", code=0)
                if command.startswith("rmdir ") and ".suite-stage-" in command:
                    raise ControllerDied()
                return CommandResult(stdout="", stderr="", code=0)

        store = SuiteTaskStore(Path(self._store_dir.name) / "committed-download.sqlite3")
        runtime_instance = transfers_api.runtime.get_runtime()
        old_store = runtime_instance.suite_task_store
        runtime_instance.suite_task_store = store
        old = self._install_runtime(SshManager(), suites_path="/srv/suites")
        try:
            with self.assertRaises(ControllerDied):
                await download_test_suite_from_url(
                    self._FakeRequest(),
                    SuiteDownloadRequest(url="https://example.com/suite.zip"),
                )
            with _creator_process_is_gone():
                recover_suite_tasks()
        finally:
            runtime = transfers_api.runtime.get_runtime()
            runtime.config_manager, runtime.ssh_manager, runtime.get_client_id_from_request = old
            runtime.suite_task_store = old_store

        restores = [
            command for command in commands
            if command.startswith("mv ") and command.split()[1].endswith(".previous")
        ]
        self.assertEqual(restores, [])
        self.assertTrue(remote["target"])
        self.assertFalse(remote["backup"])
        self.assertEqual(store.list_active(), [])
        connection = store._connect()
        try:
            rows = connection.execute("SELECT task_id FROM suite_tasks").fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(store.get(rows[0]["task_id"], "tester-client")["status"], "completed")

    async def test_failed_remote_download_removes_only_the_stage(self):
        commands = []

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                if command.startswith("curl"):
                    return CommandResult(stdout="partial", stderr="", code=22)
                return CommandResult(stdout="", stderr="", code=0)

        old = self._install_runtime(SshManager(), suites_path="/srv/suites")
        try:
            response = await download_test_suite_from_url(
                self._FakeRequest(),
                SuiteDownloadRequest(url="https://example.com/suite.zip"),
            )
        finally:
            runtime = transfers_api.runtime.get_runtime()
            runtime.config_manager, runtime.ssh_manager, \
                runtime.get_client_id_from_request = old

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(payload.get("code"), "UPSTREAM_FAILURE")
        curls = [command for command in commands if command.startswith("curl")]
        self.assertEqual(len(curls), 1)
        self.assertRegex(curls[0], r"-o /srv/suites/\.suite-stage-[0-9a-f]{16}/suite\.zip ")
        self.assertNotRegex(curls[0], r"-o /srv/suites/suite\.zip( |$)")
        removals = [command for command in commands if command.startswith("rm ")]
        self.assertEqual(len(removals), 1)
        self.assertRegex(removals[0], r"^rm -rf /srv/suites/\.suite-stage-[0-9a-f]{16}$")
        self.assertFalse(any(command.startswith("mv ") for command in commands))


if __name__ == "__main__":
    unittest.main()


class SuiteTransferAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    """创建即验收：注册表未接受时 HTTP 拒绝，且恢复后不产生任何副作用。"""

    def setUp(self):
        super().setUp()
        _bind_suite_store(self)

    def _local_runtime(self, suites_path):
        class ConfigManager:
            def load_config(self):
                return {"suites_path": suites_path}

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        runtime_instance.config_manager = ConfigManager()

        def restore():
            transfers_api.runtime.get_runtime().config_manager = old_config

        self.addCleanup(restore)

    def _store(self):
        return transfers_api.runtime.get_runtime().suite_task_store

    async def test_unaccepted_creation_is_refused_and_never_executes_later(self):
        """投递失败 → 503 → 投递恢复/重启后没有解压、没有远端动作。"""
        from unittest.mock import patch

        from foundation.task_runtime import mirror as task_mirror

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            archive = root / "suite.zip"
            archive.write_bytes(b"unused")
            self._local_runtime(str(root))

            def explode(*_args, **_kwargs):
                raise AssertionError("a refused transfer must not extract")

            with (
                patch.object(transfers_api, "is_config_host_local", return_value=True),
                patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                patch.object(transfers_api, "_extract_archive_local_with_progress", side_effect=explode),
                patch.object(transfers_api, "_schedule_suite_task") as schedule,
                patch("foundation.task_runtime.mirror._deliver_task", return_value=(False, "")),
            ):
                response = await extract_test_suite_archive(_dev_request(), SuiteExtractRequest(
                    archive_path=str(archive),
                    extract_dir=str(root),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 503, response.body)
            payload = json.loads(response.body)
            self.assertEqual(payload.get("code"), "DEPENDENCY_UNAVAILABLE")
            self.assertFalse(payload.get("success"))
            schedule.assert_not_called()
            self.assertEqual(self._store().list_active(), [])
            self.assertEqual(list(root.glob(".suite-stage-*")), [])

            # 故障恢复后重放：投影终态化，重启恢复不重建副作用。
            import sqlite3

            with sqlite3.connect(self._store().db_path) as conn:
                conn.execute("UPDATE task_status_outbox SET retry_at=0")
            with patch.object(task_mirror, "_deliver_task", wraps=task_mirror._deliver_task):
                self.assertEqual(task_mirror.flush_task_outbox(self._store().db_path), 2)

            from features.test_execution.transfers_api import recover_suite_tasks

            with (
                patch.object(transfers_api, "is_config_host_local", return_value=True),
                patch.object(transfers_api, "get_default_suites_path", return_value=str(root)),
                patch.object(transfers_api, "_schedule_suite_task") as recovered_schedule,
            ):
                self.assertEqual(recover_suite_tasks(), [])
            recovered_schedule.assert_not_called()

    async def test_remote_download_is_refused_before_any_remote_side_effect(self):
        """远端下载：注册表未接受时连 mkdir/curl 都不发出。"""
        from unittest.mock import patch

        commands = []

        class SshManager:
            @asynccontextmanager
            async def async_optional_connection(self, _config):
                yield object()

            def execute_command(self, _ssh, command, timeout=None):
                commands.append(command)
                return CommandResult(stdout="", stderr="", code=0)

        with TemporaryDirectory() as tmp:
            class ConfigManager:
                def load_config(self):
                    return {
                        "ubuntu_host": "test-host",
                        "ubuntu_user": "tester",
                        "suites_path": tmp,
                    }

                def get_ubuntu_user(self, config):
                    return config["ubuntu_user"]

                def is_config_host_local(self, _config):
                    return False

            runtime_instance = transfers_api.runtime.get_runtime()
            old = (
                runtime_instance.config_manager,
                runtime_instance.ssh_manager,
            )
            runtime_instance.config_manager = ConfigManager()
            runtime_instance.ssh_manager = SshManager()

            def restore():
                current = transfers_api.runtime.get_runtime()
                current.config_manager, current.ssh_manager = old

            self.addCleanup(restore)
            with patch("foundation.task_runtime.mirror._deliver_task", return_value=(False, "")):
                response = await download_test_suite_from_url(
                    SimpleNamespace(headers={}, cookies={}, state=SimpleNamespace()),
                    SuiteDownloadRequest(url="https://example.com/suite.zip"),
                )

        self.assertEqual(commands, [])
        self.assertEqual(response.status_code, 503, response.body)
        self.assertEqual(json.loads(response.body).get("code"), "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(self._store().list_active(), [])

    async def test_status_endpoints_project_away_the_fence_credential(self):
        """状态接口只回公共投影：绝不回 fence_token。"""
        from unittest.mock import patch

        from features.test_execution.transfers_api import (
            get_test_suite_download_status,
            get_test_suite_extract_status,
        )

        store = self._store()
        store.create({
            "task_id": "download-1",
            "owner_id": "owner-1",
            "actor_id": "actor-1",
            "kind": "download",
            "status": "downloading",
            "archive_path": "/srv/suites/cts.zip",
        })
        store.create({
            "task_id": "extract-1",
            "owner_id": "owner-1",
            "actor_id": "actor-1",
            "kind": "extract",
            "status": "extracting",
        })
        # 恢复过后的世代带真实 fence 凭据。
        with patch(
            "features.test_execution.suite_tasks.process_identity_matches",
            return_value=False,
        ):
            reclaimed = store.reclaim("download-1")
        self.assertTrue(reclaimed["fence_token"])

        responses = [
            await get_test_suite_download_status(_dev_request(), "download-1"),
            await get_test_suite_extract_status(_dev_request(), "extract-1"),
        ]
        for response in responses:
            body = json.loads(response.body)
            self.assertTrue(body["success"])
            self.assertNotIn("fence_token", body["task"])
            self.assertIn("task_id", body["task"])
            self.assertIn("execution_generation", body["task"])
            self.assertIn("status", body["task"])
            self.assertNotIn(reclaimed["fence_token"], response.body.decode())


class StartExtractRouteContractTests(unittest.IsolatedAsyncioTestCase):
    """HTTP contract of ``POST /api/test/suites/extract-start``.

    The route keeps only the identity read and the response envelope; the
    transfer service decides admission. These cases pin the status codes and
    envelope the route returns so moving the decisions did not change what a
    client sees, and that a refusal never opens a transfer row.
    """

    def setUp(self):
        super().setUp()
        _bind_suite_store(self)

    def _local_runtime(self, suites_path):
        class ConfigManager:
            def load_config(self):
                return {"suites_path": suites_path}

            def get_ubuntu_user(self, _config):
                return "tester"

            def is_config_host_local(self, _config):
                return True

        runtime_instance = transfers_api.runtime.get_runtime()
        old_config = runtime_instance.config_manager
        runtime_instance.config_manager = ConfigManager()
        self.addCleanup(
            lambda: setattr(
                transfers_api.runtime.get_runtime(), "config_manager", old_config
            )
        )

    def _store(self):
        return transfers_api.runtime.get_runtime().suite_task_store

    async def _start(self, request_model):
        from features.test_execution.transfers_api import start_test_suite_extract

        return await start_test_suite_extract(_dev_request(), request_model)

    async def test_escaping_archive_path_is_a_400_without_a_transfer_row(self):
        from unittest.mock import patch

        from features.test_execution import suite_transfers

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            self._local_runtime(str(root))
            outside = Path(tmp) / "escape.zip"
            outside.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            with (
                patch.object(suite_transfers, "is_config_host_local", return_value=True),
                patch.object(suite_transfers.suite_tasks, "schedule_suite_task") as schedule,
            ):
                response = await self._start(SuiteExtractRequest(
                    archive_path=str(outside),
                    extract_dir=str(root),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 400, response.body)
            payload = json.loads(response.body)
            self.assertEqual(payload.get("code"), "MALFORMED_REQUEST")
            self.assertFalse(payload.get("success"))
            self.assertIn("archive_path must stay inside suites_path", payload.get("error", ""))
            schedule.assert_not_called()
            self.assertEqual(self._store().list_active(), [])

    async def test_extract_dir_escaping_the_root_is_a_400(self):
        from unittest.mock import patch

        from features.test_execution import suite_transfers

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            self._local_runtime(str(root))
            archive = root / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("payload.txt", "content")

            with patch.object(suite_transfers, "is_config_host_local", return_value=True):
                response = await self._start(SuiteExtractRequest(
                    archive_path=str(archive),
                    extract_dir=str(Path(tmp) / "outside"),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 400, response.body)
            payload = json.loads(response.body)
            self.assertEqual(payload.get("code"), "MALFORMED_REQUEST")
            self.assertIn("extract_dir must stay inside suites_path", payload.get("error", ""))
            self.assertEqual(self._store().list_active(), [])

    async def test_missing_archive_is_a_404_and_starts_nothing(self):
        from unittest.mock import patch

        from features.test_execution import suite_transfers

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            self._local_runtime(str(root))

            with (
                patch.object(suite_transfers, "is_config_host_local", return_value=True),
                patch.object(suite_transfers.suite_tasks, "schedule_suite_task") as schedule,
            ):
                response = await self._start(SuiteExtractRequest(
                    archive_path=str(root / "absent.zip"),
                    extract_dir=str(root),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 404, response.body)
            self.assertEqual(json.loads(response.body).get("code"), "NOT_FOUND")
            schedule.assert_not_called()
            self.assertEqual(self._store().list_active(), [])

    async def test_registry_refusal_is_a_503_and_starts_nothing(self):
        from unittest.mock import patch

        from features.test_execution import suite_transfers

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            self._local_runtime(str(root))
            archive = root / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("payload.txt", "content")

            with (
                patch.object(suite_transfers, "is_config_host_local", return_value=True),
                patch.object(suite_transfers, "bound_task_registry", return_value=None),
                patch.object(suite_transfers.suite_tasks, "schedule_suite_task") as schedule,
            ):
                response = await self._start(SuiteExtractRequest(
                    archive_path=str(archive),
                    extract_dir=str(root),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 503, response.body)
            self.assertEqual(json.loads(response.body).get("code"), "DEPENDENCY_UNAVAILABLE")
            schedule.assert_not_called()
            self.assertEqual(self._store().list_active(), [])

    async def test_accepted_request_keeps_the_response_shape(self):
        from unittest.mock import patch

        from features.test_execution import suite_transfers

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "suites"
            root.mkdir()
            self._local_runtime(str(root))
            archive = root / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("payload.txt", "content")

            def close_task(coroutine):
                coroutine.close()

            with (
                patch.object(suite_transfers, "is_config_host_local", return_value=True),
                patch.object(
                    suite_transfers.suite_tasks,
                    "schedule_suite_task",
                    side_effect=close_task,
                ),
            ):
                response = await self._start(SuiteExtractRequest(
                    archive_path=str(archive),
                    extract_dir=str(root),
                    target_dir_name="suite",
                ))

            self.assertEqual(response.status_code, 200, response.body)
            payload = json.loads(response.body)
            self.assertEqual(
                set(payload),
                {"success", "task_id", "message", "archive_path", "target_dir_name"},
            )
            self.assertTrue(payload["success"])
            self.assertEqual(payload["message"], "Extraction started")
            self.assertEqual(payload["archive_path"], str(archive))
            self.assertEqual(payload["target_dir_name"], "suite")
            task = self._store().get(payload["task_id"], "owner-1")
            self.assertEqual(task["kind"], "extract")
            self.assertEqual(task["status"], "queued")
