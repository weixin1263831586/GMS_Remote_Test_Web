from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from foundation.command_result import CommandResult
from foundation.redaction import redact_sensitive_text


logger = logging.getLogger(__name__)

# Characters retained per stream by the synchronous executors. Head and tail
# share the budget: parsers read the beginning, error causes and progress read
# the end, and the middle of a very large output is what gets dropped.
DEFAULT_MAX_OUTPUT_CHARS = 256 * 1024


class _BoundedTextBuffer:
    """Keep a bounded head and tail of one text stream plus the dropped count."""

    __slots__ = ('_head', '_head_limit', '_tail', '_tail_limit', '_total')

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError('max_output_chars must be positive')
        head_limit = limit // 2 + limit % 2
        self._total = 0
        self._head: list[str] = []
        self._head_limit = head_limit
        self._tail_limit = limit - head_limit
        self._tail = ''

    def add(self, chunk: str) -> None:
        if not chunk:
            return
        self._total += len(chunk)
        head_len = sum(len(part) for part in self._head)
        if head_len < self._head_limit:
            take = chunk[: self._head_limit - head_len]
            self._head.append(take)
            chunk = chunk[len(take):]
        if not chunk:
            return
        if self._tail_limit == 0:
            return
        combined = self._tail + chunk
        self._tail = combined[-self._tail_limit:]

    @property
    def omitted(self) -> int:
        head_len = sum(len(part) for part in self._head)
        return max(0, self._total - head_len - len(self._tail))

    @property
    def truncated(self) -> bool:
        return self.omitted > 0

    def text(self) -> str:
        head = ''.join(self._head)
        if not self.truncated:
            return head + self._tail
        return f"{head}\n[output truncated: {self.omitted} characters omitted]\n{self._tail}"


def _pump_stream(stream, buffer: _BoundedTextBuffer) -> None:
    """Drain one pipe into a bounded buffer so a fast writer never blocks."""
    try:
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            buffer.add(chunk)
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def _feed_stdin(stream, text: str) -> None:
    try:
        if text:
            stream.write(text)
            stream.flush()
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def command_reports_running(output: str | None) -> bool:
    """Return True if a status command's output contains an exact ``RUNNING`` line."""
    return any(line.strip() == 'RUNNING' for line in (output or '').splitlines())


def _signal_process_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception as exc:
        logger.warning("Failed to kill command process group: %s", exc)


def _kill_process_group(process: subprocess.Popen) -> None:
    """Kill and reap a process started with its own session.

    Uses ``wait`` rather than ``communicate``: the pipes may already be owned
    by reader threads, and reaping must not race them.
    """
    _signal_process_group(process)
    with contextlib.suppress(Exception):
        process.wait(timeout=1)


def _run_bounded(
    process: subprocess.Popen,
    *,
    timeout: float,
    bounds: dict[str, _BoundedTextBuffer],
    cancel_event: threading.Event | None = None,
    input_text: str | None = None,
) -> CommandResult:
    """Drain both pipes into bounded buffers while watching timeout and cancel.

    Reading happens in pump threads so a command that writes more than a pipe
    buffer can never block, and only ``max_output_chars`` per stream is kept in
    memory. Containers are shared with the caller so a timeout or cancellation
    still returns whatever the command produced before it was killed.
    """
    stdout_buffer, stderr_buffer = bounds['stdout'], bounds['stderr']
    readers = [
        threading.Thread(target=_pump_stream, args=(process.stdout, stdout_buffer), daemon=True),
        threading.Thread(target=_pump_stream, args=(process.stderr, stderr_buffer), daemon=True),
    ]
    for reader in readers:
        reader.start()
    feeder = None
    if input_text is not None and process.stdin is not None:
        feeder = threading.Thread(target=_feed_stdin, args=(process.stdin, input_text), daemon=True)
        feeder.start()

    finished = threading.Event()
    cancelled = threading.Event()

    def watch_cancel():
        while not finished.wait(0.1):
            if cancel_event.is_set():
                cancelled.set()
                _signal_process_group(process)
                return

    watcher = None
    if cancel_event is not None:
        watcher = threading.Thread(target=watch_cancel, daemon=True)
        watcher.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _signal_process_group(process)
        with contextlib.suppress(Exception):
            process.wait(timeout=5)
    finally:
        finished.set()
        if watcher is not None:
            watcher.join()
        for reader in readers:
            reader.join(timeout=5)
        if feeder is not None:
            feeder.join(timeout=5)

    if cancelled.is_set():
        return CommandResult(stdout=stdout_buffer.text(), stderr="Command cancelled", code=-1)
    if timed_out:
        return CommandResult(
            stdout=stdout_buffer.text(), stderr="Command timed out", code=-1, timed_out=True,
        )
    return CommandResult(
        stdout=stdout_buffer.text(), stderr=stderr_buffer.text(), code=process.returncode,
        truncated=stdout_buffer.truncated or stderr_buffer.truncated,
    )


