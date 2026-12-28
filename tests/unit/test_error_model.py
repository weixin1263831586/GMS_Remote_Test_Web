"""foundation/web/error_model.py 与 foundation/web/errors.py 的全局错误模型回归测试。"""

import asyncio
import json
import sqlite3
import unittest
from unittest.mock import Mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from foundation.web.error_model import API_ERROR_CODES, ApiError, register_api_error_handler
from foundation.web.errors import handle_api_errors


class ApiErrorCodeTableTests(unittest.TestCase):
    def test_status_mapping_matches_review_contract(self):
        # Infrastructure failures use their semantic status instead of 500.
        self.assertEqual(API_ERROR_CODES['MALFORMED_REQUEST'], 400)
        self.assertEqual(API_ERROR_CODES['UNAUTHENTICATED'], 401)
        self.assertEqual(API_ERROR_CODES['FORBIDDEN'], 403)
        self.assertEqual(API_ERROR_CODES['NOT_FOUND'], 404)
        self.assertEqual(API_ERROR_CODES['STATE_CONFLICT'], 409)
        self.assertEqual(ApiError.payload_too_large('too large').status_code, 413)
        self.assertEqual(API_ERROR_CODES['INVALID_SEMANTICS'], 422)
        self.assertEqual(ApiError.rate_limited('retry later').status_code, 429)
        self.assertEqual(API_ERROR_CODES['INTERNAL_ERROR'], 500)
        self.assertEqual(API_ERROR_CODES['UPSTREAM_FAILURE'], 502)
        self.assertEqual(API_ERROR_CODES['DEPENDENCY_UNAVAILABLE'], 503)
        self.assertEqual(API_ERROR_CODES['DEPENDENCY_TIMEOUT'], 504)

    def test_unknown_code_rejected(self):
        with self.assertRaises(ValueError):
            ApiError(code='NOT_A_REAL_CODE', message='x')

    def test_from_status_uses_the_reverse_table(self):
        timeout = ApiError.from_status('worker command timed out', 504)
        self.assertEqual(timeout.code, 'DEPENDENCY_TIMEOUT')
        self.assertEqual(timeout.to_response().status_code, 504)
        self.assertEqual(ApiError.from_status('nope', 418).code, 'MALFORMED_REQUEST')
        self.assertEqual(ApiError.from_status('nope', 599).code, 'INTERNAL_ERROR')

    def test_envelope_contains_code_and_next_actions(self):
        exc = ApiError.upstream_failure(
            'SSH connection failed',
            service='ssh',
            next_actions=[{'action': 'retry later'}],
        )
        payload = exc.envelope()
        self.assertFalse(payload['success'])
        self.assertEqual(payload['code'], 'UPSTREAM_FAILURE')
        self.assertEqual(payload['error'], 'SSH connection failed')
        self.assertEqual(payload['details'], {'service': 'ssh'})
        self.assertEqual(payload['next_actions'], [{'action': 'retry later'}])
        self.assertEqual(exc.to_response().status_code, 502)


