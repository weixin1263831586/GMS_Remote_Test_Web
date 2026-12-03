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
from foundation.command_result import CommandResult
from foundation.outbound import ResolvedOutboundTarget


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


class RemoteSuiteExtractTests(unittest.IsolatedAsyncioTestCase):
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
            response = await extract_test_suite_archive(SuiteExtractRequest(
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


class RemoteSuiteDownloadTests(unittest.IsolatedAsyncioTestCase):
    """回归：远程套件下载的退出码顺序与事件循环阻塞。"""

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


if __name__ == "__main__":
    unittest.main()
