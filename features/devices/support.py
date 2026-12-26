from __future__ import annotations

import asyncio
import functools
import inspect
import logging
from typing import Any

from fastapi.responses import JSONResponse

from foundation.error_model import ApiError
from foundation.responses import error_response
from foundation.responses import ssh_connection_failed_response as _ssh_connection_failed_response
from foundation.ssh_runtime.connection import acquire_ssh_async
from foundation.timestamps import utc_iso
from foundation.websocket_registry import notification_targets, send_notification

from . import runtime
from .locks import device_lock_manager
from .manager import device_manager
from .operations.claims import (
    acquire_device_operation_claim,
    audit_device_operation,
    release_device_operation_claim,
)


logger = logging.getLogger(__name__)

# Shared review-page login shell used by deployment/debug approval routes;
# request data stays behind authenticated APIs.
LOGIN_ASSETS = '''<link rel="stylesheet" href="/static/css/theme.css">
<link rel="stylesheet" href="/static/css/ui-foundations.css">
<link rel="stylesheet" href="/static/css/form-controls.css">
<link rel="stylesheet" href="/static/css/modal-tech.css">
<link rel="stylesheet" href="/static/css/modal-tech-dialogs.css">
<link rel="stylesheet" href="/static/css/modal-tech-cases.css">
<script src="/static/js/embedded-ui/resource-registry.js" defer></script>
<script src="/static/js/shell/act-bridge.js" defer></script>
<script src="/static/js/password-controls.js" defer></script>
<script src="/static/js/utils.js" defer></script>
<script src="/static/js/dialog-frame.js" defer></script>
<script src="/static/js/modal-lifecycle.js" defer></script>
<script src="/static/js/modal.js" defer></script>
<script src="/static/js/embedded-ui/detail-list.js" defer></script>
<script src="/static/js/pages/device-review-login.js" defer></script>'''

LOGIN_PANEL = '''<div id="review-login-modal" class="modal" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="review-login-title">
<section class="modal-content modal-xs tech-dialog tech-dialog--review-login" tabindex="-1">{{MODAL_PERIMETER}}
<div class="modal-header tech-dialog-header"><div class="tech-title-group"><span class="tech-title-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#shield"></use></svg></span><span class="tech-title-divider" aria-hidden="true"></span><h2 id="review-login-title" class="modal-title">登录审批账号</h2></div><button type="button" id="review-login-close" class="modal-close" aria-label="关闭">&times;</button>{{MODAL_HEADER_RULE}}</div>
<form id="review-login-form" class="modal-body modal-stack">
<p id="review-login-message" class="tech-intro">请登录发起申请的 Agent 所属平台账号后查看和批准请求。</p>
<label for="review-login-username">申请 Agent 所属平台账号</label>
<input id="review-login-username" name="username" placeholder="平台用户名或 SSH用户@客户端IP" autocomplete="username" autofocus required>
<label for="review-login-password">密码</label>
<span class="password-input-wrap"><input id="review-login-password" name="password" type="password" autocomplete="current-password" required><button type="button" class="password-visibility-toggle" data-click="togglePasswordVisibility" data-r0="el" aria-controls="review-login-password" aria-label="显示密码" title="显示密码"></button></span>
<p id="review-login-error" role="alert"></p>
</form><div class="modal-actions tech-dialog-actions">
<span class="tech-footer-decoration" aria-hidden="true"></span>
<button id="review-login-cancel" type="button" data-busy-size="plain">暂不登录</button>
<button id="review-login-submit" class="btn-primary" form="review-login-form" type="submit" data-busy-size="long">登录并返回审批</button>
</div></section></div>'''


def iter_websocket_targets() -> list[tuple[str, Any]]:
    """Snapshot public system-notification subscriptions."""
    return notification_targets(runtime.global_state)


# ==================== 设备锁管理 ====================

