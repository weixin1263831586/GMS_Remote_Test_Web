"""高风险写入口：ActionExecutor 在隔离 ASGI 上对照真实路由守卫的边界测试。

既有测试已覆盖守卫路由发现、``test_stop`` 缺目标与固件分享的提权语义；
这里把剩余高风险写入口与真实执行边界对齐：

- human-only 路由（``/api/vpn/connect``）对 Agent 令牌的真实 403；
- 提权路由（``/api/firmware-shares``）对未提权人类账号的真实 403，
  且守卫拒绝发生在读取任何数据之前；
- ATS 运行取消的跨 owner 拒绝（ApiError 403，不触达服务取消）；
- 同一取消请求重复提交保持幂等边界（同参数两次真实投递）；
- 编排层取消（CancelledError）必须传播，不得降级成工具错误；
- 路由处理超时（TimeoutError）只回统一错误 + request_id，不外显细节；
- ``test_stop`` 缺 ``job_id`` 在进入任何路由前被拒绝；
- 全部高风险写工具的 ``api_path`` 锚定在装配 app 的真实路由表上，
  ``burn_firmware``/``burn_gsi`` 保持"仅页面"边界。

守卫依赖本身不被 mock：隔离 app 复用各领域模块注册的真实路由
（与生产同一 ``Depends`` 依赖），编排层只替换领域服务与后端桩。
"""

import asyncio
import importlib
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from features.assistant.executor import ActionExecutor
from features.assistant.tools import registry
from features.auth import CurrentUser
from foundation.web.routing_introspection import flatten_app_routes as flatten_routes


@pytest.fixture
def isolated_app():
    """真实路由与真实守卫依赖、无生产 runtime 副作用的最小 ASGI 组装。"""
    from features.automation import api as automation_api
    from features.devices.operations import api as devices_operations_api
    from features.firmware import shares_api
    from features.system import integrations as system_integrations
    from features.test_execution import api as test_execution_api

    app = FastAPI()
    app.include_router(shares_api.router)
    app.include_router(system_integrations.router)
    app.include_router(devices_operations_api.router)
    app.include_router(automation_api.router)
    app.include_router(test_execution_api.status_router)
    return app


@pytest.fixture(autouse=True)
def production_auth_required(monkeypatch):
    """Deterministic production auth policy for the real guard dependencies."""
    monkeypatch.setattr("features.auth.access.authentication_required", lambda: True)


def _request(app, *, path, method="POST", user, auth_method="session"):
    scope = {
        "type": "http", "app": app, "headers": [], "method": method,
        "scheme": "http", "path": path, "query_string": b"",
        "server": ("controller", 80), "client": ("192.0.2.77", 51000),
    }
    request = Request(scope)
    request.state.current_user = user
    request.state.auth_method = auth_method
    return request


def _human(app, owner="owner-a"):
    return _request(
        app, path="/api/agent/chat",
        user=CurrentUser(id=owner, username=owner, role="user"),
    )


def _agent(app):
    return _request(
        app, path="/api/agent/chat", auth_method="agent_token",
        user=CurrentUser(id="agent:tok1", username="agent", role="agent_service",
                         resource_owner_id="owner-a"),
    )


@pytest.mark.asyncio
async def test_vpn_connect_via_agent_token_is_refused_by_the_real_human_only_guard(isolated_app):
    from foundation.auth.constants import AGENT_ROLE

    executor = ActionExecutor()
    request = _request(
        isolated_app, path="/api/vpn/connect", auth_method="agent_token",
        user=CurrentUser(id="agent:tok1", username="agent", role=AGENT_ROLE,
                         resource_owner_id="owner-a"),
    )
    result = await executor.execute({}, request, "vpn_connect", {})
    assert result.success is False
    assert result.data["status_code"] == 403
    assert result.data["code"] == "FORBIDDEN"
    assert "Agent tokens cannot call this endpoint" in result.error


@pytest.mark.asyncio
async def test_firmware_shares_without_elevation_is_refused_before_any_read(isolated_app, monkeypatch):
    from features.firmware import shares_api

    read = Mock(side_effect=AssertionError("must not read records before authorization"))
    monkeypatch.setattr(shares_api, "_load_records", read)
    result = await ActionExecutor().execute({}, _human(isolated_app), "firmware_shares", {})
    assert result.success is False
    assert result.data["status_code"] == 403
    assert result.data["elevation_required"] is True
    read.assert_not_called()