def _result_bounds(max_output_chars: int) -> dict[str, _BoundedTextBuffer]:
    return {
        'stdout': _BoundedTextBuffer(max_output_chars),
        'stderr': _BoundedTextBuffer(max_output_chars),
    }


def run_local_command(
    argv: list[str], timeout: int = 30, *,
    env: dict[str, str] | None = None, cwd: str | None = None,
    cancel_event: threading.Event | None = None,
    pass_fds: tuple[int, ...] = (),
    input_text: str | None = None,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> CommandResult:
    """Run a local command from an argv list (no shell interpretation).

    Preferred over :func:`run_local_shell_command`: argv form has no shell
    metacharacter surface, so callers cannot accidentally introduce injection
    via unquoted dynamic values. 与 SSH 侧 ``SSHExecutor`` 一致，统一返回
    :class:`CommandResult`，杜绝 ``(stdout, stderr, code)`` 裸 tuple 的
    位置错用。

    ``cancel_event``: optional shutdown signal; when set while the command is
    running, the process group is killed and the result reports a non-zero
    exit with ``stderr='Command cancelled'`` so callers can persist an
    interrupted state instead of orphaning the subprocess.

    ``max_output_chars`` bounds what is retained per stream. Output beyond it
    keeps the head and tail and drops the middle, and the result sets
    ``truncated``; the pipes are still drained completely so a chatty command
    cannot deadlock.
    """
    if cancel_event is not None and cancel_event.is_set():
        return CommandResult(stdout="", stderr="Command cancelled", code=-1)
    bounds = _result_bounds(max_output_chars)
    process = None
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env=env,
            cwd=cwd,
            **({'pass_fds': pass_fds} if pass_fds else {}),
        )
        return _run_bounded(
            process, timeout=timeout, bounds=bounds,
            cancel_event=cancel_event, input_text=input_text,
        )
    except Exception as exc:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(
            stdout=bounds['stdout'].text(), stderr=redact_sensitive_text(exc), code=-1,
        )


