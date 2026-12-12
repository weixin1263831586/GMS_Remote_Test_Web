"""Suppress the host adb daemon while an AOA HID session owns the USB device.

Entering accessory mode re-enumerates the device; with USB debugging
enabled it comes back as a composite ``18d1:2D0x`` accessory whose
interfaces include an adb port. The host adb daemon then races the pyusb
AOA executor for the same USB device: it connects, resets or retrains the
interface in the middle of HID control transfers until the gadget stack
gives up (observed on RK3576: ``usbfs: process (adb) did not claim
interface 1`` → xhci reset storm → ``device vanished`` mid-playback).

While at least one AOA session is active on this host:

- the Worker app, the Controller's LocalWorkerBridge and the Controller's own
  Web devices scan skip adb device enumeration (fastboot / usb_only probing is
  unaffected) and keep serving the last successful ADB inventory, so only the
  serial under replay changes state instead of the whole inventory;
- the adb server is killed once when the first session starts and only
  restarts after the last session ends, so AOA's own ``_wait_adb_state``
  (which runs after the session) still observes adb recovery.

Dispatchers must only arm the suppression while no Tradefed attempt and
no ADB Proxy import needs the adb server (see
``features/cluster/device_operations/execution.py`` and
``worker/app.py``); killing the server mid-test would break device
communication for unrelated running jobs.

The state is shared with every other local process through one flag file per
suppressing process (``...-<uid>-<pid>.flag``, see
``foundation.adb_suppression``) that also names the serial under replay, with a
TTL that outlives the longest permitted AOA operation, covering a Worker
process that dies before its cleanup runs. Per-process flags keep concurrent
suppressors independent: a process that finishes its own sessions unlinks only
its own flag and never revokes another live process's suppression (the Worker
app and the Controller's LocalWorkerBridge run side by side on the same host).
"""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path

from foundation import adb_suppression as _shared_state
from foundation.adb_suppression import FLAG_TTL_SECONDS  # noqa: F401  (re-export)
from foundation.processes import run_checked_command


logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_SESSIONS = 0
_SESSION_SERIALS: list[str] = []


def _flag_path(pid: int | None = None) -> Path:
    return _shared_state.flag_path(pid)


def _suppression_dir() -> Path:
    return _shared_state.suppression_dir()


def adb_daemon_suppressed(now: float | None = None) -> bool:
    """True while an AOA session holds the host adb daemon (cross-process).

    Process-internal sessions short-circuit; otherwise any fresh
    per-PID flag (this process included) means another live session.
    """
    with _LOCK:
        if _SESSIONS > 0:
            return True
    return _shared_state.suppressed(now)


def active_replay_serials(now: float | None = None) -> set[str]:
    """Serials in accessory-mode replay, this process's sessions included."""
    serials = _shared_state.active_serials(now)
    with _LOCK:
        serials.update(serial for serial in _SESSION_SERIALS if serial)
    return serials


def _kill_adb_server() -> None:
    run_checked_command(["adb", "kill-server"], timeout=15, check=True)


class AoaAdbSuppression:
    """Session handle returned by ``begin_suppression``; ``end`` is idempotent."""

    def __init__(self, serial: str, on_end) -> None:
        self.serial = serial
        self._on_end = on_end
        self._ended = False
        self._end_lock = threading.Lock()

    def end(self) -> None:
        with self._end_lock:
            if self._ended:
                return
            self._ended = True
            self._on_end(self.serial)


def begin_suppression(serial: str = "") -> AoaAdbSuppression:
    """Open one suppression session; returns a handle ending it again.

    ``serial`` is the device entering accessory mode. It is published in this
    process's flag so inventory consumers can keep every other device's ADB
    state and downgrade exactly the device under replay. On the first
    concurrent session of this process the adb server is killed so it does not
    race the accessory-mode enumeration that follows. Sessions from other
    processes keep their own flags; nothing here revokes them.
    """
    global _SESSIONS

    target = str(serial or "")
    with _LOCK:
        # Publish before mutating local ownership. A failed atomic write
        # leaves the previous sessions intact and cannot start unguarded AOA.
        active = [*_SESSION_SERIALS, target] if target else list(_SESSION_SERIALS)
        _shared_state.mark_suppressed(active)
        if _SESSIONS == 0:
            try:
                _kill_adb_server()
            except (OSError, subprocess.SubprocessError):
                # A failed daemon stop is not a valid suppression session.
                # Do not publish local ownership or leave a phantom hold.
                _shared_state.clear_suppressed()
                raise
        _SESSIONS += 1
        _SESSION_SERIALS[:] = active

    def _end_session(ended_serial: str) -> None:
        global _SESSIONS
        with _LOCK:
            _SESSIONS = max(0, _SESSIONS - 1)
            # 按 serial 而非末位出栈：会话结束顺序与开始顺序无关。
            if ended_serial in _SESSION_SERIALS:
                _SESSION_SERIALS.remove(ended_serial)
            if _SESSIONS == 0:
                # Only unlink this process's own flag, while still holding
                # the lock so a newly opened session cannot lose its flag.
                _shared_state.clear_suppressed()
            else:
                try:
                    _shared_state.mark_suppressed(tuple(_SESSION_SERIALS))
                except OSError:
                    # The old complete flag still protects surviving sessions.
                    logger.warning("Could not refresh ADB suppression flag", exc_info=True)

    return AoaAdbSuppression(target, _end_session)
