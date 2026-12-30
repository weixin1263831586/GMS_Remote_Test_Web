"""System router - WebSocket, health check, docs, help, skills download, root page."""

import asyncio
import hashlib
import html
import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    Response,
)

from features.auth import (
    browser_actor_key,
    browser_session_page,
    build_elevation_required_detail,
    get_authenticated_user,
    is_elevated,
)
from features.system import gms_assistant_proxy
from features.system.agent_package import registry as agent_package_registry
from features.system.api_catalog import build_api_catalog, format_catalog_help
from features.system.host.ssh import ssh_manager
from features.system.host.terminal.service import (
    close_websocket_terminal,
    handle_terminal_connect,
    handle_terminal_input,
    handle_terminal_resize,
)
from features.system.state import global_state
from features.system.topology_view import render_topology
from features.system.websocket_security import (
    authorize_websocket_identity,
)
from features.system.websocket_security import (
    get_websocket_client_ip as _get_websocket_client_ip,
)
from features.users import load_workspace_context, owner_id_from_request
from features.users import runtime as users_runtime
from foundation.config import PROJECT_ROOT, config_manager
from foundation.devices.locks import device_lock_manager
from foundation.net.websocket_registry import WebSocketLimitExceededError
from foundation.observability.timestamps import utc_iso
from foundation.ports.cluster import get_local_worker_id as _get_local_worker_id
from foundation.ssh_runtime.connection import acquire_ssh_async
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response, success_response


logger = logging.getLogger(__name__)
router = APIRouter()

# GMS Assistant boot shell + same-origin proxy live in their own module
# (api.py size budget); their routes are included here.
router.include_router(gms_assistant_proxy.router)

# Template factory (initialized from app.py)
_templates = None

SHELL_PAGE_TITLES = {
    "test": "测试界面 - GMS远程测试",
    "desktop": "主机桌面 - GMS远程测试",
    "terminal": "主机终端 - GMS远程测试",
    "users": "用户管理 - GMS远程测试",
    "devices": "设备管理 - GMS远程测试",
    "reports": "报告管理 - GMS远程测试",
    "report-analysis": "报告分析 - GMS远程测试",
    "apk-analysis": "APK分析 - GMS远程测试",
    "test-suites": "测试套件 - GMS远程测试",
    "api-docs": "系统接口 - GMS远程测试",
    "architecture": "系统架构 - GMS远程测试",
    "websites": "常用网址 - GMS远程测试",
    "tools": "常用工具 - GMS远程测试",
    "security-audit": "安全审计 - GMS 远程测试",
    "gms-assistant": "GMS助手 - GMS 远程测试",
    "automation": "自动工坊 - GMS 远程测试",
    "cluster": "主机集群 - GMS 远程测试",
    "redmine-agent": "Redmine - GMS 远程测试",
    "gerrit-dashboard": "Gerrit看板 - GMS 远程测试",
    "agent": "私人助理 - GMS 远程测试",
    "notes": "知识空间 - GMS 远程测试",
}

def init_templates(templates):
    """Initialize Jinja2 templates reference from the main app."""
    global _templates
    _templates = templates


# ==================== Root Page ====================

@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Serve the browser's conventional favicon URL."""
    return FileResponse(
        os.path.join(PROJECT_ROOT, "web", "static", "favicon.svg"),
        media_type="image/svg+xml",
    )


