from __future__ import annotations

import asyncio
import fcntl
import functools
import hashlib
import inspect
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.web.responses import error_response


class USBIPOperationGate:
    """Reject overlapping mutations for one source across threads/processes."""

    def __init__(self, lock_dir: Path | str | None = None) -> None:
        self._lock = threading.Lock()
        self._active: set[str] = set()
        data_root = Path(
            env_get(
                "GMS_DATA_ROOT",
                str(Path(__file__).resolve().parents[3] / "data"),
            )
        )
        self._lock_dir = Path(
            lock_dir
            or env_get("GMS_USBIP_OPERATION_LOCK_DIR", "")
            or data_root / "locks" / "usbip"
        )
        self._descriptors: dict[str, int] = {}
        self._owners: dict[str, str] = {}

    @staticmethod
    def normalize_scope(value: object) -> str:
        return str(value or "__default__").strip().casefold() or "__default__"

    def owner_of(self, scope: object) -> str:
        key = self.normalize_scope(scope)
        with self._lock:
            return self._owners.get(key, "")

    def try_acquire(self, scope: object, *, owner: str = "http") -> bool:
        key = self.normalize_scope(scope)
        with self._lock:
            if key in self._active:
                return False
            self._lock_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            path = self._lock_dir / f"{digest}.lock"
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.chmod(path, 0o600)
                fcntl.flock(
                    descriptor,
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except BlockingIOError:
                os.close(descriptor)
                return False
            except Exception:
                os.close(descriptor)
                raise
            self._active.add(key)
            self._descriptors[key] = descriptor
            self._owners[key] = str(owner or "http")
            return True

    def release(self, scope: object) -> None:
        with self._lock:
            key = self.normalize_scope(scope)
            descriptor = self._descriptors.pop(key, None)
            self._active.discard(key)
            self._owners.pop(key, None)
            if descriptor is not None:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)


usbip_operation_gate = USBIPOperationGate()


def _request_scope(signature, args, kwargs) -> str:
    bound = signature.bind_partial(*args, **kwargs)
    request_model = bound.arguments.get("req")
    explicit_host = getattr(request_model, "device_host", "")
    if explicit_host:
        return str(explicit_host)
    request = bound.arguments.get("request")
    query_host = getattr(getattr(request, "query_params", None), "get", lambda _key: "")(
        "device_host"
    )
    return str(query_host or "__default__")


def _preempt_usbip_reconnect(scope: str) -> bool:
    """Suppress and signal any background reconnect worker for ``scope``.

    Returns True when a reconnect worker was actively running before signaling.
    """
    try:
        from features.devices.reconnect import (
            is_usbip_reconnect_running,
            stop_usbip_reconnect_for_host,
            suppress_usbip_reconnect,
        )
    except Exception:
        return False
    was_running = is_usbip_reconnect_running(scope)
    suppress_usbip_reconnect(scope)
    stop_usbip_reconnect_for_host(scope, timeout=0)
    return was_running


def _is_usbip_reconnect_active(scope: str) -> bool:
    try:
        from features.devices.reconnect import is_usbip_reconnect_running
    except Exception:
        return False
    return is_usbip_reconnect_running(scope)


