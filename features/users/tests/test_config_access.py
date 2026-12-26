import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.users import config_api
from foundation.proc.command_result import CommandResult
from foundation.web.error_model import register_api_error_handler


def test_shell_defaults_are_available_without_exposing_admin_configuration(monkeypatch):
    monkeypatch.setenv('GMS_AUTH_REQUIRED', 'true')
    monkeypatch.setattr(config_api, '_config_view', lambda _request: {
        'effective_ubuntu_user': 'tester', 'effective_suites_path': '/suites', 'local_server': 'me@192.0.2.1',
        'client_hosts': {'private': 'other'}, 'device_hosts': ['private-host'],
        'wifi': {'ssid': 'lab', 'password': 'private-password', 'has_password': True},
    })
    app = FastAPI()

    @app.middleware('http')
    async def authenticate(request, call_next):
        request.state.current_user = CurrentUser(id='user', username='tester', role='user')
        request.state.auth_method = 'session'
        return await call_next(request)

    app.include_router(config_api.router)
    with TestClient(app) as client:
        assert client.get('/api/config/read').status_code == 403
        response = client.get('/api/config/client')
    assert response.status_code == 200
    assert response.json()['effective_suites_path'] == '/suites'
    assert 'client_hosts' not in response.json()
    assert 'device_hosts' not in response.json()
    assert 'private-password' not in response.text
    assert response.json()['wifi']['password'] == ''


def test_opengrok_config_requires_authenticated_user(monkeypatch):
    monkeypatch.setenv('GMS_AUTH_REQUIRED', 'true')
    app = FastAPI()
    app.include_router(config_api.router)
    with TestClient(app) as client:
        assert client.get('/api/config/opengrok').status_code == 401


def test_opengrok_config_served_in_dev_mode(monkeypatch):
    monkeypatch.delenv('GMS_AUTH_REQUIRED', raising=False)

    class FakeConfigManager:
        def load_config(self):
            return {'opengrok': {'base_url': 'http://opengrok.local/source', 'project': 'gms'}}

    monkeypatch.setattr(config_api, 'config_manager', FakeConfigManager())
    app = FastAPI()
    app.include_router(config_api.router)
    with TestClient(app) as client:
        response = client.get('/api/config/opengrok')
    assert response.status_code == 200
    assert response.json()['data']['base_url'] == 'http://opengrok.local/source'


@pytest.mark.parametrize(('state', 'ips', 'status', 'expected'), [
    ('Running', ['fd7a:115c:a1e0::1', '100.64.0.42'], 200, 'https://100.64.0.42:5001'),
    ('NeedsLogin', ['100.64.0.42'], 503, 'sudo tailscale up'),
    ('NeedsMachineAuth', [], 503, '批准 Controller 设备接入'),
    ('Stopped', [], 503, 'Tailscale 已停止'),
])
def test_tailscale_status_uses_daemon_state_without_exposing_login_data(monkeypatch, state, ips, status, expected):
    monkeypatch.setenv('GMS_AUTH_REQUIRED', 'true')
    monkeypatch.setenv('GMS_PORT', '5001')
    monkeypatch.setenv('GMS_TAILSCALE_SCHEME', 'https')
    probes = []

    def read_status(command, **kwargs):
        probes.append(command)
        return CommandResult(code=0, stdout=json.dumps({
            'BackendState': state, 'TailscaleIPs': ips,
            'AuthURL': 'https://login.tailscale.com/a/fixture-link',
        }))

    monkeypatch.setattr(config_api, 'run_checked_command', read_status)
    app = FastAPI()
    register_api_error_handler(app)

    @app.middleware('http')
    async def authenticate(request, call_next):
        request.state.current_user = CurrentUser(id='user', username='tester', role='user')
        request.state.auth_method = 'session'
        return await call_next(request)

    app.include_router(config_api.router)
    with TestClient(app) as client:
        assert client.post('/api/tailscale/ensure').status_code == 403
        response = client.get('/api/tailscale/status')
    assert probes == [['tailscale', 'status', '--json', '--peers=false']]
    assert response.status_code == status
    assert 'fixture-link' not in response.text
    if status == 200:
        assert response.json() == {'success': True, 'public_url': expected, 'connected': True}
    else:
        payload = response.json()
        assert payload['code'] == 'DEPENDENCY_UNAVAILABLE'
        assert expected in payload['error']
        assert payload['next_actions'][0]['action']
