import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from foundation.processes import run_local_command, run_local_stream, start_detached_process


class ProcessHelperTests(unittest.TestCase):
    def test_local_command_isolates_environment_and_working_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"GMS_PROCESS_PARENT_MARKER": "parent"}):
            result = run_local_command([
                sys.executable, "-c",
                "import os; print(os.getcwd()); print(os.getenv('GMS_PROCESS_FIXTURE')); print(os.getenv('GMS_PROCESS_PARENT_MARKER'))",
            ], env={"GMS_PROCESS_FIXTURE": "isolated"}, cwd=directory)
            self.assertTrue(result.ok, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [directory, "isolated", "None"])

    def test_cancel_event_kills_running_process_and_reports_cancelled(self):
        cancel = threading.Event()
        threading.Timer(1.0, cancel.set).start()
        started = time.monotonic()
        result = run_local_command(
            [sys.executable, "-c", "print('child started', flush=True); import time; time.sleep(300)"],
            timeout=120, cancel_event=cancel,
        )
        elapsed = time.monotonic() - started
        self.assertFalse(result.ok)
        self.assertEqual(result.stderr, "Command cancelled")
        # 取消事件触发后 ~1s 内中止，而不是等满 timeout。
        self.assertLess(elapsed, 10)

    def test_cancel_event_set_before_start_still_reports_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        with patch("foundation.processes.subprocess.Popen") as popen:
            result = run_local_command([sys.executable, "-c", "import time; time.sleep(30)"], cancel_event=cancel)
            popen.assert_not_called()
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.stderr, "Command cancelled")

    def test_timeout_sets_structured_flag_for_both_command_helpers(self):
        from foundation.processes import run_local_shell_command

        result = run_local_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1,
                                   cancel_event=threading.Event())
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        result = run_local_shell_command("sleep 30", timeout=0.1)
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)

    def test_cancel_event_unset_keeps_plain_communicate_contract(self):
        result = run_local_command([sys.executable, "-c", "print('done')"], timeout=30,
                                   cancel_event=threading.Event())
        self.assertTrue(result.ok)
        self.assertIn("done", result.stdout)

    def test_cancellable_command_delivers_full_stdin_to_a_slow_reader(self):
        payload = "value\n" * 50_000
        result = run_local_command([
            sys.executable, "-c",
            "import sys, time; time.sleep(1.1); print(len(sys.stdin.read()))",
        ], input_text=payload, timeout=5, cancel_event=threading.Event())
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(result.stdout.strip(), str(len(payload)))

    def test_stream_reports_unterminated_line_and_bounds_retained_output(self):
        lines = []
        result = run_local_stream(
            [sys.executable, "-c", "print('x' * 512); print('progress 50%', end='')"],
            timeout=5, on_line=lines.append, tail_bytes=32,
        )
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(lines, ["x" * 512, "progress 50%"])
        self.assertEqual(len(result.stdout), 32)
        self.assertTrue(result.stdout.endswith("progress 50%"))

    def test_stream_times_out_with_pending_line(self):
        result = run_local_stream(
            [sys.executable, "-c", "import time; print('progress', end='', flush=True); time.sleep(30)"],
            timeout=1, on_line=lambda _: None,
        )
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        self.assertEqual(result.stdout, "progress")

    def test_start_detached_process_starts_reaper_thread(self):
        process = Mock()
        process.pid = 1234

        with (
            patch("foundation.processes.subprocess.Popen", return_value=process) as popen,
            patch("foundation.processes.threading.Thread") as thread_cls,
        ):
            returned = start_detached_process(["websockify", "6080"], name="websockify_6080")

        self.assertIs(returned, process)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        thread_cls.assert_called_once()
        thread_cls.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
