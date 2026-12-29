"""通过后台心跳将 Controller 主机注册为本地 Worker。"""

from __future__ import annotations

import getpass
import logging
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from foundation.config import settings
from foundation.config.runtime_env import env_get
from foundation.observability.timestamps import parse_utc, utc_iso, utc_now
from foundation.ports.local_worker import (
    aoa_capabilities,
    probe_devices,
    scan_suite_roots,
    tradefed_launcher_families,
)
from foundation.proc.host_metrics import collect_host_metrics
from foundation.proc.inventory import discover_tradefed_processes
from foundation.task_runtime.tasks import start_daemon_thread

from .config import ClusterConfig, normalize_max_jobs
from .repository import ClusterRepository


logger = logging.getLogger(__name__)
AGENT_VERSION = "controller-0.1.0"


def _probe_devices() -> list[dict[str, Any]]:
    """Return locally attached ADB / Fastboot devices in Worker format."""
    return probe_devices(include_details=True)


def _host_metrics() -> dict[str, float | int | None]:
    return collect_host_metrics(settings.data_root)


def _suite_roots() -> list[Path]:
    from foundation.config import config_manager

    config = config_manager.load_config()
    ubuntu_user = config_manager.get_ubuntu_user(config)
    default = Path(f"/home/{ubuntu_user}/GMS-Suite")
    configured = Path(config.get("suites_path") or default)
    return list({configured, default, Path("/opt/GMS-Suite"),
                 Path.home() / "GMS-Suite"})



def scan_local_suites() -> list[dict[str, Any]]:
    """Controller-local suite inventory through the Worker execution boundary."""
    return scan_suite_roots(_suite_roots())


