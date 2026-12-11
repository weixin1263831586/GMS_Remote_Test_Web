"""Shared strict SSH connection and interactive channel construction."""
from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager, suppress

import paramiko

from foundation.ssh_pool import close_ssh as close_ssh_resources
from foundation.ssh_pool import remember_derived_channel
from foundation.ssh_security import configure_strict_host_keys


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


@contextmanager
def sftp_session(ssh, *, timeout=None):
    """Scope SFTP channel ownership to a synchronous operation."""
    sftp = open_sftp_channel(ssh, timeout=timeout)
    try:
        yield sftp
    finally:
        close_ssh_resources(sftp)