class HandlerIntegrationTests(unittest.TestCase):
    def _app(self) -> FastAPI:
        app = FastAPI()
        register_api_error_handler(app)

        @app.get('/upstream')
        async def upstream():
            raise ApiError.upstream_failure('worker unavailable', service='worker')

        @app.get('/legacy')
        @handle_api_errors
        async def legacy():
            raise ApiError.conflict('job already running')

        @app.get('/boom')
        @handle_api_errors
        async def boom():
            raise RuntimeError('unexpected')

        @app.get('/busy')
        async def busy():
            raise sqlite3.OperationalError('database table is locked: private_table')

        @app.get('/full')
        @handle_api_errors
        def full():
            raise sqlite3.OperationalError('database or disk is full')

        @app.get('/http-exc')
        @handle_api_errors
        async def http_exc():
            raise HTTPException(status_code=404, detail='absent')

        # Service layers without ApiError in scope raise bare HTTPException(5xx).
        @app.get('/worker-down')
        async def worker_down():
            raise HTTPException(status_code=503, detail='local Worker Agent is offline')

        @app.get('/worker-timeout')
        async def worker_timeout():
            raise HTTPException(status_code=504, detail='worker command timed out')

        @app.get('/scoped')
        async def scoped():
            raise HTTPException(status_code=403, detail={'scope_required': 'devices.read'})

        return app

    def test_global_handler_maps_code(self):
        client = TestClient(self._app(), raise_server_exceptions=False)
        resp = client.get('/upstream')
        self.assertEqual(resp.status_code, 502)
        body = resp.json()
        self.assertEqual(body['code'], 'UPSTREAM_FAILURE')
        self.assertFalse(body['success'])

    def test_decorated_route_maps_code(self):
        client = TestClient(self._app(), raise_server_exceptions=False)
        resp = client.get('/legacy')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()['code'], 'STATE_CONFLICT')

    def test_bare_infrastructure_http_exceptions_carry_the_code(self):
        client = TestClient(self._app())
        for path, status, code in (
            ('/worker-down', 503, 'DEPENDENCY_UNAVAILABLE'),
            ('/worker-timeout', 504, 'DEPENDENCY_TIMEOUT'),
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, status)
            body = response.json()
            self.assertEqual((body['success'], body['code'], body['error']),
                             (False, code, body['detail']))

    def test_client_and_structured_http_exceptions_use_the_shared_envelope(self):
        client = TestClient(self._app())
        missing = client.get('/http-exc')
        self.assertEqual(missing.status_code, 404)
        body = missing.json()
        self.assertEqual((body['success'], body['code'], body['error'], body['detail']),
                         (False, 'NOT_FOUND', 'absent', 'absent'))
        scoped = client.get('/scoped')
        self.assertEqual(scoped.status_code, 403)
        payload = scoped.json()
        self.assertEqual(payload['code'], 'FORBIDDEN')
        self.assertEqual(payload['detail'], {'scope_required': 'devices.read'})
        self.assertEqual(payload['details'], payload['detail'])

    def test_unexpected_exception_still_500(self):
        client = TestClient(self._app(), raise_server_exceptions=False)
        resp = client.get('/boom')
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json()['code'], 'INTERNAL_ERROR')

    def test_storage_failures_share_safe_error_envelopes(self):
        client = TestClient(self._app())
        for path, message in (('/busy', 'Database is busy'), ('/full', 'Database storage is full')):
            response = client.get(path)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['code'], 'DEPENDENCY_UNAVAILABLE')
            self.assertEqual(response.json()['error'], message)

    def test_http_exception_passthrough(self):
        client = TestClient(self._app(), raise_server_exceptions=False)
        resp = client.get('/http-exc')
        self.assertEqual(resp.status_code, 404)

    def test_internal_error_message_hides_exception_and_carries_request_id(self):
        from foundation.web.error_model import internal_error_message

        first = internal_error_message('烧写固件')
        second = internal_error_message('烧写固件')
        # 动作名可见、每次请求生成不同的 request id（用于回查日志）。
        self.assertIn('烧写固件', first)
        self.assertIn('request_id=', first)
        self.assertIn('已记录日志', first)
        self.assertNotEqual(first, second)
        # 不接受调用方把异常文本拼进动作名后整段回显给客户端的用法：
        # 消息只包含动作短语与 request id，不包含调用方额外塞入的内容。
        self.assertTrue(all(part not in first for part in ('Secret', '/home/')))

    def test_record_internal_error_logs_the_returned_request_id(self):
        from foundation.web.error_model import record_internal_error

        logger = Mock()
        message = record_internal_error(
            logger,
            '烧写固件',
            'firmware burn failed',
            context={'serial': 'device-1'},
        )

        logger.error.assert_called_once()
        args, kwargs = logger.error.call_args
        # 固定格式的 %-format：message / context 只作为参数，不拼进格式串，
        # 占位符数量恒为 3，杜绝字面 %s 残留与 "not all arguments converted"。
        self.assertEqual(args[0], '%s%s: %s')
        self.assertEqual(args[1], 'firmware burn failed')
        self.assertEqual(args[2], ' serial=device-1')
        self.assertEqual(args[3], message)
        self.assertTrue(kwargs['exc_info'])

    def test_record_internal_error_without_context_has_empty_suffix(self):
        from foundation.web.error_model import record_internal_error

        logger = Mock()
        message = record_internal_error(logger, '烧写固件', 'firmware burn error')

        logger.error.assert_called_once()
        args, kwargs = logger.error.call_args
        self.assertEqual(args[1], 'firmware burn error')
        self.assertEqual(args[2], '')
        self.assertEqual(args[3], message)
        self.assertTrue(kwargs['exc_info'])

    def test_record_internal_error_placeholder_mismatch_cannot_crash(self):
        from foundation.web.error_model import record_internal_error

        logger = Mock()
        # 旧契约下占位符与参数错配会让 logging 抛 "not all arguments
        # converted"；新契约格式串固定，任何调用都恰好 3 个占位参数。
        record_internal_error(
            logger,
            'SSH 登录校验',
            'SSH credential check failed',
            context={'client_ip': '172.16.0.9'},
        )

        args, _ = logger.error.call_args
        self.assertEqual(args[0].count('%s'), 3)
        # 按 logging 的真实渲染方式展开，保证 logging 层永不报占位符错配。
        rendered = args[0] % tuple(args[1:4])
        self.assertIn('client_ip=172.16.0.9', rendered)


def _payload(response):
    return json.loads(response.body.decode("utf-8"))


