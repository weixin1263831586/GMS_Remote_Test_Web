import json
import unittest
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from features.devices import screens_api
from features.devices import support as device_support
from features.devices.models import DeviceActionRequest
from foundation.proc.command_result import CommandResult


class FakeConfigManager:
    def is_config_host_local(self, _config):
        return False

    def load_config(self):
        return {"ubuntu_host": "192.168.0.2", "ubuntu_user": "test user"}

    def get_ubuntu_user(self, _config):
        return "test user"

    def get_ubuntu_host(self, _config):
        return "192.168.0.2"


class FakeSshManager:
    def __init__(self, *, audio_supported=False, scrcpy_version="", deployed_scrcpy="",
                 android_release=""):
        self.commands = []
        self.audio_supported = audio_supported
        self.scrcpy_version = scrcpy_version
        self.deployed_scrcpy = deployed_scrcpy
        self.android_release = android_release

    @contextmanager
    def optional_connection(self, _config):
        yield object()

    @asynccontextmanager
    async def async_optional_connection(self, config):
        with self.optional_connection(config) as ssh:
            yield ssh

    def execute_command(self, _ssh, command, timeout=None):
        self.commands.append(command)
        if "curl -fL" in command:
            return CommandResult(
                stdout="/home/test user/Software/scrcpy-linux-x86_64-v3.3.4/scrcpy\n",
                stderr="", code=0,
            )
        if command.startswith("curl "):
            return CommandResult(stdout="200", stderr="", code=0)
        if command.startswith("ls -d "):
            return CommandResult(stdout=self.deployed_scrcpy, stderr="", code=0)
        if "--version" in command:
            return CommandResult(stdout=self.scrcpy_version, stderr="", code=0)
        if "ro.build.version.release" in command:
            return CommandResult(stdout=self.android_release, stderr="", code=0)
        if command == "which scrcpy":
            return CommandResult(stdout="/usr/bin/scrcpy\n", stderr="", code=0)
        if "--help" in command:
            return CommandResult(stdout="--no-audio\n" if self.audio_supported else "", stderr="", code=0)
        if "pgrep -f" in command:
            return CommandResult(stdout="RUNNING\n", stderr="", code=0)
        return CommandResult(stdout="", stderr="", code=0)


class DeviceScreensApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_scrcpy_is_rejected_before_launch_on_android_13_plus(self):
        """主机 scrcpy 1.x 无法投屏 Android 13+：不发启动命令，直接给可执行原因。"""
        ssh_manager = FakeSshManager(
            scrcpy_version="scrcpy 1.21 <https://github.com/Genymobile/scrcpy>",
            android_release="17",
        )
        config_manager = FakeConfigManager()
        config_manager.load_config = lambda: {
            "ubuntu_host": "192.168.0.2",
            "ubuntu_user": "test user",
            "scrcpy_path": "/usr/bin/scrcpy",
        }

        with (
            patch.object(screens_api.runtime.get_runtime(), "config_manager", config_manager),
            patch.object(screens_api.runtime.get_runtime(), "ssh_manager", ssh_manager),
            patch.object(
                screens_api.DeviceUtils, "check_scrcpy_healthy", return_value=(False, "not-running"),
            ),
            patch.object(screens_api, "device_fencing_owner_id", return_value="user-id"),
            patch.object(
                device_support,
                "acquire_device_operation_claim",
                return_value=(
                    "operation:scrcpy:test",
                    [{
                        "id": "claim-1",
                        "device_key": "ats-worker-controller:ABC-123",
                        "generation": 1,
                        "owner_id": "user-id",
                    }],
                    None,
                ),
            ),
            patch.object(device_support, "release_device_operation_claim"),
            patch.object(device_support, "audit_device_operation"),
            patch.object(screens_api.asyncio, "sleep", return_value=None),
        ):
            response = await screens_api.show_device_screens(
                DeviceActionRequest(devices=["ABC-123"]),
                SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}),
            )

        body = json.loads(response.body)
        self.assertFalse(body["success"])
        self.assertEqual(body["results"][0]["started"], False)
        self.assertIn("不支持 Android 17", body["results"][0]["error"])
        self.assertIn("scrcpy 2", body["results"][0]["error"])
        self.assertEqual(body["vnc_sessions"], [])
        # 已知不兼容就不该启动（只会再白等一轮轮询）。
        self.assertFalse(any("nohup" in cmd for cmd in ssh_manager.commands))

    async def test_deployed_scrcpy_preferred_when_config_key_is_empty(self):
        """配置缺 scrcpy_path 时要优先用部署目录里的新版，而不是 PATH 上的旧版。"""
        ssh_manager = FakeSshManager(
            audio_supported=True,
            scrcpy_version="scrcpy 3.3.4 <https://github.com/Genymobile/scrcpy>",
            deployed_scrcpy="/home/tester/Software/scrcpy-linux-x86_64-v3.3.4/scrcpy\n",
            android_release="17",
        )
        health_states = iter([
            (False, "not-running"),
            (True, "4321"),
            (True, "4321"),
            (True, "4321"),
        ])

        class DeployedConfigManager(FakeConfigManager):
            def load_config(self):
                return {"ubuntu_host": "192.168.0.2", "ubuntu_user": "tester"}

            def get_ubuntu_user(self, _config):
                return "tester"

        with (
            patch.object(
                screens_api.runtime.get_runtime(), "config_manager", DeployedConfigManager(),
            ),
            patch.object(screens_api.runtime.get_runtime(), "ssh_manager", ssh_manager),
            patch.object(
                screens_api.DeviceUtils,
                "check_scrcpy_healthy",
                side_effect=lambda *_args, **_kw: next(health_states),
            ),
            patch.object(screens_api, "device_fencing_owner_id", return_value="user-id"),
            patch.object(
                device_support,
                "acquire_device_operation_claim",
                return_value=(
                    "operation:scrcpy:test",
                    [{
                        "id": "claim-1",
                        "device_key": "ats-worker-controller:ABC-123",
                        "generation": 1,
                        "owner_id": "user-id",
                    }],
                    None,
                ),
            ),
            patch.object(device_support, "release_device_operation_claim"),
            patch.object(device_support, "audit_device_operation"),
            patch.object(screens_api.asyncio, "sleep", return_value=None),
        ):
            response = await screens_api.show_device_screens(
                DeviceActionRequest(devices=["ABC-123"]),
                SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}),
            )

        body = json.loads(response.body)
        self.assertTrue(body["success"])
        launch = next(cmd for cmd in ssh_manager.commands if "nohup" in cmd)
        self.assertIn("nohup /home/tester/Software/scrcpy-linux-x86_64-v3.3.4/scrcpy", launch)
        self.assertNotIn("nohup scrcpy", launch)

    async def test_scrcpy_requires_explicit_devices(self):
        with (
            patch.object(
                screens_api.runtime.get_runtime(),
                "config_manager",
                FakeConfigManager(),
            ),
            patch.object(
                screens_api.runtime.get_runtime(),
                "ssh_manager",
                FakeSshManager(),
            ),
        ):
            response = await screens_api.show_device_screens(
                DeviceActionRequest(devices=[]),
                SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}),
            )

        body = json.loads(response.body)
        self.assertEqual(response.status_code, 400)
        self.assertIn("explicit device selection", body["error"])

    async def test_scrcpy_probes_websockify_on_loopback(self):
        ssh_manager = FakeSshManager(audio_supported=True)
        health_states = iter([
            (False, "not-running"),
            (True, "9876"),
            (True, "4321"),
            (True, "4321"),
            (True, "4321"),
        ])

        with (
            patch.object(screens_api.runtime.get_runtime(), "config_manager", FakeConfigManager()),
            patch.object(FakeConfigManager, "is_config_host_local", return_value=True),
            patch.object(screens_api, "adb_binary", return_value="/opt/platform tools/adb"),
            patch.object(screens_api.runtime.get_runtime(), "ssh_manager", ssh_manager),
            patch.object(
                screens_api.DeviceUtils,
                "check_scrcpy_healthy",
                side_effect=lambda *_args, **_kw: next(health_states),
            ),
            # fencing 身份接缝改为 device_fencing_owner_id（ADR 0010）：
            # 生产代码不再走 runtime.get_client_id_from_request。
            patch.object(
                screens_api,
                "device_fencing_owner_id",
                return_value="user-id",
            ),
            patch.object(
                device_support,
                "acquire_device_operation_claim",
                return_value=(
                    "operation:scrcpy:test",
                    [
                        {
                            "id": f"claim-{serial}",
                            "device_key": f"ats-worker-controller:{serial}",
                            "generation": 1,
                            "owner_id": "user-id",
                        }
                        for serial in ("ABC-123", "OPEN-456")
                    ],
                    None,
                ),
            ),
            patch.object(device_support, "release_device_operation_claim"),
            patch.object(device_support, "audit_device_operation"),
            patch.object(screens_api.asyncio, "sleep", return_value=None),
        ):
            response = await screens_api.show_device_screens(
                DeviceActionRequest(devices=["ABC-123", "OPEN-456"]),
                SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}),
            )

        body = json.loads(response.body)
        self.assertTrue(body["success"])
        # websockify 只监听 127.0.0.1（浏览器走同源代理），可用性探测必须
        # 对 loopback 发起；对 ubuntu_host 的外部地址探测会误报不可用。
        curl_check = "http://127.0.0.1:6080/vnc.html?resize=scale --connect-timeout 3"
        self.assertTrue(any(curl_check in cmd for cmd in ssh_manager.commands))
        self.assertEqual(body["vnc_sessions"][0]["message"], "VNC view available")
        self.assertEqual(body["results"][1], {
            "device": "OPEN-456", "started": False, "already_running": True,
        })
        # 直连 URL 对浏览器不可达，不再下发。
        self.assertNotIn("url", body["vnc_sessions"][0])
        expected_launch = "'/home/test user/Software/scrcpy-linux-x86_64-v3.3.4/scrcpy' -s ABC-123"
        self.assertTrue(any(expected_launch in cmd for cmd in ssh_manager.commands))
        self.assertFalse(any("-s OPEN-456" in cmd and "nohup " in cmd for cmd in ssh_manager.commands))
        launch = next(cmd for cmd in ssh_manager.commands if "nohup " in cmd and expected_launch in cmd)
        self.assertIn("ADB='/opt/platform tools/adb'", launch)
        self.assertIn("--no-audio", launch)
        self.assertIn("</dev/null", launch)
        self.assertFalse(any("--no-control" in cmd for cmd in ssh_manager.commands))

    def test_scrcpy_crash_after_disconnect_line_reports_crash(self):
        """视频流建立时崩溃也带 Device disconnected，须报崩溃而不是"确认设备在线"。"""
        from foundation.ssh_runtime.executor import ssh_executor

        crash_log = (
            "[server] INFO: Device: [unknown] Android GSI on ARM64 (Android 17)\n"
            "Segmentation fault \n"
            "WARN: Device disconnected\n"
        )
        with patch.object(
            ssh_executor,
            "run",
            return_value=CommandResult(stdout=crash_log, stderr="", code=0),
        ):
            reason = screens_api._scrcpy_log_tail(object(), "ABC-123")

        self.assertIn("段错误", reason)
        self.assertNotIn("确认设备在线", reason)
        self.assertIn("Device disconnected", reason)

    def test_scrcpy_server_incompatibility_is_reported_as_version_mismatch(self):
        """Android 移除了 SurfaceControl.createDisplay：要指出版本不兼容而不是"编码器崩溃"。"""
        from foundation.ssh_runtime.executor import ssh_executor

        incompatible_log = (
            "[server] ERROR: Exception on thread Thread[main,5,main]\n"
            "java.lang.AssertionError: java.lang.NoSuchMethodException: "
            "android.view.SurfaceControl.createDisplay [class java.lang.String, boolean]\n"
            "WARN: Device disconnected\n"
            "Segmentation fault \n"
        )
        with patch.object(
            ssh_executor, "run", return_value=CommandResult(stdout=incompatible_log, stderr="", code=0),
        ):
            reason = screens_api._scrcpy_log_tail(object(), "ABC-123")

        self.assertIn("不兼容", reason)
        self.assertIn("scrcpy 2", reason)
        self.assertNotIn("视频编码器在初始化时崩溃", reason)

    def test_scrcpy_encoder_crash_keeps_the_device_crash_log_command(self):
        """设备端编码器崩溃要给出可直接复制的 logcat 证据命令。"""
        from foundation.ssh_runtime.executor import ssh_executor

        crash_log = (
            "[server] INFO: Device: [unknown] Android GSI on ARM64 (Android 17)\n"
            "Fatal signal 11 (SIGSEGV) in tid 16824 (CodecLooper)\n"
            "Segmentation fault \n"
        )
        with patch.object(
            ssh_executor, "run", return_value=CommandResult(stdout=crash_log, stderr="", code=0),
        ):
            reason = screens_api._scrcpy_log_tail(object(), "ABC-123")

        self.assertIn("编码器", reason)
        self.assertIn("adb -s ABC-123 logcat -d -b crash", reason)

    async def test_scrcpy_window_that_crashes_during_startup_is_not_ready(self):
        with (
            patch.object(
                screens_api.DeviceUtils,
                "check_scrcpy_healthy",
                side_effect=[(True, "4321"), (False, "failed")],
            ) as check,
            patch.object(screens_api, "_scrcpy_log_tail", return_value="scrcpy 发生段错误"),
            patch.object(screens_api.asyncio, "sleep", return_value=None),
        ):
            result = await screens_api._verify_scrcpy_started(object(), "ABC-123", "tester")

        self.assertEqual(result, (False, "scrcpy 发生段错误"))
        self.assertEqual(check.call_count, 2)

    async def test_scrcpy_start_failure_reports_log_reason(self):
        """进程短暂存活但日志无 Connected 时不得误报成功，须带回日志原因。"""
        ssh_manager = FakeSshManager()

        with (
            patch.object(screens_api.runtime.get_runtime(), "config_manager", FakeConfigManager()),
            patch.object(screens_api.runtime.get_runtime(), "ssh_manager", ssh_manager),
            # 健康检查始终不通过：进程虽在但投屏从未就绪。
            patch.object(
                screens_api.DeviceUtils,
                "check_scrcpy_healthy",
                return_value=(False, None),
            ),
            patch.object(
                screens_api,
                "_scrcpy_log_tail",
                return_value="[server] ERROR: Could not open video stream: Device is offline",
            ),
            # fencing 身份接缝改为 device_fencing_owner_id（ADR 0010）：
            # 生产代码不再走 runtime.get_client_id_from_request。
            patch.object(
                screens_api,
                "device_fencing_owner_id",
                return_value="user-id",
            ),
            patch.object(
                device_support,
                "acquire_device_operation_claim",
                return_value=(
                    "operation:scrcpy:test",
                    [{
                        "id": "claim-1",
                        "device_key": "ats-worker-controller:ABC-123",
                        "generation": 1,
                        "owner_id": "user-id",
                    }],
                    None,
                ),
            ),
            patch.object(device_support, "release_device_operation_claim"),
            patch.object(device_support, "audit_device_operation"),
            # 轮询等待不真 sleep，失败路径 8 次轮询立即走完。
            patch.object(screens_api.asyncio, "sleep", return_value=None),
        ):
            response = await screens_api.show_device_screens(
                DeviceActionRequest(devices=["ABC-123"]),
                SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}),
            )

        body = json.loads(response.body)
        self.assertFalse(body["success"])
        self.assertIn("投屏启动失败", body["message"])
        self.assertIn("Device is offline", body["message"])
        self.assertEqual(body["results"][0]["started"], False)
        self.assertIn("Device is offline", body["results"][0]["error"])
        self.assertEqual(body["vnc_sessions"], [])
        self.assertEqual(body["note"], "")

    async def test_ensure_deployed_scrcpy_binary_uses_bounded_mktemp_and_atomic_swap(self):
        """远端 scrcpy 安装须用 mktemp+EXIT 清理、大小上限、SHA-256 校验与暂存目录原子切换。"""
        import subprocess

        ssh_manager = FakeSshManager()
        with patch.object(screens_api.runtime.get_runtime(), "ssh_manager", ssh_manager):
            resolved = await screens_api._ensure_deployed_scrcpy_binary(object(), "test user")

        self.assertEqual(resolved, "/home/test user/Software/scrcpy-linux-x86_64-v3.3.4/scrcpy")
        cmd = ssh_manager.commands[-1]
        self.assertIn("mktemp \"$archive.tmp.XXXXXX\"", cmd)
        self.assertIn("mktemp -d \"$software_root/.scrcpy-stage.XXXXXX\"", cmd)
        self.assertIn("--max-filesize ", cmd)
        self.assertIn("trap '", cmd)
        self.assertIn("mv \"$stage/$scrcpy_dir\" \"$install_dir\"", cmd)
        self.assertNotIn(".tmp.$", cmd)
        syntax = subprocess.run(["sh", "-n", "-c", cmd], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)


if __name__ == "__main__":
    unittest.main()
