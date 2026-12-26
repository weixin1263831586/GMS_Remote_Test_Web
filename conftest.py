"""Repository-wide test isolation and cluster port registration."""

import os
from unittest.mock import patch

import pytest


# Isolate deployment settings before importing application modules.
os.environ['GMS_SKIP_RUNTIME_ENV'] = '1'
os.environ['GMS_ENV'] = 'development'
os.environ['GMS_AUTH_REQUIRED'] = 'false'
os.environ['GMS_ASSISTANT_KKAGENT_ENABLED'] = '0'


def _register_test_ports() -> None:
    from bootstrap.dependencies import register_local_worker_port
    from features.cluster import register_cluster_port

    register_cluster_port()
    register_local_worker_port()


_register_test_ports()


@pytest.fixture(autouse=True)
def _isolate_deployment_environment():
    """Restore process environment after every test; production cases opt in locally."""
    with patch.dict(os.environ, {'GMS_ENV': 'development', 'GMS_AUTH_REQUIRED': 'false'}):
        yield


@pytest.fixture(autouse=True)
def _isolate_agent_session_anchor_store(tmp_path, monkeypatch):
    """Keep Agent session data outside the runtime directory."""
    from features.assistant import session_store

    store_path = tmp_path / 'agent_sessions.json'
    monkeypatch.setattr(session_store, 'default_sessions_path', lambda: store_path)
    monkeypatch.setattr(session_store, 'default_transcripts_dir', lambda: tmp_path / 'agent_transcripts')
    yield store_path


# Programs that change this host (services, firewall, routing, power state).
# The Controller host doubles as the vpn-proxy host in production, and a test
# that really shells out to `sudo systemctl stop rk-vpn-proxy` takes the proxy
# and its kill switch down for every client. Mocking is the only supported way;
# a genuinely host-touching test must opt in explicitly.
_PRIVILEGED_PROGRAMS = frozenset({
    'sudo', 'su', 'systemctl', 'service', 'nft', 'iptables', 'ip6tables', 'ufw',
    'reboot', 'poweroff', 'shutdown', 'mount', 'umount',
})


@pytest.fixture(autouse=True)
def _block_privileged_host_commands(monkeypatch):
    """Fail fast instead of letting a test change the running host."""
    if os.environ.get('GMS_ALLOW_PRIVILEGED_TEST_COMMANDS') == '1':
        return

    import subprocess

    real_popen = subprocess.Popen

    def guarded_popen(args, *pargs, **kwargs):
        program = args if isinstance(args, str) else (args[0] if args else '')
        name = os.path.basename(str(program)).split()[0] if program else ''
        if name in _PRIVILEGED_PROGRAMS:
            raise RuntimeError(
                f'test attempted privileged host command {name!r}: mock it, or set '
                'GMS_ALLOW_PRIVILEGED_TEST_COMMANDS=1 for a deliberate host test'
            )
        return real_popen(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', guarded_popen)
