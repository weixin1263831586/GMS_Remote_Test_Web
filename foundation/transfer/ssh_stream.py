"""Unified external SSH high-speed binary stream engine (Route A).

Replaces slow Python/Paramiko SFTP & third-party `scp.SCPClient` bulk
transfers with native OpenSSH binary streaming (`ssh -o BatchMode=yes
-o Compression=no ...`) for key-authenticated hosts (~95-105 MB/s on 1GbE),
with automatic transparent fallback to high-window pipelined Paramiko SFTP
when password authentication or passphrase-locked keys are used.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundation.proc.processes import open_process_group
from foundation.transfer.uploads import DEFAULT_SSH_TRANSFER_READ_BYTES


logger = logging.getLogger(__name__)

# Only engage native OpenSSH subprocess streaming when the requested range is
# large enough to amortize the SSH handshake.
NATIVE_SSH_MIN_STREAM_BYTES = 16 * 1024 * 1024
_NATIVE_SSH_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_NATIVE_SSH_COOLDOWN_SECONDS = 300.0
_UNAVAILABLE_LOCK = threading.Lock()
_UNAVAILABLE_UNTIL: dict[tuple[str, int, str, tuple[str, ...]], float] = {}
_CTL_DIR: Path | None = None
_CTL_LOCK = threading.Lock()


class NativeSshUnavailableError(RuntimeError):
    """Raised before yielding any bytes when native `ssh` streaming cannot run."""


@dataclass(frozen=True)
class SshEndpoint:
    """Non-sensitive SSH endpoint metadata captured at connection factory time."""

    hostname: str
    port: int = 22
    username: str = ""
    key_filename: tuple[str, ...] = ()
    uses_password: bool = False

    def cache_key(self) -> tuple[str, int, str, tuple[str, ...]]:
        return (self.hostname, int(self.port or 22), self.username, self.key_filename)

    def can_use_native_ssh(self) -> bool:
        if self.uses_password or not self.hostname:
            return False
        if self.hostname.startswith("-"):
            return False
        if shutil.which("ssh") is None:
            return False
        with _UNAVAILABLE_LOCK:
            until = _UNAVAILABLE_UNTIL.get(self.cache_key(), 0.0)
            if until > time.monotonic():
                return False
        return True


def _mark_native_ssh_unavailable(endpoint: SshEndpoint) -> None:
    with _UNAVAILABLE_LOCK:
        _UNAVAILABLE_UNTIL[endpoint.cache_key()] = time.monotonic() + _NATIVE_SSH_COOLDOWN_SECONDS


def _control_socket_path(endpoint: SshEndpoint) -> str | None:
    """Return a short private OpenSSH ControlPath to multiplex parallel slices over 1 handshake."""
    global _CTL_DIR
    if os.name == "nt":
        return None
    with _CTL_LOCK:
        if _CTL_DIR is None:
            path = Path(tempfile.gettempdir()) / f"gms-ssh-ctl-{os.getpid()}"
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(path, 0o700)
            _CTL_DIR = path
    key_hash = hashlib.sha256(repr(endpoint.cache_key()).encode("utf-8")).hexdigest()[:16]
    return str(_CTL_DIR / f"ctl-{key_hash}")


def _build_native_ssh_argv(endpoint: SshEndpoint, remote_command: str) -> list[str]:
    from foundation.ssh_runtime.security import known_hosts_path

    argv = [
        "ssh",
        "-T",
        "-x",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts_path()}",
        "-o", "ConnectTimeout=10",
        "-o", "Compression=no",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=4",
        "-p", str(int(endpoint.port or 22)),
    ]
    ctl_path = _control_socket_path(endpoint)
    if ctl_path:
        argv.extend([
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={ctl_path}",
            "-o", "ControlPersist=60",
        ])
    for key_path in endpoint.key_filename:
        if key_path:
            argv.extend(["-i", str(key_path)])
    target = f"{endpoint.username}@{endpoint.hostname}" if endpoint.username else endpoint.hostname
    argv.extend([target, remote_command])
    return argv


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3)


def stream_ssh_file_native(
    endpoint: SshEndpoint,
    remote_path: str,
    offset: int,
    length: int,
    *,
    chunk_size: int = _NATIVE_SSH_CHUNK_BYTES,
    cancel_event: threading.Event | None = None,
) -> Iterator[bytes]:
    """Stream `[offset, offset + length)` from a remote SSH host via native `ssh`.

    Raises `NativeSshUnavailableError` if native `ssh` cannot authenticate or
    start before any payload bytes are emitted, allowing callers to fall back
    seamlessly to Paramiko SFTP.
    """
    if length <= 0:
        return
    if not endpoint.can_use_native_ssh():
        raise NativeSshUnavailableError("Native OpenSSH binary or key auth unavailable")

    quoted = shlex.quote(remote_path)
    # Use GNU dd iflag=skip_bytes,count_bytes for exact byte-range reads.
    remote_cmd = (
        f"dd if={quoted} bs=1048576 skip={int(offset)} count={int(length)} "
        "iflag=skip_bytes,count_bytes status=none"
    )
    argv = _build_native_ssh_argv(endpoint, remote_cmd)
    read_step = max(64 * 1024, int(chunk_size))

    proc = open_process_group(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    emitted = 0
    try:
        assert proc.stdout is not None
        while emitted < length:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process(proc)
                return
            to_read = min(read_step, length - emitted)
            chunk = proc.stdout.read(to_read)
            if not chunk:
                break
            emitted += len(chunk)
            yield chunk
        proc.stdout.close()
        stderr_data = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
        returncode = proc.wait(timeout=30)
        if returncode != 0:
            if emitted == 0:
                _mark_native_ssh_unavailable(endpoint)
                raise NativeSshUnavailableError(
                    f"Native ssh stream exited {returncode}: {stderr_data[:200]}"
                )
            raise OSError(
                f"Native ssh stream failed mid-transfer (exit={returncode}): {stderr_data[:200]}"
            )
    except BaseException:
        _terminate_process(proc)
        raise


def push_ssh_file_native(
    endpoint: SshEndpoint,
    source: Any,
    remote_path: str,
    *,
    size: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Atomically upload a local file/stream to a remote SSH host via native `ssh`."""
    if not endpoint.can_use_native_ssh():
        raise NativeSshUnavailableError("Native OpenSSH binary or key auth unavailable")

    remote_tmp = f"{remote_path}.gms-upload-{uuid.uuid4().hex}.tmp"
    remote_cmd = (
        f"cat > {shlex.quote(remote_tmp)} && "
        f"mv -f {shlex.quote(remote_tmp)} {shlex.quote(remote_path)}"
    )
    argv = _build_native_ssh_argv(endpoint, remote_cmd)

    opened_handle = None
    if not hasattr(source, "read"):
        source_path = Path(source)
        if size is None:
            size = source_path.stat().st_size
        opened_handle = source_path.open("rb")
        reader = opened_handle
    else:
        reader = source
        with contextlib.suppress(Exception):
            reader.seek(0)

    total = int(size or 0)
    sent = 0
    deadline = (time.monotonic() + float(timeout)) if timeout else None
    proc = open_process_group(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    try:
        assert proc.stdin is not None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("SSH upload cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Native SSH upload timed out")
            chunk = reader.read(_NATIVE_SSH_CHUNK_BYTES)
            if not chunk:
                break
            try:
                proc.stdin.write(chunk)
            except BrokenPipeError as exc:
                if sent == 0:
                    raise NativeSshUnavailableError("Native ssh pipe closed immediately") from exc
                raise OSError("Native ssh upload pipe broken") from exc
            sent += len(chunk)
            if progress_cb is not None:
                progress_cb(sent, total or sent)
        proc.stdin.close()
        stderr_data = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
        returncode = proc.wait(timeout=30)
        if returncode != 0:
            if sent == 0:
                _mark_native_ssh_unavailable(endpoint)
                raise NativeSshUnavailableError(
                    f"Native ssh upload exited {returncode}: {stderr_data[:200]}"
                )
            raise OSError(f"Native ssh upload failed (exit={returncode}): {stderr_data[:200]}")
        return sent
    except BaseException:
        _terminate_process(proc)
        raise
    finally:
        if opened_handle is not None:
            with contextlib.suppress(Exception):
                opened_handle.close()


def upload_via_sftp_pipelined(
    ssh,
    source: Any,
    remote_path: str,
    *,
    size: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    chunk_size: int = DEFAULT_SSH_TRANSFER_READ_BYTES,
) -> int:
    """Upload a file or stream over high-window pipelined Paramiko SFTP (replaces SCPClient)."""
    from foundation.ssh_runtime.connection import open_bulk_sftp_channel

    opened_handle = None
    if not hasattr(source, "read"):
        source_path = Path(source)
        if size is None:
            size = source_path.stat().st_size
        opened_handle = source_path.open("rb")
        reader = opened_handle
    else:
        reader = source
        with contextlib.suppress(Exception):
            reader.seek(0)

    total = int(size or 0)
    sent = 0
    step = max(64 * 1024, int(chunk_size))
    sftp = open_bulk_sftp_channel(ssh)
    try:
        with sftp.open(remote_path, "wb") as remote_file:
            if callable(getattr(remote_file, "set_pipelined", None)):
                remote_file.set_pipelined(True)
            while True:
                chunk = reader.read(step)
                if not chunk:
                    break
                remote_file.write(chunk)
                sent += len(chunk)
                if progress_cb is not None:
                    progress_cb(sent, total or sent)
        return sent
    finally:
        with contextlib.suppress(Exception):
            sftp.close()
        if opened_handle is not None:
            with contextlib.suppress(Exception):
                opened_handle.close()


def upload_via_ssh(
    ssh,
    source: Any,
    remote_path: str,
    *,
    size: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Unified SSH upload entry point: native OpenSSH stream with Paramiko SFTP fallback."""
    endpoint = getattr(ssh, "_gms_ssh_endpoint", None)
    if (
        isinstance(endpoint, SshEndpoint)
        and endpoint.can_use_native_ssh()
        and (size is None or int(size) >= NATIVE_SSH_MIN_STREAM_BYTES)
    ):
        try:
            return push_ssh_file_native(
                endpoint,
                source,
                remote_path,
                size=size,
                progress_cb=progress_cb,
                timeout=timeout,
                cancel_event=cancel_event,
            )
        except NativeSshUnavailableError as exc:
            logger.debug("Falling back to pipelined SFTP upload: %s", exc)
    return upload_via_sftp_pipelined(
        ssh,
        source,
        remote_path,
        size=size,
        progress_cb=progress_cb,
    )