class LocalWorkerBridge:
    """Registers the Controller host under its configured Worker ID and heartbeats it."""

    def __init__(self, repository: ClusterRepository, config: ClusterConfig):
        self.repository = repository
        self.config = config
        self._suites: list[dict[str, Any]] = []
        self._last_suite_scan = 0.0
        self._suite_scan_interval = 300.0
        self._heartbeat_interval = 15.0
        self._initial_heartbeat_delay = 1.0
        self._registered = False
        self.session_id = f"controller-bridge-session-{uuid.uuid4().hex}"
        self.connection_generation = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._start_pending = False

    @property
    def worker_id(self) -> str:
        return self.config.local_worker_id

    def _registration(self) -> dict[str, Any]:
        from foundation.adb.proxy import capability_status
        from foundation.config import config_manager

        config = config_manager.load_config()
        ubuntu_user = config_manager.get_ubuntu_user(config)
        ubuntu_host = config_manager.get_ubuntu_host(config) or socket.gethostname()
        adb_proxy = capability_status()
        # 与真实 Worker 同规：注册期探测本机 tradefed 启动器，无套件时
        # 如实上报 False（调度实际按 suites 表匹配，能力位仅展示用）。
        families = tradefed_launcher_families(_suite_roots())
        return {
            "worker_id": self.worker_id,
            "name": self.worker_id,
            "hostname": socket.gethostname(),
            "address": ubuntu_host,
            "agent_version": AGENT_VERSION,
            "session_id": self.session_id,
            "max_jobs": normalize_max_jobs(env_get("GMS_LOCAL_WORKER_MAX_JOBS", str(self.config.default_max_jobs))),
            "capabilities": {
                "adb": True, "fastboot": True,
                **aoa_capabilities(),
                "tradefed": bool(families),
                "cts": "cts" in families, "gts": "gts" in families,
                "vts": "vts" in families, "sts": "sts" in families,
                "adb_proxy": bool(adb_proxy.get("installed")),
                "adb_proxy_version": str(adb_proxy.get("version") or ""),
                "adb_proxy_logs": True,
                "ssh_user": ubuntu_user or getpass.getuser(),
                "novnc_port": int(env_get("GMS_NOVNC_PORT", "6080")),
            },
        }

    def _register(self) -> None:
        if self._real_agent_active():
            return
        data = self._registration()
        worker = self.repository.register_worker(data)
        self.session_id = str(worker.get("session_id") or self.session_id)
        self.connection_generation = int(worker.get("connection_generation") or 0)
        self._registered = True
        logger.info("Local worker bridge registered as %s", self.worker_id)

    def _real_agent_active(self) -> bool:
        worker = self.repository.get_worker(self.worker_id)
        if not worker or str(worker.get("agent_version", "")).startswith("controller-"):
            return False
        if str(worker.get("status") or "").lower() == "offline":
            return False
        try:
            heartbeat = parse_utc(str(worker["last_heartbeat_at"]))
        except (KeyError, TypeError, ValueError):
            return False
        return (utc_now() - heartbeat).total_seconds() <= 45

    def _heartbeat(self) -> None:
        if self._real_agent_active():
            return
        from features.devices import local_proxy_secret
        from foundation.adb.proxy import execute_adb_proxy_action, recover_managed_state

        try:
            recovery = recover_managed_state(secret=local_proxy_secret())
            if recovery["recovered"]:
                logger.info(
                    "recovered local ADB Proxy roles: %s",
                    ", ".join(recovery["recovered"]),
                )
            if recovery["errors"]:
                logger.debug(
                    "local ADB Proxy recovery pending: %s",
                    "; ".join(recovery["errors"]),
                )
        except Exception:
            logger.warning("local ADB Proxy recovery failed", exc_info=True)
        now_mono = time.monotonic()
        include_suites = (not self._suites
                          or now_mono - self._last_suite_scan >= self._suite_scan_interval)
        if include_suites:
            self._suites = scan_local_suites()
            self._last_suite_scan = now_mono
        try:
            adb_proxy_status = execute_adb_proxy_action("status")
        except Exception as exc:
            logger.warning("local ADB Proxy status probe failed: %s", exc)
            adb_proxy_status = {
                "transport_state": "failed",
                "protocol_state": "unknown",
                "readiness": "not_ready",
                "error": str(exc),
            }
        payload: dict[str, Any] = {
            "agent_version": AGENT_VERSION,
            "session_id": self.session_id,
            "connection_generation": self.connection_generation,
            **_host_metrics(),
            "running_jobs": discover_tradefed_processes(),
            "devices": _probe_devices(),
            "adb_proxy": adb_proxy_status,
            "timestamp": utc_iso(),
        }
        if include_suites:
            payload["suites"] = self._suites
        result = self.repository.heartbeat(self.worker_id, payload)
        try:
            from features.devices import get_adb_proxy_service

            get_adb_proxy_service().observe_worker(
                self.worker_id, payload.get("adb_proxy") or {}
            )
        except Exception:
            logger.warning("local ADB Proxy status reconcile failed", exc_info=True)
        if result is None:
            self._registered = False

    def wake(self) -> None:
        """Wake the local bridge loop immediately (e.g. on USB hotplug/mode change)."""
        self._wake.set()

    def _loop(self) -> None:
        def tick() -> None:
            if self._real_agent_active():
                return
            try:
                if not self._registered:
                    self._register()
                self._heartbeat()
            except Exception:
                logger.exception("local worker bridge iteration failed")
                self._registered = False

        if self._initial_heartbeat_delay > 0 and self._stop.wait(self._initial_heartbeat_delay):
            return
        while not self._stop.is_set():
            self._wake.clear()
            tick()
            if self._stop.is_set():
                return
            self._wake.wait(timeout=self._heartbeat_interval)

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = start_daemon_thread(
                self._loop,
                name=f"LocalWorkerBridge:{self.worker_id}",
            )

    def stop(self, timeout: float = 20.0) -> bool:
        self._stop.set()
        self._wake.set()
        with self._lifecycle_lock:
            thread = self._thread
        if thread is None:
            return True
        if thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))
        stopped = not thread.is_alive()
        if stopped:
            with self._lifecycle_lock:
                if self._thread is thread:
                    self._thread = None
        else:
            logger.warning("Local worker bridge did not stop within %.1fs", timeout)
        return stopped

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def is_start_pending(self) -> bool:
        with self._lifecycle_lock:
            return self._start_pending


_bridge: LocalWorkerBridge | None = None
_bridge_lock = threading.Lock()


def _finish_bridge_replacement(
    previous: LocalWorkerBridge,
    current: LocalWorkerBridge,
) -> None:
    while not previous.stop(timeout=20.0):
        pass
    with _bridge_lock:
        with current._lifecycle_lock:
            current._start_pending = False
        if _bridge is current and not current._stop.is_set():
            current.start()


def start_local_bridge(repository: ClusterRepository, config: ClusterConfig) -> LocalWorkerBridge:
    global _bridge
    with _bridge_lock:
        if (
            _bridge is not None
            and _bridge.repository is repository
            and _bridge.config == config
            and not _bridge._stop.is_set()
            and (_bridge.is_running or _bridge.is_start_pending)
        ):
            return _bridge
        previous = _bridge
        current = LocalWorkerBridge(repository, config)
        _bridge = current
        if previous is not None and not previous.stop(timeout=0.25):
            with current._lifecycle_lock:
                current._start_pending = True
            start_daemon_thread(
                _finish_bridge_replacement,
                previous,
                current,
                name="LocalWorkerBridgeHandoff",
            )
            return current
        current.start()
        return current


def wake_local_bridge() -> None:
    """Trigger an immediate heartbeat on the active local worker bridge, if any."""
    with _bridge_lock:
        bridge = _bridge
    if bridge is not None and not bridge._stop.is_set():
        bridge.wake()


def stop_local_bridge() -> None:
    global _bridge
    with _bridge_lock:
        if _bridge is not None:
            if _bridge.stop(timeout=5.0):
                _bridge = None
