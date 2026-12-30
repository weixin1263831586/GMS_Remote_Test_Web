"""Controller-native Stateless Streamable HTTP MCP Gateway router.

Endpoints:
  * ``POST /mcp`` — default ``core`` toolset (<=12 tools, <4K tokens)
  * ``POST /mcp/readonly`` — default ``core`` toolset, read-only enforced
  * ``POST /mcp/x/{toolsets}`` — comma-separated domain slices (e.g. ``build,debug``)
  * ``POST /mcp/x/{toolsets}/readonly`` — domain slices, read-only enforced
  * ``GET`` / ``DELETE`` on ``/mcp*`` — ``405 Method Not Allowed`` (``Allow: POST, OPTIONS``)
    per MCP 2026-07-28 Stateless Streamable HTTP specification
  * ``GET /api/mcp/client-config`` — ready-to-paste client configs for all 8 Agents
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from features.auth import CurrentUser, require_role
from foundation.auth import AGENT_ROLE, same_origin
from foundation.media.product import APPLICATION_VERSION
from foundation.web.error_model import ApiError

from .catalog import (
    DEFAULT_PROTOCOL_VERSION,
    MCP_SEARCH_TOOL_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    build_client_config,
    estimate_tools_tokens,
    mcp_catalog,
    parse_toolsets,
    sanitize_tool_arguments,
)
from .tasks import extract_elicitation, mcp_task_manager


logger = logging.getLogger(__name__)
router = APIRouter()

SERVER_NAME = "gms-remote-test-controller"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_executor_factory: Callable[[], Any] | None = None


def configure_mcp_gateway(
    *,
    tool_registry: Any,
    executor_factory: Callable[[], Any],
    handler_names: Iterable[str] = (),
    unsupported_tools: Iterable[str] = (),
) -> None:
    """Wire Controller tool registry and executor from composition root (bootstrap/routes.py)."""
    global _executor_factory
    _executor_factory = executor_factory
    mcp_catalog.configure(
        tool_registry=tool_registry,
        handler_names=handler_names,
        unsupported_tools=unsupported_tools,
    )


def _is_origin_allowed(request: Request) -> bool:
    """Validate ``Origin`` header per MCP Streamable HTTP security guidelines.

    Non-browser clients omit ``Origin`` and are allowed; browser/local-app
    clients sending ``Origin`` must match same-origin/configured ``allowed_origins``
    or a loopback origin.
    """
    origin = str(request.headers.get("origin") or "").strip()
    if not origin:
        return True
    if same_origin(request, origin):
        return True
    try:
        parsed = urlsplit(origin)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in {"http", "https"} and host in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _negotiate_protocol_version(requested: str | None) -> str:
    candidate = str(requested or "").strip()
    if candidate in SUPPORTED_PROTOCOL_VERSIONS:
        return candidate
    return DEFAULT_PROTOCOL_VERSION


def _mcp_headers(protocol_version: str) -> dict[str, str]:
    return {
        "MCP-Protocol-Version": protocol_version,
        "X-Accel-Buffering": "no",
        "Cache-Control": "no-store",
    }


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _format_tool_call_result(
    result: Any,
    *,
    base_url: str = "",
) -> dict[str, Any]:
    """Convert ``ActionExecutor`` ``ToolResult`` into MCP ``CallToolResult``."""
    structured: dict[str, Any] = {
        "ok": bool(result.success),
        "tool": result.tool_name,
    }
    if result.data is not None:
        structured["data"] = result.data
    if result.error:
        structured["error"] = result.error
    if result.page:
        structured["page"] = result.page

    text_body = result.formatted_text
    if not text_body:
        text_body = json.dumps(structured, ensure_ascii=False)

    payload: dict[str, Any] = {
        "content": [{"type": "text", "text": text_body}],
        "structuredContent": structured,
        "isError": not bool(result.success),
    }

    elicitation = extract_elicitation(
        result.tool_name,
        result.data if isinstance(result.data, dict) else None,
        error=result.error,
        page=result.page,
        base_url=base_url,
    )
    if elicitation:
        payload["_meta"] = {"elicitation": elicitation}
    return payload


def _resolve_request_options(
    request: Request,
    path_toolsets: str | None,
    path_readonly: bool,
) -> tuple[tuple[str, ...], bool]:
    raw_toolsets = path_toolsets or request.headers.get("X-MCP-Toolsets") or "core"
    toolsets = parse_toolsets(raw_toolsets)
    header_ro = str(request.headers.get("X-MCP-Readonly") or "").strip().lower()
    readonly = bool(path_readonly or header_ro in {"1", "true", "yes"})
    return toolsets, readonly


def _parse_optional_int(raw: Any, *, field_name: str, default: int) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"Invalid integer for '{field_name}': {raw!r}")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for '{field_name}': {raw!r}") from exc


async def _execute_tool_call(
    *,
    request: Request,
    principal: CurrentUser,
    tool_name: str,
    raw_arguments: dict[str, Any],
    readonly: bool,
) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")

    if tool_name == MCP_SEARCH_TOOL_NAME:
        try:
            limit = _parse_optional_int(raw_arguments.get("limit"), field_name="limit", default=10)
            search_result = mcp_catalog.search_tools(
                query=str(raw_arguments.get("query") or ""),
                domain=str(raw_arguments.get("domain") or "all"),
                readonly_only=bool(raw_arguments.get("readonly_only") or readonly),
                limit=limit,
            )
        except ValueError as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "structuredContent": {"ok": False, "error": str(exc)},
                "isError": True,
            }
        return {
            "content": [
                {"type": "text", "text": json.dumps(search_result, ensure_ascii=False)}
            ],
            "structuredContent": {"ok": True, **search_result},
            "isError": False,
        }

    tool = mcp_catalog.get_tool(tool_name)
    if tool is None:
        msg = f"Unknown or unsupported MCP tool: {tool_name}"
        return {
            "content": [{"type": "text", "text": msg}],
            "structuredContent": {"ok": False, "error": msg, "code": "tool_not_found"},
            "isError": True,
        }

    if readonly and not tool.is_readonly:
        msg = f"Tool '{tool_name}' is mutating and blocked on this readonly MCP endpoint."
        return {
            "content": [{"type": "text", "text": msg}],
            "structuredContent": {
                "ok": False,
                "error": msg,
                "code": "readonly_mode_blocked",
            },
            "isError": True,
        }

    schema = mcp_catalog.to_mcp_descriptor(tool)["inputSchema"]
    clean_args = sanitize_tool_arguments(schema, raw_arguments)
    session = {
        "session_id": f"mcp:{principal.actor_id}",
        "owner_id": principal.resource_owner_id,
        "transport": "mcp_http",
    }
    if _executor_factory is None:
        msg = "MCP gateway executor is not configured"
        return {
            "content": [{"type": "text", "text": msg}],
            "structuredContent": {"ok": False, "error": msg, "code": "gateway_unconfigured"},
            "isError": True,
        }
    executor = _executor_factory()
    tool_result = await executor.execute(session, request, tool_name, clean_args)
    return _format_tool_call_result(tool_result, base_url=base_url)


async def _handle_jsonrpc_message(
    message: Any,
    *,
    request: Request,
    principal: CurrentUser,
    toolsets: tuple[str, ...],
    readonly: bool,
    protocol_version: str,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object"), protocol_version

    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    is_notification = "id" not in message

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method"), protocol_version

    if method == "initialize":
        negotiated = _negotiate_protocol_version(params.get("protocolVersion"))
        result = {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "tasks": {
                    "list": {},
                    "cancel": {},
                    "requests": {"tools": {"call": {}}},
                },
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": APPLICATION_VERSION,
            },
            "instructions": (
                "GMS Remote Test Controller native stateless Streamable HTTP MCP gateway. "
                "Use mcp_search_tools to discover platform tools outside the active toolset, "
                "and pass params.task for long-running firmware builds or test executions."
            ),
        }
        return _jsonrpc_result(req_id, result), negotiated

    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None, protocol_version

    if method == "ping":
        return (None if is_notification else _jsonrpc_result(req_id, {})), protocol_version

    if method == "server/discover":
        active_tools = mcp_catalog.list_tools(toolsets, readonly=readonly)
        result = {
            "serverInfo": {"name": SERVER_NAME, "version": APPLICATION_VERSION},
            "protocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "stateless": True,
            "activeToolsets": list(toolsets),
            "readonly": readonly,
            "activeToolCount": len(active_tools),
            "estimatedTokens": estimate_tools_tokens(active_tools),
            "availableToolsets": mcp_catalog.toolset_summary(),
        }
        return (None if is_notification else _jsonrpc_result(req_id, result)), protocol_version

    if method == "tools/list":
        tools = mcp_catalog.list_tools(toolsets, readonly=readonly)
        return (None if is_notification else _jsonrpc_result(req_id, {"tools": tools})), protocol_version

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        if not tool_name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name"), protocol_version
        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            raw_arguments = {}
        if not isinstance(raw_arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object"), protocol_version

        task_param = params.get("task")
        if isinstance(task_param, dict):
            ttl_ms = task_param.get("ttl") if isinstance(task_param.get("ttl"), int) else None
            try:
                record = mcp_task_manager.submit(
                    owner_id=principal.resource_owner_id,
                    tool_name=tool_name,
                    ttl_ms=ttl_ms,
                    coro_factory=lambda: _execute_tool_call(
                        request=request,
                        principal=principal,
                        tool_name=tool_name,
                        raw_arguments=raw_arguments,
                        readonly=readonly,
                    ),
                )
            except RuntimeError as exc:
                return _jsonrpc_error(req_id, -32009, str(exc)), protocol_version
            return _jsonrpc_result(req_id, {"task": record.to_mcp_dict()}), protocol_version

        call_result = await _execute_tool_call(
            request=request,
            principal=principal,
            tool_name=tool_name,
            raw_arguments=raw_arguments,
            readonly=readonly,
        )
        return (None if is_notification else _jsonrpc_result(req_id, call_result)), protocol_version

    if method == "tasks/get":
        task_id = str(params.get("taskId") or "").strip()
        if not task_id:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing taskId"), protocol_version
        record = mcp_task_manager.get(task_id, principal.resource_owner_id)
        if record is None:
            return _jsonrpc_error(req_id, -32004, f"Task not found: {task_id}"), protocol_version
        return _jsonrpc_result(req_id, record.to_mcp_dict()), protocol_version

    if method == "tasks/result":
        task_id = str(params.get("taskId") or "").strip()
        if not task_id:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing taskId"), protocol_version
        try:
            wait_ms = _parse_optional_int(params.get("waitMs"), field_name="waitMs", default=0)
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32602, f"Invalid params: {exc}"), protocol_version
        record, call_result = await mcp_task_manager.get_result(
            task_id,
            principal.resource_owner_id,
            wait_ms=wait_ms,
        )
        if record is None:
            return _jsonrpc_error(req_id, -32004, f"Task not found: {task_id}"), protocol_version
        if call_result is None:
            return _jsonrpc_result(
                req_id,
                {
                    "task": record.to_mcp_dict(),
                    "isError": record.status in {"failed", "cancelled"},
                    "content": [{"type": "text", "text": record.status_message}],
                },
            ), protocol_version
        return _jsonrpc_result(req_id, call_result), protocol_version

    if method == "tasks/cancel":
        task_id = str(params.get("taskId") or "").strip()
        if not task_id:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing taskId"), protocol_version
        record = mcp_task_manager.cancel(task_id, principal.resource_owner_id)
        if record is None:
            return _jsonrpc_error(req_id, -32004, f"Task not found: {task_id}"), protocol_version
        return _jsonrpc_result(req_id, record.to_mcp_dict()), protocol_version

    if method == "tasks/list":
        tasks = mcp_task_manager.list_for_owner(principal.resource_owner_id)
        return _jsonrpc_result(req_id, {"tasks": tasks}), protocol_version

    return (
        None
        if is_notification
        else _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
    ), protocol_version


async def _handle_mcp_post(
    request: Request,
    principal: CurrentUser,
    *,
    path_toolsets: str | None = None,
    path_readonly: bool = False,
) -> Response:
    if not _is_origin_allowed(request):
        return JSONResponse(
            {"error": "Origin not allowed"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )
    if principal.role == "worker_service":
        return JSONResponse(
            {"error": "Worker service accounts cannot use the MCP gateway"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    protocol_version = _negotiate_protocol_version(
        request.headers.get("MCP-Protocol-Version")
    )
    try:
        toolsets, readonly = _resolve_request_options(
            request, path_toolsets, path_readonly
        )
    except ValueError as exc:
        return JSONResponse(
            _jsonrpc_error(None, -32602, str(exc)),
            status_code=400,
            headers=_mcp_headers(protocol_version),
        )

    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(
            _jsonrpc_error(None, -32700, "Parse error: invalid JSON payload"),
            status_code=400,
            headers=_mcp_headers(protocol_version),
        )

    if isinstance(body, list):
        if not body:
            return JSONResponse(
                _jsonrpc_error(None, -32600, "Invalid Request: empty batch"),
                status_code=400,
                headers=_mcp_headers(protocol_version),
            )
        responses: list[dict[str, Any]] = []
        negotiated = protocol_version
        for item in body:
            reply, negotiated = await _handle_jsonrpc_message(
                item,
                request=request,
                principal=principal,
                toolsets=toolsets,
                readonly=readonly,
                protocol_version=negotiated,
            )
            if reply is not None:
                responses.append(reply)
        if not responses:
            return Response(status_code=202, headers=_mcp_headers(negotiated))
        return JSONResponse(responses, headers=_mcp_headers(negotiated))

    reply, negotiated = await _handle_jsonrpc_message(
        body,
        request=request,
        principal=principal,
        toolsets=toolsets,
        readonly=readonly,
        protocol_version=protocol_version,
    )
    if reply is None:
        return Response(status_code=202, headers=_mcp_headers(negotiated))
    return JSONResponse(reply, headers=_mcp_headers(negotiated))


def _stateless_method_not_allowed() -> Response:
    return JSONResponse(
        {
            "error": (
                "Method Not Allowed: this MCP gateway operates in stateless "
                "Streamable HTTP mode (POST JSON-RPC only)."
            )
        },
        status_code=405,
        headers={
            "Allow": "POST, OPTIONS",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/mcp")
async def mcp_post_default(
    request: Request,
    principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    return await _handle_mcp_post(request, principal, path_toolsets=None, path_readonly=False)


@router.post("/mcp/readonly")
async def mcp_post_default_readonly(
    request: Request,
    principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    return await _handle_mcp_post(request, principal, path_toolsets=None, path_readonly=True)


@router.post("/mcp/x/{toolsets}")
async def mcp_post_toolsets(
    toolsets: str,
    request: Request,
    principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    return await _handle_mcp_post(request, principal, path_toolsets=toolsets, path_readonly=False)


@router.post("/mcp/x/{toolsets}/readonly")
async def mcp_post_toolsets_readonly(
    toolsets: str,
    request: Request,
    principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    return await _handle_mcp_post(request, principal, path_toolsets=toolsets, path_readonly=True)


@router.get("/mcp")
@router.delete("/mcp")
@router.get("/mcp/readonly")
@router.delete("/mcp/readonly")
async def mcp_stateless_405_default(
    _principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    return _stateless_method_not_allowed()


@router.get("/mcp/x/{toolsets}")
@router.delete("/mcp/x/{toolsets}")
@router.get("/mcp/x/{toolsets}/readonly")
@router.delete("/mcp/x/{toolsets}/readonly")
async def mcp_stateless_405_toolsets(
    toolsets: str,
    _principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> Response:
    _ = toolsets
    return _stateless_method_not_allowed()


@router.get("/api/mcp/client-config")
async def get_mcp_client_config(
    request: Request,
    client: str = Query("all"),
    toolsets: str = Query("core"),
    readonly: bool = Query(False),
    token_env: str = Query("GMS_AGENT_TOKEN"),
    principal: CurrentUser = Depends(require_role("admin", "user", AGENT_ROLE)),
) -> dict[str, Any]:
    """Return ready-to-paste Streamable HTTP MCP configs for supported Agents."""
    if principal.role == "worker_service":
        return ApiError.forbidden("Worker service accounts cannot query MCP client config").to_response()
    try:
        config = build_client_config(
            str(request.base_url).rstrip("/"),
            client=client,
            toolsets=toolsets,
            readonly=readonly,
            token_env=token_env,
        )
    except ValueError as exc:
        return ApiError.malformed_request(str(exc)).to_response()
    return {"success": True, "data": config}