def device_mutation_guard(
    operation: str,
    *,
    request_model: str = "req",
    device_field: str = "devices",
    device_argument: str = "",
):
    """Atomically fence a local device mutation for its full execution.

    Free devices receive a short-lived operation claim; any active test,
    reservation, transfer, or concurrent operation causes a 409 before the
    handler reaches ADB/Fastboot. The durable claim record supplies the
    lease-id, generation, and owner tuple used for audit and fencing.
    """

    def decorate(function):
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def guarded(*args, **kwargs):
            bound = signature.bind_partial(*args, **kwargs)
            request = bound.arguments.get("request")
            model = bound.arguments.get(request_model)
            raw_devices = (
                bound.arguments.get(device_argument)
                if device_argument
                else getattr(model, device_field, None)
            )
            devices = (
                [raw_devices]
                if isinstance(raw_devices, str)
                else list(raw_devices or [])
            )
            if not devices and model is not None:
                single = getattr(model, "device_id", None)
                if single:
                    devices = [single]
            devices = [str(item).strip() for item in devices if str(item or "").strip()]
            # Every mutation needs a resolved device to fence.
            if not devices:
                return error_response("An explicit device selection is required", status_code=400)
            source_id, records, conflict = acquire_device_operation_claim(
                request,
                devices,
                operation,
            )
            if conflict:
                return conflict
            if not records:
                return error_response("No valid device serials", status_code=400)
            try:
                response = await function(*args, **kwargs)
                audit_device_operation(
                    request,
                    operation,
                    records,
                    getattr(response, "status_code", 200),
                )
                return response
            except asyncio.CancelledError:
                # Cancellation of the waiter is not evidence that the physical operation stopped.
                request.state.retain_device_lock = True
                raise
            except Exception as exc:
                audit_device_operation(
                    request,
                    operation,
                    records,
                    500,
                    error=str(exc),
                )
                raise
            finally:
                if getattr(request.state, "retain_device_lock", False):
                    # Borrowed reservations have no operation source_id. Isolate the
                    # exact acquisition groups used by the handler, never a
                    # newer claim that has since taken over the device.
                    groups = {}
                    for record in records:
                        groups.setdefault((record["owner_id"], record["source_id"]), []).append(
                            (record["device_key"], record["id"], record["generation"]),
                        )
                    for (owner_id, recorded_source), anchors in groups.items():
                        device_lock_manager.registry.isolate_task_anchors(
                            anchors, owner_id=owner_id, source_id=recorded_source,
                            reason=f"{operation}: remote exit unconfirmed",
                        )
                    logger.warning(
                        "Device operation %s requires review; remote exit unconfirmed",
                        operation,
                    )
                else:
                    release_device_operation_claim(source_id, records)

        return guarded

    return decorate

def device_fencing_owner_id(request) -> str:
    """Device fencing / claim identity for this request (ADR 0010).

    Authenticated principals fence through their RESOURCE owner id — the
    human account, the agent token's enrolling account, or the ATS run's
    creating account — never the synthetic ``agent:<token_id>`` /
    ``automation:<run_id>`` actor id, which would make a principal conflict
    with its own owner's reservation. Dev/anonymous deployments fall back
    to the stable anonymous client id. Audit records that also need the
    acting principal should additionally store ``actor_id``.
    """
    from features.auth import require_identity_context

    return require_identity_context(
        request, development_resolver=runtime.get_client_id_from_request,
    ).owner_id


def device_claim_conflict_response(
    device_ids: list[str],
    client_id: str,
    *,
    allow_owner: bool = False,
) -> JSONResponse | None:
    """Return 409 when a direct device action would violate an active claim."""
    conflicts = []
    for device_id in dict.fromkeys(str(item).strip() for item in device_ids):
        if not device_id:
            continue
        claim = device_lock_manager.get_lock_status(device_id)
        if not claim:
            continue
        if (
            allow_owner
            and claim.get("status") != "review_required"
            and claim.get("client_id") == client_id
        ):
            continue
        conflicts.append(
            {
                "device_id": device_id,
                "owner": claim.get("username") or claim.get("client_id") or "another user",
                "source_type": claim.get("source_type") or "operation",
            }
        )
    if not conflicts:
        return None
    first = conflicts[0]
    return JSONResponse(
        content={
            "success": False,
            "error": (
                f"Device {first['device_id']} is reserved by an active "
                f"{first['source_type']} operation"
            ),
            "conflicts": conflicts,
        },
        status_code=409,
    )

