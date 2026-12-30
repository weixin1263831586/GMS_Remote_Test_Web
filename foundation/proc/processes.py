from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Generic, TypeVar

from foundation.proc.command_result import CommandResult
from foundation.security.redaction import redact_sensitive_text


try:
    import pty
except ImportError:  # pragma: no cover - non-POSIX fallback
    pty = None


logger = logging.getLogger(__name__)

# Characters retained per stream by the synchronous executors. Head and tail
# share the budget: parsers read the beginning, error causes and progress read
# the end, and the middle of a very large output is what gets dropped.
DEFAULT_MAX_OUTPUT_CHARS = 256 * 1024


_Output = TypeVar("_Output", str, bytes)


class BoundedOutput(Generic[_Output]):
    """Retain the head and tail in the units of the input (characters or bytes)."""

    def __init__(self, empty: _Output, *, head: int, tail: int):
        if min(head, tail) < 0:
            raise ValueError("output limits must be non-negative")
        self.head = empty
        self.tail = empty
        self._head_limit = head
        self._tail_limit = tail
        self._total = 0

    def add(self, chunk: _Output) -> None:
        self._total += len(chunk)
        keep = min(len(chunk), self._head_limit - len(self.head))
        if keep:
            self.head += chunk[:keep]
        if self._tail_limit and keep < len(chunk):
            remainder = chunk[keep:]
            self.tail = (self.tail + remainder)[-self._tail_limit:]

    @property
    def omitted(self) -> int:
        return self._total - len(self.head) - len(self.tail)

    @property
    def truncated(self) -> bool:
        return self.omitted > 0


