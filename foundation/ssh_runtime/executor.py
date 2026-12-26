"""Unified SSH execution layer (sync + async + streaming).

同步 ``SSHManager`` 与异步 ``SSHAsyncManager`` 两套实现
行为漂移（stdout/stderr API 混用、``recv_exit_status`` 顺序、tuple 顺序
错位），统一收敛到本模块——整个项目只有这一份 SSH 执行实现：

- :meth:`SSHExecutor.run`          同步执行，返回 :class:`CommandResult`
- :meth:`SSHExecutor.run_async`    线程池执行同一实现（FastAPI async 路由用）
- :meth:`SSHExecutor.run_stream`   异步流式执行，逐行回调，stderr 走
  ``recv_stderr`` API，drain 完成后再取退出码

本模块位于 foundation 层，是 Build / System / Cluster 共用的 SSH 执行
原语（feature 之间禁止互相 import 内部模块，共享实现必须下沉到这里）。
各 feature（Build / System / Cluster）直接 import 本模块。

``SSHManager.execute_command`` / ``SSHAsyncManager`` 只做连接管理与薄委托，
不存在第二份执行语义；所有结果统一为 :class:`CommandResult`。

架构硬规则（由 ``tests/architecture/test_no_regression_rules.py`` 强制）：
业务模块禁止直接调用 ``ssh.exec_command()``——命令执行必须经过本模块
（``SSHExecutor``/``SSHManager.execute_command``），例外仅限本文件与
已登记的 connection-health 原语。直接调用会重新引入 stdout/stderr
channel 窗口互锁死锁与双实现漂移。

See docs/architecture/adr/0004-ssh-execution-boundary.md.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from threading import Event

import paramiko

from foundation.proc.command_result import CommandResult
from foundation.security.redaction import redact_sensitive_text
from foundation.task_runtime.tasks import run_owned_thread
from foundation.tradefed.common_utils import CommonUtils


logger = logging.getLogger(__name__)

_READ_CHUNK = 65536
_POLL_INTERVAL = 0.01
_EXIT_DRAIN_GRACE_SECONDS = 0.05
# 退出状态就绪后允许的尾部 drain 上限——远端在 exit 之后仍持续
# 输出（如派生进程继承 channel）不能把执行器拖住。
_EXIT_TAIL_DRAIN_SECONDS = 10.0
# 单条命令在内存中捕获的每流输出上限；超出部分丢弃并打标记，
# 防止高输出任务把 Controller/Worker 内存打爆。
_MAX_CAPTURED_STREAM_BYTES = 8 * 1024 * 1024
_TRUNCATION_MARKER = "\n...[GMS: output truncated]"


class SSHExecutor:
    """Single execution implementation shared by sync and async managers.

    执行语义（唯一实现，杜绝双实现漂移）：
    1. 先 drain stdout/stderr，再 ``recv_exit_status()``——Paramiko 官方
       警告，大输出场景下先取退出码可能因 channel 窗口耗尽永久等待；
    2. stderr 一律走 ``recv_stderr_ready()/recv_stderr()``，与 stdout 的
       ``recv_ready()/recv()`` 分离——历史实现两个读取任务争抢同一个
       stdout channel，stderr 日志错乱/丢失；
    3. 异常一律折叠为 ``CommandResult(stdout='', stderr=<msg>, code=-1)``，
       调用方统一以 ``code == -1`` 判错，超时保留 ``timed_out=True``
       （流式路径额外回调一条 error 日志）；
    4. 执行结束（成功/超时/取消/异常）都在
       ``finally`` 中关闭 channel。注意这只释放本地 SSH channel 并向远端
       发送 EOF——脱离会话的远端进程（nohup/setsid）不会因此被终止；
       对需要强终止的长任务，应使用可追踪的远端任务/进程组协议，不能
       把"channel 已关闭"等同于"远端进程已退出"；
    5. 总体 deadline 在持续 drain 期间同样生效，退出后的尾部 drain
       与内存中的输出捕获均有上限；可选 ``should_cancel`` 回调提供协作
       式取消（检查点返回 True 时停止执行并关闭 channel）。
    """

    def __init__(
        self,
        exit_tail_drain_seconds: float = _EXIT_TAIL_DRAIN_SECONDS,
        max_captured_stream_bytes: int = _MAX_CAPTURED_STREAM_BYTES,
    ):
        # 默认值即生产语义；测试用小值验证尾部 drain 上限与截断标记。
        self._exit_tail_drain_seconds = float(exit_tail_drain_seconds)
        self._max_captured_stream_bytes = int(max_captured_stream_bytes)

    def run(
        self,
        ssh: paramiko.SSHClient,
        command: str,
        timeout: int = 30,
        get_pty: bool = False,
        should_cancel: Callable[[], bool] | None = None,
        input_text: str | None = None,
        *,
        stdout_sink: Callable[[bytes], object] | None = None,
    ) -> CommandResult:
        """Blocking execution on an established SSH client.

        When a stdout sink is supplied, deliver bytes without retaining them
        in memory. Callers discard the sink if execution fails.

        ``input_text``：命令启动后写入 stdin 的数据（如 ``sudo -S`` 的密
        码行）。写入后立即关闭 stdin 送 EOF，避免远端继续等待输入。
        """
        channel = None
        try:
            _stdin, stdout, _stderr = ssh.exec_command(
                command, timeout=timeout, get_pty=get_pty,
            )
            channel = stdout.channel
            if input_text is not None:
                # sudo -S 等交互输入：写完立即 EOF，不阻塞 drain 循环。
                try:
                    _stdin.write(input_text)
                    _stdin.flush()
                except Exception as exc:
                    logger.warning("[SSH] stdin write failed: %s", exc)
                with suppress(Exception):
                    _stdin.channel.shutdown_write()
            # 缓冲原始字节、结束后整体解码：decode_ssh_output 的
            # utf-8→gbk 兜底链必须作用于完整流，逐 chunk 解码会把跨
            # chunk 的多字节字符误判为非 UTF-8 而产生乱码。
            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []
            stdout_bytes = 0
            stderr_bytes = 0
            stdout_truncated = False
            stderr_truncated = False
            # timeout 非正值曾意味着 deadline=None（无限等待）；任何超时
            # 参数至少钳位到 1s，防止调用方误传 0/负值后命令永不超时。
            deadline = time.monotonic() + max(int(timeout or 0), 1)
            exit_seen_at: float | None = None
            max_captured = self._max_captured_stream_bytes

            def _over_deadline() -> bool:
                # 总体 deadline 在持续 drain 期间同样生效，不能只
                # 在外层轮询处检查——高输出会一直走 recv 分支绕过它。
                return (
                    deadline is not None
                    and exit_seen_at is None
                    and time.monotonic() >= deadline
                )

            def _cancel_requested() -> bool:
                return should_cancel is not None and should_cancel()

            # stdout/stderr share one SSH channel window. Reading one stream to
            # EOF before touching the other can deadlock when the unconsumed
            # stream fills the remote window. Drain both streams concurrently.
            while True:
                made_progress = False
                if channel.recv_ready():
                    data = channel.recv(_READ_CHUNK)
                    if data and stdout_sink is not None:
                        stdout_sink(data)
                    elif data:
                        room = max_captured - stdout_bytes
                        if room > 0:
                            piece = data[:room]
                            stdout_chunks.append(piece)
                            stdout_bytes += len(piece)
                            if len(piece) < len(data):
                                stdout_truncated = True
                        else:
                            stdout_truncated = True
                    made_progress = True
                    if _over_deadline():
                        raise TimeoutError(
                            f"SSH command timed out after {timeout} seconds"
                        )
                    if _cancel_requested():
                        raise RuntimeError("SSH command cancelled by caller")
                if channel.recv_stderr_ready():
                    data = channel.recv_stderr(_READ_CHUNK)
                    if data:
                        room = max_captured - stderr_bytes
                        if room > 0:
                            piece = data[:room]
                            stderr_chunks.append(piece)
                            stderr_bytes += len(piece)
                            if len(piece) < len(data):
                                stderr_truncated = True
                        else:
                            stderr_truncated = True
                    made_progress = True
                    if _over_deadline():
                        raise TimeoutError(
                            f"SSH command timed out after {timeout} seconds"
                        )
                    if _cancel_requested():
                        raise RuntimeError("SSH command cancelled by caller")

                now = time.monotonic()
                if channel.exit_status_ready():
                    if exit_seen_at is None:
                        exit_seen_at = now
                    if (
                        not channel.recv_ready()
                        and not channel.recv_stderr_ready()
                        and now - exit_seen_at >= _EXIT_DRAIN_GRACE_SECONDS
                    ):
                        break
                    if now - exit_seen_at >= self._exit_tail_drain_seconds:
                        # exit 之后仍有数据到达（远端派生进程持有 channel）：
                        # 尾部 drain 到上限为止，避免执行器被无限拖住。
                        logger.warning(
                            "[SSH] tail drain exceeded %.1fs after exit; "
                            "closing channel anyway",
                            self._exit_tail_drain_seconds,
                        )
                        if stdout_sink is not None:
                            raise RuntimeError("SSH byte stream did not finish draining")
                        break
                else:
                    exit_seen_at = None

                if _over_deadline():
                    raise TimeoutError(
                        f"SSH command timed out after {timeout} seconds"
                    )
                if _cancel_requested():
                    raise RuntimeError("SSH command cancelled by caller")
                if not made_progress:
                    time.sleep(_POLL_INTERVAL)

            stdout_text = CommonUtils.decode_ssh_output(b"".join(stdout_chunks))
            stderr_text = CommonUtils.decode_ssh_output(b"".join(stderr_chunks))
            if stdout_truncated:
                stdout_text += _TRUNCATION_MARKER
            if stderr_truncated:
                stderr_text += _TRUNCATION_MARKER
            exit_code = channel.recv_exit_status()
            return CommandResult(
                stdout=stdout_text, stderr=stderr_text, code=exit_code,
                truncated=stdout_truncated or stderr_truncated,
                remote_exit_confirmed=True,
            )
        except Exception as e:
            logger.error(f"[SSH] Command execution error: {redact_sensitive_text(e)}")
            # 返回值与日志同纪律：异常原文可能内嵌凭据，出 SSH 边界前脱敏。
            # 超时和取消没有观察到远端退出码，关闭 channel 不能当作进程已结束。
            return CommandResult(
                stdout="", stderr=redact_sensitive_text(e), code=-1,
                timed_out=isinstance(e, TimeoutError),
                remote_exit_confirmed=False,
            )
        finally:
            # 无论成功、超时、取消还是异常，都释放本地 channel，
            # 不再让调用方认为已结束的命令继续占用 SSH 资源。
            if channel is not None:
                with suppress(Exception):
                    channel.close()

    async def run_async(
        self,
        ssh: paramiko.SSHClient,
        command: str,
        timeout: int = 30,
        get_pty: bool = False,
        input_text: str | None = None,
    ) -> CommandResult:
        """Non-blocking execution for async routes (thread offload)."""
        cancelled = Event()
        return await run_owned_thread(
            self.run, ssh, command, timeout, get_pty, cancelled.is_set, input_text,
            cancel_event=cancelled,
        )

    async def run_stream(
        self,
        ssh: paramiko.SSHClient,
        command: str,
        log_callback: Callable[[str, str], Awaitable[None]],
        timeout: int = 300,
        get_pty: bool = False,
        should_cancel: Callable[[], bool] | None = None,
    ) -> CommandResult:
        """Streaming execution with per-line log callback.

        - ``get_pty=False``（默认）：stdout/stderr 是两条独立流，stderr 行
          以 ``error`` 级别回调；需要 tty 的命令（如 sudo 提示）显式传
          ``get_pty=True``，此时 stderr 合并进 stdout，统一按 ``info`` 回调；
        - 逐行回调的同时捕获全文，结束后返回带 stdout/stderr/exit code
          的 :class:`CommandResult`；
        - 退出状态就绪后仍继续 drain 缓冲数据，避免尾部输出丢失；
        - 超时/取消/异常路径在 ``finally`` 中关闭 channel；持续高
          输出同样受总体 deadline 约束；内存捕获有上限（超出打标记），
          退出后的尾部 drain 有时限。
        """
        logger.info(f"[SSH] Executing command: {redact_sensitive_text(command)[:100]}")
        channel = None
        try:
            from foundation.ssh_runtime.connection import acquire_ssh_async

            _stdin, stdout, _stderr = await acquire_ssh_async(
                ssh.exec_command,
                command,
                get_pty=get_pty,
                timeout=timeout,
                dispose=lambda streams: streams[1].channel.close(),
            )
            channel = stdout.channel
            stdout_capture = bytearray()
            stderr_capture = bytearray()
            stdout_pending = b""
            stderr_pending = b""
            stdout_truncated = False
            stderr_truncated = False
            loop = asyncio.get_running_loop()
            # 与 run() 相同的 timeout 钳位纪律，杜绝无限等待。
            deadline = loop.time() + max(int(timeout or 0), 1)
            exit_seen_at: float | None = None

            def _over_deadline() -> bool:
                # 总体 deadline 在持续 drain 期间同样生效。
                return (
                    deadline is not None
                    and exit_seen_at is None
                    and loop.time() >= deadline
                )

            def _cancel_requested() -> bool:
                return should_cancel is not None and should_cancel()

            max_captured = self._max_captured_stream_bytes

            async def consume_chunk(
                data: bytes, pending: bytes, captured: bytearray, log_type: str,
            ) -> tuple[bytes, bool]:
                room = max_captured - len(captured)
                captured.extend(data[:room])
                pending += data
                while pending:
                    newline = pending.find(b"\n")
                    if newline >= 0:
                        raw, pending = pending[:newline], pending[newline + 1:]
                    elif len(pending) > _READ_CHUNK:
                        # Bound buffering even if the remote emits no newline.
                        # Split before the next complete UTF-8 character.
                        split = _READ_CHUNK
                        while split > 0 and pending[split] & 0xC0 == 0x80:
                            split -= 1
                        split = split or _READ_CHUNK
                        raw, pending = pending[:split], pending[split:]
                    else:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        await log_callback(line, log_type)
                return pending, len(data) > room

            def captured_text(captured: bytearray, truncated: bool) -> str:
                text = captured.decode("utf-8", errors="replace")
                text = "\n".join(line for line in text.split("\n") if line.strip())
                return text + _TRUNCATION_MARKER if truncated else text

            # One loop owns the shared channel and drains both streams. This
            # avoids two relay tasks racing on exit_status_ready() and prevents
            # either stream from exiting before late tail data becomes ready.
            while True:
                made_progress = False
                if channel.recv_ready():
                    data = await run_owned_thread(channel.recv, _READ_CHUNK)
                    if data:
                        stdout_pending, truncated = await consume_chunk(
                            data, stdout_pending, stdout_capture, "info",
                        )
                        stdout_truncated |= truncated
                    made_progress = True
                    if _over_deadline():
                        raise TimeoutError(
                            f"SSH command timed out after {timeout} seconds"
                        )
                    if _cancel_requested():
                        raise RuntimeError("SSH command cancelled by caller")
                if channel.recv_stderr_ready():
                    data = await run_owned_thread(channel.recv_stderr, _READ_CHUNK)
                    if data:
                        stderr_pending, truncated = await consume_chunk(
                            data, stderr_pending, stderr_capture, "error",
                        )
                        stderr_truncated |= truncated
                    made_progress = True
                    if _over_deadline():
                        raise TimeoutError(
                            f"SSH command timed out after {timeout} seconds"
                        )
                    if _cancel_requested():
                        raise RuntimeError("SSH command cancelled by caller")

                now = loop.time()
                if channel.exit_status_ready():
                    if exit_seen_at is None:
                        exit_seen_at = now
                    if (
                        not channel.recv_ready()
                        and not channel.recv_stderr_ready()
                        and now - exit_seen_at >= _EXIT_DRAIN_GRACE_SECONDS
                    ):
                        break
                    if now - exit_seen_at >= self._exit_tail_drain_seconds:
                        # exit 之后仍有数据到达（远端派生进程持有 channel）：
                        # 尾部 drain 到上限为止，避免执行器被无限拖住。
                        logger.warning(
                            "[SSH] stream tail drain exceeded %.1fs after "
                            "exit; closing channel anyway",
                            self._exit_tail_drain_seconds,
                        )
                        break
                else:
                    exit_seen_at = None

                if _over_deadline():
                    raise TimeoutError(
                        f"SSH command timed out after {timeout} seconds"
                    )
                if _cancel_requested():
                    raise RuntimeError("SSH command cancelled by caller")
                if not made_progress:
                    await asyncio.sleep(_POLL_INTERVAL)

            for pending, log_type in ((stdout_pending, "info"), (stderr_pending, "error")):
                line = pending.decode("utf-8", errors="replace").strip()
                if line:
                    await log_callback(line, log_type)

            stdout_text = captured_text(stdout_capture, stdout_truncated)
            stderr_text = captured_text(stderr_capture, stderr_truncated)

            # drain 完成后再取退出码，并移入线程避免阻塞事件循环。
            exit_code = await run_owned_thread(channel.recv_exit_status)
            logger.info(f"[SSH] Command completed with exit code: {exit_code}")
            return CommandResult(
                stdout=stdout_text, stderr=stderr_text, code=exit_code,
                truncated=stdout_truncated or stderr_truncated,
                remote_exit_confirmed=True,
            )

        except Exception as e:
            logger.error(f"[SSH] Error executing command: {redact_sensitive_text(e)}")
            with suppress(Exception):
                await log_callback(f"SSH 执行错误: {redact_sensitive_text(e)}", "error")
            # 同步版 run() 一致：返回值 stderr 也要脱敏，防止凭据
            # 经 features 层流入 API 响应。
            return CommandResult(
                stdout="", stderr=redact_sensitive_text(e), code=-1,
                timed_out=isinstance(e, TimeoutError),
                remote_exit_confirmed=False,
            )
        finally:
            # 无论成功、超时、取消还是异常，都释放本地 channel。
            # 注意：这只是关闭 SSH channel（向远端送 EOF），不能保证
            # 脱离会话的远端进程退出；需要强终止的长任务须使用进程组
            # 级别的远端取消协议。
            if channel is not None:
                with suppress(Exception):
                    await run_owned_thread(channel.close)


# 全局执行器实例（无状态，可在同步与异步上下文共用）
ssh_executor = SSHExecutor()
