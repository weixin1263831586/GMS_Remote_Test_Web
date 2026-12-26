"""Regression tests for the SSH checkout execution boundary."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock, NonCallableMagicMock

import pytest
from paramiko import Channel, SFTPClient, Transport
from paramiko.channel import ChannelFile

from foundation.ssh_runtime.pool import SSHConnectionPool, SSHLeaseExpiredError, close_ssh


def _checkout(pool):
    key = ("host", 22, "user", "credential")
    client = MagicMock()
    client._gms_pool_key = key
    lease = pool.checkout(key, lambda: client, lambda _: True)
    return key, client, lease


def test_released_lease_cannot_execute_or_open_new_resources():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    key, client, first = _checkout(pool)
    cached_execute = first.exec_command
    pool.release(first)
    with pytest.raises(SSHLeaseExpiredError):
        first.exec_command("stale")
    second = pool.checkout(key, lambda: None, lambda _: True)
    with pytest.raises(SSHLeaseExpiredError):
        cached_execute("stale")
    with pytest.raises(SSHLeaseExpiredError):
        first.open_sftp()
    with pytest.raises(SSHLeaseExpiredError):
        first.get_transport()
    with pytest.raises(SSHLeaseExpiredError):
        first._gms_pool_key = ("other", 22, "user", "credential")
    client.exec_command.assert_not_called()
    client.open_sftp.assert_not_called()
    client.get_transport.assert_not_called()
    second.exec_command("current")
    client.exec_command.assert_called_once_with("current")
    pool.release(second)
    pool.close()


def test_raw_return_during_health_check_does_not_close_handoff():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    key, client, first = _checkout(pool)
    pool.release(first)

    def healthy(raw):
        pool.release(raw)
        close_ssh(raw)
        raw.close.assert_not_called()
        return True

    second = pool.checkout(key, lambda: None, healthy)
    assert second is not None
    second.exec_command("current")
    client.exec_command.assert_called_once_with("current")
    client.close.assert_not_called()
    pool.release(second)
    pool.close()
    client.close.assert_called_once_with()


def test_retiring_transport_cannot_be_closed_again_by_raw_caller():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    _, client, lease = _checkout(pool)
    client.close.side_effect = lambda: close_ssh(client)
    close_ssh(lease)
    client.close.assert_called_once_with()


def test_closed_derived_resources_are_fenced_after_pool_reuse():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    key, client, first = _checkout(pool)
    transport = NonCallableMagicMock(spec=Transport)
    channel = NonCallableMagicMock(spec=Channel)
    channel.closed = False
    sftp = NonCallableMagicMock(spec=SFTPClient)
    client.get_transport.return_value = transport
    transport.open_session.return_value = channel
    client.open_sftp.return_value = sftp
    old_transport = first.get_transport()
    old_channel = old_transport.open_session()
    old_sftp = first.open_sftp()
    saved_send = old_channel.send
    saved_put = old_sftp.put
    old_channel.close()
    old_sftp.close()
    pool.release(first)
    second = pool.checkout(key, lambda: None, lambda _: True)
    assert second is not None
    for invoke in (
        lambda: old_transport.open_session(),
        lambda: old_transport.close(),
        lambda: saved_send(b"stale"),
        lambda: saved_put("local", "remote"),
        lambda: old_channel.close(),
        lambda: old_sftp.close(),
    ):
        with pytest.raises(SSHLeaseExpiredError):
            invoke()
    transport.open_session.assert_called_once()
    transport.close.assert_not_called()
    channel.send.assert_not_called()
    channel.close.assert_called_once()
    sftp.put.assert_not_called()
    sftp.close.assert_called_once()
    pool.release(second)
    pool.close()


def test_unclosed_exec_channel_retires_transport_instead_of_reusing_it():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    key, client, first = _checkout(pool)
    channel = NonCallableMagicMock(spec=Channel)
    channel.closed = False
    streams = tuple(NonCallableMagicMock(spec=ChannelFile) for _ in range(3))
    for stream in streams:
        stream.channel = channel
    client.exec_command.return_value = streams
    _, stdout, _ = first.exec_command("current")
    old_channel = stdout.channel
    pool.release(first)
    client.close.assert_called_once()
    assert pool.idle_count == 0
    with pytest.raises(SSHLeaseExpiredError):
        old_channel.recv(32)
    channel.recv.assert_not_called()
    replacement = MagicMock()
    assert pool.checkout(key, lambda: replacement, lambda _: True) is not None


def test_release_during_inflight_call_cannot_reassign_transport():
    pool = SSHConnectionPool(capacity=1, per_target=1)
    key, client, lease = _checkout(pool)
    entered, proceed = Event(), Event()

    def execute(*_args):
        entered.set()
        assert proceed.wait(3)
        return None

    client.exec_command.side_effect = execute
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(lease.exec_command, "current")
        try:
            assert entered.wait(3)
            pool.release(lease)
            client.close.assert_called_once()
            assert pool.idle_count == 0
        finally:
            proceed.set()
        with pytest.raises(SSHLeaseExpiredError):
            pending.result(timeout=3)
    replacement = MagicMock()
    assert pool.checkout(key, lambda: replacement, lambda _: True) is not None