def serialize_usbip_operation(
    function: Callable[..., Any] | None = None,
    *,
    gate: USBIPOperationGate | None = None,
    preempt_reconnect: bool = False,
    reconnect_wait_seconds: float = 15.0,
    reconnect_poll_interval: float = 0.25,
):
    """FastAPI-safe decorator that rejects duplicate connect/disconnect work.

    When ``preempt_reconnect=True`` (used by manual/force disconnect), any
    background auto-reconnect worker for the same source host is suppressed
    and signaled to stop before acquiring the gate, and we wait briefly
    (non-blocking) for an in-flight reconnect attempt to release the gate
    instead of immediately failing with HTTP 409.
    """

    selected_gate = gate or usbip_operation_gate

    def decorate(target):
        signature = inspect.signature(target)

        @functools.wraps(target)
        async def guarded(*args, **kwargs):
            scope = _request_scope(signature, args, kwargs)
            preempted_reconnect = False
            if preempt_reconnect and scope != "__default__":
                preempted_reconnect = _preempt_usbip_reconnect(scope)
            acquired = selected_gate.try_acquire(scope, owner="http")
            if (
                not acquired
                and preempt_reconnect
                and scope != "__default__"
                and (
                    preempted_reconnect
                    or selected_gate.owner_of(scope) == "reconnect"
                    or _is_usbip_reconnect_active(scope)
                )
            ):
                deadline = time.monotonic() + max(0.0, float(reconnect_wait_seconds))
                poll = max(0.01, float(reconnect_poll_interval))
                while time.monotonic() < deadline:
                    await asyncio.sleep(poll)
                    if selected_gate.try_acquire(scope, owner="http"):
                        acquired = True
                        break
                    if (
                        selected_gate.owner_of(scope) not in {"", "reconnect"}
                        and not _is_usbip_reconnect_active(scope)
                    ):
                        break
            if not acquired:
                reconnect_busy = preempt_reconnect and (
                    preempted_reconnect
                    or selected_gate.owner_of(scope) == "reconnect"
                    or _is_usbip_reconnect_active(scope)
                )
                return error_response(
                    (
                        "该USB/IP来源的后台自动重连正在收尾，已停止后续重连，请稍候重试断开"
                        if reconnect_busy
                        else "该USB/IP来源正在执行连接或断开操作，请等待完成后重试"
                    ),
                    status_code=409,
                    error_code="USBIP_OPERATION_IN_PROGRESS",
                    retryable=True,
                    device_host="" if scope == "__default__" else scope,
                )
            try:
                return await target(*args, **kwargs)
            finally:
                selected_gate.release(scope)

        return guarded

    return decorate(function) if function is not None else decorate


def usbip_error_fields(message: str) -> dict[str, object]:
    detail = str(message or "")
    lowered = detail.lower()
    rules = (
        (("ssh", "凭据"), "USBIP_SOURCE_SSH_FAILED", "请检查来源主机SSH地址、凭据和sshd服务。"),
        (("usbipd未安装",), "USBIPD_NOT_INSTALLED", "请先在来源主机安装usbipd（Windows用usbipd-win，Ubuntu用用户态usbipd）。"),
        (("未找到android设备", "未找到android usb", "设备已不可用"), "USBIP_SOURCE_DEVICE_NOT_FOUND", "请刷新USB设备列表并确认设备仍连接来源主机。"),
        (("绑定失败", "bind failed"), "USBIP_BIND_FAILED", "请检查usbipd共享状态和Windows管理员权限。"),
        (("vhci",), "VHCI_LOAD_FAILED", "请在目标Linux主机安装USB/IP工具并加载vhci_hcd。"),
        (("attach",), "USBIP_ATTACH_FAILED", "请检查TCP 3240、防火墙及残留USB/IP会话。"),
        (("unauthorized",), "ADB_UNAUTHORIZED", "请在设备端确认ADB授权。"),
        (("offline",), "ADB_OFFLINE", "请检查USB链路并等待ADB重新枚举。"),
        (("回滚", "cleanup"), "ROLLBACK_INCOMPLETE", "请使用当前接入中的“清理”操作完成残留会话清理。"),
    )
    for markers, code, remediation in rules:
        if any(marker in lowered for marker in markers):
            return {
                "error_code": code,
                "retryable": code != "USBIPD_NOT_INSTALLED",
                "remediation": remediation,
            }
    return {
        "error_code": "USBIP_OPERATION_FAILED",
        "retryable": True,
        "remediation": "请查看USB/IP分层状态和来源/目标主机日志后重试。",
    }


def selected_usbip_serials(
    assignments: dict[str, dict],
    device_host: str,
    busids: list[str],
) -> list[str]:
    selected_busids = {str(item or "").strip() for item in busids if str(item or "").strip()}
    return list(dict.fromkeys(
        str(serial or "").strip()
        for assignment in assignments.values()
        if str(assignment.get("device_host") or "") == device_host
        and str(assignment.get("busid") or "") in selected_busids
        for serial in assignment.get("device_serials") or []
        if str(serial or "").strip()
    ))


def has_remaining_usbip_assignments(
    assignments: dict[str, dict],
    device_host: str,
    removed_busids: list[str],
) -> bool:
    removed = {str(item or "").strip() for item in removed_busids}
    return any(
        str(item.get("device_host") or "") == device_host
        and str(item.get("busid") or "") not in removed
        and str(item.get("status") or "") in {
            "attaching", "attached", "unknown", "cleanup_required", "detaching",
        }
        for item in assignments.values()
    )
