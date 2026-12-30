"""Unit tests for the Windows source-side flash dispatcher."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from features.devices import device_lock_manager
from features.firmware import source_flash
from features.firmware.source_flash import (
    SourceFlashError,
    enqueue_task,
    run_source_flash,
    sftp_mkdir_chain,
    wait_result,
    windows_exec,
)


def test_source_ssh_uses_configured_host_port_and_strict_host_keys():
    config = MagicMock()
    config.load_config.return_value = {}
    config.find_device_host_password.return_value = "fixture"
    with (
        patch.object(source_flash.runtime, "config_manager", config),
        patch("paramiko.SSHClient") as factory,
        patch("foundation.ssh_runtime.connection.configure_strict_host_keys") as strict,
    ):
        client = source_flash.open_windows_ssh("tester@source-host:2222")
    config.find_device_host_password.assert_called_once_with("tester@source-host:2222")
    assert client is factory.return_value
    strict.assert_called_once_with(client)
    client.connect.assert_called_once_with(
        "source-host", port=2222, username="tester", password="fixture", timeout=15,
        banner_timeout=15, auth_timeout=15, allow_agent=False, look_for_keys=False,
    )


def _make_ssh():
    ssh = MagicMock()
    stdout = MagicMock()
    stdout.channel.recv_exit_status.return_value = 0
    stdout.read.return_value = b""
    stderr = MagicMock()
    stderr.read.return_value = b""
    ssh.exec_command.return_value = (MagicMock(), stdout, stderr)
    return ssh, stdout, stderr


def _emulate_channel(stdout_bytes: bytes, stderr_bytes: bytes = b"",
                     exit_code: int = 0) -> MagicMock:
    """Mock a channel with one-shot readiness flags and real byte payloads."""

    channel = MagicMock()
    out_pending = [bool(stdout_bytes)]
    err_pending = [bool(stderr_bytes)]

    def _recv_ready() -> bool:
        seen, out_pending[0] = out_pending[0], False
        return seen

    def _recv_stderr_ready() -> bool:
        seen, err_pending[0] = err_pending[0], False
        return seen

    channel.recv_ready.side_effect = _recv_ready
    channel.recv.side_effect = [stdout_bytes] if stdout_bytes else []
    channel.recv_stderr_ready.side_effect = _recv_stderr_ready
    channel.recv_stderr.side_effect = [stderr_bytes] if stderr_bytes else []
    channel.exit_status_ready.return_value = True
    channel.recv_exit_status.return_value = exit_code
    return channel


def _ssh_with_channel(stdout_bytes: bytes, stderr_bytes: bytes = b"",
                      exit_code: int = 0) -> tuple[MagicMock, MagicMock]:
    stdout = MagicMock()
    stdout.channel = _emulate_channel(stdout_bytes, stderr_bytes, exit_code)
    ssh = MagicMock()
    ssh.exec_command.return_value = (MagicMock(), stdout, MagicMock())
    return ssh, stdout


class WindowsExecTests(unittest.TestCase):
    def test_combines_stdout_and_stderr(self) -> None:
        ssh, stdout, _stderr = _make_ssh()
        # 统一执行层：windows_exec 委托 foundation.ssh_runtime.executor.run，
        # mock 伪造的是 channel 级接口（recv_ready/recv/recv_stderr_*）——
        # executor 并发 drain 这两个流，而不是顺序 file.read()。
        # ready 标志必须"一次性"：executor 在 exit 后还会继续轮询
        # recv_ready()/recv_stderr_ready()，恒真 mock 会把 side_effect
        # 列表耗尽（StopIteration）并让整条命令报错。
        channel = stdout.channel
        _out_pending = [True]
        _err_pending = [True]

        def _recv_ready() -> bool:
            seen, _out_pending[0] = _out_pending[0], False
            return seen

        def _recv_stderr_ready() -> bool:
            seen, _err_pending[0] = _err_pending[0], False
            return seen

        channel.recv_ready.side_effect = _recv_ready
        channel.recv.side_effect = [b"out"]
        channel.recv_stderr_ready.side_effect = _recv_stderr_ready
        channel.recv_stderr.side_effect = [b"err"]
        channel.exit_status_ready.return_value = True
        out, code = windows_exec(ssh, "dir", timeout=10)
        self.assertIn("out", out)
        self.assertIn("err", out)
        self.assertEqual(code, 0)


class SftpMkdirChainTests(unittest.TestCase):
    def test_creates_missing_dirs_only(self) -> None:
        sftp = MagicMock()
        sftp.stat.side_effect = [
            FileNotFoundError(),  # C:\
            FileNotFoundError(),  # C:\gms-flash\
            None,  # C:\gms-flash\t1 exists
        ]
        sftp_mkdir_chain(sftp, r"C:\gms-flash\t1")
        self.assertEqual(sftp.mkdir.call_count, 2)
        sftp.mkdir.assert_any_call("C:\\")
        sftp.mkdir.assert_any_call("C:\\gms-flash\\")


class EnqueueTaskTests(unittest.TestCase):
    def test_writes_task_json_with_device(self) -> None:
        ssh = MagicMock()
        sftp = MagicMock()
        sftp.stat.return_value = None  # queue dir exists
        ssh.open_sftp.return_value = sftp
        queue_dir = source_flash.windows_queue_dir("hcq@172.16.14.66")
        self.assertEqual(queue_dir, r"C:\Users\hcq\gms-flash-queue")
        enqueue_task(ssh, queue_dir, "flash-D1-1",
                     r"C:\gms-flash\t1\u.img", device="RK3576GMS1")
        handle = sftp.open.call_args[0][0]
        self.assertEqual(handle, queue_dir + "\\flash-D1-1.json.tmp")
        sftp.rename.assert_called_once_with(handle, queue_dir + "\\flash-D1-1.json")
        # 任务 JSON 必须携带目标设备。
        written = sftp.open.return_value.__enter__.return_value
        self.assertIn('"device"', written.write.call_args[0][0])

    def test_queue_dir_follows_ssh_user(self) -> None:
        self.assertEqual(
            source_flash.windows_queue_dir("wlq@10.0.0.5"),
            r"C:\Users\wlq\gms-flash-queue",
        )

    def test_queue_dir_rejects_username_with_cmd_metacharacters(self) -> None:
        # username 与 device 同级校验：它被插值进 wait_result 的
        # `type "...result.json"` cmd.exe 命令，引号/& 等元字符即注入。
        with self.assertRaises(SourceFlashError) as ctx:
            source_flash.windows_queue_dir('bad"user@10.0.0.5')
        self.assertEqual(ctx.exception.status_code, 422)
        with self.assertRaises(SourceFlashError) as ctx:
            source_flash.windows_queue_dir("a&b@10.0.0.5")
        self.assertEqual(ctx.exception.status_code, 422)
        # 常规域账号字符（点/连字符/下划线）不受影响。
        self.assertEqual(
            source_flash.windows_queue_dir("first.last-win_01@10.0.0.5"),
            r"C:\Users\first.last-win_01\gms-flash-queue",
        )


class WaitResultTests(unittest.TestCase):
    def test_returns_parsed_result(self) -> None:
        ssh, _stdout = _ssh_with_channel(
            json.dumps({"status": "SUCCESS", "log_tail": "ok"}).encode(),
        )

        with patch.object(
            source_flash.time, "sleep", new=lambda _s: None,
        ):
            result = wait_result(ssh, r"C:\Users\hcq\gms-flash-queue",
                                 "flash-D1-1")
        self.assertEqual(result["status"], "SUCCESS")

    def test_raises_on_timeout(self) -> None:
        ssh, _stdout = _ssh_with_channel(b"", exit_code=1)

        calls = {"n": 0}

        def fake_sleep(_s):
            calls["n"] += 1
            if calls["n"] > 3:
                raise KeyboardInterrupt

        with patch.object(
            source_flash.time, "sleep", side_effect=fake_sleep,
        ), self.assertRaises(KeyboardInterrupt):
            wait_result(ssh, r"C:\Users\hcq\gms-flash-queue", "flash-D1-1")

    def test_timeout_keeps_the_device_lock(self) -> None:
        ssh, _stdout = _ssh_with_channel(b"", exit_code=1)

        with patch.object(source_flash.time, "time", side_effect=[0, 10**9]), \
                patch.object(source_flash.time, "sleep", lambda _seconds: None), \
                self.assertRaises(source_flash.SourceFlashError) as caught:
            wait_result(ssh, r"C:\Users\hcq\gms-flash-queue", "flash-D1-1")

        self.assertTrue(caught.exception.retain_device_lock)
        self.assertEqual(caught.exception.stage, "FLASHING")


class RunSourceFlashTests(unittest.TestCase):
    def _live_lease(self, device: str = "D1") -> tuple[str, int]:
        """source_flash 属不可逆执行：begin_remote_execution 在 conftest
        绑定的隔离 DeviceClaimRegistry 上校验活租约，fixture 必须
        真实 acquire 出 lease id/generation，测试结束再 release。"""
        locked, records = device_lock_manager.lock_devices(
            [device],
            "fixture-owner",
            "fixture-owner",
            source_id=f"source-flash:{device}",
            source_type="firmware",
        )
        if not locked:
            self.fail(f"fixture device claim refused: {records}")
        claim = records[0]
        self.addCleanup(
            device_lock_manager.registry.release,
            f"source-flash:{device}",
            device_keys=[f"{device_lock_manager.local_worker_id}:{device}"],
        )
        return str(claim["id"]), int(claim["generation"])

    def test_success_flow_uploads_and_returns_report(self) -> None:
        ssh = MagicMock()
        sftp = MagicMock()
        sftp.stat.return_value = None
        ssh.open_sftp.return_value = sftp
        ssh.exec_command.return_value = (
            MagicMock(),
            MagicMock(),
            MagicMock(),
        )
        # Patch exec_command AFTER capturing the channel-emulating stdout:
        # wait_result's `type` probe must return the SUCCESS result exactly
        # once (one-shot ready flags), then "not found" on later polls.
        success = json.dumps({
            "status": "SUCCESS",
            "log_tail": "Download Firmware Success",
        }).encode()
        stdout = MagicMock()
        stdout.channel = _emulate_channel(success)
        ssh.exec_command.side_effect = [
            (MagicMock(), stdout, MagicMock()),
            # poll 2+: result not written yet — command succeeds, empty stdout
            *(
                (MagicMock(), MagicMock(), MagicMock())
                for _ in range(50)
            ),
        ]

        claim_id, claim_generation = self._live_lease()
        with tempfile.TemporaryDirectory() as tmpdir:
            fw_path = Path(tmpdir) / "update.img"
            fw_path.write_bytes(b"rk-update-img")
            with (
                patch.object(source_flash, "open_windows_ssh", return_value=ssh),
                patch.object(source_flash.time, "sleep", new=lambda _s: None),
            ):
                logs: list[str] = []
                async def collect(msg):
                    logs.append(msg)
                report = asyncio.run(run_source_flash(
                    device="D1",
                    device_host="hcq@172.16.14.66",
                    firmware_path=str(fw_path),
                    authorize=lambda: None,
                    on_log=collect,
                    claim_id=claim_id,
                    claim_generation=claim_generation,
                ))

        self.assertTrue(report.success)
        self.assertEqual(report.stage, "SUCCEEDED")
        self.assertTrue(sftp.open.called)

    def test_failure_raises_source_flash_error(self) -> None:
        ssh = MagicMock()
        sftp = MagicMock()
        sftp.stat.return_value = None
        ssh.open_sftp.return_value = sftp
        failure = json.dumps({
            "status": "FAILED",
            "log_tail": "Download Firmware Fail",
            "error": "",
        }).encode()
        stdout = MagicMock()
        stdout.channel = _emulate_channel(failure)
        ssh.exec_command.side_effect = [
            (MagicMock(), stdout, MagicMock()),
            *(
                (MagicMock(), MagicMock(), MagicMock())
                for _ in range(50)
            ),
        ]

        claim_id, claim_generation = self._live_lease()
        with tempfile.TemporaryDirectory() as tmpdir:
            fw_path = Path(tmpdir) / "update.img"
            fw_path.write_bytes(b"rk-update-img")
            with (
                patch.object(source_flash, "open_windows_ssh", return_value=ssh),
                patch.object(source_flash.time, "sleep", new=lambda _s: None),self.assertRaises(SourceFlashError) as ctx
            ):
                asyncio.run(run_source_flash(
                    device="D1",
                    device_host="hcq@172.16.14.66",
                    firmware_path=str(fw_path),
                    authorize=lambda: None,
                    on_log=None,
                    claim_id=claim_id,
                claim_generation=claim_generation,
            ))
        self.assertEqual(ctx.exception.stage, "FLASHING")

    def test_ambiguous_enqueue_failure_keeps_device_claim(self) -> None:
        claim_id, claim_generation = self._live_lease()
        with (
            patch.object(source_flash, "open_windows_ssh", return_value=MagicMock()),
            patch.object(source_flash, "sftp_upload"),
            patch.object(source_flash, "enqueue_task", side_effect=OSError("connection lost")),
            self.assertRaises(SourceFlashError) as ctx,
        ):
            asyncio.run(run_source_flash(
                device="D1", device_host="tester@192.0.2.10",
                firmware_path="/suite/update.img", authorize=lambda: None,
                claim_id=claim_id, claim_generation=claim_generation,
            ))
        self.assertTrue(ctx.exception.retain_device_lock)

    def test_unconfirmed_source_results_keep_device_claim(self) -> None:
        claim_id, claim_generation = self._live_lease()
        for result in ({"status": "TIMEOUT"}, {"status": "FAILED", "error": "lost GUI"},
                       {"status": "running"}, []):
            with (
                self.subTest(result=result),
                patch.object(source_flash, "open_windows_ssh", return_value=MagicMock()),
                patch.object(source_flash, "sftp_upload"),
                patch.object(source_flash, "enqueue_task"),
                patch.object(source_flash, "wait_result", return_value=result),
                self.assertRaises(SourceFlashError) as ctx,
            ):
                asyncio.run(run_source_flash(
                    device="D1", device_host="tester@192.0.2.10",
                    firmware_path="/suite/update.img", authorize=lambda: None,
                    claim_id=claim_id, claim_generation=claim_generation,
                ))
            self.assertTrue(ctx.exception.retain_device_lock)

    def test_lost_lease_after_upload_prevents_agent_enqueue(self) -> None:
        ssh = MagicMock()
        with (
            patch.object(source_flash, "open_windows_ssh", return_value=ssh),
            patch.object(source_flash, "sftp_upload") as upload,
            patch.object(source_flash, "enqueue_task") as enqueue,
            patch.object(source_flash, "wait_result") as wait,
            self.assertRaisesRegex(RuntimeError, "lease lost"),
        ):
            def authorize():
                raise RuntimeError("lease lost")

            asyncio.run(run_source_flash(
                device="D1", device_host="tester@192.0.2.10",
                firmware_path="/suite/update.img", authorize=authorize,
            ))
        upload.assert_called_once()
        enqueue.assert_not_called()
        wait.assert_not_called()
        ssh.close.assert_called_once()

    def test_ssh_failure_raises(self) -> None:
        with patch.object(
            source_flash,
            "open_windows_ssh",
            side_effect=SourceFlashError(
                "SSH fail", status_code=502, stage="SSH",
            ),
        ), self.assertRaises(SourceFlashError) as ctx:
            asyncio.run(run_source_flash(
                device="D1",
                device_host="hcq@172.16.14.66",
                firmware_path="/suite/update.img",
                authorize=lambda: None,
            ))
        self.assertEqual(ctx.exception.stage, "SSH")


if __name__ == "__main__":
    unittest.main()