@pytest.mark.asyncio
async def test_ats_cancel_by_another_owner_is_refused_without_touching_the_run(isolated_app, monkeypatch):
    from features.automation import api as automation_api

    run = {"run_id": "run-1", "created_by": "owner-a", "status": "running"}
    cancel = Mock(side_effect=AssertionError("must not cancel a foreign run"))
    monkeypatch.setattr(automation_api, "automation_service",
                        Mock(get_run=Mock(return_value=run), cancel_run=cancel))
    result = await ActionExecutor().execute(
        {}, _human(isolated_app, owner="owner-b"), "automation_run_cancel", {"run_id": "run-1"},
    )
    assert result.success is False
    assert result.data["status_code"] == 403
    assert "只有运行创建者或管理员可以操作此运行" in result.error
    cancel.assert_not_called()


@pytest.mark.asyncio
async def test_ats_cancel_replays_keep_the_owner_boundary_and_payload(isolated_app, monkeypatch):
    from features.automation import api as automation_api

    run = {"run_id": "run-1", "created_by": "owner-a", "status": "running"}
    cancel = Mock(return_value={**run, "status": "cancelled"})
    monkeypatch.setattr(automation_api, "automation_service",
                        Mock(get_run=Mock(return_value=run), cancel_run=cancel))
    executor = ActionExecutor()
    for _ in range(2):
        result = await executor.execute(
            {}, _human(isolated_app, owner="owner-a"), "automation_run_cancel", {"run_id": "run-1"},
        )
        assert result.success is True
        assert result.data["status"] == "cancelled"
    assert [call.args for call in cancel.call_args_list] == [("run-1",), ("run-1",)]


@pytest.mark.asyncio
async def test_orchestration_cancellation_propagates_instead_of_degrading(isolated_app, monkeypatch):
    from features.assistant import executor as assistant_executor

    def interrupted(*_args, **_kwargs):
        # read_test_status 在工作线程执行；取消沿 to_thread future 传回
        # 事件循环，CancelledError 是 BaseException，不得被守护层降级。
        raise asyncio.CancelledError()

    monkeypatch.setattr(assistant_executor, "read_test_status", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await ActionExecutor().execute({}, _human(isolated_app), "test_status", {})


@pytest.mark.asyncio
async def test_route_timeout_stays_internal_and_redacted(isolated_app, monkeypatch):
    module = importlib.import_module("features.devices")

    async def timed_out(req, request):
        raise TimeoutError("adb 10.0.0.1 timed out after 30s")

    monkeypatch.setattr(module, "reboot_devices", timed_out)
    result = await ActionExecutor().execute(
        {}, _human(isolated_app), "devices_reboot", {"devices": ["SERIAL1"]},
    )
    assert result.success is False
    assert "adb 10.0.0.1 timed out" not in result.error
    assert "request_id=" in result.error


@pytest.mark.asyncio
async def test_stop_without_job_id_is_rejected_before_the_route(monkeypatch):
    from features.test_execution import execution_api

    route = Mock(side_effect=AssertionError("must not reach /api/test/stop"))
    monkeypatch.setattr(execution_api, "stop_test", route)
    result = await ActionExecutor().execute({}, _human(FastAPI()), "test_stop", {})
    assert result.success is False
    assert "Job ID" in result.error
    route.assert_not_called()


def test_high_risk_overrides_anchor_on_the_assembled_app():
    """每个高风险写入口都锚定装配 app 的真实路由；烧写入口保持仅页面。"""
    from app import app
    from features.assistant.route_invocation import _UNSUPPORTED_DIRECT_TOOLS

    anchored = {}
    for route in flatten_routes(app):
        for method in (getattr(route, "methods", None) or set()):
            anchored[(getattr(route, "path", ""), method)] = route
    high_risk = [
        "devices_reboot", "devices_factory_reset", "devices_bootloader_lock",
        "devices_bootloader_unlock", "devices_remount", "devices_wifi",
        "devices_shell", "devices_scrcpy", "test_stop", "vpn_connect",
        "vpn_disconnect", "config_update", "automation_run_cancel",
    ]
    for name in high_risk:
        tool = registry.get(name)
        assert tool is not None, name
        assert (tool.api_path, tool.method.upper()) in anchored, name
    for name in ("burn_firmware", "burn_gsi"):
        assert name in _UNSUPPORTED_DIRECT_TOOLS
