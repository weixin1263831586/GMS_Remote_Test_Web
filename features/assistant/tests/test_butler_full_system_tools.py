"""Full-system personal butler tool contract tests."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import typing
from types import SimpleNamespace

from pydantic import BaseModel

from features.assistant.butler_tools import butler_definitions
from features.assistant.route_invocation import (
    _UNSUPPORTED_DIRECT_TOOLS,
    build_call_kwargs,
    get_model_by_tool,
)
from features.assistant.session_registry import AgentRequestShim
from features.assistant.tools import registry
from foundation.web.routing_introspection import flatten_app_routes


_SECRET_PARAM_RE = re.compile(r"password|secret|token|private_key|api_key", re.IGNORECASE)

_READONLY_POST_TOOLS = frozenset(
    {
        "build_discover_workspaces",
        "build_discover_lunch_options",
        "automation_profile_dry_run",
        "convergence_triage",
    }
)


def _live_route_map() -> dict[tuple[str, str], object]:
    from app import app

    routes: dict[tuple[str, str], object] = {}
    for route in flatten_app_routes(app):
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or ()
        endpoint = getattr(route, "endpoint", None)
        if not path or endpoint is None:
            continue
        for method in methods:
            routes[(path, method.upper())] = endpoint
    return routes


def test_all_butler_tools_registered_and_unique():
    defs = butler_definitions()
    names = [item["name"] for item in defs]
    assert len(names) == len(set(names)), "Duplicate tool names in butler_definitions()"
    assert len(defs) >= 80
    for name in names:
        assert registry.get(name) is not None, f"Butler tool {name} missing from registry"


def test_all_butler_tools_anchor_on_live_app_routes_and_resolve_executor():
    live_routes = _live_route_map()
    for item in butler_definitions():
        name = item["name"]
        key = (item["api_path"], item["method"].upper())
        assert key in live_routes, f"{name} targets non-existent route {key}"

        module_name, func_name = item["executor_ref"].split(":", 1)
        module = importlib.import_module(module_name)
        func = getattr(module, func_name)
        assert callable(func), f"{name} executor_ref {item['executor_ref']} is not callable"
        assert live_routes[key] is func, (
            f"{name} executor_ref {item['executor_ref']} does not match live endpoint "
            f"{live_routes[key]!r} on {key}"
        )


def test_butler_tools_enforce_confirmation_and_zero_secret_params():
    for item in butler_definitions():
        name = item["name"]
        method = item["method"].upper()
        for param in item.get("params", ()):
            assert not _SECRET_PARAM_RE.search(param["name"]), (
                f"{name} exposes sensitive parameter {param['name']!r}"
            )
        if not item["is_readonly"]:
            assert item["requires_confirm"] is True, (
                f"Mutating butler tool {name} must require confirmation"
            )
        if method != "GET" and name not in _READONLY_POST_TOOLS:
            assert item["is_readonly"] is False, f"{name} ({method}) must not be readonly"
            assert item["requires_confirm"] is True, f"{name} ({method}) must require confirmation"

    # High-risk boundaries remain intact.
    assert "burn_firmware" in _UNSUPPORTED_DIRECT_TOOLS
    assert "burn_gsi" in _UNSUPPORTED_DIRECT_TOOLS
    for dangerous_name in (
        "burn_firmware_async",
        "ops_kill_switch_set",
        "ops_disk_cleanup",
        "email_send",
        "redmine_issue_reply",
        "device_override_apply",
        "device_override_revert",
        "device_override_disable_verity",
        "build_job_cancel",
        "build_job_delete",
        "cluster_job_delete",
        "convergence_session_cancel",
    ):
        tool = registry.get(dangerous_name)
        assert tool is not None
        assert tool.is_dangerous is True
        assert tool.requires_confirm is True


def _extract_pydantic_model(annotation: object) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in typing.get_args(annotation):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def test_butler_pydantic_models_and_kwargs_binding():
    model_map = get_model_by_tool()
    for item in butler_definitions():
        module_name, func_name = item["executor_ref"].split(":", 1)
        func = getattr(importlib.import_module(module_name), func_name)
        hints = typing.get_type_hints(func)
        for param_name in ("req", "body", "payload"):
            if param_name not in inspect.signature(func).parameters:
                continue
            expected_model = _extract_pydantic_model(hints.get(param_name))
            if expected_model is not None:
                assert item["name"] in model_map, (
                    f"{item['name']} expects Pydantic model {expected_model.__name__} "
                    f"for {param_name!r} but is missing from _MODEL_BY_TOOL"
                )
                assert model_map[item["name"]] is expected_model

    for tool_name in (
        "device_config_decompile_apk",
        "device_override_upsert",
        "serial_binding_update",
        "automation_plan_create",
        "automation_plan_update",
        "automation_plan_set_enabled",
        "automation_run_release_reservation",
        "convergence_session_create",
        "convergence_propose_patch",
        "convergence_iteration_reject",
        "convergence_session_cancel",
        "ops_kill_switch_set",
        "ops_disk_cleanup",
    ):
        assert tool_name in model_map, f"{tool_name} missing from _MODEL_BY_TOOL"

    dummy_request = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        cookies={},
        state=SimpleNamespace(),
        method="POST",
        url=None,
        query_params={},
    )

    # Path param + Pydantic body binding
    serial_tool = registry.get("serial_binding_update")
    assert serial_tool is not None
    from features.devices.serial.api import update_binding

    kwargs = build_call_kwargs(
        update_binding,
        serial_tool,
        dummy_request,
        {"port_key": "usb-1-2", "label": "DUT-1", "baudrate": 115200, "capture_enabled": True},
    )
    assert kwargs["port_key"] == "usb-1-2"
    assert kwargs["body"].label == "DUT-1"
    assert kwargs["body"].baudrate == 115200
    assert kwargs["body"].capture_enabled is True


def test_agent_request_shim_stream_supports_email_send():
    dummy_request = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        cookies={},
        state=SimpleNamespace(),
        method="POST",
        url=None,
        query_params={},
    )
    payload = {"to": ["alice@example.com"], "subject": "日报", "body": "测试正文"}
    shim = AgentRequestShim(dummy_request, json_body=payload)

    async def _collect() -> bytes:
        chunks = []
        async for chunk in shim.stream():
            chunks.append(chunk)
        return b"".join(chunks)

    raw = asyncio.run(_collect())
    assert json.loads(raw.decode("utf-8")) == payload


def test_butler_discovery_finds_new_system_domains():
    cases = {
        "查看串口日志": "serial_logs_read",
        "查看磁盘空间": "ops_disk_overview",
        "查询 Mainline 豁免": "gms_mainline_exemptions",
        "新建编译任务": "build_job_create",
        "发邮件": "email_send",
        "回复工单": "redmine_issue_reply",
        "自动化计划": "automation_plans_list",
        "收敛会话": "convergence_sessions_list",
        "收敛证据": "convergence_evidence",
    }
    for query, expected_tool in cases.items():
        results = [item.tool.name for item in registry.find(query, top_k=10)]
        assert expected_tool in results, f"Query {query!r} did not surface {expected_tool}; got {results}"


def test_agent_request_shim_form_supports_async_firmware_burn_without_uploads():
    dummy_request = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        cookies={},
        state=SimpleNamespace(),
        method="POST",
        url=None,
        query_params={},
    )
    shim = AgentRequestShim(
        dummy_request,
        json_body={
            "devices": ["DEV1", "DEV2"],
            "firmware_path": "/srv/fw/update.img",
            "erase_flash": False,
            "firmware_file": object(),
        },
    )
    form = asyncio.run(shim.form())
    assert form == {
        "devices": "DEV1,DEV2",
        "firmware_path": "/srv/fw/update.img",
        "erase_flash": "false",
    }
    assert "firmware_file" not in form
    for name in ("firmware_share_check", "burn_firmware_async", "burn_firmware_status"):
        assert registry.get(name) is not None
