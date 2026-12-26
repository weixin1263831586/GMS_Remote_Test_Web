"""Tests for the Controller-native Stateless Streamable HTTP MCP Gateway."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.assistant.executor import ActionExecutor
from features.assistant.response import ToolResult
from features.assistant.route_invocation import _UNSUPPORTED_DIRECT_TOOLS
from features.assistant.tools import registry as assistant_tool_registry
from features.auth import CurrentUser
from features.mcp.api import configure_mcp_gateway
from features.mcp.api import router as mcp_router
from features.mcp.catalog import (
    DEFAULT_PROTOCOL_VERSION,
    MCP_SEARCH_TOOL_NAME,
    SUPPORTED_CLIENTS,
    estimate_tools_tokens,
    mcp_catalog,
    sanitize_tool_arguments,
)
from features.mcp.tasks import McpTaskManager, extract_elicitation, mcp_task_manager


def _origin(scheme: str, host: str, path: str = "") -> str:
    return f"{scheme}://{host}{path}"


def _make_user(user_id: str = "u-alice", role: str = "user") -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=user_id,
        role=role,
        display_name=user_id,
    )


@pytest.fixture()
def mcp_app(monkeypatch):
    mcp_task_manager.clear()
    configure_mcp_gateway(
        tool_registry=assistant_tool_registry,
        executor_factory=ActionExecutor,
        handler_names=ActionExecutor()._handlers.keys(),
        unsupported_tools=_UNSUPPORTED_DIRECT_TOOLS,
    )
    app = FastAPI()
    app.include_router(mcp_router)
    active_user = {"user": _make_user("u-alice")}

    def _override_user(request) -> CurrentUser:
        return active_user["user"]

    monkeypatch.setattr("features.auth.access.require_authenticated_user", _override_user)
    yield app, active_user
    mcp_task_manager.clear()


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: Any = 1) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    return payload


def test_stateless_get_and_delete_return_405(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)
    for path in ("/mcp", "/mcp/readonly", "/mcp/x/build", "/mcp/x/build,debug/readonly"):
        for method in ("GET", "DELETE"):
            resp = client.request(method, path)
            assert resp.status_code == 405
            assert resp.headers.get("allow") == "POST, OPTIONS"
            assert resp.headers.get("x-accel-buffering") == "no"


def test_initialize_negotiates_protocol_and_sets_headers(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)
    resp = client.post(
        "/mcp",
        json=_rpc("initialize", {"protocolVersion": "2026-07-28", "clientInfo": {"name": "codex"}}),
    )
    assert resp.status_code == 200
    assert resp.headers["mcp-protocol-version"] == "2026-07-28"
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["result"]["protocolVersion"] == "2026-07-28"
    assert "tools" in body["result"]["capabilities"]
    assert "tasks" in body["result"]["capabilities"]

    resp_old = client.post(
        "/mcp",
        json=_rpc("initialize", {"protocolVersion": "2025-03-26"}),
    )
    assert resp_old.status_code == 200
    assert resp_old.json()["result"]["protocolVersion"] == "2025-03-26"

    resp_unknown = client.post(
        "/mcp",
        json=_rpc("initialize", {"protocolVersion": "1999-01-01"}),
    )
    assert resp_unknown.json()["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION


def test_notifications_return_202_and_batch_works(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)
    resp = client.post("/mcp", json=_rpc("notifications/initialized", req_id=None))
    assert resp.status_code == 202
    assert resp.content == b""

    batch_resp = client.post(
        "/mcp",
        json=[_rpc("ping", req_id=1), _rpc("server/discover", req_id=2)],
    )
    assert batch_resp.status_code == 200
    items = batch_resp.json()
    assert len(items) == 2
    assert items[0]["result"] == {}
    assert items[1]["result"]["stateless"] is True
    assert items[1]["result"]["activeToolsets"] == ["core"]


def test_origin_validation_blocks_external_and_allows_loopback(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)
    blocked = client.post(
        "/mcp",
        headers={"Origin": _origin("https", "untrusted.invalid")},
        json=_rpc("ping"),
    )
    assert blocked.status_code == 403

    allowed = client.post(
        "/mcp",
        headers={"Origin": _origin("http", "127.0.0.1:3000")},
        json=_rpc("ping"),
    )
    assert allowed.status_code == 200


def test_worker_service_role_is_blocked(mcp_app):
    app, active_user = mcp_app
    active_user["user"] = _make_user("worker-1", role="worker_service")
    client = TestClient(app)
    resp = client.post("/mcp", json=_rpc("ping"))
    assert resp.status_code == 403


def test_default_core_toolset_token_budget_and_domain_slicing(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)

    core_resp = client.post("/mcp", json=_rpc("tools/list"))
    assert core_resp.status_code == 200
    core_tools = core_resp.json()["result"]["tools"]
    core_names = {t["name"] for t in core_tools}
    assert len(core_tools) <= 12
    assert estimate_tools_tokens(core_tools) < 4000
    assert MCP_SEARCH_TOOL_NAME in core_names
    assert "build_servers_list" in core_names
    assert "android_internals_search" in core_names
    assert "devices_list" in core_names
    assert "reports_diagnose" in core_names

    build_resp = client.post("/mcp/x/build", json=_rpc("tools/list"))
    assert build_resp.status_code == 200
    build_names = {t["name"] for t in build_resp.json()["result"]["tools"]}
    assert "build_servers_list" in build_names
    assert "build_job_create" in build_names
    assert "gerrit_dashboard_changes" in build_names

    debug_resp = client.post("/mcp/x/debug", json=_rpc("tools/list"))
    assert debug_resp.status_code == 200
    debug_names = {t["name"] for t in debug_resp.json()["result"]["tools"]}
    assert "device_config_explore" in debug_names
    assert "device_override_list" in debug_names

    header_resp = client.post(
        "/mcp",
        headers={"X-MCP-Toolsets": "internals"},
        json=_rpc("tools/list"),
    )
    assert header_resp.status_code == 200
    internals_names = {t["name"] for t in header_resp.json()["result"]["tools"]}
    assert "android_internals_search" in internals_names
    assert "knowledge_search" in internals_names

    bad_resp = client.post("/mcp/x/nonexistent_slice", json=_rpc("tools/list"))
    assert bad_resp.status_code == 400
    assert bad_resp.json()["error"]["code"] == -32602


def test_cross_llm_schema_safety_across_entire_catalog():
    configure_mcp_gateway(
        tool_registry=assistant_tool_registry,
        executor_factory=ActionExecutor,
        handler_names=ActionExecutor()._handlers.keys(),
        unsupported_tools=_UNSUPPORTED_DIRECT_TOOLS,
    )
    all_tools = mcp_catalog.list_tools(("all",))
    assert len(all_tools) >= 40
    for tool in all_tools:
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert "oneOf" not in schema
        assert "anyOf" not in schema
        assert "$ref" not in schema
        for prop_name, prop in schema["properties"].items():
            assert "password" not in prop_name.lower()
            assert "secret" not in prop_name.lower()
            if prop.get("type") == "array":
                assert "items" in prop, f"{tool['name']}.{prop_name} missing items"
        ann = tool["annotations"]
        for key in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert key in ann


def test_sanitize_tool_arguments_strips_optional_nulls():
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["query"],
    }
    cleaned = sanitize_tool_arguments(schema, {"query": "lmkd", "limit": None})
    assert cleaned == {"query": "lmkd"}


def test_readonly_mode_filters_list_and_blocks_mutating_calls(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)

    ro_list = client.post("/mcp/x/build/readonly", json=_rpc("tools/list"))
    assert ro_list.status_code == 200
    for tool in ro_list.json()["result"]["tools"]:
        assert tool["annotations"]["readOnlyHint"] is True

    blocked_call = client.post(
        "/mcp/x/build/readonly",
        json=_rpc("tools/call", {"name": "build_job_create", "arguments": {}}),
    )
    assert blocked_call.status_code == 200
    result = blocked_call.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "readonly_mode_blocked"


def test_dynamic_discovery_mcp_search_tools(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)
    resp = client.post(
        "/mcp",
        json=_rpc(
            "tools/call",
            {
                "name": MCP_SEARCH_TOOL_NAME,
                "arguments": {"query": "rro", "domain": "debug", "limit": 5},
            },
        ),
    )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["isError"] is False
    names = [t["name"] for t in result["structuredContent"]["tools"]]
    assert any(n.startswith("device_override_") for n in names)


def test_tools_call_executes_and_supports_async_tasks_with_owner_isolation(mcp_app, monkeypatch):
    app, active_user = mcp_app

    async def _fake_execute(self, session, request, tool_name, params):
        await asyncio.sleep(0.01)
        return ToolResult(
            success=True,
            tool_name=tool_name,
            data={"status": "healthy", "echo": params},
            formatted_text="Controller healthy",
        )

    monkeypatch.setattr(ActionExecutor, "execute", _fake_execute)
    with TestClient(app) as client:
        sync_resp = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {"name": "system_health", "arguments": {"unused_opt": None}},
            ),
        )
        assert sync_resp.status_code == 200
        sync_res = sync_resp.json()["result"]
        assert sync_res["isError"] is False
        assert sync_res["structuredContent"]["data"]["status"] == "healthy"
        assert sync_res["structuredContent"]["data"]["echo"] == {}

        task_resp = client.post(
            "/mcp",
            json=_rpc(
                "tools/call",
                {
                    "name": "system_health",
                    "arguments": {},
                    "task": {"ttl": 60000},
                },
            ),
        )
        assert task_resp.status_code == 200
        task_info = task_resp.json()["result"]["task"]
        task_id = task_info["taskId"]
        assert task_id.startswith("mcpt_")

        res_resp = client.post(
            "/mcp",
            json=_rpc("tasks/result", {"taskId": task_id, "waitMs": 2000}),
        )
        assert res_resp.status_code == 200
        assert res_resp.json()["result"]["structuredContent"]["data"]["status"] == "healthy"

        active_user["user"] = _make_user("u-bob")
        bob_get = client.post("/mcp", json=_rpc("tasks/get", {"taskId": task_id}))
        assert bob_get.status_code == 200
        assert bob_get.json()["error"]["code"] == -32004


def test_url_elicitation_metadata_extraction():
    review_url = _origin("http", "127.0.0.1:5001", "/approvals/123")
    elicit = extract_elicitation(
        "build_job_create",
        {"review_url": review_url, "message": "Approve build"},
    )
    assert elicit == {
        "mode": "url",
        "url": review_url,
        "message": "Approve build",
    }

    elicit_confirm = extract_elicitation(
        "devices_reboot",
        {"requires_confirm": True},
        page="devices",
        base_url=_origin("http", "127.0.0.1:5001"),
    )
    assert elicit_confirm is not None
    assert elicit_confirm["mode"] == "url"
    assert elicit_confirm["url"] == _origin("http", "127.0.0.1:5001", "/devices")


def test_client_config_endpoint_covers_all_supported_agents(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)

    resp = client.get("/api/mcp/client-config?toolsets=build,debug&readonly=true")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["endpoint"].endswith("/mcp/x/build,debug/readonly")
    assert set(data["clients"].keys()) == set(SUPPORTED_CLIENTS)
    for agent_name in ("claude", "codex", "gemini", "agy", "kimi", "kkagent", "grok", "deepseek"):
        assert agent_name in data["clients"]

    bad = client.get("/api/mcp/client-config?client=unknown_agent")
    assert bad.status_code == 400


def test_tasks_list_and_cancel_with_owner_isolation(mcp_app, monkeypatch):
    app, active_user = mcp_app

    async def _slow_execute(self, session, request, tool_name, params):
        await asyncio.sleep(5.0)
        return ToolResult(success=True, tool_name=tool_name, data={"done": True})

    monkeypatch.setattr(ActionExecutor, "execute", _slow_execute)
    with TestClient(app) as client:
        created = client.post(
            "/mcp",
            json=_rpc("tools/call", {"name": "system_health", "arguments": {}, "task": {"ttl": 60000}}),
        )
        assert created.status_code == 200
        task_id = created.json()["result"]["task"]["taskId"]

        listed = client.post("/mcp", json=_rpc("tasks/list"))
        assert listed.status_code == 200
        alice_ids = [t["taskId"] for t in listed.json()["result"]["tasks"]]
        assert task_id in alice_ids

        # Bob cannot see or cancel Alice's task
        active_user["user"] = _make_user("u-bob")
        bob_list = client.post("/mcp", json=_rpc("tasks/list"))
        assert bob_list.status_code == 200
        assert all(t["taskId"] != task_id for t in bob_list.json()["result"]["tasks"])

        bob_cancel = client.post("/mcp", json=_rpc("tasks/cancel", {"taskId": task_id}))
        assert bob_cancel.status_code == 200
        assert bob_cancel.json()["error"]["code"] == -32004

        # Alice can cancel her own task
        active_user["user"] = _make_user("u-alice")
        cancelled = client.post("/mcp", json=_rpc("tasks/cancel", {"taskId": task_id}))
        assert cancelled.status_code == 200
        assert cancelled.json()["result"]["status"] == "cancelled"


def test_create_app_mcp_middleware_integration(monkeypatch):
    from bootstrap.application import create_app
    from foundation.auth.constants import AGENT_ROLE

    alice = _make_user("u-alice", role=AGENT_ROLE)

    def _fake_auth_user(request):
        auth = str(request.headers.get("Authorization") or "")
        if auth == "Bearer test-mcp-token":
            return alice
        return None

    monkeypatch.setattr("features.auth.access.get_authenticated_user", _fake_auth_user)
    monkeypatch.setattr("features.auth.access.require_authenticated_user", lambda request: alice)

    app = create_app()
    client = TestClient(app)

    # Bearer-authenticated POST /mcp with loopback Origin bypasses Cookie-CSRF and passes gateway Origin check
    ok_resp = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer test-mcp-token",
            "Origin": _origin("http", "127.0.0.1:6274"),
        },
        json=_rpc("ping"),
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["result"] == {}
    assert "no-store" in ok_resp.headers.get("cache-control", "")

    # Evil cross-site Origin is still rejected by gateway _is_origin_allowed
    evil_resp = client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer test-mcp-token",
            "Origin": _origin("https", "evil.example"),
        },
        json=_rpc("ping"),
    )
    assert evil_resp.status_code == 403

    # OpenAPI schema advertises both SessionCookie and ServiceBearer for /mcp and /api/mcp/client-config
    schema = app.openapi()
    mcp_sec = schema["paths"]["/mcp"]["post"]["security"]
    cfg_sec = schema["paths"]["/api/mcp/client-config"]["get"]["security"]
    assert {"ServiceBearer": []} in mcp_sec
    assert {"SessionCookie": []} in mcp_sec
    assert {"ServiceBearer": []} in cfg_sec
    assert "parameters" not in schema["paths"]["/mcp"]["get"]
    assert "parameters" not in schema["paths"]["/mcp/readonly"]["get"]


def test_invalid_limit_and_wait_ms_return_structured_errors(mcp_app):
    app, _ = mcp_app
    client = TestClient(app)

    bad_limit = client.post(
        "/mcp",
        json=_rpc(
            "tools/call",
            {"name": MCP_SEARCH_TOOL_NAME, "arguments": {"query": "device", "limit": "not-an-int"}},
        ),
    )
    assert bad_limit.status_code == 200
    assert bad_limit.json()["result"]["isError"] is True
    assert "Invalid integer" in bad_limit.json()["result"]["structuredContent"]["error"]

    bool_limit = client.post(
        "/mcp",
        json=_rpc(
            "tools/call",
            {"name": MCP_SEARCH_TOOL_NAME, "arguments": {"query": "device", "limit": True}},
        ),
    )
    assert bool_limit.status_code == 200
    assert bool_limit.json()["result"]["isError"] is True

    bad_wait = client.post(
        "/mcp",
        json=_rpc("tasks/result", {"taskId": "mcpt_nonexistent", "waitMs": "abc"}),
    )
    assert bad_wait.status_code == 200
    assert bad_wait.json()["error"]["code"] == -32602


def test_task_manager_get_result_propagates_caller_cancellation():
    async def _scenario() -> None:
        manager = McpTaskManager()
        gate = asyncio.Event()

        async def _slow_tool() -> dict[str, object]:
            await gate.wait()
            return {"ok": True}

        record = manager.submit(
            owner_id="alice",
            tool_name="slow_tool",
            coro_factory=_slow_tool,
        )
        waiter = asyncio.create_task(manager.get_result(record.task_id, "alice", wait_ms=5_000))
        await asyncio.sleep(0.02)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # Background task itself was shielded and remains active until cleaned up.
        assert record._runner is not None and not record._runner.cancelled()
        manager.clear()

    asyncio.run(_scenario())