async def release_device_locks(
    client_id: str,
    device_ids: list[str],
    broadcast: bool = True,
    *,
    source_id: str | None = None,
):
    """
    批量释放设备锁并广播更新

    Args:
        client_id: 客户端ID
        device_ids: 要释放的设备ID列表
        broadcast: 是否广播设备锁更新
    """
    if not device_ids:
        return

    for device_id in device_ids:
        device_lock_manager.unlock_device(
            device_id,
            client_id,
            source_id=source_id,
        )

    if broadcast:
        await broadcast_device_lock_update(device_ids)


# ==================== 设备变更广播 ====================

async def broadcast_device_change(devices: list[str], disconnected: list[str] | None = None, connected: list[str] | None = None, source: str = 'usb_monitor'):
    """广播设备变化事件到所有 WebSocket 客户端

    Args:
        devices: 当前设备列表
        disconnected: 断开的设备列表（可选）
        connected: 连接的设备列表（可选）
        source: 事件来源 ('usb_monitor' 或 'usbip_disconnect')
    """
    from starlette.websockets import WebSocketState

    message = {
        'type': 'devices_changed',
        'devices': devices,
        'disconnected': disconnected or [],
        'connected': connected or [],
        'source': source,
        'timestamp': utc_iso(timespec='auto')
    }

    logger.debug("[Broadcast] Device change source: %s", source)
    sockets = iter_websocket_targets()

    notification_level = ''
    notification_title = ''
    notification_message = ''
    if disconnected:
        notification_level = 'warning'
        notification_title = 'USB设备断开'
        notification_message = '断开：' + ', '.join(disconnected)
    elif connected:
        notification_level = 'success'
        notification_title = 'USB设备已连接'
        notification_message = '连接：' + ', '.join(connected)

    # 按 owner（base client_id）分组：每个 owner 各自入库一份并投递
    # 自己的通知 ID。不能只给一个 owner 入库却向所有用户广播——否则
    # 其他用户实时看到通知、刷新后历史却没有，已读状态也无法按 owner
    # 持久化。
    owners: dict[str, list] = {}
    for cid, socket in sockets:
        owners.setdefault(cid, []).append((cid, socket))

    notifications_by_owner: dict[str, Any] = {}
    if notification_title:
        for owner_id in owners:
            if not owner_id:
                continue
            notifications_by_owner[owner_id] = runtime.store_notification(
                owner_id,
                notification_title,
                notification_message,
                notification_level,
                'device',
                {
                    'connected': connected or [],
                    'disconnected': disconnected or [],
                    'source': source,
                }
            )

    async def _send_device_change(client_id, socket):
        try:
            if socket.client_state == WebSocketState.CONNECTED:
                client_message = dict(message)
                notification = notifications_by_owner.get(client_id)
                if notification is not None:
                    client_message['notification'] = notification
                await send_notification(socket, client_message)
        except Exception as e:
            logger.debug(f"Failed to broadcast to {client_id}: {e}")

    await asyncio.gather(
        *[_send_device_change(cid, socket)
          for connections in owners.values()
          for cid, socket in connections]
    )


async def notify_device_change(devices_to_remove: list[str], context: str = "USB/IP Stop"):
    """通知设备变化到 WebSocket 客户端

    Args:
        devices_to_remove: 已断开的设备列表
        context: 日志上下文标识
    """
    if not devices_to_remove:
        return

    try:
        # 使用 asyncio.to_thread 避免阻塞事件循环
        current_devices = await asyncio.to_thread(device_manager.get_connected_devices)
        logger.info(f"[{context}] Notifying device change: {current_devices}")
        await broadcast_device_change(current_devices, disconnected=devices_to_remove, source='usbip_disconnect')
    except Exception as e:
        logger.warning(f"[{context}] Failed to notify device change: {e}")


def format_device_list_info(devices: list[str]) -> str:
    """格式化设备列表用于显示

    Args:
        devices: 设备列表

    Returns:
        格式化后的字符串，如 " (device1, device2)" 或空字符串
    """
    return f" ({', '.join(devices)})" if devices else ""


