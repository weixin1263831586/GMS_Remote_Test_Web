"""Shared strict SSH connection and interactive channel construction."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import paramiko

from foundation.ssh_pool import close_ssh as close_ssh_resources
from foundation.ssh_pool import remember_derived_channel
from foundation.ssh_security import configure_strict_host_keys
from foundation.uploads import (
    DEFAULT_SSH_TRANSFER_PACKET_BYTES,
    DEFAULT_SSH_TRANSFER_READ_BYTES,
    DEFAULT_SSH_TRANSFER_WINDOW_BYTES,
)


DEFAULT_BULK_SFTP_REKEY_BYTES = pow(2, 40)
DEFAULT_BULK_SFTP_REKEY_PACKETS = pow(2, 40)


def open_ssh_connection(*args, **kwargs) -> paramiko.SSHClient:
    """Open a verified connection; explicitly select password authentication."""
    timeout = kwargs.setdefault("timeout", 10)
    kwargs.setdefault("banner_timeout", timeout)
    kwargs.setdefault("auth_timeout", timeout)
    if kwargs.get("password"):
        kwargs.setdefault("allow_agent", False)
        kwargs.setdefault("look_for_keys", False)
    client = paramiko.SSHClient()
    try:
        configure_strict_host_keys(client)
        client.connect(*args, **kwargs)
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
            return sftp
        except BaseException:
            close_ssh_resources(sftp)
            raise
    return open_sftp_channel(ssh, timeout=timeout)


def stream_sftp_range(
    sftp_file,
    offset: int,
    length: int,
    *,
    read_size: int = DEFAULT_SSH_TRANSFER_READ_BYTES,
    max_concurrent_requests: int = 32,
) -> Iterator[bytes]:
    """Stream `[offset, offset + length)` using bounded pipelined reads.

    For real Paramiko ``SFTPFile`` handles, use ``readv()`` per window instead
    of ``prefetch(file_size=...)``: ``prefetch()`` materializes chunk tables
    from byte 0 up to ``file_size`` and buffers unboundedly, which breaks
    parallel high-offset range reads and risks OOM on multi-GiB firmware images.
    """
    if length <= 0:
        return
    step = max(32 * 1024, int(read_size))
    concurrency = max(1, int(max_concurrent_requests))
    if isinstance(sftp_file, paramiko.SFTPFile) and callable(getattr(sftp_file, "readv", None)):
        pos = offset
        remaining = length
        while remaining > 0:
            window = min(step, remaining)
            chunk = next(
                sftp_file.readv(
                    [(pos, window)],
                    max_concurrent_prefetch_requests=concurrency,
                ),
                b"",
            )
            if not chunk:
                break
            pos += len(chunk)
            remaining -= len(chunk)
            yield chunk
            if len(chunk) != window:
                break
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