class _BoundedTextBuffer(BoundedOutput[str]):
    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("max_output_chars must be positive")
        super().__init__("", head=(limit + 1) // 2, tail=limit // 2)

    def text(self) -> str:
        if not self.truncated:
            return self.head + self.tail
        return f"{self.head}\n[output truncated: {self.omitted} characters omitted]\n{self.tail}"


class _BoundedBytesBuffer(BoundedOutput[bytes]):
    """Same retention rule for callers that must not decode binary output."""

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError('max_output_chars must be positive')
        super().__init__(b'', head=(limit + 1) // 2, tail=limit // 2)

    def text(self) -> bytes:  # keeps the shared result-construction call sites
        return self.head + self.tail


def _pump_stream(stream, buffer: _BoundedTextBuffer) -> None:
    """Drain one pipe into a bounded buffer so a fast writer never blocks."""
    if stream is None:
        return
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


def _feed_stdin(stream, payload: str | bytes) -> None:
    try:
        if payload:
            stream.write(payload)
            stream.flush()
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def command_reports_running(output: str | None) -> bool:
    """Return True if a status command's output contains an exact ``RUNNING`` line."""
    return any(line.strip() == 'RUNNING' for line in (output or '').splitlines())


def _stat_fields(pid: int) -> list[str]:
    """Fields after ``comm`` in ``/proc/<pid>/stat``; empty when unavailable."""
    try:
        raw = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
    except OSError:
        return []
    fields = raw.rsplit(')', 1)[-1].split()
    return fields if len(fields) > 19 else []


def process_start_token(pid: int) -> str:
    """Linux start-time token for ``pid``; a reused pid has a different value.

    Empty when the process is gone or ``/proc`` is unavailable, which lets a
    caller treat "no token" as "cannot prove the same process".
    """
    fields = _stat_fields(pid)
    # Field 22 (starttime) is index 19 of the fields that follow comm.
    return fields[19] if fields else ''


def process_is_alive(pid: int) -> bool:
    """True while ``pid`` exists; a permission error still means it exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def process_identity_matches(process_id: str, process_start: str) -> bool:
    """True when a recorded executor identity is still a live process.

    A pid that is gone is a dead executor even if a recorded lease has not
    expired. A live pid must also match its recorded start time, so a reused
    pid is not mistaken for the original executor.
    """
    try:
        pid = int(process_id)
    except (TypeError, ValueError):
        return False
    if not process_is_alive(pid):
        return False
    # A zombie no longer executes anything: an unreaped dead executor must
    # not keep its lease, even though its /proc entry still answers.
    fields = _stat_fields(pid)
    if fields and fields[0] == 'Z':
        return False
    recorded = fields[19] if fields else ''
    current = str(process_start or '')
    if recorded and current:
        return recorded == current
    # A live process with inaccessible start metadata cannot be proven gone.
    return True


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
    input_text: str | bytes | None = None,
) -> CommandResult:
    """Drain both pipes into bounded buffers while watching timeout and cancel.

    Reading happens in pump threads so a command that writes more than a pipe
    buffer can never block, and only ``max_output_chars`` per stream is kept in
    memory. Containers are shared with the caller so a timeout or cancellation
    still returns whatever the command produced before it was killed.
    """
    stdout_buffer, stderr_buffer = bounds['stdout'], bounds['stderr']
    readers = [
        threading.Thread(target=_pump_stream, args=(stream, buf), daemon=True)
        for stream, buf in ((process.stdout, stdout_buffer), (process.stderr, stderr_buffer))
        if stream is not None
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

    return _command_result(process, stdout_buffer, stderr_buffer, cancelled.is_set(), timed_out)


def _command_result(
    process, stdout_buffer: BoundedOutput, stderr_buffer: BoundedOutput,
    cancelled: bool, timed_out: bool,
) -> CommandResult:
    truncated = stdout_buffer.truncated or stderr_buffer.truncated
    if isinstance(stdout_buffer, _BoundedBytesBuffer):
        return CommandResult(
            stdout_bytes=stdout_buffer.text(), stderr_bytes=stderr_buffer.text(),
            code=-1 if (cancelled or timed_out) else process.returncode,
            timed_out=timed_out, truncated=truncated,
        )
    if cancelled:
        return CommandResult(stdout=stdout_buffer.text(), stderr="Command cancelled", code=-1)
    if timed_out:
        return CommandResult(
            stdout=stdout_buffer.text(), stderr="Command timed out", code=-1, timed_out=True,
        )
    return CommandResult(
        stdout=stdout_buffer.text(), stderr=stderr_buffer.text(), code=process.returncode,
        truncated=truncated,
    )


def _result_bounds(max_output_chars: int, *, text: bool = True) -> dict[str, BoundedOutput]:
    buffer = _BoundedTextBuffer if text else _BoundedBytesBuffer
    return {
        'stdout': buffer(max_output_chars),
        'stderr': buffer(max_output_chars),
    }


def open_process_group(
    args: list[str],
    *,
    stdin=None,
    stdout=None,
    stderr=None,
    env: dict[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    text: bool = False,
    bufsize: int = -1,
    close_fds: bool = True,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.Popen:
    """Start an argv process in its own session. The caller owns the handle.

    Short commands that only need a bounded result use ``run_local_command``.
    Streaming readers, console sessions, isolated decoders, device exports and
    long-lived services start here, so a new session and the later group stop
    stay in one place. This function does not accept a shell string.
    """
    options: dict[str, Any] = {
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "start_new_session": True,
        "env": env,
        "cwd": cwd,
        "close_fds": True if pass_fds else close_fds,
    }
    if text:
        options["text"] = True
    if bufsize != -1:
        options["bufsize"] = bufsize
    if pass_fds:
        options["pass_fds"] = pass_fds
    return subprocess.Popen(args, **options)


def run_local_command(
    argv: list[str], timeout: float = 30, *,
    env: dict[str, str] | None = None, cwd: str | None = None,
    cancel_event: threading.Event | None = None,
    pass_fds: tuple[int, ...] = (),
    input_text: str | None = None,
    input_data: str | bytes | None = None,
    discard_output: bool = False,
    text: bool = True,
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
    stdin_payload = input_data if input_data is not None else input_text
    if cancel_event is not None and cancel_event.is_set():
        return CommandResult(stdout="", stderr="Command cancelled", code=-1)
    bounds = _result_bounds(max_output_chars, text=text)
    process = None
    try:
        process = open_process_group(
            argv,
            stdin=subprocess.PIPE if stdin_payload is not None else None,
            stdout=subprocess.DEVNULL if discard_output else subprocess.PIPE,
            stderr=subprocess.DEVNULL if discard_output else subprocess.PIPE,
            text=text,
            env=env,
            cwd=cwd,
            pass_fds=pass_fds,
        )
        return _run_bounded(
            process, timeout=timeout, bounds=bounds,
            cancel_event=cancel_event, input_text=stdin_payload,
        )
    except Exception as exc:
        if process is not None:
            _kill_process_group(process)
        message = redact_sensitive_text(exc)
        if text:
            return CommandResult(
                stdout=bounds['stdout'].text(), stderr=message, code=-1,
            )
        return CommandResult(
            stdout_bytes=bounds['stdout'].text(),
            stderr_bytes=message.encode('utf-8', errors='replace'),
            code=-1,
        )


def run_checked_command(
    argv: list[str], timeout: float = 30, *,
    check: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    text: bool = True,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> CommandResult:
    """Run a local argv command with the ``subprocess.run`` exception contract.

    :func:`run_local_command` folds a timeout and a missing executable into a
    failed result. Call sites that branch on those causes — 504 on timeout, 503
    when a tool is not installed — need them raised, and must not fall back to a
    raw ``subprocess.run`` to get that. This helper applies the same
    process-group, bounded-output and kill-on-timeout handling and raises
    ``subprocess.TimeoutExpired``/``OSError`` like the standard library; with
    ``check=True`` a non-zero exit raises ``CalledProcessError`` carrying the
    captured output.

    ``text=False`` keeps binary output byte-exact in ``stdout_bytes`` /
    ``stderr_bytes`` (git blobs, firmware tooling) under the same retention
    limit.
    """
    bounds = _result_bounds(max_output_chars, text=text)
    process = open_process_group(
        argv,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        env=env,
        cwd=cwd,
    )
    try:
        result = _run_bounded(
            process, timeout=timeout, bounds=bounds, input_text=input_text,
        )
    except Exception:
        _kill_process_group(process)
        raise
    stdout = result.stdout if text else result.stdout_bytes
    stderr = result.stderr if text else result.stderr_bytes
    if result.timed_out:
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr)
    if check and result.code != 0:
        raise subprocess.CalledProcessError(result.code, argv, stdout, stderr)
    return result


def run_output_file(
    argv: list[str],
    output,
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> subprocess.CompletedProcess:
    """Run an argv command and write stdout to an already-open binary file.

    Device exports can be larger than the in-memory capture used by
    ``run_checked_command``. A timeout kills the process group and still
    raises ``subprocess.TimeoutExpired``. A missing executable raises
    ``OSError``.
    """
    process = open_process_group(
        argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE,
        env=env, cwd=cwd,
    )
    try:
        _, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    return subprocess.CompletedProcess(argv, process.returncode if process.returncode is not None else -1, None, stderr)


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
        process = subprocess.Popen(  # noqa: S602  # nosemgrep: gitlab.bandit.B602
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
    use_pty: bool = False,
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
    master_fd: int | None = None
    slave_fd: int | None = None
    tail = b''
    pending = b''

    def deliver(raw: bytes) -> None:
        try:
            on_line(raw.decode('utf-8', errors='replace').rstrip('\r'))
        except Exception:
            logger.debug('Command output listener failed')

    try:
        if use_pty and pty is not None:
            master_fd, slave_fd = pty.openpty()
            process = open_process_group(
                argv, stdout=slave_fd, stderr=slave_fd,
            )
            os.close(slave_fd)
            slave_fd = None
            fd = master_fd
        else:
            process = open_process_group(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            fd = process.stdout.fileno()
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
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
                # A cancellation watcher needs a bounded wait to notice it.
                wait = min(remaining, 0.2) if cancel_event is not None else remaining
                if not selector.select(wait):
                    if cancel_event is None:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    continue
                try:
                    chunk = os.read(fd, 64 * 1024)
                except OSError as exc:
                    if master_fd is not None and exc.errno == errno.EIO:
                        break
                    raise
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
        if slave_fd is not None:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        if master_fd is not None:
            with contextlib.suppress(OSError):
                os.close(master_fd)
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
    process = open_process_group(
        args, stdin=stdin, stdout=stdout, stderr=stderr, env=env,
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
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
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
