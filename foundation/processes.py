from __future__ import annotations

import contextlib
import logging
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable

from foundation.command_result import CommandResult
from foundation.redaction import redact_sensitive_text


logger = logging.getLogger(__name__)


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
    """Kill and reap a process started with its own session."""
    _signal_process_group(process)
    with contextlib.suppress(Exception):
        process.communicate(timeout=1)


def _communicate_cancellable(
    process: subprocess.Popen, timeout: int, cancel_event: threading.Event, input_text: str | None,
) -> CommandResult:
    """Feed stdin and drain both pipes while watching the cancellation signal."""
    finished = threading.Event()
    cancelled = threading.Event()

    def watch_cancel():
        while not finished.wait(0.1):
            if cancel_event.is_set():
                cancelled.set()
                _signal_process_group(process)
                return

    watcher = threading.Thread(target=watch_cancel, daemon=True)
    watcher.start()
    try:
        stdout, stderr = process.communicate(input=input_text, timeout=timeout)
    finally:
        finished.set()
        watcher.join()
    if cancelled.is_set():
        return CommandResult(stderr="Command cancelled", code=-1)
    return CommandResult(stdout=stdout, stderr=stderr, code=process.returncode)


def run_local_command(
    argv: list[str], timeout: int = 30, *,
    env: dict[str, str] | None = None, cwd: str | None = None,
    cancel_event: threading.Event | None = None,
    pass_fds: tuple[int, ...] = (),
    input_text: str | None = None,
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
    """
    if cancel_event is not None and cancel_event.is_set():
        return CommandResult(stdout="", stderr="Command cancelled", code=-1)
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
        if cancel_event is None:
            stdout, stderr = process.communicate(input=input_text, timeout=timeout)
        else:
            return _communicate_cancellable(process, timeout, cancel_event, input_text)
        return CommandResult(
            stdout=stdout, stderr=stderr, code=process.returncode,
        )
    except subprocess.TimeoutExpired:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(stdout="", stderr="Command timed out", code=-1, timed_out=True)
    except Exception as exc:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(stdout="", stderr=redact_sensitive_text(exc), code=-1)


def run_local_shell_command(command: str, timeout: int = 30) -> CommandResult:
    """Run a local shell command and return a :class:`CommandResult`.

    Keep shell-string execution behind this helper so call sites can be audited
    and migrated to argv-based subprocess calls incrementally. 结果类型与
    SSH 侧 ``SSHExecutor`` 一致（``result.stdout``/``result.ok``），本节
    重构后本地与远程执行不再有第二套结果形态。
    """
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
        stdout, stderr = process.communicate(timeout=timeout)
        return CommandResult(
            stdout=stdout, stderr=stderr, code=process.returncode,
        )
    except subprocess.TimeoutExpired:
        if process is not None:
            _kill_process_group(process)
        return CommandResult(stdout="", stderr="Command timed out", code=-1, timed_out=True)
    except Exception as exc:
        return CommandResult(stdout="", stderr=redact_sensitive_text(exc), code=-1)


def run_local_stream(
    argv: list[str], *, timeout: int, on_line: Callable[[str], None],
    tail_bytes: int = 64 * 1024,
) -> CommandResult:
    """Stream merged command output and retain a bounded tail for the result."""
    if tail_bytes < 1:
        raise ValueError('tail_bytes must be positive')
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
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                raise subprocess.TimeoutExpired(argv, timeout)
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
