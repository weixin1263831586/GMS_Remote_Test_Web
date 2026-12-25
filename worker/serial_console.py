"""Worker-side serial console discovery and one-shot device operations.

Executed by ``worker/app.py`` for ``command_type == "serial_console"`` so the
Controller can inspect and interact with serial ports attached to remote
Workers without requiring direct SSH or local USB-IP forwarding.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any


try:
    import serial
    from serial.tools import list_ports as serial_list_ports
except ImportError:  # pragma: no cover - optional on minimal worker hosts
    serial = None
    serial_list_ports = None


ALLOWED_BAUDRATES = frozenset({9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000})
ALLOWED_BYTESIZES = frozenset({5, 6, 7, 8})
ALLOWED_PARITIES = frozenset({"N", "E", "O", "M", "S"})
ALLOWED_STOPBITS = frozenset({1.0, 1.5, 2.0})
MAX_WRITE_BYTES = 4096


def _port_key_for(identifier: str) -> str:
    return hashlib.sha1(identifier.encode("utf-8")).hexdigest()[:16]


def _resolve_serial_device_path(device_path: str) -> str:
    raw = str(device_path or "").strip()
    if not raw:
        raise ValueError("缺少串口设备路径 device_path")
    if not (raw.startswith("/dev/tty") or raw.startswith("/dev/serial/by-id/")):
        raise ValueError(f"不支持的串口设备路径: {raw}")
    resolved = os.path.realpath(raw)
    if not resolved.startswith("/dev/tty"):
        raise ValueError(f"串口路径解析结果不在 /dev/tty* 范围内: {resolved}")
    return resolved


def _validated_serial_params(payload: dict[str, Any]) -> dict[str, Any]:
    baudrate = int(payload.get("baudrate", 115200))
    if baudrate not in ALLOWED_BAUDRATES:
        raise ValueError(f"不支持的波特率: {baudrate}")
    bytesize = int(payload.get("bytesize", 8))
    if bytesize not in ALLOWED_BYTESIZES:
        raise ValueError(f"不支持的数据位: {bytesize}")
    parity = str(payload.get("parity", "N") or "N").upper()
    if parity not in ALLOWED_PARITIES:
        raise ValueError(f"不支持的校验位: {parity}")
    stopbits = float(payload.get("stopbits", 1.0))
    if stopbits not in ALLOWED_STOPBITS:
        raise ValueError(f"不支持的停止位: {stopbits}")
    return {
        "baudrate": baudrate,
        "bytesize": bytesize,
        "parity": parity,
        "stopbits": stopbits,
        "rtscts": bool(payload.get("rtscts", False)),
        "xonxoff": bool(payload.get("xonxoff", False)),
    }


def _open_serial(device_path: str, params: dict[str, Any], *, timeout: float = 0.5, write_timeout: float = 1.0):
    if serial is None:
        raise RuntimeError("Worker 主机未安装 pyserial")
    resolved = _resolve_serial_device_path(device_path)
    return serial.Serial(
        port=resolved,
        baudrate=params["baudrate"],
        bytesize=params["bytesize"],
        parity=params["parity"],
        stopbits=params["stopbits"],
        rtscts=params["rtscts"],
        xonxoff=params["xonxoff"],
        timeout=timeout,
        write_timeout=write_timeout,
        exclusive=True,
    )


def list_worker_serial_ports() -> dict[str, Any]:
    """Enumerate serial devices attached to this Worker host."""
    by_id_map: dict[str, str] = {}
    by_id_dir = Path("/dev/serial/by-id")
    if by_id_dir.is_dir():
        for entry in sorted(by_id_dir.iterdir()):
            try:
                target = os.path.realpath(str(entry))
            except OSError:
                continue
            by_id_map[target] = str(entry)

    ports: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    if serial_list_ports is not None:
        for info in serial_list_ports.comports():
            dev_path = str(getattr(info, "device", "") or "")
            if not dev_path:
                continue
            resolved = os.path.realpath(dev_path)
            by_id = by_id_map.get(resolved, "")
            identity = by_id or resolved
            seen_paths.add(resolved)
            ports.append(
                {
                    "port_key": _port_key_for(identity),
                    "device_path": dev_path,
                    "resolved_path": resolved,
                    "by_id": by_id,
                    "description": str(getattr(info, "description", "") or ""),
                    "hwid": str(getattr(info, "hwid", "") or ""),
                    "serial_number": str(getattr(info, "serial_number", "") or ""),
                    "online": True,
                }
            )
    else:
        for resolved, by_id in sorted(by_id_map.items()):
            seen_paths.add(resolved)
            ports.append(
                {
                    "port_key": _port_key_for(by_id),
                    "device_path": resolved,
                    "resolved_path": resolved,
                    "by_id": by_id,
                    "description": Path(by_id).name,
                    "hwid": "",
                    "serial_number": "",
                    "online": True,
                }
            )

    return {"ports": ports, "count": len(ports)}


def read_worker_serial_tail(payload: dict[str, Any]) -> dict[str, Any]:
    """Read a bounded live sample from a Worker serial port."""
    device_path = str(payload.get("device_path") or "")
    params = _validated_serial_params(payload)
    read_seconds = max(0.1, min(float(payload.get("read_seconds", 0.5)), 2.0))
    max_bytes = max(256, min(int(payload.get("max_bytes", 16384)), 65536))
    chunks: list[bytes] = []
    total = 0
    deadline = time.monotonic() + read_seconds
    with _open_serial(device_path, params, timeout=0.1) as ser:
        while time.monotonic() < deadline and total < max_bytes:
            chunk = ser.read(min(1024, max_bytes - total))
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    return {
        "device_path": _resolve_serial_device_path(device_path),
        "bytes_read": total,
        "text": text,
        "lines": text.splitlines(),
    }


def write_worker_serial(payload: dict[str, Any]) -> dict[str, Any]:
    """Write a bounded UTF-8 payload to a Worker serial port with exclusive lock."""
    device_path = str(payload.get("device_path") or "")
    params = _validated_serial_params(payload)
    text = str(payload.get("data") or "")
    if payload.get("append_newline"):
        text = text.rstrip("\r\n") + "\r\n"
    raw = text.encode("utf-8")
    if len(raw) > MAX_WRITE_BYTES:
        raise ValueError(f"单次写入不得超过 {MAX_WRITE_BYTES} 字节")
    with _open_serial(device_path, params) as ser:
        written = int(ser.write(raw) or 0)
        ser.flush()
    return {
        "device_path": _resolve_serial_device_path(device_path),
        "written": written,
    }


def send_worker_serial_break(payload: dict[str, Any]) -> dict[str, Any]:
    """Send a hardware BREAK signal on a Worker serial port."""
    device_path = str(payload.get("device_path") or "")
    params = _validated_serial_params(payload)
    duration = max(0.05, min(float(payload.get("duration", 0.25)), 2.0))
    with _open_serial(device_path, params) as ser:
        ser.send_break(duration=duration)
    return {
        "device_path": _resolve_serial_device_path(device_path),
        "duration": duration,
    }


def set_worker_serial_control_lines(payload: dict[str, Any]) -> dict[str, Any]:
    """Toggle DTR/RTS modem control lines on a Worker serial port."""
    device_path = str(payload.get("device_path") or "")
    params = _validated_serial_params(payload)
    dtr = payload.get("dtr")
    rts = payload.get("rts")
    with _open_serial(device_path, params) as ser:
        if dtr is not None:
            ser.dtr = bool(dtr)
        if rts is not None:
            ser.rts = bool(rts)
        applied_dtr = bool(getattr(ser, "dtr", False))
        applied_rts = bool(getattr(ser, "rts", False))
    return {
        "device_path": _resolve_serial_device_path(device_path),
        "dtr": applied_dtr,
        "rts": applied_rts,
    }


def execute_serial_console_action(payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one ``serial_console`` Worker host command."""
    action = str((payload or {}).get("action") or "list_ports").strip().lower()
    if action == "list_ports":
        return list_worker_serial_ports()
    if action == "read_tail":
        return read_worker_serial_tail(payload)
    if action == "write":
        return write_worker_serial(payload)
    if action == "send_break":
        return send_worker_serial_break(payload)
    if action == "set_control_lines":
        return set_worker_serial_control_lines(payload)
    raise ValueError(f"不支持的 serial_console 动作: {action}")
