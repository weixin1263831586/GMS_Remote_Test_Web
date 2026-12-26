"""Validation and atomic binding persistence for the serial console."""

from __future__ import annotations

import importlib
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any

from foundation.config.private import write_atomic_text
from foundation.observability.timestamps import utc_iso as utc_now
from foundation.ports.cluster import get_local_worker_id


logger = logging.getLogger(__name__)

DEFAULT_BAUDRATE = 1_500_000
DEFAULT_BYTESIZE = 8
DEFAULT_PARITY = "N"
DEFAULT_STOPBITS = 1
PORT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
SUPPORTED_NEWLINES = {"cr": "\r", "lf": "\n", "crlf": "\r\n", "none": ""}
SUPPORTED_BYTESIZES = frozenset({5, 6, 7, 8})
SUPPORTED_PARITIES = frozenset({"N", "E", "O", "M", "S"})
SUPPORTED_STOPBITS = (1, 1.5, 2)


def load_serial_module():
    """Load pyserial lazily so a package install is picked up without restart."""
    try:
        return importlib.import_module("serial")
    except ImportError:
        raise RuntimeError("缺少 pyserial 依赖，请安装 requirements.txt") from None


def validate_port_key(port_key: str) -> str:
    value = str(port_key or "").strip()
    if not PORT_KEY_RE.fullmatch(value) or ".." in value:
        raise ValueError("无效的串口标识")
    return value


def validate_baudrate(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("波特率必须是整数")
    try:
        baudrate = int(value)
    except (TypeError, ValueError):
        raise ValueError("波特率必须是整数") from None
    if baudrate < 300 or baudrate > 4_000_000:
        raise ValueError("波特率必须在 300 到 4000000 之间")
    return baudrate


def validate_newline(value: Any) -> str:
    newline = str(value or "cr").lower()
    if newline not in SUPPORTED_NEWLINES:
        raise ValueError("换行模式必须是 cr、lf、crlf 或 none")
    return newline


def validate_bytesize(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("数据位必须是 5、6、7 或 8")
    try:
        bits = int(DEFAULT_BYTESIZE if value is None else value)
    except (TypeError, ValueError):
        raise ValueError("数据位必须是 5、6、7 或 8") from None
    if bits not in SUPPORTED_BYTESIZES:
        raise ValueError("数据位必须是 5、6、7 或 8")
    return bits


def validate_parity(value: Any) -> str:
    parity = str(DEFAULT_PARITY if value is None else value).strip().upper() or DEFAULT_PARITY
    if parity not in SUPPORTED_PARITIES:
        raise ValueError("校验位必须是 N、E、O、M 或 S")
    return parity


def validate_stopbits(value: Any) -> int | float:
    if isinstance(value, bool):
        raise ValueError("停止位必须是 1、1.5 或 2")
    try:
        raw = float(DEFAULT_STOPBITS if value is None else value)
    except (TypeError, ValueError):
        raise ValueError("停止位必须是 1、1.5 或 2") from None
    if raw == 1.0:
        return 1
    if raw == 1.5:
        return 1.5
    if raw == 2.0:
        return 2
    raise ValueError("停止位必须是 1、1.5 或 2")


class BindingStore:
    """Thread-safe JSON store with atomic replacement writes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._bindings = self._load_unlocked()

    def _load_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Serial console bindings are unreadable; using an empty store")
            return {}
        bindings = value.get("bindings", value) if isinstance(value, dict) else {}
        return bindings if isinstance(bindings, dict) else {}

    def _save_unlocked(self, bindings: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema_version": 2, "bindings": bindings},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n"
        write_atomic_text(self.path, payload)

    def list(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                key: self._normalized(value)
                for key, value in self._bindings.items()
                if isinstance(value, dict)
            }

    @staticmethod
    def _normalized(value: dict[str, Any]) -> dict[str, Any]:
        """Expose legacy v1 labels as low-confidence device identities."""
        result = dict(value)
        explicit_device = str(result.get("device_id") or "").strip()
        legacy_device = str(result.get("label") or "").strip()
        result.setdefault("device_id", explicit_device or legacy_device)
        result.setdefault(
            "worker_id", get_local_worker_id() if result["device_id"] else ""
        )
        result.setdefault("binding_version", 1)
        result.setdefault("bytesize", DEFAULT_BYTESIZE)
        result.setdefault("parity", DEFAULT_PARITY)
        result.setdefault("stopbits", DEFAULT_STOPBITS)
        result.setdefault("rtscts", False)
        result.setdefault("xonxoff", False)
        result["identity_verified"] = bool(
            result.get("binding_version", 1) >= 2
            and explicit_device
            and str(result.get("worker_id") or "").strip()
        )
        return result

    def get(self, port_key: str) -> dict[str, Any] | None:
        binding = self.list().get(validate_port_key(port_key))
        return dict(binding) if binding else None

    def upsert(self, port_key: str, value: dict[str, Any]) -> dict[str, Any]:
        key = validate_port_key(port_key)
        device_id = str(value.get("device_id") or "").strip()[:200]
        worker_id = str(value.get("worker_id") or "").strip()[:120]
        if device_id and not worker_id:
            worker_id = get_local_worker_id()
        binding = {
            "label": str(value.get("label") or "").strip()[:120],
            "device_id": device_id,
            "worker_id": worker_id,
            "note": str(value.get("note") or "").strip()[:500],
            "baudrate": validate_baudrate(value.get("baudrate", DEFAULT_BAUDRATE)),
            "bytesize": validate_bytesize(value.get("bytesize", DEFAULT_BYTESIZE)),
            "parity": validate_parity(value.get("parity", DEFAULT_PARITY)),
            "stopbits": validate_stopbits(value.get("stopbits", DEFAULT_STOPBITS)),
            "rtscts": bool(value.get("rtscts", False)),
            "xonxoff": bool(value.get("xonxoff", False)),
            "capture_enabled": bool(value.get("capture_enabled", False)),
            "newline": validate_newline(value.get("newline", "cr")),
            "updated_at": utc_now(),
            "binding_version": 2,
        }
        capture_task_id = str(value.get("capture_task_id") or "").strip()[:80]
        if capture_task_id:
            binding["capture_task_id"] = capture_task_id
            binding["capture_owner_id"] = str(value.get("capture_owner_id") or "").strip()[:120]
            binding["capture_actor_id"] = str(value.get("capture_actor_id") or "").strip()[:120]
        binding["identity_verified"] = bool(device_id and worker_id)
        with self._lock:
            updated = dict(self._bindings)
            updated[key] = binding
            self._save_unlocked(updated)
            self._bindings = updated
        return dict(binding)

    def delete(self, port_key: str) -> bool:
        key = validate_port_key(port_key)
        with self._lock:
            if key not in self._bindings:
                return False
            updated = dict(self._bindings)
            updated.pop(key, None)
            self._save_unlocked(updated)
            self._bindings = updated
            return True
