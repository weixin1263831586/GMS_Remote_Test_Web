"""Exercise the actual Paramiko wire protocol against an isolated loopback peer."""
from __future__ import annotations

import secrets
import socket
import stat
import threading
from contextlib import suppress

import paramiko

from foundation.ssh_runtime.connection import open_ssh_connection, sftp_session


class _Peer(paramiko.ServerInterface):
    def __init__(self, password):
        self.password = password

    def check_auth_password(self, username, password):
        if username == 'transport-test' and secrets.compare_digest(password, self.password):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return 'password'

    def check_channel_request(self, kind, _chanid):
        return (paramiko.OPEN_SUCCEEDED if kind == 'session'
                else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED)


class _ReadOnlySFTP(paramiko.SFTPServerInterface):
    def stat(self, path):
        if path != '/probe':
            return paramiko.SFTP_NO_SUCH_FILE
        attrs = paramiko.SFTPAttributes()
        attrs.st_mode = stat.S_IFREG | 0o400
        attrs.st_size = 17
        return attrs


def test_real_strict_ssh_handshake_and_sftp(tmp_path, monkeypatch):
    password = secrets.token_urlsafe(32)
    key = paramiko.RSAKey.generate(2048)
    errors = []
    ready = threading.Event()
    done = threading.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(5)
        host, port = listener.getsockname()
        known_hosts = tmp_path / 'known_hosts'
        known_hosts.write_text(f'[{host}]:{port} {key.get_name()} {key.get_base64()}\n', encoding='utf-8')
        monkeypatch.setenv('GMS_SSH_KNOWN_HOSTS', str(known_hosts))

        def serve():
            transport = None
            channels = []
            try:
                ready.set()
                connection, _ = listener.accept()
                with connection:
                    transport = paramiko.Transport(connection)
                    transport.add_server_key(key)
                    transport.set_subsystem_handler('sftp', paramiko.SFTPServer, _ReadOnlySFTP)
                    transport.start_server(server=_Peer(password))
                    while transport.is_active() and not done.is_set():
                        channel = transport.accept(timeout=0.2)
                        if channel is not None:
                            channels.append(channel)
            except Exception as exc:
                errors.append(exc)
            finally:
                for channel in channels:
                    with suppress(Exception):
                        channel.close()
                if transport is not None:
                    transport.close()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        assert ready.wait(2)
        client = None
        try:
            client = open_ssh_connection(hostname=host, port=port, username='transport-test',
                                         password=password, timeout=5)
            assert client.get_transport().is_authenticated()
            with sftp_session(client, timeout=5) as sftp:
                assert sftp.stat('/probe').st_size == 17
        finally:
            if client is not None:
                client.close()
            done.set()
            worker.join(6)
        assert not worker.is_alive()
        assert not errors