async def broadcast_device_lock_update(device_ids: list | None = None):
    """广播设备锁定更新（快速版本，不需要SSH查询）"""
    try:
        all_locks = device_lock_manager.get_all_locks()

        device_updates = []
        if device_ids:
            for device_id in device_ids:
                if device_id in all_locks:
                    lock_info = all_locks[device_id]
                    locked_by = lock_info['username']
                    device_updates.append({
                        'device_id': device_id,
                        'locked': True,
                        'locked_by': locked_by,
                        'locked_username': lock_info['username'],
                        'locked_client_id': lock_info['client_id'],
                        'locked_at': lock_info['timestamp']
                    })
                else:
                    device_updates.append({
                        'device_id': device_id,
                        'locked': False
                    })
        else:
            for device_id, lock_info in all_locks.items():
                locked_by = lock_info['username']
                device_updates.append({
                    'device_id': device_id,
                    'locked': True,
                    'locked_by': locked_by,
                    'locked_username': lock_info['username'],
                    'locked_client_id': lock_info['client_id'],
                    'locked_at': lock_info['timestamp']
                })

        lock_msg = {'type': 'device_lock_update', 'devices': device_updates}

        # Also emit via EventBus so event-bus listeners are notified.
        from foundation.events import EVENT_DEVICE_LOCK_CHANGED, event_bus

        event_bus.emit(
            EVENT_DEVICE_LOCK_CHANGED,
            {"devices": [item["device_id"] for item in device_updates]},
        )

        async def send_lock_state(owner, socket):
            try:
                visible_updates = [
                    item if item.get("locked_client_id") == owner else
                    {"device_id": item["device_id"], "locked": item["locked"]}
                    for item in device_updates
                ]
                await send_notification(socket, {**lock_msg, "devices": visible_updates})
            except Exception as exc:
                logger.debug("[Broadcast Device Lock] Failed to send to %s: %s", owner, exc)

        await asyncio.gather(*(send_lock_state(owner, socket) for owner, socket in iter_websocket_targets()))

    except Exception as e:
        logger.error(f"[Broadcast Device Lock] 广播设备锁定更新失败: {e}")


# ==================== 用户状态管理 ====================

def get_or_create_user_state(client_id: str) -> dict:
    """获取或创建用户状态（不修正client_id，使用原始key）"""
    with runtime.global_state.user_states_lock:
        if client_id not in runtime.global_state.user_states:
            runtime.global_state.user_states[client_id] = {
                'running': False,
                'devices': [],
                'ssh_connected': False,
                'log_file': None,
                'test_type': 'cts',
                'created_at': utc_iso(timespec='auto'),
                'client_id': client_id,
                'last_seen': utc_iso(timespec='auto')
            }
        else:
            runtime.global_state.user_states[client_id]['last_seen'] = utc_iso(timespec='auto')
        return runtime.global_state.user_states[client_id]


def update_user_state_field(client_id: str, updates: dict):
    """更新用户状态的特定字段"""
    with runtime.global_state.user_states_lock:
        if client_id in runtime.global_state.user_states:
            runtime.global_state.user_states[client_id].update(updates)
            logger.info(f"[State] Updated {client_id}: {list(updates.keys())} = {updates}")
        else:
            logger.warning(f"[State] Client {client_id} not found in user_states")


