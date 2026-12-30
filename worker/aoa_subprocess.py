"""Isolated subprocess runner for parallel Phase-1 AOA HID replay.

Running each device's ``pyusb``/``libusb`` AOA session in its own Python
subprocess isolates ``libusb_context`` initialization, enumeration, reset, and
garbage collection across concurrent devices so a kernel/libusb teardown race
cannot crash sibling devices or the main Worker Agent process.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foundation.aoa.profile import MAX_AOA_OPERATION_SECONDS
from foundation.proc.processes import open_process_group, stop_detached_process


_WORKER_PARENT_DIR = Path(__file__).resolve().parent.parent
_MAX_STDERR_BYTES = 16 * 1024
_DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = MAX_AOA_OPERATION_SECONDS + 90


def _child_environment() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    parent = str(_WORKER_PARENT_DIR)
    existing = env.get("PYTHONPATH", "")
    parts = [item for item in existing.split(os.pathsep) if item] if existing else []
    if parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([parent, *parts]) if parts else parent
    return env


def _deliver_stdout_line(
    raw_line: bytes,
    on_event: Callable[[dict[str, Any]], None] | None,
    state: dict[str, Any],
) -> None:
    text = raw_line.decode("utf-8", errors="replace").strip()
    if not text:
        return
    try:
        message = json.loads(text)
    except ValueError:
        return
    if not isinstance(message, dict):
        return
    kind = message.get("type")
    if kind == "event":
        event = message.get("event")
        if isinstance(event, dict) and callable(on_event):
            on_event(event)
    elif kind == "result":
        result = message.get("result")
        if isinstance(result, dict):
            state["result"] = result
    elif kind == "error":
        state["error"] = message


def run_aoa_sequence_subprocess(
    serial: str,
    commands: list[str],
    wait_adb_seconds: int = 0,
    *,
    usb_port_path: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    validate_fencing: Callable[[], None] | None = None,
    suppress_adb_daemon: bool = False,
    touch_mode: str = "pointer",
    hid_settle_seconds: int = 2,
    session_mode: str = "continuous",
    touch_mapping: dict[str, Any] | None = None,
    source_touch_mapping: dict[str, Any] | None = None,
    mapping_policy: str = "",
    defer_adb_wait: bool = True,
    timeout_seconds: float = _DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    """Execute one device's AOA replay inside an isolated Python child process."""
    payload = {
        "serial": serial,
        "usb_port_path": usb_port_path,
        "commands": [str(item) for item in commands],
        "wait_adb_seconds": int(wait_adb_seconds or 0),
        "suppress_adb_daemon": bool(suppress_adb_daemon),
        "touch_mode": touch_mode,
        "hid_settle_seconds": int(hid_settle_seconds),
        "session_mode": session_mode,
        "touch_mapping": touch_mapping,
        "source_touch_mapping": source_touch_mapping,
        "mapping_policy": str(mapping_policy or ""),
        "defer_adb_wait": bool(defer_adb_wait),
    }
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    command = list(argv) if argv is not None else [sys.executable, "-m", "worker.aoa_subprocess"]
    process = open_process_group(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(_WORKER_PARENT_DIR),
        env=_child_environment(),
    )
    if process.stdin is not None:
        try:
            process.stdin.write(encoded)
            process.stdin.close()
        except OSError:
            pass

    state: dict[str, Any] = {"result": None, "error": None}
    pending_stdout = b""
    stderr_tail = bytearray()
    deadline = time.monotonic() + max(5.0, float(timeout_seconds))

    try:
        with selectors.DefaultSelector() as selector:
            if process.stdout is not None:
                selector.register(process.stdout, selectors.EVENT_READ, data="stdout")
            if process.stderr is not None:
                selector.register(process.stderr, selectors.EVENT_READ, data="stderr")

            while selector.get_map():
                if callable(validate_fencing):
                    validate_fencing()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"AOA replay subprocess timed out on {serial}")
                events = selector.select(min(0.5, remaining))
                if not events:
                    continue
                for key, _ in events:
                    fd = key.fileobj.fileno()
                    chunk = os.read(fd, 64 * 1024)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    if key.data == "stdout":
                        *lines, pending_stdout = (pending_stdout + chunk).split(b"\n")
                        for line in lines:
                            _deliver_stdout_line(line, on_event, state)
                    else:
                        stderr_tail.extend(chunk)
                        if len(stderr_tail) > _MAX_STDERR_BYTES:
                            del stderr_tail[: len(stderr_tail) - _MAX_STDERR_BYTES]
        if pending_stdout:
            _deliver_stdout_line(pending_stdout, on_event, state)
        returncode = process.wait(timeout=5)
    except Exception:
        stop_detached_process(process, timeout=2.0)
        raise

    if state["error"] is not None:
        from .aoa_actions import AoaError

        err_msg = state["error"]
        exc = AoaError(str(err_msg.get("error") or "AOA subprocess failed"))
        exc.cleanup_errors = list(err_msg.get("cleanup_errors") or [])
        exc.aoa_result = dict(err_msg.get("aoa_result") or {})
        if err_msg.get("reconcile_required"):
            exc.aoa_result.setdefault("reconcile_required", True)
        raise exc

    if returncode != 0 or not isinstance(state["result"], dict):
        tail_text = stderr_tail.decode("utf-8", errors="replace").strip()[-600:]
        detail = f"AOA replay subprocess terminated unexpectedly (exit={returncode})"
        if tail_text:
            detail = f"{detail}: {tail_text}"
        return {
            "serial": serial,
            "success": False,
            "adb_recovered": False,
            "replay_completed": False,
            "reconcile_required": True,
            "error": detail,
        }

    return state["result"]


def main() -> int:
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    write_lock = threading.Lock()

    def _write_record(record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        with write_lock:
            proto_out.write(line + "\n")
            proto_out.flush()

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError as exc:
        _write_record({"type": "error", "error": f"invalid subprocess payload: {exc}"})
        return 1

    from .aoa_actions import AoaError, run_aoa_sequence
    from .aoa_usb import bind_usb

    serial = str(payload.get("serial") or "")
    port = str(payload.get("usb_port_path") or "")

    try:
        with bind_usb(port, serial=serial):
            result = run_aoa_sequence(
                serial,
                [str(item) for item in payload.get("commands") or []],
                int(payload.get("wait_adb_seconds") or 0),
                on_event=lambda event: _write_record({"type": "event", "event": event}),
                suppress_adb_daemon=bool(payload.get("suppress_adb_daemon")),
                touch_mode=str(payload.get("touch_mode") or "pointer"),
                hid_settle_seconds=int(payload.get("hid_settle_seconds") or 2),
                session_mode=str(payload.get("session_mode") or "continuous"),
                touch_mapping=payload.get("touch_mapping"),
                source_touch_mapping=payload.get("source_touch_mapping"),
                mapping_policy=str(payload.get("mapping_policy") or ""),
                defer_adb_wait=bool(payload.get("defer_adb_wait", True)),
            )
        _write_record({"type": "result", "result": result})
        return 0
    except AoaError as exc:
        _write_record({
            "type": "error",
            "error": str(exc),
            "aoa_result": dict(getattr(exc, "aoa_result", {}) or {}),
            "cleanup_errors": list(getattr(exc, "cleanup_errors", []) or []),
        })
        return 1
    except Exception as exc:
        _write_record({
            "type": "error",
            "error": str(exc),
            "aoa_result": {"serial": serial, "reconcile_required": True},
            "cleanup_errors": [],
            "reconcile_required": True,
        })
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