def run_local_shell_command(
    command: str, timeout: int = 30, *, max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> CommandResult:
    """Run a local shell command and return a :class:`CommandResult`.

    Keep shell-string execution behind this helper so call sites can be audited
    and migrated to argv-based subprocess calls incrementally. 结果类型与
    SSH 侧 ``SSHExecutor`` 一致（``result.stdout``/``result.ok``），本节
    重构后本地与远程执行不再有第二套结果形态。
    """
    bounds = _result_bounds(max_output_chars)
    process = None
    try:
        # 审计过的 shell-string 边界（见上方 docstring）：调用方负责转义
        # 动态 token，本地 shell 出口收敛在此与 features/build/executor.py
        # 两处；远程执行统一经 SSHExecutor。
        process = subprocess.Popen(  # nosemgrep: gitlab.bandit.B602
            command,
            # Callers use this boundary for audited pipelines/redirection and
            # quote every dynamic token before it reaches the local shell.
            shell=True,  # nosec B602  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        return _run_bounded(process, timeout=timeout, bounds=bounds)
    except Exception as exc:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(
            stdout=bounds['stdout'].text(), stderr=redact_sensitive_text(exc), code=-1,
        )


def run_local_stream(
    argv: list[str], *, timeout: int, on_line: Callable[[str], None],
    tail_bytes: int = 64 * 1024,
    cancel_event: threading.Event | None = None,
) -> CommandResult:
    """Stream merged command output and retain a bounded tail for the result.

    Only ``tail_bytes`` of output is retained and each delivered line is passed
    to ``on_line`` as it arrives, so memory stays bounded regardless of how
    much the command writes. ``cancel_event`` follows the same contract as
    :func:`run_local_command`: the process group is killed and the result
    reports ``stderr='Command cancelled'`` with the tail captured so far.
    """
    if tail_bytes < 1:
        raise ValueError('tail_bytes must be positive')
    if cancel_event is not None and cancel_event.is_set():
        return CommandResult(stdout='', stderr='Command cancelled', code=-1)
    process = None
    tail = b''
    pending = b''

    def deliver(raw: bytes) -> None:
        try:
            on_line(raw.decode('utf-8', errors='replace').rstrip('\r'))
        except Exception:
            logger.debug('Command output listener failed')

    try:
        process = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        fd = process.stdout.fileno()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _kill_process_group(process)
                return CommandResult(
                    stdout=tail.decode('utf-8', errors='replace'),
                    stderr='Command cancelled', code=-1,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            # A cancellation watcher needs a bounded select wait to notice it.
            wait = min(remaining, 0.2) if cancel_event is not None else remaining
            readable, _, _ = select.select([fd], [], [], wait)
            if not readable:
                if cancel_event is None:
                    raise subprocess.TimeoutExpired(argv, timeout)
                continue
            chunk = os.read(fd, 64 * 1024)
            if not chunk:
                break
            tail = (tail + chunk)[-tail_bytes:]
            *lines, pending = (pending + chunk).split(b'\n')
            for line in lines:
                deliver(line)
            if len(pending) >= 64 * 1024:
                deliver(pending)
                pending = b''
        if pending:
            deliver(pending)
        code = process.wait(timeout=max(0, deadline - time.monotonic()))
        return CommandResult(stdout=tail.decode('utf-8', errors='replace'), code=code)
    except subprocess.TimeoutExpired:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(stdout=tail.decode('utf-8', errors='replace'),
                             stderr='Command timed out', code=-1, timed_out=True)
    except Exception as exc:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(stdout=tail.decode('utf-8', errors='replace'),
                             stderr=redact_sensitive_text(exc), code=-1)
    finally:
        if process is not None and process.stdout is not None:
            process.stdout.close()


def start_detached_process(
    args: list[str],
    *,
    stdout=None,
    stderr=None,
    name: str | None = None,
    stdin=None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen:
    """Start a long-lived local process and reap it when it exits."""
    process = subprocess.Popen(
        args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
        env=env,
    )

    def _reap() -> None:
        return_code = process.wait()
        logger.debug("Detached process %s exited with code %s", name or args[0], return_code)

    thread = threading.Thread(
        target=_reap,
        name=f"reap_{name or args[0]}_{process.pid}",
        daemon=True,
    )
    thread.start()
    return process

def stop_detached_process(process: subprocess.Popen, *, timeout: float = 3.0) -> None:
    """Terminate and reap a process started by start_detached_process.

    The child owns its process group. Stop the whole group rather than
    leaving descendants alive; an already exited process is safe to stop
    again. The reaper thread and Popen.wait share Popen's wait lock.
    """
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=timeout)


PROCESS_STOP_GRACE_SECONDS = 5.0


async def terminate_process_tree(process: asyncio.subprocess.Process, *, grace: float = PROCESS_STOP_GRACE_SECONDS) -> None:
    """TERM→grace→KILL 并回收独立进程组。"""
    if process.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    else:  # pragma: no cover - Windows fallback
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:  # pragma: no cover - Windows fallback
        process.kill()
    await process.wait()


async def settle_reader_future(reader: asyncio.Future[Any]) -> None:
    """回收 communicate/gather，避免其异常在 event loop 关闭后泄漏。"""
    if not reader.done():
        # 子进程已在调用前收敛；此时取消仅剩的 pipe reader
        # 比无界等待更稳健，也不会遗留孤儿子进程。
        reader.cancel()
    try:
        await reader
    except asyncio.CancelledError:
        pass
    except Exception:
        # 与正常 cancel 区分：reader 自身异常（pipe 损坏/解码失败等）
        # 直接影响实时分析轨迹与 session replay 的故障定位，必须可观测。
        logger.debug("Subprocess stream reader failed", exc_info=True)


async def start_async_process(*argv: str, **options: Any) -> asyncio.subprocess.Process:
    """Create an independent argv-only subprocess; reclaim cancelled startups."""
    options["start_new_session"] = os.name == "posix"
    pending = asyncio.create_task(asyncio.create_subprocess_exec(*argv, **options))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        try:
            process = await pending
        except Exception:
            logger.debug("Cancelled subprocess startup failed", exc_info=True)
        else:
            draining = asyncio.create_task(process.communicate())
            try:
                await terminate_process_tree(process)
            finally:
                await settle_reader_future(draining)
        raise
