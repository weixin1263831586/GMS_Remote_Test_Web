from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

from foundation.devices.claims import DeviceClaimRegistry
from foundation.observability.timestamps import parse_utc, utc_now
from foundation.task_runtime.tasks import start_daemon_thread

from .admission import (
    min_disk_free_gb,
    min_memory_available_gb,
    worker_admission_state,
)
from .capabilities import DeviceResources, DurableJobs, WorkerInventory
from .config import ClusterConfig
from .repository import ClusterRepository


logger = logging.getLogger(__name__)

# Watchdog failures are logged at most once per this window so a persistently
# broken SQLite (or clock) cannot stay invisible without spamming every pass.
WATCHDOG_ERROR_LOG_INTERVAL_SECONDS = 300.0


class ClusterService:
    """Cluster runtime state plus the capabilities other features may consume.

    ``workers``, ``jobs`` and ``devices`` are the published surface: each one
    groups the operations of one business purpose and owns their invariants, so
    no consumer needs the repository behind them.
    """

    def __init__(self, repository: ClusterRepository, offline_seconds: int = 45,
                 config: ClusterConfig | None = None) -> None:
        self.repository = repository
        self.workers = WorkerInventory(repository)
        self.jobs = DurableJobs(repository)
        self.devices = DeviceResources(repository)
        self.config = config or ClusterConfig(enabled=True, remote_dispatch_enabled=True,
                                              global_device_pool_enabled=True,
                                              lease_enforcement_enabled=True,
                                              worker_offline_seconds=offline_seconds)
        self.offline_seconds = self.config.worker_offline_seconds
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._dispatch_lock = threading.Lock()
        self._dispatch_seq = 0
        self._last_selected_seq: dict[str, int] = {}

    @property
    def data_root(self) -> Path:
        """Directory for cluster transfers and artifacts. Callers do not see the database file."""
        return self.repository.db_path.parent

    @property
    def claims(self) -> DeviceClaimRegistry:
        """Device ownership registry owned by the cluster service."""
        return self.repository.claims

    def start_watchdog(self) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()

        def monitor() -> None:
            interval = max(5.0, min(15.0, self.offline_seconds / 3))
            last_error_log: float | None = None
            while not self._watchdog_stop.wait(interval):
                try:
                    self.repository.flush_task_status_events()
                    self.list_workers()
                    self.repository.fail_abandoned_worker_lost_jobs(
                        self.config.worker_lost_fail_seconds
                    )
                    self.repository.fail_stale_local_device_actions()
                except Exception:
                    # The next pass retries; never terminate the watchdog on a
                    # transient SQLite or clock parsing failure. Log (rate
                    # limited) so a persistently failing pass is visible in
                    # diagnostics instead of only surfacing as drifting Worker
                    # states.
                    now = time.monotonic()
                    if (last_error_log is None
                            or now - last_error_log >= WATCHDOG_ERROR_LOG_INTERVAL_SECONDS):
                        last_error_log = now
                        logger.exception(
                            "cluster watchdog pass failed; will retry next interval"
                        )
                    continue

        self._watchdog_thread = start_daemon_thread(
            monitor,
            name="ClusterWorkerWatchdog",
        )

    def stop_watchdog(self) -> None:
        self._watchdog_stop.set()
        if self._watchdog_thread:
            self._watchdog_thread.join(timeout=1)
        self._watchdog_thread = None

    @property
    def effective_enabled(self) -> bool:
        """Whether this deployment exposes remote cluster capability."""
        return self.config.enabled

    def list_workers(self) -> list[dict[str, Any]]:
        now = utc_now()
        workers = self.repository.list_workers()
        tests_by_worker: dict[str, list[dict[str, Any]]] = {}
        for item in self.repository.list_worker_tests():
            tests_by_worker.setdefault(item["worker_id"], []).append(item)
        for worker in workers:
            try:
                last = parse_utc(worker["last_heartbeat_at"])
                if (now - last).total_seconds() > self.offline_seconds:
                    was_offline = worker.get("status") == "offline"
                    worker["status"] = "offline"
                    if not was_offline:
                        self.repository.mark_worker_offline(worker["id"])
                        # ADR 0030：offline 切换沿经 foundation 端口写一条
                        # 运维告警（去重由 dedup_key 承担）；端口未注册或
                        # 钩子失败都不影响 watchdog 主循环。
                        try:
                            from foundation.ports.ops import record_incident

                            record_incident(
                                severity="warning",
                                kind="worker_offline",
                                subject=str(worker.get("id") or ""),
                                dedup_key=f"worker_offline:{worker.get('id')}",
                                message=f"Worker {worker.get('id')} 心跳超时，已标记离线",
                                suppress_minutes=60,
                            )
                        except Exception:
                            logger.debug(
                                "ops worker_offline incident hook failed",
                                exc_info=True,
                            )
            except (KeyError, ValueError, TypeError):
                worker["status"] = "offline"
            warnings = [item["warning"] for item in tests_by_worker.get(worker["id"], [])
                        if item.get("warning")]
            disk_free = float(worker.get("disk_free_gb") or 0)
            memory_available = float(worker.get("memory_available_gb") or 0)
            if disk_free and disk_free < min_disk_free_gb():
                warnings.append(
                    f"Only {disk_free:.1f} GB disk is free (admission threshold {min_disk_free_gb():.1f} GB)"
                )
            if memory_available and memory_available < min_memory_available_gb():
                warnings.append(
                    f"Only {memory_available:.1f} GB memory is available"
                )
            if int(worker.get("unknown_external_jobs") or 0):
                warnings.append("An external Tradefed process has no identifiable device; new tests are blocked")
            worker["warnings"] = list(dict.fromkeys(warnings))
            # UI, API, scheduler and the claim path consume the same
            # admission decision (features/cluster/admission.py); the
            # directory must never re-interpret "schedulable" on its own.
            admission = worker_admission_state(worker)
            worker["admission_blocked"] = admission["blocked"]
            worker["admission_reasons"] = admission["reasons"]
        # All Worker selectors consume this directory directly or through
        # /api/cluster/hosts. Promote the Controller/Local Worker while the
        # stable sort preserves the repository order of every remote Worker.
        workers.sort(key=lambda worker: worker.get("id") != self.config.local_worker_id)
        return workers

    def select_worker(
        self,
        suite_key: str,
        device_count: int = 1,
        include_local: bool = True,
        require_agent: bool = False,
        excluded_transports: set[str] | None = None,
        *,
        requested_devices: list[str] | None = None,
        worker_id: str | None = None,
        suite_path: str = "",
        allowed_transports: set[str] | None = None,
    ) -> tuple[str, list[str]]:
        """Match suite, device identity, transport and admission in one decision.

        Explicit devices determine the required count. An empty list selects
        device_count available devices, including for an explicit Worker.
        """
        requested = list(requested_devices or [])
        blocked_transports = {
            str(value).strip().lower()
            for value in (excluded_transports or set())
            if str(value).strip()
        }
        suites_by_worker: dict[str, list[dict[str, Any]]] = {}
        for suite in self.repository.list_suites():
            if (suite["available"] and (not suite_key or suite["suite_key"] == suite_key)
                    and (not suite_path or suite["tools_path"] == suite_path)):
                suites_by_worker.setdefault(suite["worker_id"], []).append(suite)
        devices_by_worker: dict[str, list[dict[str, Any]]] = {}
        inventory = self.repository.list_devices()
        inventory_ids = {device["id"] for device in inventory}
        for device in inventory:
            if (
                device["state"] == "available"
                and str(device.get("transport") or "local_usb").strip().lower()
                not in blocked_transports
                and (allowed_transports is None
                     or str(device.get("transport") or "local_usb").strip().lower()
                     in allowed_transports)
            ):
                devices_by_worker.setdefault(device["worker_id"], []).append(device)
        with self._dispatch_lock:
            last_selected = dict(self._last_selected_seq)
        candidates: list[tuple[float, int, int, str, list[dict[str, Any]]]] = []
        for worker in self.list_workers():
            devices = devices_by_worker.get(worker["id"], [])
            if ((worker_id and worker["id"] != worker_id)
                    or (not include_local and worker["id"] == self.config.local_worker_id)
                    or (require_agent
                        and worker["id"] == self.config.local_worker_id
                        and str(worker.get("agent_version", "")).startswith("controller-"))
                    or worker["id"] not in suites_by_worker
                    or len(devices) < (len(requested) or device_count)):
                continue
            selected = devices[:device_count]
            if requested:
                selected = []
                for identity in requested:
                    match = next((device for device in devices
                                  if (device["id"] if identity in inventory_ids else device["serial"])
                                  == identity), None)
                    if match is None or any(item["id"] == match["id"] for item in selected):
                        break
                    selected.append(match)
                if len(selected) != len(requested):
                    continue
            # Same admission source as the UI directory: a Worker blocked for
            # low disk/memory/capacity is skipped here too, never silently.
            if worker_admission_state(worker)["blocked"]:
                continue
            max_jobs = max(1, int(worker.get("max_jobs") or 1))
            running_jobs = max(0, int(worker.get("running_jobs") or 0))
            slot_score = max(0.0, (max_jobs - running_jobs) / max_jobs) * 35.0
            memory_score = min(15.0, float(worker.get("memory_available_gb") or 0.0) / 4.0)
            disk_score = min(10.0, float(worker.get("disk_free_gb") or 0.0) / 50.0)
            load_score = max(0.0, 15.0 - float(worker.get("cpu_percent") or 0.0) * 0.15)
            device_score = min(15.0, len(devices) * 3.0)
            score = slot_score + memory_score + disk_score + load_score + device_score
            candidates.append((
                round(score, 4),
                -running_jobs,
                -last_selected.get(worker["id"], 0),
                worker["id"],
                selected,
            ))
        if not candidates:
            raise ValueError("no worker has the requested suite and available devices")
        _, _, _, worker_id, devices = max(
            candidates, key=lambda item: (item[0], item[1], item[2], item[3])
        )
        with self._dispatch_lock:
            self._dispatch_seq += 1
            self._last_selected_seq[worker_id] = self._dispatch_seq
        return worker_id, [item["id"] for item in devices]

    def has_command_agent(self, worker_id: str) -> bool:
        """Return whether a Worker has an Agent that consumes queued commands."""
        worker = self.repository.get_worker(worker_id)
        if not worker or worker.get("status") not in {"online", "busy"}:
            return False
        return not (
            worker_id == self.config.local_worker_id
            and str(worker.get("agent_version", "")).startswith("controller-")
        )

    def enqueue_suite_export(
        self, worker_id: str, suite_path: str, path: str, *, directory: bool,
        owner_id: str, actor_id: str, report_id: str = '',
    ) -> tuple[dict[str, Any], str]:
        """Queue one suite export from an authorized principal."""
        if not owner_id.strip() or not actor_id.strip():
            raise ValueError("Suite export requires explicit Owner and Actor")
        source = {"suite_path": suite_path, "path": path, "directory": directory}
        metadata = {**source, "report_id": report_id} if report_id else source
        transfer = self.repository.create_transfer(worker_id, owner_id=owner_id, metadata=metadata)
        payload = {**source, "transfer_id": transfer["id"], "owner_id": owner_id}
        if report_id and not directory:
            payload["report_member"] = True
        try:
            command = self.repository.create_command({
                "worker_id": worker_id,
                "command_type": "suite_export",
                "actor_id": actor_id,
                "payload": payload,
            })
        except Exception:
            self.repository.fail_pending_transfer(transfer["id"], "suite export command could not be queued")
            raise
        return transfer, command["id"]

    async def fetch_suite_exports(
        self, worker_id: str, suite_path: str, paths: list[str], *,
        owner_id: str, actor_id: str, timeout_seconds: float, report_id: str = '',
        directory: bool = True,
    ) -> dict[str, Path]:
        """Collect the available authenticated suite exports."""
        if not self.has_command_agent(worker_id):
            raise RuntimeError("Report download requires an online Worker agent")
        pending = {}
        for path in paths:
            transfer, command_id = self.enqueue_suite_export(
                worker_id, suite_path, path, directory=directory,
                owner_id=owner_id, actor_id=actor_id, report_id=report_id,
            )
            pending[path] = (transfer["id"], command_id)

        exports: dict[str, Path] = {}
        errors = []
        root = (self.data_root / "transfers").resolve()
        deadline = time.monotonic() + max(1, timeout_seconds)
        while pending and time.monotonic() < deadline:
            for name, (transfer_id, command_id) in list(pending.items()):
                transfer = self.repository.get_transfer(transfer_id) or {}
                command = self.repository.get_command(command_id) or {}
                if transfer.get("status") == "completed":
                    path = (root / str(transfer.get("relative_path") or "")).resolve()
                    if path.is_relative_to(root) and path.is_file():
                        exports[name] = path
                    else:
                        errors.append(f"{name}: transferred archive is missing")
                    del pending[name]
                elif command.get("status") in {"failed", "cancelled"}:
                    error = str(command.get("error") or "export failed")
                    self.repository.fail_pending_transfer(transfer_id, error)
                    errors.append(f"{name}: {error}")
                    del pending[name]
            if pending:
                await asyncio.sleep(0.25)

        for name, (transfer_id, _) in pending.items():
            self.repository.fail_pending_transfer(transfer_id, "report export timed out")
            errors.append(f"{name}: export timed out")
        if exports:
            return exports
        message = "; ".join(errors) or "Report results and logs are unavailable"
        if errors and all("timed out" in error for error in errors):
            raise TimeoutError(message)
        raise RuntimeError(message)
