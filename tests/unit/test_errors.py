import asyncio
import json

from foundation.web.errors import handle_api_errors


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
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic import BaseModel

    from foundation.web.error_model import register_api_error_handler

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
    from foundation.web.error_model import ApiError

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
    from foundation.web.error_model import ApiError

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