def get_device_properties_optimized(device_id: str, ssh) -> dict[str, str]:
    """获取设备属性 - 一次SSH调用获取所有属性(同步,阻塞;调用方应在 to_thread 里跑)。"""
    # 建议: device_id 进入 shell 字符串前必须过白名单校验
    # (对齐 ui_control_api.py 的防御;is_safe_device_id 拒绝所有 shell 元字符)。
    from foundation.security import is_safe_device_id

    if not is_safe_device_id(device_id):
        raise ValueError(f"unsafe device id: {device_id!r}")
    cmd = f"""adb -s {device_id} shell "
    getprop ro.boot.verifiedbootstate;
    getprop | grep api_level;
    getprop sys.gmali.version;
    getprop persist.sys.timezone;
    getprop persist.sys.locale;
    cat /proc/meminfo | grep -E 'MemTotal|MemFree';
    cat vendor/etc/fstab.rk30board 2>/dev/null | grep userdata || echo 'N/A'
" """

    result = runtime.ssh_manager.execute_command(ssh, cmd, timeout=15)
    lines = result.stdout.strip().split('\n')

    properties = {}
    for line in lines:
        line = line.strip()
        if 'verifiedbootstate' in line or line in ['green', 'orange', 'yellow']:
            properties['boot_state'] = line
        elif 'api_level' in line:
            properties['api_level'] = line.split(':')[-1].strip() if ':' in line else line
        elif 'sys.gmali.version' in line:
            properties['mali_version'] = line.split(':')[-1].strip() if ':' in line else line
        elif 'MemTotal' in line:
            properties['mem_total'] = line.split()[-2] if len(line.split()) > 1 else line
        elif 'MemFree' in line:
            properties['mem_free'] = line.split()[-2] if len(line.split()) > 1 else line
        elif 'persist.sys.timezone' in line:
            properties['timezone'] = line.split(':')[-1].strip() if ':' in line else line
        elif 'persist.sys.locale' in line:
            properties['locale'] = line.split(':')[-1].strip() if ':' in line else line
        elif 'userdata' in line:
            properties['data_partition'] = line.split()[-1] if len(line.split()) > 0 else line

    return properties


# ==================== SSH 连接上下文管理器 ====================

class SSHConnection:
    """SSH连接上下文管理器，自动处理连接获取和归还"""

    def __init__(self, config=None):
        self.config = config or runtime.config_manager.load_config()
        self.ssh = None
        self._ssh_manager = runtime.ssh_manager

    def __enter__(self):
        self.ssh = self._ssh_manager.get_connection(self.config)
        if not self.ssh:
            raise ApiError.upstream_failure(
                "SSH连接失败",
                service="ssh",
                next_actions=({"action": "检查 SSH 配置和目标主机可达性"},),
            )
        return self.ssh

    def __exit__(self, *_exc):
        if self.ssh:
            try:
                self._ssh_manager.return_connection(self.ssh)
            except Exception as e:
                logger.error(f"Failed to return SSH connection: {e}")


class AsyncSSHConnection:
    """Async SSH context whose acquire/release never touch the loop.

    ``SSHConnection.__enter__`` calls the pool synchronously: the health
    check sends SSH commands and a cold connect does a TCP+auth handshake,
    so an async handler using ``with SSHConnection()`` stalled the whole
    event loop whenever the host was slow or unreachable. This variant
    moves acquire AND return into worker threads, mirroring
    ``ssh_manager.async_optional_connection``.

    See docs/architecture/adr/0004-ssh-execution-boundary.md.
    """

    def __init__(self, config=None):
        self.config = config or runtime.config_manager.load_config()
        self.ssh = None
        self._ssh_manager = runtime.ssh_manager

    async def __aenter__(self):
        self.ssh = await acquire_ssh_async(
            self._ssh_manager.get_connection, self.config
        )
        if not self.ssh:
            raise ApiError.upstream_failure(
                "SSH连接失败",
                service="ssh",
                next_actions=({"action": "检查 SSH 配置和目标主机可达性"},),
            )
        return self.ssh

    async def __aexit__(self, exc_type, *_exc):
        if self.ssh:
            try:
                if exc_type is not None:
                    await asyncio.to_thread(self.ssh.close)
                else:
                    await asyncio.to_thread(
                        self._ssh_manager.return_connection, self.ssh
                    )
            except Exception as e:
                logger.error(f"Failed to return SSH connection: {e}")


