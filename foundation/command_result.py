"""Canonical result shared by local and remote command executors."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandResult:
    """Unified result of one command execution (local or SSH)."""

    stdout: str = ""
    stderr: str = ""
    # Binary callers (``text=False``) read these instead; text callers never do.
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""
    code: int = 0
    timed_out: bool = False
    # Set when the captured output exceeded the executor's retention limit and
    # the middle of the stream was dropped (head and tail are both kept).
    truncated: bool = False

    @property
    def output(self) -> str:
        """stdout/stderr 合并文本（非空段按序拼接），用于日志与错误详情。"""
        return "\n".join(
            value.strip() for value in (self.stdout, self.stderr) if value.strip()
        )

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def returncode(self) -> int:
        """Alias for ``code`` so call sites keep the ``subprocess`` habit.

        Both spellings are the same value; the alias exists so a call site does
        not have to know whether it holds a CommandResult or a CompletedProcess.
        """
        return self.code

