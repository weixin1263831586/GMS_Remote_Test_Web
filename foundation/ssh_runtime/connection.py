"""Shared strict SSH connection and interactive channel construction."""
from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import paramiko

from foundation.ssh_runtime.pool import close_ssh as close_ssh_resources
from foundation.ssh_runtime.pool import remember_derived_channel
from foundation.ssh_runtime.security import configure_strict_host_keys
from foundation.transfer.ssh_stream import (
    NATIVE_SSH_MIN_STREAM_BYTES,
    NativeSshUnavailableError,
    SshEndpoint,
    stream_ssh_file_native,
)
from foundation.transfer.uploads import (
    DEFAULT_SSH_TRANSFER_PACKET_BYTES,
    DEFAULT_SSH_TRANSFER_READ_BYTES,
    DEFAULT_SSH_TRANSFER_WINDOW_BYTES,
)


logger = logging.getLogger(__name__)

DEFAULT_BULK_SFTP_REKEY_BYTES = pow(2, 40)
DEFAULT_BULK_SFTP_REKEY_PACKETS = pow(2, 40)

_SFTP_FILE_META: weakref.WeakKeyDictionary[object, tuple[SshEndpoint, str]] = (
    weakref.WeakKeyDictionary()
)


def _extract_ssh_endpoint(args: tuple, kwargs: dict) -> SshEndpoint | None:
    hostname = str(kwargs.get("hostname") or (args[0] if len(args) >= 1 else "") or "").strip()
    if not hostname:
        return None
    port_raw = kwargs.get("port", args[1] if len(args) >= 2 else 22)
    try:
        port = int(port_raw or 22)
    except (TypeError, ValueError):
        port = 22
    username = str(kwargs.get("username") or (args[2] if len(args) >= 3 else "") or "").strip()
    key_raw = kwargs.get("key_filename")
    if isinstance(key_raw, str):
        keys: tuple[str, ...] = (key_raw,) if key_raw.strip() else ()
    elif isinstance(key_raw, (list, tuple)):
        keys = tuple(str(item) for item in key_raw if item)
    else:
        keys = ()
    uses_password = bool(kwargs.get("password") or (len(args) >= 4 and args[3]))
    return SshEndpoint(
        hostname=hostname,
        port=port,
        username=username,
        key_filename=keys,
        uses_password=uses_password,
    )


def _bind_bulk_sftp_tracking(sftp, endpoint: SshEndpoint | None) -> None:
    if endpoint is None or not hasattr(sftp, "open"):
        return
    original_open = sftp.open

    def tracked_open(filename, mode="r", bufsize=-1):
        handle = original_open(filename, mode, bufsize)
        if "r" in str(mode):
            with suppress(TypeError):
                _SFTP_FILE_META[handle] = (endpoint, str(filename))
        return handle

    with suppress(AttributeError, TypeError):
        sftp._gms_ssh_endpoint = endpoint
        sftp.open = tracked_open


def open_ssh_connection(*args, **kwargs) -> paramiko.SSHClient:
    """Open a verified connection; explicitly select password authentication."""
    timeout = kwargs.setdefault("timeout", 10)
    kwargs.setdefault("banner_timeout", timeout)
    kwargs.setdefault("auth_timeout", timeout)
    if kwargs.get("password"):
        kwargs.setdefault("allow_agent", False)
        kwargs.setdefault("look_for_keys", False)
    endpoint = _extract_ssh_endpoint(args, kwargs)
    client = paramiko.SSHClient()
    try:
        configure_strict_host_keys(client)
        client.connect(*args, **kwargs)
        if endpoint is not None:
            client._gms_ssh_endpoint = endpoint
        return client
    except BaseException:
        with suppress(Exception):
            client.close()
        raise


async def acquire_ssh_async(acquire, *args, dispose=close_ssh_resources, **kwargs):
    """Dispose a connection that finishes after the async caller is cancelled."""
    lock = threading.Lock()
    cancelled = False
    opened = None

    def connect():
        nonlocal opened
        client = acquire(*args, **kwargs)
        with lock:
            if not cancelled:
                opened = client
                return client
        dispose(client)
        return None

    task = asyncio.create_task(asyncio.to_thread(connect))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with lock:
            cancelled = True
            late = opened

        def consume(completed):
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(consume)
        if late is not None:
            cleanup = asyncio.create_task(asyncio.to_thread(dispose, late))
            cleanup.add_done_callback(consume)
            await asyncio.shield(cleanup)
        raise


def open_ssh_terminal(client, *, term="xterm-256color", resize=True):
    """Return an initialized PTY or close the failed channel and client."""
    channel = None
    try:
        channel = client.invoke_shell(term=term)
        channel.setblocking(0)
        if resize:
            channel.resize_pty(width=80, height=24)
        remember_derived_channel(client, channel)
        return channel
    except BaseException:
        if channel is not None:
            with suppress(Exception):
                channel.close()
        close_ssh_resources(client)
        raise


def close_ssh_terminal_result(result):
    """Dispose a late PTY acquisition (client, channel[, error])."""
    if result:
        close_ssh_resources(result[1])
        close_ssh_resources(result[0])


async def acquire_ssh_terminal_async(acquire):
    return await acquire_ssh_async(acquire, dispose=close_ssh_terminal_result)


def open_sftp_channel(ssh, *, timeout=None):
    """Open a channel; ownership passes to the caller for streaming transfers."""
    sftp = ssh.open_sftp()
    try:
        if timeout is not None:
            sftp.get_channel().settimeout(timeout)
        remember_derived_channel(ssh, sftp)
        return sftp
    except BaseException:
        close_ssh_resources(sftp)
        raise