class DeviceSSHConnection:
    """设备SSH连接上下文管理器，自动处理连接获取和归还（连接池）"""

    def __init__(self, config=None):
        self.config = config or runtime.config_manager.load_config()
        self.ssh = None
        self._pool_key = None

    def _get_pool_key(self):
        """生成连接池的键值，基于设备主机地址"""
        return self.config.get('device_host') or None

    def __enter__(self):
        self._pool_key = self._get_pool_key()
        if not self._pool_key:
            raise ApiError.dependency_unavailable(
                "无效的设备主机配置",
                next_actions=({"action": "配置 Windows 设备主机 (user@ip)"},),
            )

        self.ssh = runtime.global_state.device_ssh_pool_get(self._pool_key, self.config)
        if not self.ssh:
            # 避免把内部生成的随机 ID 直接暴露成“主机名”
            if not self._pool_key or "@" not in self._pool_key:
                raise ApiError.dependency_unavailable(
                    "无效的设备主机配置，请确认已设置 Windows 设备主机 (user@ip)",
                    next_actions=({"action": "配置 Windows 设备主机 (user@ip)"},),
                )
            raise ApiError.upstream_failure(
                f"无法连接到设备主机: {self._pool_key}，请检查网络、SSH 凭据及目标主机是否可达",
                service="ssh",
                next_actions=({"action": "检查网络、SSH 凭据及目标主机"},),
            )
        return self.ssh

    def __exit__(self, *_exc):
        if self.ssh and self._pool_key:
            try:
                runtime.global_state.device_ssh_pool_return(self._pool_key, self.ssh)
            except Exception as e:
                logger.error(f"Failed to return device SSH connection: {e}")


# ==================== 标准错误响应 ====================

def ssh_connection_failed_response() -> JSONResponse:
    """SSH连接失败的标准错误响应（502：远端依赖不可达，而非控制器缺陷）"""
    return _ssh_connection_failed_response()


_FIELDS = {
    "serial_no": "Serial Number", "model": "Model", "android_version": "Android Version",
    "fingerprint": "Fingerprint", "build_type": "Build Type", "build_tags": "Build Tags",
    "build_date": "Build Date", "sdk_version": "SDK Version", "security_patch": "Security Patch",
}


def read_device_info(device_id: str, ssh) -> dict:
    try:
        return _read_device_info(device_id, ssh)
    except ApiError as exc:
        _invalidate_cached_readiness(exc)
        raise


def _invalidate_cached_readiness(error: ApiError) -> None:
    details = error.details or {}
    status = {"absent": "offline", "offline": "offline", "unauthorized": "unauthorized",
              "unknown": "unknown"}.get(details.get("adb_state"))
    state = runtime.global_state
    if not state or not status:
        return
    cache = state.device_cache
    snapshot = cache.get(None, allow_expired=True)
    device_id = details.get('device')
    if snapshot and any(item.get('device_id') == device_id for item in snapshot):
        updated = [{**item, 'status': status} if item.get('device_id') == device_id else item for item in snapshot]
        cache.replace(None, snapshot, updated, ttl_seconds=0)


def _read_device_info(device_id: str, ssh) -> dict:
    base = device_manager.get_device_info(device_id, ssh)
    properties = {label: base.get(key, "未知") for key, label in _FIELDS.items()}
    missing = [label for label, value in properties.items()
               if str(value or "").strip().lower() in {"", "未知", "unknown", "n/a"}]
    if len(missing) == len(_FIELDS):
        raise ApiError.upstream_failure(
            "设备属性读取失败，未获取到有效信息", service="adb",
            details={"device": device_id, "adb_state": "device"},
            next_actions=({"action": "确认 USB 调试可用后重新读取设备信息"},))
    extra = get_device_properties_optimized(device_id, ssh)
    formatters = {
        "boot_state": ("Boot State", lambda value: value or "Unknown"),
        "api_level": ("API Level", lambda value: value.split("[")[-1].replace("]", "")
                      if "[" in value else value or "Unknown"),
        "mali_version": ("Mali Version", lambda value: value or "Unknown"),
        "mem_total": ("Total Memory", lambda value: f"{value} KB" if value else "Unknown"),
        "mem_free": ("Free Memory", lambda value: f"{value} KB" if value else "Unknown"),
        "timezone": ("Timezone", lambda value: value or "Unknown"),
        "locale": ("Language", lambda value: value or "Unknown"),
        "data_partition": ("DATA Partition", lambda value: value.split()[-1]
                           if value and "userdata" in value else "Unknown"),
    }
    for key, (label, formatter) in formatters.items():
        if key in extra:
            properties[label] = formatter(extra[key])
    return {"device": device_id, "success": True, "adb_state": "device", "properties": properties,
            "complete": not missing, "missing_properties": missing}