@router.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """主页 - 使用FastAPI专用模板"""
    config = dict(config_manager.load_config())
    # 模板使用解析后的运行时主机和用户名。
    config["ubuntu_user"] = config_manager.get_ubuntu_user(config)
    config["ubuntu_host"] = config_manager.get_ubuntu_host(config)
    request_host = str(request.url.hostname or "").strip()
    if (
        str(config["ubuntu_host"]).strip().lower() in {"127.0.0.1", "localhost", "::1"}
        and request_host
        and request_host.lower() not in {"127.0.0.1", "localhost", "::1"}
    ):
        config["ubuntu_host"] = request_host
    saved_page = request.cookies.get("gms_current_page") or "test"
    initial_title = SHELL_PAGE_TITLES.get(saved_page, SHELL_PAGE_TITLES["test"])
    user = get_authenticated_user(request)
    # The initial scope is a presentation hint only. The browser must still
    # resolve the authenticated workspace context before any scoped operation.
    initial_scope = (
        load_workspace_context(owner_id_from_request(request))["scope_mode"]
        if user is not None else "pending"
    )

    # local_worker_id: 单一真值, 随页面注入前端 (shell.html bootstrap)。
    # ubuntu_user/ubuntu_host: 同一真值通道，供静态终端脚本读取默认
    # SSH 端点（外置 JS 不经 Jinja 渲染，历史占位符会原样显示）。
    response = _templates.TemplateResponse(
        request=request, name="shell.html",
        context={"config": config, "initial_title": initial_title,
                 "document_actor": browser_actor_key(user),
                 "initial_workspace_scope": initial_scope,
                 "local_worker_id": _get_local_worker_id(),
                 "ubuntu_user": config["ubuntu_user"],
                 "ubuntu_host": config["ubuntu_host"]},
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


# Enterprise build servers often cannot reach
# github.com, so the installer prefers a jq binary served by the Controller
# itself over the GitHub fallback. Integrity is double-checked: the endpoint
# only serves the pinned file path, and the installer verifies the
# SHA-256 it receives in the X-GMS-SHA256 header before installing.
JQ_BIN_PATH = os.path.join(PROJECT_ROOT, "tools", "jq-linux-amd64")
_JQ_MIN_BYTES = 1024 * 1024
_JQ_EM_X86_64 = 62  # e_machine value for EM_X86_64


def jq_binary_rejection_reason(data: bytes) -> str | None:
    """Return why ``data`` is not a usable Linux x86-64 jq binary, else None."""
    if len(data) < _JQ_MIN_BYTES:
        return (
            f"文件过小（{len(data)} 字节），不像 jq 发布二进制"
            "（可能是依赖 libjq 的发行版包装或截断文件）"
        )
    if data[:4] != b"\x7fELF":
        return "不是 ELF 文件（可能是文本/HTML 误存为二进制）"
    if len(data) < 20:
        return "ELF 头不完整"
    if data[4] != 2:  # ELFCLASS64
        return "不是 64 位 ELF"
    if data[5] != 1:  # little-endian
        return "不是小端 ELF"
    machine = int.from_bytes(data[18:20], "little")
    if machine != _JQ_EM_X86_64:
        return f"不是 x86-64 二进制（e_machine={machine}）"
    return None


def load_jq_binary() -> tuple[bytes, str, str | None]:
    """Read the pinned file and return ``(data, sha256, rejection_reason)``."""
    with open(JQ_BIN_PATH, "rb") as jq_file:
        data = jq_file.read()
    digest = hashlib.sha256(data).hexdigest()
    return data, digest, jq_binary_rejection_reason(data)


@router.get("/api/system/tools/jq")
async def download_jq_binary(request: Request) -> Response:
    """Serve the pinned jq binary for the skill installer."""
    try:
        data, digest, rejection = await asyncio.to_thread(load_jq_binary)
    except OSError:
        logger.warning("[TOOLS_JQ] pinned jq binary missing: %s", JQ_BIN_PATH)
        return error_response("jq 二进制不可用", status_code=404)
    if rejection:
        logger.error(
            "[TOOLS_JQ] staged jq binary rejected (%s): %s",
            JQ_BIN_PATH,
            rejection,
        )
        return error_response(f"jq 二进制不可用: {rejection}", status_code=404)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="jq"',
            "X-GMS-SHA256": digest,
            "Cache-Control": "no-store",
        },
    )


# ==================== Agent Package Registry ====================
# The Controller is the single production distribution source for the GMS
# Agent Runtime; implementation lives in features/system/agent_package/registry.py.
# Endpoints:
#   GET /api/agent/install                                 bootstrap installer
#   GET /api/agent/install.sh                              one-line curl|bash installer
#   GET /api/agent/ca.crt                                  Controller CA (install.sh TOFU source)
#   GET /api/agent/packages/gms-remote-test/manifest      latest version + SHA-256
#   GET /api/agent/packages/gms-remote-test/{version}     distribution zip


@router.get("/api/agent/install")
async def agent_install_bootstrap(request: Request):
    return await agent_package_registry.agent_bootstrap_installer(request)


@router.get("/api/agent/install.sh")
async def agent_install_sh_endpoint(request: Request):
    """Agent 安装器：配对码通过终端提示或受保护文件读取。"""
    return await agent_package_registry.agent_install_sh(request)


