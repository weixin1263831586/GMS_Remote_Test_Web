import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from features.devices.utils import DeviceUtils


class DeviceUtilsTests(unittest.TestCase):
    def test_scrcpy_helpers_reject_invalid_device_id(self):
        with self.assertRaises(ValueError):
            DeviceUtils.scrcpy_log_path("SERIAL;rm -rf /")

        with self.assertRaises(ValueError):
            DeviceUtils.scrcpy_process_pattern("bad id")

    def test_build_scrcpy_command_quotes_paths_and_device(self):
        command = DeviceUtils.build_scrcpy_command(
            scrcpy_path="/opt/scrcpy bin/scrcpy",
            device_id="ABC-123",
            ubuntu_user="test user",
            x_offset=1,
            y_offset=2,
            window_width=300,
            window_height=400,
            use_gdm_xauthority_fallback=True,
        )

        self.assertIn("nohup '/opt/scrcpy bin/scrcpy' -s ABC-123", command)
        self.assertNotIn("--no-control", command)
        self.assertNotIn("--stay-awake", command)
        self.assertIn("--window-title ABC-123", command)
        self.assertIn("> /tmp/scrcpy_ABC-123.log 2>&1 &", command)
        self.assertIn("/home/'test user'/.Xauthority", command)

    def test_kill_process_uses_safe_pkill_pattern(self):
        ssh = Mock()

        self.assertTrue(DeviceUtils.kill_process(ssh, "scrcpy.*-s ABC-123"))

        # 统一执行层：走 foundation.ssh_executor（并发 drain），命令本身
        # 仍是 pkill -f -- + shlex.quote 的安全模式。
        from foundation.ssh_executor import ssh_executor

        with unittest.mock.patch.object(ssh_executor, "run") as run_mock:
            self.assertTrue(DeviceUtils.kill_process(ssh, "scrcpy.*-s ABC-123"))
            run_mock.assert_called_once_with(
                ssh, "pkill -f -- 'scrcpy.*-s ABC-123'", timeout=10,
            )

    def test_check_scrcpy_healthy_uses_quoted_pattern_and_log_path(self):
        from foundation.command_result import CommandResult
        from foundation.ssh_executor import ssh_executor

        ssh = Mock()
        command_used = {}

        def fake_run(_ssh, cmd, timeout=0, **_kw):
            command_used["cmd"] = cmd
            return CommandResult(stdout="1234\n", stderr="", code=0)

        with unittest.mock.patch.object(ssh_executor, "run", side_effect=fake_run):
            healthy, pid = DeviceUtils.check_scrcpy_healthy(ssh, "ABC-123")

        self.assertTrue(healthy)
        self.assertEqual(pid, "1234")
        command = command_used["cmd"]
        self.assertIn("pgrep -x scrcpy", command)
        self.assertIn('"/proc/$candidate/cmdline"', command)
        self.assertIn('*" -s ABC-123 "*', command)
        self.assertIn('*" --no-control "*) continue', command)
        self.assertNotIn("pgrep -f", command)
        self.assertIn("tail -c 2048 /tmp/scrcpy_ABC-123.log", command)
        self.assertNotIn("[[", command)
        self.assertIn('case "$state" in R|S|D)', command)
        self.assertIn("(Initial |New )?texture: [0-9]+x[0-9]+", command)
        self.assertIn("Device disconnected|Server disconnected", command)
        self.assertEqual(
            subprocess.run(["dash", "-n", "-c", command], check=False).returncode,
            0,
        )

    def test_scrcpy_video_probe_rejects_handshake_and_disconnected_texture(self):
        from foundation.command_result import CommandResult
        from foundation.ssh_executor import ssh_executor

        simulate = (
            "import ctypes, time; "
            "assert ctypes.CDLL(None).prctl(15, b'scrcpy', 0, 0, 0) == 0; "
            "print('ready', flush=True); time.sleep(15)"
        )

        def run_probe(_ssh, command, **_kwargs):
            result = subprocess.run(["dash", "-c", command], capture_output=True, text=True, timeout=5, check=False)
            return CommandResult(stdout=result.stdout, stderr=result.stderr, code=result.returncode)

        with (
            TemporaryDirectory() as directory,
            subprocess.Popen(
                [sys.executable, "-c", simulate, "-s", "GMS-SCREEN-PROBE"],
                stdout=subprocess.PIPE, text=True,
            ) as process,
        ):
            try:
                self.assertEqual(process.stdout.readline().strip(), "ready")
                log_path = Path(directory) / "cast.log"
                with (
                    unittest.mock.patch.object(DeviceUtils, "scrcpy_log_path", return_value=str(log_path)),
                    unittest.mock.patch.object(ssh_executor, "run", side_effect=run_probe),
                ):
                    log_path.write_text("[server] INFO: Device: test device\nINFO: Renderer: opengl\n")
                    self.assertEqual(DeviceUtils.check_scrcpy_healthy(None, "GMS-SCREEN-PROBE"), (False, None))
                    log_path.write_text("INFO: Initial texture: 450x800\n")
                    self.assertEqual(DeviceUtils.check_scrcpy_healthy(None, "GMS-SCREEN-PROBE"), (True, str(process.pid)))
                    log_path.write_text("INFO: Texture: 450x800\nWARN: Device disconnected\n")
                    self.assertEqual(DeviceUtils.check_scrcpy_healthy(None, "GMS-SCREEN-PROBE"), (False, None))
            finally:
                process.terminate()


if __name__ == "__main__":
    unittest.main()