def test_sync_unexpected_exception_is_not_exposed_to_client():
    secret = "ssh://user:password@example.invalid/private/path"

    @handle_api_errors
    def explode():
        raise RuntimeError(secret)

    response = explode()
    payload = _payload(response)

    assert response.status_code == 500
    assert payload["success"] is False
    assert payload["error"] == "Internal server error"
    assert secret not in response.body.decode("utf-8")


def test_async_unexpected_exception_is_not_exposed_to_client():
    secret = "/home/private/controller/configs/secrets/token.json"

    @handle_api_errors
    async def explode():
        raise RuntimeError(secret)

    response = asyncio.run(explode())
    payload = _payload(response)

    assert response.status_code == 500
    assert payload["success"] is False
    assert payload["error"] == "Internal server error"
    assert secret not in response.body.decode("utf-8")


def test_request_model_validation_preserves_422_envelope():
    from pydantic import BaseModel

    class Body(BaseModel):
        count: int

    app = FastAPI()
    register_api_error_handler(app)

    @app.post("/validate")
    def validate(body: Body):
        return {"success": True}

    with TestClient(app) as client:
        response = client.post("/validate", json={"count": "private-invalid-value"})
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_SEMANTICS"
    assert "private-invalid-value" not in response.text


def test_internal_device_action_port_maps_validation_to_422():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import pytest

    from features.cluster import _port_device_action_request

    with patch("features.cluster.device_action", new_callable=AsyncMock) as dispatch, pytest.raises(ApiError) as caught:
        asyncio.run(_port_device_action_request(SimpleNamespace(), {
            "worker_id": "w", "devices": ["A"], "action": "aoa_sequence", "wait_adb_seconds": 601,
        }))
    dispatch.assert_not_called()
    assert caught.value.to_response().status_code == 422
    assert "wait_adb_seconds" in caught.value.message


def test_shared_error_response_carries_the_code_for_its_status():
    """Every failure envelope names its class; clients branch on code, not text."""
    from foundation.web.responses import ApiResponse, error_code_for_status, error_response

    expected = {
        400: "MALFORMED_REQUEST", 401: "UNAUTHENTICATED", 403: "FORBIDDEN",
        404: "NOT_FOUND", 409: "STATE_CONFLICT", 413: "PAYLOAD_TOO_LARGE",
        422: "INVALID_SEMANTICS", 429: "RATE_LIMITED", 500: "INTERNAL_ERROR",
        502: "UPSTREAM_FAILURE", 503: "DEPENDENCY_UNAVAILABLE", 504: "DEPENDENCY_TIMEOUT",
    }
    for status, code in expected.items():
        assert error_code_for_status(status) == code
        assert _payload(error_response("x", status_code=status))["code"] == code
        assert _payload(ApiResponse.error("x", status_code=status))["code"] == code
    # The default is the internal class, matching the decorator's fallback.
    assert _payload(error_response("x"))["code"] == "INTERNAL_ERROR"


def test_shared_error_response_keeps_caller_supplied_code_and_detail():
    from foundation.web.responses import error_response

    payload = _payload(error_response(
        "Device is claimed", status_code=409, detail={"holder": "w1"}, code="STATE_CONFLICT",
    ))

    assert payload == {
        "success": False, "error": "Device is claimed", "code": "STATE_CONFLICT",
        "detail": {"holder": "w1"},
    }


def test_handle_api_errors_fallback_matches_shared_internal_envelope():
    @handle_api_errors
    def explode():
        raise RuntimeError("secret")

    assert _payload(explode())["code"] == "INTERNAL_ERROR"


def test_api_error_propagates_across_context_managers_rollback_and_async():
    from contextlib import asynccontextmanager, contextmanager

    import pytest

    from foundation.storage.database import connect_sqlite

    @contextmanager
    def sync_cm():
        yield

    @asynccontextmanager
    async def async_cm():
        yield

    def inner_conflict():
        raise ApiError.conflict("busy")

    with pytest.raises(ApiError) as sync_exc, sync_cm():
        try:
            inner_conflict()
        except ApiError as err:
            err.__traceback__ = err.__traceback__
            raise ApiError.dependency_unavailable("wrapped") from err

    assert sync_exc.value.status_code == 503
    assert isinstance(sync_exc.value.__cause__, ApiError)
    assert sync_exc.value.__cause__.status_code == 409

    # Verify generator contextmanager unwind during SQLite transaction rollback.
    with pytest.raises(ApiError) as db_exc, connect_sqlite(":memory:") as conn:
        conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY)")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO demo (id) VALUES (1)")
        raise ApiError.conflict("abort write")
    assert db_exc.value.status_code == 409

    async def run_async():
        async with async_cm():
            raise ApiError.forbidden("denied")

    with pytest.raises(ApiError) as async_exc:
        asyncio.run(run_async())
    assert async_exc.value.status_code == 403


if __name__ == '__main__':
    unittest.main()