@router.get("/api/agent/ca.crt")
async def agent_ca_cert_endpoint(request: Request):
    """Controller CA 证书分发(install.sh 在系统校验失败时的 TOFU 信任源)"""
    return await agent_package_registry.agent_ca_cert(request)


@router.get("/api/agent/packages/gms-remote-test/manifest")
async def agent_package_manifest_endpoint(request: Request):
    return await agent_package_registry.agent_package_manifest(request)


@router.get("/api/agent/packages/gms-remote-test/{version}")
async def agent_package_download_endpoint(version: str, request: Request):
    return await agent_package_registry.agent_package_download(version, request)


# ==================== Architecture Page ====================

ARCHITECTURE_TOPOLOGIES = {
    "PLATFORM_TOPOLOGY": "platform-topology.mmd",
    "USBIP_TOPOLOGY": "usbip-topology.mmd",
    "AOA_TOPOLOGY": "aoa-topology.mmd",
    "FIRMWARE_TOPOLOGY": "firmware-topology.mmd",
    "TEST_FLOW_TOPOLOGY": "test-flow-topology.mmd",
    "AGENT_ANALYSIS_TOPOLOGY": "agent-analysis-topology.mmd",
    "IDENTITY_TOPOLOGY": "identity-topology.mmd",
    "KNOWLEDGE_ASSISTANT_TOPOLOGY": "knowledge-assistant-topology.mmd",
}


_ARCHITECTURE_RENDER_CACHE: dict[str, tuple[tuple[Any, ...], str]] = {}


def _render_architecture_page_sync(architecture_file: str) -> str | None:
    if not os.path.exists(architecture_file):
        return None
    config = config_manager.load_config()
    ui_defaults = config.get("ui_defaults") or {}
    build_server = str(ui_defaults.get("architecture_build_server") or "未配置")

    mtimes: list[Any] = [os.path.getmtime(architecture_file), build_server]
    topology_paths: dict[str, str] = {}
    for placeholder, source_name in ARCHITECTURE_TOPOLOGIES.items():
        topology_file = os.path.join(PROJECT_ROOT, 'docs', 'architecture', source_name)
        topology_paths[placeholder] = topology_file
        try:
            mtimes.append(os.path.getmtime(topology_file))
        except OSError:
            mtimes.append(None)

    cache_key = tuple(mtimes)
    cached = _ARCHITECTURE_RENDER_CACHE.get(architecture_file)
    if cached is not None and cached[0] == cache_key:
        return cached[1]

    with open(architecture_file, encoding='utf-8') as f:
        content = f.read()
    if "{{BUILD_SERVER_LABEL}}" in content:
        content = content.replace("{{BUILD_SERVER_LABEL}}", html.escape(build_server))
    for placeholder, source_name in ARCHITECTURE_TOPOLOGIES.items():
        marker = f"{{{{{placeholder}}}}}"
        if marker not in content:
            continue
        with open(topology_paths[placeholder], encoding='utf-8') as source:
            content = content.replace(marker, render_topology(source.read(), source_name=source_name))

    _ARCHITECTURE_RENDER_CACHE[architecture_file] = (cache_key, content)
    return content


@router.get("/templates/architecture.html")
async def get_architecture(request: Request):
    """获取系统架构页，提供八个本地架构视图及规范拓扑占位符渲染。"""
    architecture_file = os.path.join(PROJECT_ROOT, 'web', 'templates', 'architecture.html')
    content = await asyncio.to_thread(_render_architecture_page_sync, architecture_file)
    if content is not None:
        return browser_session_page(request, content)
    return error_response("Architecture diagram not found", status_code=404)