def open_bulk_sftp_channel(
    ssh,
    *,
    timeout=None,
    window_size: int = DEFAULT_SSH_TRANSFER_WINDOW_BYTES,
    max_packet_size: int = DEFAULT_SSH_TRANSFER_PACKET_BYTES,
    rekey_bytes: int | None = DEFAULT_BULK_SFTP_REKEY_BYTES,
    rekey_packets: int | None = DEFAULT_BULK_SFTP_REKEY_PACKETS,
):
    """Open a high-window SFTP channel when backed by a real Paramiko Transport."""
    get_transport = getattr(ssh, "get_transport", None)
    transport = get_transport() if callable(get_transport) else None
    if isinstance(transport, paramiko.Transport):
        packetizer = getattr(transport, "packetizer", None)
        if packetizer is not None:
            if rekey_bytes is not None:
                packetizer.REKEY_BYTES = rekey_bytes
            if rekey_packets is not None:
                packetizer.REKEY_PACKETS = rekey_packets
        chan = transport.open_session(
            window_size=window_size,
            max_packet_size=max_packet_size,
        )
        try:
            if timeout is not None:
                chan.settimeout(timeout)
            chan.invoke_subsystem("sftp")
            sftp = paramiko.SFTPClient(chan)
        except BaseException:
            close_ssh_resources(chan)
            raise
        try:
            remember_derived_channel(ssh, sftp)
            _bind_bulk_sftp_tracking(sftp, getattr(ssh, "_gms_ssh_endpoint", None))
            return sftp
        except BaseException:
            close_ssh_resources(sftp)
            raise
    return open_sftp_channel(ssh, timeout=timeout)


DEFAULT_SSH_READV_BATCH_BYTES = 32 * 1024 * 1024


def stream_sftp_range(
    sftp_file,
    offset: int,
    length: int,
    *,
    read_size: int = DEFAULT_SSH_TRANSFER_READ_BYTES,
    max_concurrent_requests: int = 64,
    batch_bytes: int = DEFAULT_SSH_READV_BATCH_BYTES,
) -> Iterator[bytes]:
    """Stream `[offset, offset + length)` using bounded pipelined reads.

    For real Paramiko ``SFTPFile`` handles, feed multi-chunk batches into
    ``readv()`` instead of calling ``readv([(pos, step)])`` one chunk at a
    time (which drains the SFTP pipeline on every chunk) or ``prefetch()``
    (which buffers unboundedly from byte 0 and breaks parallel range reads).
    """
    if length <= 0:
        return
    # Route A fast path: stream large ranges via native OpenSSH (`ssh -o BatchMode=yes`)
    # to bypass Paramiko's Python GIL and 32 KiB SFTP packetization (~95-105 MB/s).
    tracked = _SFTP_FILE_META.get(sftp_file)
    if (
        tracked is not None
        and length >= NATIVE_SSH_MIN_STREAM_BYTES
        and tracked[0].can_use_native_ssh()
    ):
        endpoint, remote_path = tracked
        try:
            yield from stream_ssh_file_native(
                endpoint,
                remote_path,
                offset,
                length,
                chunk_size=max(64 * 1024, int(read_size)),
            )
            return
        except NativeSshUnavailableError as exc:
            logger.debug("Native OpenSSH stream unavailable, falling back to SFTP readv: %s", exc)
    step = max(32 * 1024, int(read_size))
    concurrency = max(1, int(max_concurrent_requests))
    # Paramiko SFTPFile.readv() only pipelines up to
    # `max_concurrent_prefetch_requests` 32 KiB packets per call and falls back
    # to synchronous self.read() for any trailing chunks beyond that budget.
    max_pipeline_bytes = concurrency * 32 * 1024
    if isinstance(sftp_file, paramiko.SFTPFile) and callable(getattr(sftp_file, "readv", None)):
        readv_step = min(step, max_pipeline_bytes)
        batch_limit = min(max(readv_step, int(batch_bytes)), max_pipeline_bytes)
        pos = offset
        remaining = length
        while remaining > 0:
            batch_remaining = min(remaining, batch_limit)
            batch: list[tuple[int, int]] = []
            batch_pos = pos
            while batch_remaining > 0:
                window = min(readv_step, batch_remaining)
                batch.append((batch_pos, window))
                batch_pos += window
                batch_remaining -= window
            received_chunks = 0
            for (_chunk_pos, expected_len), chunk in zip(
                batch,
                sftp_file.readv(
                    batch,
                    max_concurrent_prefetch_requests=concurrency,
                ),
                strict=False,
            ):
                received_chunks += 1
                if not chunk:
                    return
                pos += len(chunk)
                remaining -= len(chunk)
                yield chunk
                if len(chunk) != expected_len:
                    return
            if received_chunks < len(batch):
                return
        return
    if offset > 0 or getattr(sftp_file, "_realpos", 0) != offset:
        sftp_file.seek(offset)
    remaining = length
    while remaining > 0:
        chunk = sftp_file.read(min(step, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        yield chunk


@contextmanager
def sftp_session(ssh, *, timeout=None, bulk: bool = False):
    """Scope SFTP channel ownership to a synchronous operation."""
    opener = open_bulk_sftp_channel if bulk else open_sftp_channel
    sftp = opener(ssh, timeout=timeout)
    try:
        yield sftp
    finally:
        close_ssh_resources(sftp)
