from unittest.mock import MagicMock, patch

import pytest

from foundation.ssh_connection import open_ssh_connection, open_ssh_terminal


def test_password_connection_does_not_fall_back_to_controller_keys():
    client = MagicMock()
    with patch("foundation.ssh_connection.paramiko.SSHClient", return_value=client), patch(
        "foundation.ssh_connection.configure_strict_host_keys"
    ) as verify:
        assert open_ssh_connection("host", username="user", password="secret") is client
    verify.assert_called_once_with(client)
    assert client.connect.call_args.kwargs["allow_agent"] is False
    assert client.connect.call_args.kwargs["look_for_keys"] is False


def test_failed_handshake_closes_client():
    client = MagicMock()
    client.connect.side_effect = OSError("offline")
    with patch("foundation.ssh_connection.paramiko.SSHClient", return_value=client), patch(
        "foundation.ssh_connection.configure_strict_host_keys"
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
