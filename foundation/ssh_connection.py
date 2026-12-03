"""Shared strict SSH connection and interactive channel construction."""
from __future__ import annotations

import asyncio
import threading
from contextlib import suppress

import paramiko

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


async def acquire_ssh_async(acquire, *args, **kwargs):
    """Dispose a connection that finishes after the async caller is cancelled."""
    lock = threading.Lock()
    cancelled = False
    opened = None

    def connect():
        nonlocal opened
        client = acquire(*args, **kwargs)
        with lock:
            if cancelled:
                if client is not None:
                    with suppress(Exception):
                        client.close()
                return None
            opened = client
        return client

    task = asyncio.create_task(asyncio.to_thread(connect))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with lock:
            cancelled = True
            if opened is not None:
                with suppress(Exception):
                    opened.close()
        def consume(completed):
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(consume)
        raise


async def open_ssh_connection_async(*args, **kwargs) -> paramiko.SSHClient:
    return await acquire_ssh_async(open_ssh_connection, *args, **kwargs)


def open_ssh_terminal(client, *, term="xterm-256color", resize=True):
    """Return an initialized PTY or close the failed channel and client."""
    channel = None
    try:
        channel = client.invoke_shell(term=term)
        channel.setblocking(0)
        if resize:
            channel.resize_pty(width=80, height=24)
        return channel
    except BaseException:
        if channel is not None:
            with suppress(Exception):
                channel.close()
        with suppress(Exception):
            client.close()
        raise
