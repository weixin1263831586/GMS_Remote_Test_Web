"""
全局状态管理 - 集中管理应用运行时的全局状态

提供 GlobalState 类，管理 SSH 连接池、设备缓存、WebSocket 连接、
上传进度、USB/IP 状态、终端会话、用户状态、通知等运行时数据
"""

import logging
import threading
import time
from datetime import timedelta

from starlette.websockets import WebSocketState

from foundation.config import (
    DEVICE_CACHE_TTL,
    FIRMWARE_UPLOAD_PROGRESS_MAX_ITEMS_PER_CLIENT,
    UPLOAD_PROGRESS_MAX_AGE_SECONDS,
    USBIP_STATE_MAX_AGE_SECONDS,
    USER_STATE_MAX_AGE_HOURS,
    USER_STATE_STALE_RUNNING_HOURS,
)
from foundation.net.networking import split_host_port
from foundation.net.websocket_registry import WebSocketRegistry, websocket_registry
from foundation.observability.timestamps import parse_utc, utc_now
from foundation.ssh_runtime.pool import close_ssh
from foundation.storage.cache import TTLCache
from foundation.tradefed.common_utils import CommonUtils


logger = logging.getLogger(__name__)


class GlobalState:
    """全局状态管理"""

    def __init__(self, registry=None):
        self.test_logs = {}      # {client_id: log_entries}
        self.device_cache = TTLCache(DEVICE_CACHE_TTL, max_entries=1, retain_expired=True)
        self.websocket_registry = registry if registry is not None else WebSocketRegistry()
        self.websocket_connections = self.websocket_registry.subscribers
        self.websocket_connections_lock = self.websocket_registry.lock
        self.firmware_upload_progress = {}  # {client_id: {'progress': float, 'filename': str, 'uploaded_size': int, 'total_size': int, 'timestamp': float}}
        self.firmware_upload_progress_lock = threading.Lock()
        self.usbip_states = {}  # {client_id: {'connected': bool, 'timestamp': float}}
        self.usbip_devices_source = {}  # {device_id: {'source': device_host, 'timestamp': float}}
        self.terminal_ssh_sessions = {}  # {session_id: {'ssh': ssh, 'channel': channel, 'websocket': websocket}}
        self.terminal_lock = threading.Lock()
        self.user_states = {}  # {client_id: {running, devices, created_at, last_seen}}
        self.user_states_lock = threading.Lock()
        self.usbip_states_lock = threading.Lock()
        self.usbip_devices_source_lock = threading.Lock()
        self.test_logs_lock = threading.Lock()
        self.last_saved_log_file = {}  # {client_id: log_file_path}
        # APK 分析任务表：{task_id: {status, progress, apk_path, output_dir,
        # filename, timestamp, error}}
        self.apk_analysis_tasks = {}
        self.apk_analysis_tasks_lock = threading.Lock()
        self.apk_upload_locks = {}
        self.apk_upload_locks_lock = threading.Lock()
        self.background_tasks = set()

    @staticmethod
    def _cleanup_expired(data_dict, lock, max_age_seconds):
        """通用过期清理辅助方法"""
        now_ts = time.time()
        with lock:
            expired = [k for k, v in data_dict.items()
                       if isinstance(v, dict) and now_ts - v.get('timestamp', 0) > max_age_seconds]
            for k in expired:
                del data_dict[k]
        return expired

    def cleanup_old_user_states(self):
        """清理超过指定时间的旧用户状态，防止内存泄漏"""
        try:
            to_remove = []
            now = utc_now()

            # 收集需要清理的client_id（在锁内快速遍历）。
            # 普通条目按 USER_STATE_MAX_AGE_HOURS 回收；running=True 的条目
            # 正常测试会持续刷新 last_seen（日志/轮询），超过
            # USER_STATE_STALE_RUNNING_HOURS 仍无心跳即为僵死会话，
            # 提前回收以免 /api/users/list 长期显示无法移除的"测试中"。
            with self.user_states_lock:
                for client_id, state in self.user_states.items():
                    if 'last_seen' not in state:
                        continue
                    try:
                        last_seen = parse_utc(state['last_seen'], naive_timezone=None)
                        idle = now - last_seen
                        max_age = (
                            USER_STATE_STALE_RUNNING_HOURS
                            if state.get('running')
                            else USER_STATE_MAX_AGE_HOURS
                        )
                        if idle > timedelta(hours=max_age):
                            to_remove.append(client_id)
                    except (ValueError, TypeError):
                        to_remove.append(client_id)

                for client_id in to_remove:
                    del self.user_states[client_id]

            # 清理相关的测试日志（在user_states_lock外执行，避免嵌套锁）
            if to_remove:
                with self.test_logs_lock:
                    for client_id in to_remove:
                        self.test_logs.pop(client_id, None)
                        self.last_saved_log_file.pop(client_id, None)

            # 以下清理逻辑独立于用户状态清理，每次都执行

            expired_progress = self._cleanup_expired(
                self.firmware_upload_progress, self.firmware_upload_progress_lock, UPLOAD_PROGRESS_MAX_AGE_SECONDS)

            # 清理断开的终端SSH会话：锁内只摘除过期会话引用，资源回收
            # （SSH/channel close 含信号等待）在锁外执行，避免阻塞
            # 其他用户的终端输入/输出。
            expired_sessions = []
            with self.terminal_lock:
                for sid, session in list(self.terminal_ssh_sessions.items()):
                    ws = session.get('websocket')
                    if ws is None or (hasattr(ws, 'client_state') and ws.client_state == WebSocketState.DISCONNECTED):
                        expired_sessions.append(self.terminal_ssh_sessions.pop(sid))
            for session in expired_sessions:
                close_ssh(session.get('ssh'))
                channel = session.get('channel')
                if channel:
                    try:
                        channel.close()
                    except Exception:
                        pass

            expired_usbip = self._cleanup_expired(
                self.usbip_states, self.usbip_states_lock, USBIP_STATE_MAX_AGE_SECONDS)
            self._cleanup_expired(
                self.usbip_devices_source, self.usbip_devices_source_lock, USBIP_STATE_MAX_AGE_SECONDS)

            with self.firmware_upload_progress_lock:
                for client_id in list(self.firmware_upload_progress.keys()):
                    entries = self.firmware_upload_progress[client_id]
                    if isinstance(entries, list) and len(entries) > FIRMWARE_UPLOAD_PROGRESS_MAX_ITEMS_PER_CLIENT:
                        self.firmware_upload_progress[client_id] = entries[-FIRMWARE_UPLOAD_PROGRESS_MAX_ITEMS_PER_CLIENT:]

            if to_remove or expired_progress or expired_sessions or expired_usbip:
                logger.info(f"Cleanup: {len(to_remove)} user states, {len(expired_progress)} upload progress, "
                           f"{len(expired_sessions)} SSH sessions, {len(expired_usbip)} USB/IP states")
        except Exception as e:
            logger.error(f"Error cleaning up user states: {e}")

    def device_ssh_pool_get(self, pool_key: str, config: dict):
        """Resolve the device host and use the same SSH lease service."""
        from features.system.host.ssh import ssh_manager

        device_host = config.get("device_host") or pool_key
        password = config.get("device_pswd", "")
        if not device_host or "@" not in device_host or not password:
            return None
        username, hostname = CommonUtils.parse_host_address(device_host)
        hostname, port = split_host_port(hostname)
        return ssh_manager.get_connection({
            "host": hostname, "port": port, "username": username,
            "password": password, "authorization_scope": "machine:windows-source",
            "health_probe": None,
        })

    def device_ssh_pool_return(self, pool_key: str, ssh):
        from features.system.host.ssh import ssh_manager

        ssh_manager.return_connection(ssh)


global_state = GlobalState(websocket_registry)
