"""users_api / config_api 已分类失败出口的统一信封契约。

失败响应统一为 ``{success, error, code}``，HTTP 状态与 code 由
foundation.web.error_model 的单一错误码表绑定。未挂 @handle_api_errors 的路由
直接返回 ``ApiError(...).to_response()``；挂了装饰器的路由抛出 ApiError，
由装饰器转换成同一信封。
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import features.users.config_api as config_api
import features.users.users_api as users_api
from features.auth import CurrentUser
from foundation.web.error_model import register_api_error_handler


class _JsonRequest:
    """remove_configured_user 只消费 ``await request.json()``。"""

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def _payload(response) -> dict:
    raw = getattr(response, 'body', None)
    if raw is None:
        raw = response.content
    return json.loads(raw)


def assert_error_envelope(response, status_code, code):
    assert response.status_code == status_code
    payload = _payload(response)
    assert payload['success'] is False
    assert payload['code'] == code
    assert payload['error']
    return payload


def _install_users_runtime(monkeypatch, *, client_hosts=None, running_ip=''):
    config_manager = SimpleNamespace(
        get_runtime_config=lambda: {'client_hosts': dict(client_hosts or {})},
        remove_client_host=lambda ip: True,
    )
    global_state = SimpleNamespace(
        user_states={
            'alice@192.0.2.5': {
                'client_ip': running_ip,
                'running': bool(running_ip),
            },
        }
        if running_ip
        else {},
        user_states_lock=threading.Lock(),
    )
    monkeypatch.setattr(users_api.runtime.get_runtime(), 'config_manager', config_manager)
    monkeypatch.setattr(users_api.runtime.get_runtime(), 'global_state', global_state)


def test_remove_user_rejects_missing_ip(monkeypatch):
    _install_users_runtime(monkeypatch)
    response = asyncio.run(users_api.remove_configured_user(_JsonRequest({})))
    assert_error_envelope(response, 400, 'MALFORMED_REQUEST')


def test_remove_user_unknown_ip_is_not_found(monkeypatch):
    _install_users_runtime(monkeypatch)
    response = asyncio.run(users_api.remove_configured_user(_JsonRequest({'ip': '203.0.113.9'})))
    assert_error_envelope(response, 404, 'NOT_FOUND')


def test_remove_running_user_is_state_conflict(monkeypatch):
    _install_users_runtime(
        monkeypatch,
        client_hosts={'192.0.2.5': 'alice'},
        running_ip='192.0.2.5',
    )
    response = asyncio.run(users_api.remove_configured_user(_JsonRequest({'ip': '192.0.2.5'})))
    assert_error_envelope(response, 409, 'STATE_CONFLICT')


def test_external_services_reject_invalid_url(monkeypatch):
    monkeypatch.delenv('GMS_ASSISTANT_URL', raising=False)
    response = asyncio.run(config_api.update_external_services_config({'gms_assistant_url': 'ftp://example.invalid'}))
    assert_error_envelope(response, 400, 'MALFORMED_REQUEST')


def test_external_services_conflict_when_env_overrides(monkeypatch):
    monkeypatch.setenv('GMS_ASSISTANT_URL', 'https://assistant.example')
    response = asyncio.run(config_api.update_external_services_config({'gms_assistant_url': 'https://assistant.local'}))
    assert_error_envelope(response, 409, 'STATE_CONFLICT')


def test_opengrok_not_configured_is_not_found(monkeypatch):
    monkeypatch.setattr(config_api, 'config_manager', SimpleNamespace(load_config=lambda: {}))
    response = asyncio.run(config_api.get_opengrok_config(object()))
    assert_error_envelope(response, 404, 'NOT_FOUND')


def test_update_config_rejects_unknown_fields():
    response = asyncio.run(config_api.update_config({'theme': 'dark'}))
    payload = assert_error_envelope(response, 400, 'MALFORMED_REQUEST')
    assert 'theme' in payload['error']


def test_static_routes_requires_savable_payload():
    response = asyncio.run(config_api.update_static_routes_config({}))
    assert_error_envelope(response, 400, 'MALFORMED_REQUEST')


def test_static_routes_rejects_non_list_routes(monkeypatch):
    monkeypatch.setattr(config_api, 'config_manager', SimpleNamespace(load_config=lambda: {}))
    response = asyncio.run(config_api.update_static_routes_config({'enabled': False, 'routes': 'nope'}))
    payload = assert_error_envelope(response, 400, 'MALFORMED_REQUEST')
    assert 'routes 必须是数组' in payload['error']


@pytest.fixture
def sidebar_client(monkeypatch):
    monkeypatch.setattr(
        config_api,
        'load_navigation_preferences',
        lambda owner_id: {'order': [], 'visible_pages': []},
    )
    app = FastAPI()
    register_api_error_handler(app)

    @app.middleware('http')
    async def identity(request, call_next):
        request.state.current_user = CurrentUser(id='id-alice', username='alice', role='user')
        request.state.auth_method = 'session'
        return await call_next(request)

    app.include_router(config_api.router)
    with TestClient(app) as client:
        yield client


def test_sidebar_order_rejections_share_the_raised_envelope(sidebar_client):
    empty = sidebar_client.post('/api/sidebar-order', json={})
    assert_error_envelope(empty, 400, 'MALFORMED_REQUEST')
    no_visible = sidebar_client.post(
        '/api/sidebar-order',
        json={'order': ['test'], 'visible_pages': []},
    )
    payload = assert_error_envelope(no_visible, 400, 'MALFORMED_REQUEST')
    assert '至少需要保留一个可见页面' in payload['error']
