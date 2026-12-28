import asyncio
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from foundation.proc.processes import (
    open_process_group,
    run_local_command,
    run_local_stream,
    run_output_file,
    start_async_process,
    start_detached_process,
    stop_detached_process,
    terminate_process_tree,
)
from foundation.proc.sync import release_sync_lock, sync_lock_held, try_acquire_sync_lock


class ProcessHelperTests(unittest.TestCase):
    def test_checked_command_exposes_same_exit_code_under_both_result_accessors(self):
        from foundation.proc.processes import run_checked_command

        result = run_checked_command([sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(result.code, 7)
        self.assertEqual(result.returncode, result.code)
        self.assertFalse(result.ok)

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
        with patch("foundation.proc.processes.subprocess.Popen") as popen:
            result = run_local_command([sys.executable, "-c", "import time; time.sleep(30)"], cancel_event=cancel)
            popen.assert_not_called()
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.stderr, "Command cancelled")

    def test_timeout_sets_structured_flag_for_both_command_helpers(self):
        from foundation.proc.processes import run_local_shell_command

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

    def test_open_process_group_starts_a_new_session(self):
        process = Mock()
        with patch("foundation.proc.processes.subprocess.Popen", return_value=process) as popen:
            returned = open_process_group(["true"], stdout=subprocess.DEVNULL)
        self.assertIs(returned, process)
        self.assertEqual(popen.call_args.args[0], ["true"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIs(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_run_output_file_kills_the_group_when_the_write_times_out(self):
        process = Mock(pid=9)
        process.communicate.side_effect = subprocess.TimeoutExpired(["adb"], 1)
        with (
            patch("foundation.proc.processes.open_process_group", return_value=process),
            patch("foundation.proc.processes._kill_process_group") as kill,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            run_output_file(["adb"], Mock(), timeout=1)
        kill.assert_called_once_with(process)
        process.wait.assert_called_once_with(timeout=5)

    def test_start_detached_process_starts_reaper_thread(self):
        process = Mock()
        process.pid = 1234

        with (
            patch("foundation.proc.processes.subprocess.Popen", return_value=process) as popen,
            patch("foundation.proc.processes.threading.Thread") as thread_cls,
        ):
            returned = start_detached_process(["websockify", "6080"], name="websockify_6080")

        self.assertIs(returned, process)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        thread_cls.assert_called_once()
        thread_cls.return_value.start.assert_called_once()

    def test_stop_detached_process_reaps_and_is_idempotent(self):
        process = start_detached_process([sys.executable, "-c", "import time; time.sleep(300)"])
        try:
            stop_detached_process(process)
            self.assertIsNotNone(process.poll())
            stop_detached_process(process)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)

    def test_large_stdout_keeps_head_and_tail_within_the_limit(self):
        result = run_local_command([
            sys.executable, "-c",
            "import sys; sys.stdout.write('A' * 200000 + 'B' * 600000 + 'C' * 200000)",
        ], timeout=60, max_output_chars=4000)
        self.assertTrue(result.ok, result.stderr)
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout), 4000 + 100)
        self.assertTrue(result.stdout.startswith("A" * 100))
        self.assertTrue(result.stdout.endswith("C" * 100))
        self.assertIn("characters omitted", result.stdout)

    def test_small_output_is_returned_verbatim_without_truncation_flag(self):
        result = run_local_command(
            [sys.executable, "-c", "print('ok')"], timeout=30, max_output_chars=1024,
        )
        self.assertEqual(result.stdout, "ok\n")
        self.assertFalse(result.truncated)

    def test_huge_stdout_and_stderr_do_not_deadlock_the_executor(self):
        result = run_local_command([
            sys.executable, "-c",
            "import sys\n"
            "sys.stdout.write('o' * 3000000)\n"
            "sys.stderr.write('e' * 3000000)\n"
            "sys.stdout.flush(); sys.stderr.flush()\n",
        ], timeout=120, max_output_chars=2048, cancel_event=threading.Event())
        self.assertTrue(result.ok, result.stderr)
        self.assertTrue(result.truncated)
        self.assertEqual(len(result.stdout), len(result.stderr))
        self.assertLessEqual(len(result.stdout), 2048 + 100)

    def test_timeout_keeps_partial_output_and_reaps_the_group(self):
        started = time.monotonic()
        result = run_local_command([
            sys.executable, "-c",
            "import sys, time; print('partial', flush=True); time.sleep(60)",
        ], timeout=1, max_output_chars=1024)
        self.assertTrue(result.timed_out)
        self.assertIn("partial", result.stdout)
        self.assertLess(time.monotonic() - started, 20)

    def test_shell_helper_truncates_large_output(self):
        from foundation.proc.processes import run_local_shell_command

        result = run_local_shell_command(
            "head -c 200000 /dev/zero | tr '\\0' 'x'", timeout=60, max_output_chars=1000,
        )
        self.assertTrue(result.ok, result.stderr)
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout), 1000 + 100)

    def test_stream_cancel_event_kills_the_process_and_reports_cancelled(self):
        cancel = threading.Event()
        lines = []
        threading.Timer(0.5, cancel.set).start()
        started = time.monotonic()
        result = run_local_stream(
            [sys.executable, "-c",
             "import time\n"
             "for index in range(600):\n"
             "    print('tick', index, flush=True); time.sleep(0.05)\n"],
            timeout=60, on_line=lines.append, cancel_event=cancel,
        )
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.stderr, "Command cancelled")
        self.assertTrue(lines)
        self.assertLess(time.monotonic() - started, 20)

    def test_stream_cancel_event_set_before_start_skips_process_creation(self):
        cancel = threading.Event()
        cancel.set()
        with patch("foundation.proc.processes.subprocess.Popen") as popen:
            result = run_local_stream(
                [sys.executable, "-c", "print('never')"], timeout=5,
                on_line=lambda _: None, cancel_event=cancel,
            )
            popen.assert_not_called()
        self.assertEqual(result.stderr, "Command cancelled")
        self.assertFalse(result.timed_out)


class AsyncProcessHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_process_uses_group_and_reaps_on_stop(self):
        process = await start_async_process(sys.executable, "-c", "import time; time.sleep(300)")
        try:
            if os.name == "posix":
                self.assertEqual(os.getpgid(process.pid), process.pid)
            await terminate_process_tree(process)
            self.assertIsNotNone(process.returncode)
            await terminate_process_tree(process)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def test_cancellation_during_start_reaps_late_child(self):
        launched = asyncio.Event()
        release = asyncio.Event()
        original = asyncio.create_subprocess_exec
        children = []

        async def delayed(*args, **kwargs):
            process = await original(*args, **kwargs)
            children.append(process)
            launched.set()
            await release.wait()
            return process

        with patch("asyncio.create_subprocess_exec", side_effect=delayed):
            task = asyncio.create_task(start_async_process(
                sys.executable, "-c", "import time; time.sleep(300)"))
            try:
                await asyncio.wait_for(launched.wait(), 5)
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                self.assertIsNotNone(children[0].returncode)
            finally:
                release.set()
                for child in children:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()


def _check_from_child(path, results):
    descriptor = try_acquire_sync_lock(path)
    results.put(descriptor is None)
    if descriptor is not None:
        release_sync_lock(descriptor)


def test_sync_file_lock_blocks_another_process(tmp_path):
    lock = tmp_path / "sync.lock"
    descriptor = try_acquire_sync_lock(lock)
    assert descriptor is not None
    assert sync_lock_held(lock)
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    process = context.Process(target=_check_from_child, args=(lock, queue))
    process.start()
    process.join(timeout=15)
    assert process.exitcode == 0
    assert queue.get(timeout=5) is True
    release_sync_lock(descriptor)
    assert not sync_lock_held(lock)
    again = try_acquire_sync_lock(lock)
    assert again is not None
    release_sync_lock(again)


def test_sync_lock_released_when_owning_process_exits(tmp_path):
    lock = tmp_path / "sync.lock"
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    process = context.Process(target=_exit_with_lock, args=(lock, queue))
    process.start()
    assert queue.get(timeout=10)
    process.join(timeout=15)
    assert process.exitcode == 0
    assert not sync_lock_held(lock)


def _exit_with_lock(path, results):
    descriptor = try_acquire_sync_lock(path)
    results.put(descriptor is not None)
    # Intentionally do not release: process death must clean up the lock.
    return


if __name__ == "__main__":
    unittest.main()