# ==================== API Docs ====================
@router.get("/api/system/docs")
async def get_api_docs(request: Request):
    """Return the complete OpenAPI route inventory with curated metadata."""
    try:
        api_docs = build_api_catalog(request.app.openapi())
        resp = success_response(
            message=None,
            apis=api_docs,
            total=len(api_docs),
            documented=sum(bool(item["documented"]) for item in api_docs),
            source="openapi",
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp
    except Exception:
        message = record_internal_error(logger, "读取 API 文档", "Error getting API docs")
        return ApiError.internal(message).to_response()


# ==================== API Help ====================

@router.get("/api/system/help")
async def get_api_help(request: Request, api_path: str | None = None):
    """返回全部 API 列表或指定路径的详细帮助。"""
    try:
        catalog = build_api_catalog(request.app.openapi())
        text_content = format_catalog_help(catalog, str(request.base_url), api_path)
        if text_content is None:
            return ApiError.not_found(f"API not found: /{str(api_path or '').lstrip('/')}").to_response()

        return PlainTextResponse(
            content=text_content,
            headers={
                "Cache-Control": "public, max-age=300",
                "Content-Type": "text/plain; charset=utf-8"
            }
        )
    except HTTPException:
        raise
    except Exception:
        message = record_internal_error(logger, "读取 API 帮助", "Error getting API help")
        return ApiError.internal(message).to_response()


# ==================== WebSocket ====================


async def refresh_devices_websocket(
    _client_id: str,
    websocket: WebSocket,
) -> None:
    try:
        config = config_manager.load_config()
        ssh = await acquire_ssh_async(ssh_manager.get_connection, config)
        if not ssh:
            return
        try:
            devices_result = await asyncio.to_thread(
                ssh_manager.execute_command, ssh, "adb devices", 5
            )
            if devices_result.code != 0:
                return
            devices_info = []
            for line in devices_result.stdout.strip().split("\n")[1:]:
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                device_id, status = parts[:2]
                device_data = {"id": device_id, "status": status}
                lock_status = device_lock_manager.get_lock_status(device_id)
                if lock_status:
                    device_data["locked"] = True
                    device_data["locked_by"] = lock_status["locked_by"]
                devices_info.append(device_data)
            await websocket.send_json(
                {"type": "devices_updated", "devices": devices_info}
            )
        finally:
            ssh_manager.return_connection(ssh)
    except Exception:
        message = record_internal_error(
            logger, "刷新设备列表", "Error refreshing devices"
        )
        await websocket.send_json({
            "type": "error",
            "code": "INTERNAL_ERROR",
            "message": message,
        })


async def handle_tradefed_list_results(
    _client_id: str,
    websocket: WebSocket,
    data: dict,
) -> None:
    from features.test_execution import (
        execute_tradefed_command,
        parse_tradefed_list_results,
        resolve_tradefed_target,
    )

    ssh = None
    try:
        config = config_manager.load_config()
        suite_path, tradefed_bin = await asyncio.to_thread(
            resolve_tradefed_target, config, str(data.get("suite_path") or ""),
            str(data.get("tradefed_bin") or ""),
        )
        ssh = await acquire_ssh_async(ssh_manager.get_connection, config)
        if not ssh:
            await websocket.send_json(
                {"type": "tradefed_list_results_error", "error": "SSH 连接失败"}
            )
            return
        if not suite_path or not tradefed_bin:
            await websocket.send_json(
                {
                    "type": "tradefed_list_results_error",
                    "error": "缺少参数：suite_path 或 tradefed_bin",
                }
            )
            return
        output, error, code = await asyncio.to_thread(
            execute_tradefed_command, ssh, suite_path, tradefed_bin
        )
        command = f"cd '{suite_path}' && {tradefed_bin} list results"
        if code == 0:
            parsed = parse_tradefed_list_results(output)
            await websocket.send_json(
                {
                    "type": "tradefed_list_results",
                    "success": True,
                    "output": output,
                    "columns": parsed.get("columns", []),
                    "results": parsed.get("results", []),
                    "count": len(parsed.get("results", [])),
                    "command": command,
                }
            )
        else:
            await websocket.send_json(
                {
                    "type": "tradefed_list_results_error",
                    "success": False,
                    "error": error or f"命令执行失败，退出代码：{code}",
                    "command": command,
                }
            )
    except ValueError as exc:
        await websocket.send_json({"type": "tradefed_list_results_error", **ApiError.invalid_semantics(str(exc)).envelope()})
    except RuntimeError:
        await websocket.send_json({"type": "tradefed_list_results_error", **ApiError.upstream_failure("套件清单服务不可用").envelope()})
    except Exception:
        message = record_internal_error(
            logger,
            "列出 Tradefed 结果",
            "[TRADEFED_LIST_RESULTS] Error",
        )
        await websocket.send_json(
            {
                "type": "tradefed_list_results_error",
                "success": False,
                "code": "INTERNAL_ERROR",
                "error": message,
            }
        )
    finally:
        if ssh:
            ssh_manager.return_connection(ssh)


@router.websocket("/api/system/websocket/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    """WebSocket连接端点"""
    is_notification_socket = not client_id.startswith('terminal_')
    identity = await authorize_websocket_identity(websocket, client_id)
    if identity is None:
        return
    client_id, display_client_id, username = identity
    client_ip = _get_websocket_client_ip(websocket)

    subscribed = False
    if is_notification_socket:
        try:
            global_state.websocket_registry.subscribe(client_id, websocket)
            subscribed = True
        except WebSocketLimitExceededError as exc:
            logger.warning("WebSocket quota exceeded for %s: %s", client_id, exc)
            await websocket.close(code=4429, reason="Too many WebSocket connections")
            return

    conn_key = id(websocket)
    try:
        await websocket.accept()
        if users_runtime.get_or_create_user_state:
            users_runtime.get_or_create_user_state(client_id)
        else:
            with global_state.user_states_lock:
                global_state.user_states.setdefault(client_id, {
                    "running": False,
                    "devices": [],
                    "created_at": utc_iso(timespec='auto'),
                    "last_seen": utc_iso(timespec='auto'),
                })
        with global_state.user_states_lock:
            state = global_state.user_states.get(client_id)
            if state is not None:
                state["client_username"] = username
                connections = state.setdefault("active_connections", {})
                connections[conn_key] = {
                    "client_ip": client_ip,
                    "display_client_id": display_client_id,
                    "kind": "notification" if is_notification_socket else "terminal",
                    "connected_at": utc_iso(timespec='auto'),
                }
                if is_notification_socket or not state.get("client_ip"):
                    state["client_ip"] = client_ip
                if is_notification_socket or not state.get("display_client_id"):
                    state["display_client_id"] = display_client_id
        # PTY traffic is private to its dedicated socket.
        logger.info(f"WebSocket client connected: {client_id} ({display_client_id})")
    except Exception:
        if subscribed:
            global_state.websocket_registry.unsubscribe(client_id, websocket)
        raise

    admin_handlers = {
        "terminal_connect": handle_terminal_connect,
        "terminal_input": handle_terminal_input,
        "terminal_resize": handle_terminal_resize,
        "tradefed_list_results": handle_tradefed_list_results,
    }
    try:
        while True:
            # 接收消息（添加30秒超时，用于心跳检测）
            try:
                data = await asyncio.wait_for(websocket.receive_json(), timeout=30.0)
                if not isinstance(data, dict):
                    continue
                message_type = data.get('type')
            except asyncio.TimeoutError:
                # 超时后发送心跳包，保持连接活跃
                try:
                    await websocket.send_json({
                        'type': 'heartbeat',
                        'timestamp': utc_iso(timespec='auto')
                    })
                    continue
                except Exception as e:
                    logger.warning(f"[WebSocket] Failed to send heartbeat for {client_id}: {e}")
                    break

            if message_type == 'ping':
                await websocket.send_json({
                    'type': 'pong',
                    'timestamp': utc_iso(timespec='auto')
                })

            elif message_type == 'refresh_devices':
                await refresh_devices_websocket(client_id, websocket)

            elif isinstance(message_type, str) and message_type in admin_handlers:
                if await asyncio.to_thread(is_elevated, websocket, revalidate_session=True):
                    await admin_handlers[message_type](client_id, websocket, data)
                    continue
                error = '需要管理员权限'
                if message_type in {'terminal_input', 'terminal_resize'}:
                    close_websocket_terminal(websocket)
                    error = '管理员授权已失效，终端已关闭'
                await websocket.send_json(
                    build_elevation_required_detail(
                        error,
                        action_label='主机终端交互',
                        extra={'type': 'terminal_error', 'error': error},
                    )
                )

    except WebSocketDisconnect:
        logger.info(f"WebSocket client disconnected: {client_id}")
    except Exception as e:
        logger.error(f"WebSocket error for {client_id}: {e}")
    finally:
        with global_state.user_states_lock:
            state = global_state.user_states.get(client_id)
            if state is not None:
                connections = state.get("active_connections")
                if isinstance(connections, dict):
                    connections.pop(conn_key, None)
                    if connections:
                        latest = next(reversed(connections.values()))
                        state["client_ip"] = latest.get("client_ip") or state.get("client_ip")
                        state["display_client_id"] = (
                            latest.get("display_client_id") or state.get("display_client_id")
                        )
        if subscribed:
            global_state.websocket_registry.unsubscribe(client_id, websocket)

        close_websocket_terminal(websocket)
