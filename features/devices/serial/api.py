"""REST, WebSocket, and embedded page routes for local serial consoles."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from features.auth import (
    CurrentUser,
    browser_session_page,
    build_elevation_required_detail,
    has_permission,
    principal_actor_id,
    principal_owner_id,
    require_agent_scope,
    require_authenticated_user_when_auth_required,
    require_human_principal_when_auth_required,
    require_permission_when_auth_required,
    validate_websocket_request,
)
from foundation.config.runtime_env import env_get
from foundation.net.websocket_registry import WebSocketLimitExceededError, websocket_registry
from foundation.observability.timestamps import utc_iso
from foundation.ports.cluster import get_local_worker_id, run_worker_command
from foundation.web.browser_assets import business_asset_response
from foundation.web.error_model import ApiError
from foundation.web.responses import success_response

from .access import (
    SerialWriterClaim,
    acquire_writer_claim,
    audit_console_event,
    device_serial_availability,
    human_can_read_port,
    release_writer_claim,
    renew_writer_claim,
    require_visible_port,
    visible_ports,
    writer_claim_is_current,
)
from .service import serial_console_service
from .storage import DEFAULT_BAUDRATE, DEFAULT_BYTESIZE, DEFAULT_PARITY, DEFAULT_STOPBITS


router = APIRouter(prefix="/api/devices/console", tags=["devices-console"])
page_router = APIRouter()
logger = logging.getLogger(__name__)


def _require_console_read(request: Request) -> CurrentUser | None:
    """Require devices.read for Agent Tokens while preserving human access."""

    user = require_authenticated_user_when_auth_required(request)
    if (
        user is not None
        and getattr(request.state, "auth_method", None) == "agent_token"
    ):
        return require_agent_scope("devices.read")(request)
    return user


_READ_ACCESS = [Depends(_require_console_read)]


class BindingUpdate(BaseModel):
    label: str = Field(default="", max_length=120)
    device_id: str = Field(default="", max_length=200)
    worker_id: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=500)
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: float = DEFAULT_STOPBITS
    rtscts: bool = False
    xonxoff: bool = False
    capture_enabled: bool = False
    newline: str = "cr"


def _capture_operator(request: Request) -> tuple[str, str]:
    """Account that owns the capture and the principal who started it."""
    try:
        return principal_owner_id(request), principal_actor_id(request)
    except HTTPException:
        return "", ""


def _service_error(exc: Exception):
    if isinstance(exc, ApiError):
        return exc.to_response()
    if isinstance(exc, ValueError):
        return ApiError.malformed_request(str(exc)).to_response()
    if isinstance(exc, KeyError):
        return ApiError.not_found(str(exc.args[0])).to_response()
    message = str(exc)
    if isinstance(exc, (OSError, PermissionError)) or any(
        marker in message for marker in ("pyserial", "权限不足", "枚举串口")
    ):
        return ApiError.dependency_unavailable(
            message,
            next_actions=(
                {"action": "检查 pyserial/pyudev、dialout 权限和串口设备节点"},
            ),
        ).to_response()
    return ApiError.conflict(message).to_response()


@page_router.get("/devices-console", response_class=HTMLResponse)
def devices_console_page(request: Request, _user=Depends(require_authenticated_user_when_auth_required)):
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    html = (ui_dir / "page.html").read_text(encoding="utf-8")
    return browser_session_page(request, html)


@page_router.get("/devices-console/page.css", include_in_schema=False)
def devices_console_page_css():
    """页面样式走静态资源（CSP 收紧后禁止 inline <style>）。"""
    return business_asset_response("/devices-console/page.css", "text/css; charset=utf-8")


@page_router.get("/devices-console/page.js")
def devices_console_page_js():
    """页面脚本走静态资源（CSP 收紧后禁止 inline <script>）。"""
    return business_asset_response("/devices-console/page.js", "application/javascript")


@router.get("/ports", dependencies=_READ_ACCESS)
def list_ports(request: Request):
    try:
        ports = visible_ports(request, serial_console_service.list_ports())
    except Exception as exc:
        return _service_error(exc)
    return success_response(
        data={"ports": ports, "count": len(ports), "updated_at": utc_iso()},
        message="串口列表已更新",
    )


@router.get("/availability/{device_id}", dependencies=_READ_ACCESS)
def serial_availability(
    request: Request,
    device_id: str,
    worker_id: str = Query(default=""),
):
    selected_worker = str(worker_id or get_local_worker_id()).strip()
    try:
        ports = visible_ports(request, serial_console_service.list_ports())
        result = device_serial_availability(
            ports, device_id=str(device_id or "").strip(), worker_id=selected_worker
        )
    except Exception as exc:
        return _service_error(exc)
    return success_response(data=result, message="设备串口可用性已评估")


@router.put("/bindings/{port_key}", dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ])
def update_binding(request: Request, port_key: str, body: BindingUpdate):
    try:
        value = body.model_dump()
        if value["device_id"]:
            if not value["worker_id"]:
                value["worker_id"] = get_local_worker_id()
            if value["worker_id"] != get_local_worker_id():
                return ApiError.invalid_semantics(
                    "Controller 本机串口只能绑定到本机 Worker 设备"
                ).to_response()
        else:
            # 设备无法开机/未枚举拿不到 SN 时允许不关联设备：仅备注+
            # 波特率+常驻采集即可完成绑定（前端弹窗对应留空下拉），
            # 设备关联待板卡可枚举后再编辑补填。
            value["worker_id"] = ""
        port = next(
            (
                item
                for item in serial_console_service.list_ports()
                if item.get("port_key") == port_key
            ),
            None,
        )
        if port is None:
            return ApiError.not_found("串口不存在").to_response()
        if port.get("identity_stable") is False:
            return ApiError.conflict(
                "该端口只有易变的 tty 名称，不能持久绑定；请配置 udev by-id 或稳定 USB 路径"
            ).to_response()
        owner_id, actor_id = _capture_operator(request)
        binding = serial_console_service.update_binding(
            port_key, value, owner_id=owner_id, actor_id=actor_id,
        )
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None),
        "serial_binding_updated",
        {"port_key": port_key, "binding": binding},
        status="ok",
    )
    return success_response(
        data={"port_key": port_key, "binding": binding}, message="串口绑定已保存"
    )


@router.delete("/bindings/{port_key}", dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ])
def delete_binding(request: Request, port_key: str):
    try:
        port = next(
            (item for item in serial_console_service.list_ports() if item.get("port_key") == port_key),
            {"port_key": port_key},
        )
        deleted = serial_console_service.delete_binding(port_key)
    except Exception as exc:
        return _service_error(exc)
    if not deleted:
        return ApiError.not_found("串口绑定不存在").to_response()
    audit_console_event(
        getattr(request.state, "current_user", None),
        "serial_binding_deleted",
        port,
        status="ok",
    )
    return success_response(data={"port_key": port_key}, message="串口绑定已删除")


@router.post("/ports/{port_key}/capture/start", dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ])
def start_capture(request: Request, port_key: str):
    try:
        owner_id, actor_id = _capture_operator(request)
        binding = serial_console_service.set_capture(
            port_key, True, owner_id=owner_id, actor_id=actor_id,
        )
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None), "serial_capture_started",
        {"port_key": port_key, "binding": binding}, status="ok")
    return success_response(data={"binding": binding}, message="常驻采集已启动")


@router.post("/ports/{port_key}/capture/stop", dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ])
def stop_capture(request: Request, port_key: str):
    try:
        owner_id, actor_id = _capture_operator(request)
        binding = serial_console_service.set_capture(
            port_key, False, owner_id=owner_id, actor_id=actor_id,
        )
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None), "serial_capture_stopped",
        {"port_key": port_key, "binding": binding}, status="ok")
    return success_response(data={"binding": binding}, message="常驻采集已停止")


def _capture_status(
    port_key: str, port: dict[str, Any] | None = None
) -> dict[str, Any]:
    """空日志时派生采集状态与下一步指引。

    list_ports() 已聚合 binding/online/capture_enabled/capture_active/
    error，这里直接复用；不改动 serial_console.py（其行数正卡在大小
    天花板上）。返回的 hint 用一句话回答「是没接线、没绑定、还是没开
    采集」，避免 agent/用户拿到空结果后无从排查。
    """
    port = port or next(
        (
            item
            for item in serial_console_service.list_ports()
            if item.get("port_key") == port_key
        ),
        None,
    )
    if port is None:
        return {
            "bound": False,
            "device_online": False,
            "capture_enabled": False,
            "capture_active": False,
            "hint": "该串口键未注册：确认设备已接入并在串口控制台页(/devices-console)重新扫描绑定。",
        }
    binding = port.get("binding")
    capture_enabled = bool(port.get("capture_enabled"))
    device_online = bool(port.get("online"))
    if not binding:
        hint = "该串口尚未绑定。在串口控制台页(/devices-console)选择设备并绑定后开启采集。"
    elif not device_online:
        hint = "串口已绑定但当前不在线(未插入或驱动未加载)，接好线后重试。"
    elif not capture_enabled:
        hint = "已绑定但常驻采集未开启：在串口控制台页对该端口开启「采集」，或 POST /api/devices/console/ports/{port_key}/capture/start。"
    elif not port.get("capture_active"):
        hint = str(port.get("error") or "采集已启用但串口尚未成功打开，请检查占用和 dialout 权限。")
    else:
        hint = "采集已开启但日志为空：确认目标端确有输出(u-boot/内核早期打印)，并核对绑定波特率与目标一致。"
    return {
        "bound": bool(binding),
        "device_online": device_online,
        "capture_enabled": capture_enabled,
        "capture_active": bool(port.get("capture_active")),
        "error": port.get("error"),
        "hint": hint,
    }


@router.get("/ports/{port_key}/logs", dependencies=_READ_ACCESS)
def read_logs(
    request: Request,
    port_key: str,
    tail: int = Query(default=500, ge=1, le=10_000),
    date: str | None = Query(default=None),
):
    try:
        port = require_visible_port(
            request, serial_console_service.list_ports(), port_key
        )
        result = serial_console_service.read_log(port_key, date=date, tail=tail)
    except Exception as exc:
        return _service_error(exc)
    if not result.get("lines"):
        # 空结果必须可定位原因：没接线、没绑定、没开采集。
        try:
            result["capture_status"] = _capture_status(port_key, port)
        except Exception:  # 状态派生失败不阻塞日志读取本身
            logger.debug("capture status derivation failed", exc_info=True)
    return success_response(data=result, message="日志已读取")


@router.get("/ports/{port_key}/logs/download", dependencies=_READ_ACCESS)
def download_log(
    request: Request, port_key: str, date: str | None = Query(default=None)
):
    try:
        require_visible_port(request, serial_console_service.list_ports(), port_key)
        path = serial_console_service.log_path(port_key, date)
    except Exception as exc:
        return _service_error(exc)
    if not path.is_file():
        return ApiError.not_found("日志文件不存在").to_response()
    return FileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        filename=f"{port_key}-{path.name}",
    )


@router.delete("/ports/{port_key}/logs", dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ])
def clear_logs(request: Request, port_key: str):
    try:
        port = next(
            (item for item in serial_console_service.list_ports() if item.get("port_key") == port_key),
            {"port_key": port_key},
        )
        deleted = serial_console_service.clear_logs(port_key)
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None), "serial_logs_cleared",
        port, status="ok", byte_count=deleted)
    return success_response(data={"deleted_files": deleted}, message="串口日志已清空")


SERIAL_WS_HIGH_WATERMARK_BYTES = 262_144
SERIAL_WS_LOW_WATERMARK_BYTES = 65_536
SERIAL_WS_ACK_TIMEOUT_SECONDS = 2.0


class _SerialFlowController:
    """Byte-watermark ACK backpressure controller for serial WebSocket streams."""

    def __init__(
        self,
        *,
        high_watermark: int = SERIAL_WS_HIGH_WATERMARK_BYTES,
        low_watermark: int = SERIAL_WS_LOW_WATERMARK_BYTES,
        ack_timeout: float = SERIAL_WS_ACK_TIMEOUT_SECONDS,
    ) -> None:
        self.high_watermark = max(1024, int(high_watermark))
        self.low_watermark = max(512, min(int(low_watermark), self.high_watermark))
        self.ack_timeout = max(0.1, float(ack_timeout))
        self.unacked_bytes = 0
        self._resume_event = asyncio.Event()
        self._resume_event.set()

    def record_sent(self, byte_count: int) -> None:
        self.unacked_bytes += max(0, int(byte_count))
        if self.unacked_bytes >= self.high_watermark:
            self._resume_event.clear()

    def record_ack(self, byte_count: int) -> None:
        self.unacked_bytes = max(0, self.unacked_bytes - max(0, int(byte_count)))
        if self.unacked_bytes <= self.low_watermark:
            self._resume_event.set()

    async def wait_if_paused(self) -> None:
        if self._resume_event.is_set():
            return
        try:
            await asyncio.wait_for(self._resume_event.wait(), timeout=self.ack_timeout)
        except asyncio.TimeoutError:
            # 兼容未实现 ack 协议的旧客户端，超时后释放窗口避免永久卡死。
            self.unacked_bytes = 0
            self._resume_event.set()


async def _send_serial_data(
    websocket: WebSocket,
    queue: asyncio.Queue[Any],
    flow: _SerialFlowController | None = None,
) -> None:
    while True:
        if flow is not None:
            await flow.wait_if_paused()
        data = await queue.get()
        if data is None:
            await websocket.close(code=4404, reason="串口绑定已删除")
            return
        await websocket.send_json({"type": "data", "data": data})
        if flow is not None:
            flow.record_sent(len(str(data).encode("utf-8")))


def _websocket_can_write(websocket: WebSocket, user: CurrentUser | None) -> bool:
    return user is None or has_permission(
        websocket, user, "devices.inventory", revalidate_session=True
    )


@router.websocket("/ws/{port_key}")
async def serial_console_websocket(websocket: WebSocket, port_key: str):
    user, close_code = await asyncio.to_thread(validate_websocket_request, websocket)
    if close_code is not None:
        await websocket.close(code=close_code)
        return

    subscriber_id = ""
    sender: asyncio.Task | None = None
    writer_claim: SerialWriterClaim | None = None
    port: dict[str, Any] | None = None
    # 端口枚举（~15ms）与写锁续约（TTL 120s）无需逐按键执行：端口信息每 2s、
    # 续约每 30s 刷新一次，其余按键直达串口写线程。
    last_port_refresh = 0.0
    last_claim_renew = 0.0
    pending_audit_bytes = 0
    last_audit_flush = time.monotonic()

    async def _flush_write_audit() -> None:
        nonlocal pending_audit_bytes, last_audit_flush
        if pending_audit_bytes <= 0:
            return
        flushed = pending_audit_bytes
        pending_audit_bytes = 0
        last_audit_flush = time.monotonic()
        await asyncio.to_thread(
            audit_console_event,
            user, "serial_write", port, status="ok", byte_count=flushed,
        )

    try:
        initial_ports = await asyncio.to_thread(serial_console_service.list_ports)
        port = next(
            (
                item
                for item in initial_ports
                if item.get("port_key") == port_key
            ),
            None,
        )
        if port is None:
            raise KeyError("串口不存在")
        can_read = await asyncio.to_thread(human_can_read_port, user, port)
        if not can_read:
            await websocket.close(code=4403, reason="设备已被其他用户锁定，无法监听串口")
            return
        serial_owner_key = f"serial:{user.resource_owner_id if user else 'anon'}"
        try:
            serial_ws_limit = max(1, int(str(env_get("GMS_SERIAL_WS_MAX_PER_USER", "6") or "6").strip()))
        except ValueError:
            serial_ws_limit = 6
        slot_cm = websocket_registry.acquire_route_slot(serial_owner_key, limit=serial_ws_limit)
        slot_cm.__enter__()
    except WebSocketLimitExceededError:
        await websocket.close(code=4429, reason="Too many serial WebSocket connections")
        return
    except KeyError as exc:
        if websocket.client_state.name != "CONNECTED":
            await websocket.close(code=4404, reason=str(exc.args[0]))
        return
    try:
        subscriber_id, queue, backlog = await serial_console_service.subscribe(port_key)
        can_write = await asyncio.to_thread(_websocket_can_write, websocket, user)
        identity_verified = bool((port.get("binding") or {}).get("identity_verified"))
        if can_write and user is not None and not user.has_permission("devices.inventory"):
            websocket.state.requires_live_elevation = True
        await websocket.accept()
        await websocket.send_json(
            {
                "type": "backlog",
                "data": backlog,
                "writable": can_write and identity_verified,
                "elevation_required": not can_write and identity_verified,
                "port_status": _capture_status(port_key, port),
            }
        )
        flow_controller = _SerialFlowController()
        sender = asyncio.create_task(_send_serial_data(websocket, queue, flow_controller))
        while True:
            message = await websocket.receive_json()
            message_type = str(message.get("type") or "")
            if message_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue
            if message_type == "ack":
                try:
                    ack_bytes = int(message.get("bytes") or 0)
                except (TypeError, ValueError):
                    ack_bytes = 0
                if ack_bytes > 0:
                    flow_controller.record_ack(ack_bytes)
                continue
            if message_type not in {"input", "break", "control"}:
                await websocket.send_json(
                    {"type": "error", "error": "不支持的 WebSocket 消息类型"}
                )
                continue
            if not await asyncio.to_thread(_websocket_can_write, websocket, user):
                await asyncio.to_thread(release_writer_claim, writer_claim, user, port)
                writer_claim = None
                await websocket.send_json(
                    build_elevation_required_detail(
                        "串口写入需要管理员临时授权",
                        action_label="串口交互写入",
                        extra={"type": "error", "error": "串口写入需要管理员临时授权"},
                    )
                )
                continue
            if user is not None and not user.has_permission("devices.inventory"):
                websocket.state.requires_live_elevation = True
            try:
                now = time.monotonic()
                if writer_claim is None or now - last_port_refresh >= 2.0:
                    # 枚举含 sysfs/udev 读取，放线程池避免冻结事件循环。
                    ports = await asyncio.to_thread(serial_console_service.list_ports)
                    port = next(
                        (item for item in ports if item.get("port_key") == port_key),
                        port,
                    )
                    last_port_refresh = now
                latest = port
                claim_live = (
                    writer_claim is not None
                    and await asyncio.to_thread(writer_claim_is_current, writer_claim)
                )
                if writer_claim is not None and not claim_live:
                    await asyncio.to_thread(
                        release_writer_claim, writer_claim, user, latest
                    )
                    writer_claim = None
                if writer_claim is None:
                    writer_claim = await asyncio.to_thread(
                        acquire_writer_claim, user, latest
                    )
                    last_claim_renew = now
                elif now - last_claim_renew >= 30.0:
                    if not await asyncio.to_thread(renew_writer_claim, writer_claim):
                        await asyncio.to_thread(
                            release_writer_claim, writer_claim, user, latest
                        )
                        writer_claim = None
                        writer_claim = await asyncio.to_thread(
                            acquire_writer_claim, user, latest
                        )
                    last_claim_renew = now
                if message_type == "break":
                    duration = await asyncio.to_thread(
                        serial_console_service.send_break,
                        port_key,
                        duration=float(message.get("duration", 0.25)),
                        claim=writer_claim,
                    )
                    await asyncio.to_thread(
                        audit_console_event,
                        user, "serial_break", port, status="ok",
                    )
                    await websocket.send_json({"type": "break_sent", "duration": duration})
                    continue
                if message_type == "control":
                    lines = await asyncio.to_thread(
                        serial_console_service.set_control_lines,
                        port_key,
                        dtr=message.get("dtr"),
                        rts=message.get("rts"),
                        claim=writer_claim,
                    )
                    await asyncio.to_thread(
                        audit_console_event,
                        user, "serial_control", port, status="ok",
                    )
                    await websocket.send_json({"type": "control_applied", **lines})
                    continue
                # pyserial write 最长阻塞 write_timeout(1s)（流控/驱动
                # 卡顿），放线程池避免冻结事件循环上的其它 WS/HTTP。
                # 认领在每次写入时再核对一次，30s 续约只延长 TTL。
                written = await asyncio.to_thread(
                    serial_console_service.write,
                    port_key,
                    str(message.get("data") or ""),
                    append_newline=bool(message.get("append_newline", False)),
                    claim=writer_claim,
                )
            except (ValueError, RuntimeError) as exc:
                # 预期业务边界（占用/身份未验证/权限）；传输类错误已由
                # 服务层经 friendly_serial_error 转成稳定文案，可直接回显。
                await websocket.send_json({"type": "error", "error": str(exc)})
            except Exception:
                # 未知异常（pyserial/OS 路径/驱动/内部状态）不得把内部
                # 细节原样发给客户端。
                logger.exception("serial write failed for %s", port_key)
                await websocket.send_json({
                    "type": "error",
                    "error": "串口操作失败，请查看服务端日志",
                })
            else:
                # 先即时回执消除逐键 fsync 延迟，再按 2 秒窗口合并刷盘审计，
                # 断开连接时在 finally 兜底落盘确保审计零丢失。
                await websocket.send_json({"type": "written", "bytes": written})
                pending_audit_bytes += written
                if time.monotonic() - last_audit_flush >= 2.0:
                    await _flush_write_audit()
    except KeyError as exc:
        if websocket.client_state.name != "CONNECTED":
            await websocket.close(code=4404, reason=str(exc.args[0]))
    except (ValueError, RuntimeError) as exc:
        if websocket.client_state.name != "CONNECTED":
            await websocket.close(code=4400, reason=str(exc)[:120])
        else:
            await websocket.send_json({"type": "error", "error": str(exc)})
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception:
        # 未预期异常同样不得回显内部细节：留全栈日志，客户端只收通用
        # 错误并关闭（1011 internal error）。
        logger.exception("serial console websocket failed for %s", port_key)
        if websocket.client_state.name == "CONNECTED":
            try:
                await websocket.send_json({
                    "type": "error",
                    "error": "串口服务异常，请稍后重试",
                })
                await websocket.close(code=1011, reason="internal error")
            except Exception:
                pass
    finally:
        slot_cm.__exit__(None, None, None)
        if pending_audit_bytes > 0:
            try:
                await _flush_write_audit()
            except Exception:
                logger.warning("Failed to flush serial write audit for %s", port_key, exc_info=True)
        if writer_claim is not None:
            try:
                await asyncio.to_thread(release_writer_claim, writer_claim, user, port)
            except Exception:
                logger.warning("Failed to release serial writer claim for %s", port_key, exc_info=True)
        if sender:
            sender.cancel()
            # 客户端断开后 sender 可能已因向关闭的 socket 写数据抛出
            # ConnectionClosed（非 CancelledError），不能让它逃逸成
            # ASGI 异常日志；其余异常也在此收敛，但留 debug 痕迹，
            # 避免真正的编程错误被无声吞掉。
            try:
                await sender
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug(
                    "sender teardown failed for %s", port_key, exc_info=True)
        if subscriber_id:
            await asyncio.to_thread(
                serial_console_service.unsubscribe, port_key, subscriber_id
            )


class RemoteSerialReadRequest(BaseModel):
    device_path: str = Field(..., min_length=5, max_length=256)
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: float = DEFAULT_STOPBITS
    rtscts: bool = False
    xonxoff: bool = False
    read_seconds: float = Field(default=0.5, ge=0.1, le=2.0)
    max_bytes: int = Field(default=16384, ge=256, le=65536)


class RemoteSerialWriteRequest(BaseModel):
    device_path: str = Field(..., min_length=5, max_length=256)
    data: str = Field(default="", max_length=4096)
    append_newline: bool = False
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: float = DEFAULT_STOPBITS
    rtscts: bool = False
    xonxoff: bool = False


class RemoteSerialBreakRequest(BaseModel):
    device_path: str = Field(..., min_length=5, max_length=256)
    duration: float = Field(default=0.25, ge=0.05, le=2.0)
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: float = DEFAULT_STOPBITS
    rtscts: bool = False
    xonxoff: bool = False


class RemoteSerialControlRequest(BaseModel):
    device_path: str = Field(..., min_length=5, max_length=256)
    dtr: bool | None = None
    rts: bool | None = None
    baudrate: int = DEFAULT_BAUDRATE
    bytesize: int = DEFAULT_BYTESIZE
    parity: str = DEFAULT_PARITY
    stopbits: float = DEFAULT_STOPBITS
    rtscts: bool = False
    xonxoff: bool = False


async def _dispatch_remote_serial(
    request: Request,
    worker_id: str,
    action: str,
    payload: dict[str, Any],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    _, actor_id = _capture_operator(request)
    command_payload = {"action": action, **payload}
    result = await run_worker_command(
        worker_id,
        "serial_console",
        command_payload,
        timeout=timeout,
        actor_id=actor_id,
    )
    if not isinstance(result, dict):
        return {"worker_id": worker_id, "result": result}
    return {"worker_id": worker_id, **result}


@router.get("/workers/{worker_id}/ports", dependencies=_READ_ACCESS)
async def list_remote_worker_serial_ports(request: Request, worker_id: str):
    """Discover serial ports attached to a remote cluster Worker."""
    try:
        data = await _dispatch_remote_serial(request, worker_id, "list_ports", {})
    except HTTPException:
        raise
    except Exception as exc:
        return _service_error(exc)
    return success_response(data=data, message="远端 Worker 串口列表已获取")


@router.post("/workers/{worker_id}/ports/read", dependencies=_READ_ACCESS)
async def read_remote_worker_serial_tail(
    request: Request, worker_id: str, body: RemoteSerialReadRequest
):
    """Read a bounded live sample from a serial port on a remote cluster Worker."""
    try:
        data = await _dispatch_remote_serial(
            request, worker_id, "read_tail", body.model_dump(), timeout=12.0
        )
    except HTTPException:
        raise
    except Exception as exc:
        return _service_error(exc)
    return success_response(data=data, message="远端串口输出已读取")


@router.post(
    "/workers/{worker_id}/ports/write",
    dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ],
)
async def write_remote_worker_serial(
    request: Request, worker_id: str, body: RemoteSerialWriteRequest
):
    """Write a bounded UTF-8 payload to a serial port on a remote cluster Worker."""
    try:
        data = await _dispatch_remote_serial(
            request, worker_id, "write", body.model_dump(), timeout=10.0
        )
    except HTTPException:
        raise
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None),
        "remote_serial_write",
        {"worker_id": worker_id, "device_path": body.device_path},
        status="ok",
        byte_count=int(data.get("written") or 0),
    )
    return success_response(data=data, message="远端串口写入已完成")


@router.post(
    "/workers/{worker_id}/ports/break",
    dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ],
)
async def send_remote_worker_serial_break(
    request: Request, worker_id: str, body: RemoteSerialBreakRequest
):
    """Send a hardware BREAK signal to a serial port on a remote cluster Worker."""
    try:
        data = await _dispatch_remote_serial(
            request, worker_id, "send_break", body.model_dump(), timeout=10.0
        )
    except HTTPException:
        raise
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None),
        "remote_serial_break",
        {"worker_id": worker_id, "device_path": body.device_path},
        status="ok",
    )
    return success_response(data=data, message="远端串口 BREAK 已发送")


@router.post(
    "/workers/{worker_id}/ports/control",
    dependencies=[
        Depends(require_human_principal_when_auth_required),
        Depends(require_permission_when_auth_required("devices.inventory")),
    ],
)
async def set_remote_worker_serial_control(
    request: Request, worker_id: str, body: RemoteSerialControlRequest
):
    """Toggle DTR/RTS modem control lines on a remote cluster Worker serial port."""
    try:
        data = await _dispatch_remote_serial(
            request, worker_id, "set_control_lines", body.model_dump(), timeout=10.0
        )
    except HTTPException:
        raise
    except Exception as exc:
        return _service_error(exc)
    audit_console_event(
        getattr(request.state, "current_user", None),
        "remote_serial_control",
        {"worker_id": worker_id, "device_path": body.device_path},
        status="ok",
    )
    return success_response(data=data, message="远端串口控制线已更新")
