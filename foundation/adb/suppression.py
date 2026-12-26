"""Cross-process adb daemon suppression flag owned by AOA playback.

Accessory-mode playback re-enumerates the target as an ``18d1:2D0x`` composite
whose adb interface races the pyusb executor; ``worker.adb_suppression``
documents the observed failure mode. While a session holds the host daemon no
local process may touch adb: even ``adb devices`` restarts the suppressed
server, and that restart is what makes the transfer fail. The Controller's Web
devices scan, its same-host Worker bridge and the Worker heartbeat probe all
reach the same bus, so they have to read the same state.

Killing and restarting the daemon stays in the Worker, the only side that owns
a session. This module owns the shared flag registry: one file per suppressing
process under the runtime scratch root, carrying the serials under replay so
consumers can tell "this device is in accessory mode" from "adb is unavailable".

The TTL outlives the longest permitted AOA operation so a process that dies
before its cleanup cannot wedge the host forever. A flag whose owner process
has already exited is ignored immediately: the TTL only covers owners this
process cannot probe, such as a PID hidden behind another namespace.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from pathlib import Path

from foundation.aoa.profile import MAX_AOA_OPERATION_SECONDS
from foundation.config.paths import runtime_tmp_root
from foundation.config.private import atomic_write_json
from foundation.config.runtime_env import env_get


# One AOA session may legitimately run up to MAX_AOA_OPERATION_SECONDS;
# anything older than that (plus cleanup slack) is a dead session.
FLAG_TTL_SECONDS = MAX_AOA_OPERATION_SECONDS + 120


def suppression_dir() -> Path:
    override = str(env_get("GMS_WORKER_AOA_SUPPRESSION_DIR", "") or "")
    return Path(override) if override else runtime_tmp_root()


def _uid() -> int:
    return getattr(os, "getuid", lambda: 0)()


def flag_path(pid: int | None = None) -> Path:
    """Per-process flag: a finishing process never revokes another's hold."""
    owner = os.getpid() if pid is None else pid
    return suppression_dir() / f"gms-aoa-adb-suppression-{_uid()}-{owner}.flag"


def mark_suppressed(serials: Iterable[str] | str = (), pid: int | None = None) -> None:
    """Record this process as holding the daemon and which serials are under replay.

    A stale flag from a crashed session of the same pid is simply overwritten;
    other processes' flags are never touched here.
    """
    owner = os.getpid() if pid is None else pid
    if isinstance(serials, str):
        serials = (serials,)
    payload = {"pid": owner, "serials": [str(item) for item in serials if str(item or "")]}
    flag = flag_path(owner)
    flag.parent.mkdir(parents=True, exist_ok=True)
    # Readers must see either the previous complete flag or the new one.
    # Propagate publication failure so a new session cannot start unguarded.
    atomic_write_json(flag, payload)


def clear_suppressed(pid: int | None = None) -> None:
    try:
        flag_path(pid).unlink()
    except OSError:
        return


def _flag_pid(flag: Path) -> int | None:
    """Return the owner pid encoded in a flag name, or None when unreadable."""
    suffix = ".flag"
    name = flag.name
    if not name.endswith(suffix):
        return None
    try:
        return int(name[: -len(suffix)].rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return None


def _pid_exists(pid: int) -> bool:
    """True while ``pid`` is still a live process on this host.

    ``os.kill(pid, 0)`` probes existence without signalling the target. An
    owner that already exited must stop suppressing adb at once instead of
    holding the host for the rest of the TTL, which is exactly what a service
    restart during accessory-mode playback leaves behind. Anything the probe
    cannot determine counts as alive so a real session is never released early.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _live_flags(now: float | None = None) -> list[Path]:
    current = time.time() if now is None else now
    try:
        flags = list(suppression_dir().glob(f"gms-aoa-adb-suppression-{_uid()}-*.flag"))
    except OSError:
        return []
    live = []
    for flag in flags:
        try:
            if (current - flag.stat().st_mtime) > FLAG_TTL_SECONDS:
                continue
        except OSError:
            continue
        owner = _flag_pid(flag)
        if owner is not None and not _pid_exists(owner):
            continue
        live.append(flag)
    return live


def suppressed(now: float | None = None) -> bool:
    """True while any live local process holds the host adb daemon."""
    return bool(_live_flags(now))


def active_serials(now: float | None = None) -> set[str]:
    """Serials currently in accessory-mode replay across this host's sessions."""
    serials: set[str] = set()
    for flag in _live_flags(now):
        try:
            payload = json.loads(flag.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        serials.update(str(item) for item in payload.get("serials") or [] if str(item or ""))
    return serials
