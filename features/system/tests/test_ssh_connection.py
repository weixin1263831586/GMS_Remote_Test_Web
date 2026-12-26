from unittest.mock import MagicMock, patch

import pytest

from foundation.ssh_runtime.connection import open_ssh_connection, open_ssh_terminal


def test_password_connection_does_not_fall_back_to_controller_keys():
    client = MagicMock()
    with patch("foundation.ssh_runtime.connection.paramiko.SSHClient", return_value=client), patch(
        "foundation.ssh_runtime.connection.configure_strict_host_keys"
    ) as verify:
        assert open_ssh_connection("host", username="user", password="secret") is client
    verify.assert_called_once_with(client)
    assert client.connect.call_args.kwargs["allow_agent"] is False
    assert client.connect.call_args.kwargs["look_for_keys"] is False


def test_failed_handshake_closes_client():
    client = MagicMock()
    client.connect.side_effect = OSError("offline")
    with patch("foundation.ssh_runtime.connection.paramiko.SSHClient", return_value=client), patch(
        "foundation.ssh_runtime.connection.configure_strict_host_keys"
    ), pytest.raises(OSError):
        open_ssh_connection("host")
    client.close.assert_called_once()


def test_failed_pty_initialization_closes_channel_and_connection():
    client = MagicMock()
    channel = client.invoke_shell.return_value
    channel.resize_pty.side_effect = OSError("closed")
    with pytest.raises(OSError):
        open_ssh_terminal(client)
    channel.close.assert_called_once()
    client.close.assert_called_once()


def test_sftp_initialization_failure_closes_channel():
    from foundation.ssh_runtime.connection import open_sftp_channel
    ssh = MagicMock()
    sftp = ssh.open_sftp.return_value
    sftp.get_channel.return_value.settimeout.side_effect = OSError("broken")
    with pytest.raises(OSError):
        open_sftp_channel(ssh, timeout=30)
    sftp.close.assert_called_once()


def test_terminal_acquisition_cancel_closes_late_resources():
    import asyncio
    import threading

    from foundation.ssh_runtime.connection import acquire_ssh_terminal_async

    client, channel = MagicMock(), MagicMock()
    entered, proceed, disposed = threading.Event(), threading.Event(), threading.Event()
    client.close.side_effect = disposed.set

    def acquire():
        entered.set()
        proceed.wait(2)
        return client, channel

    async def run():
        task = asyncio.create_task(acquire_ssh_terminal_async(acquire))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        assert await asyncio.to_thread(disposed.wait, 1)

    asyncio.run(run())
    channel.close.assert_called_once()
    client.close.assert_called_once()


def test_closing_the_transport_closes_a_derived_sftp_channel():
    from foundation.ssh_runtime.pool import close_ssh, remember_derived_channel

    class Transport:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class Channel:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    transport, channel = Transport(), Channel()
    remember_derived_channel(transport, channel)
    close_ssh(transport)
    assert channel.closed is True
    assert transport.closed is True
