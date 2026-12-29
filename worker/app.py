from __future__ import annotations

import getpass
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
from contextvars import copy_context
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlencode

from foundation.adb.proxy import capability_status as adb_proxy_capability_status
from foundation.adb.proxy import execute_adb_proxy_action, pair_code_from_grant
from foundation.adb.proxy import recover_managed_state as recover_adb_proxy_state
from foundation.config.runtime_env import env_get
from foundation.media.novnc import novnc_http_ready
from foundation.net.networking import parse_vpn_connection_names, probe_tcp_quality
from foundation.net.remote_execution import (
    begin_remote_execution,
    bind_remote_execution_journal,
    default_remote_execution_journal,
    device_result_unconfirmed,
    finalize_device_execution,
    reconcile_persisted_remote_executions,
)
from foundation.net.transport_contract import TransportOperationError
from foundation.observability.log_setup import configure_stderr_logging, correlated_logs
from foundation.proc.inventory import (
    discover_tradefed_processes,
    process_inventory_capability_status,
)
from foundation.proc.processes import run_checked_command, run_local_command
from foundation.tradefed.progress import parse_progress_line

from .android_inspection import _aapt2_path, prepare_device_export
from .client import ControllerClient
from .command_events import CommandEventUploader
from .config import WorkerConfig, read_runtime_config, update_runtime_config, worker_config_path
from .device_actions import (
    aoa_capabilities,
    browse_directory,
    copy_image_into,
    execute_device_action,
    execute_usbip_action,
    flash_firmware,
    flash_gsi,
    host_metrics,
    probe_devices,
)
from .runtime import WorkerRuntime
from .suite_actions import (
    execute_suite_action,
    import_suite_report,
    prepare_suite_export,
    scan_suites,
    tradefed_launcher_families,
)


configure_stderr_logging()
logger = logging.getLogger("gms-worker")
AGENT_VERSION = "0.5.2"


def _trace_worker_command(handler):
    @wraps(handler)
    def traced(self, command):
        with correlated_logs(str(command["id"]), str(command.get("trace_id") or "")):
            return handler(self, command)

    return traced


VNC_PORT = 5900
NOVNC_PORT = 6080


def _adb_proxy_imports_active() -> bool:
    """本机是否有 ADB Proxy 导入设备（抑制 adb daemon 会切断它们）。"""
    try:
        from foundation.adb.proxy import imported_devices

        return bool(imported_devices())
    except (OSError, RuntimeError, ValueError):
        return False

# 与 suite_actions 下载防护同款的自指段：CGNAT（含云元数据服务）。
_USBIP_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _validate_usbip_source_host(source_host: str) -> str:
    """usbip 预检目标不得解析到 Worker 自身/本地侧地址。

    私网对等机必须由 Worker 操作者通过 GMS_WORKER_USBIP_ALLOWED_HOSTS
    显式授权；环回、元数据、保留地址始终拒绝。返回已验证 IP 供探测固定目标。
    """
    if not source_host:
        raise ValueError("usbip source_host is empty")
    allowed_hosts = {
        item.strip().lower().rstrip('.')
        for item in env_get("GMS_WORKER_USBIP_ALLOWED_HOSTS", "").split(",") if item.strip()
    }
    try:
        resolved = {
            item[4][0].split("%", 1)[0]
            for item in socket.getaddrinfo(source_host, None)
        }
    except socket.gaierror as exc:
        raise ValueError("usbip source_host cannot be resolved") from exc
    for raw in resolved:
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if (
            (not address.is_global and source_host.lower().rstrip('.') not in allowed_hosts)
            or address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or address.is_reserved
            or address.is_multicast
            or address in _USBIP_CGNAT
        ):
            raise ValueError(
                "usbip source_host resolves to a forbidden local address: "
                f"{source_host} ({address})"
            )
    return sorted(resolved)[0]


def _rfb_handshake_ok(port: int = VNC_PORT, timeout: float = 1.0) -> bool:
    """Return True only when a real RFB greeting is received, not just an open port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            greeting = bytearray()
            while len(greeting) < 12:
                chunk = s.recv(12 - len(greeting))
                if not chunk:
                    break
                greeting.extend(chunk)
            return len(greeting) == 12 and greeting.startswith(b"RFB ")
    except OSError:
        return False


_VNC_SERVICE_LOCK = threading.Lock()


def _managed_novnc_healthy(unit_file: Path) -> bool:
    """Probe the private address configured by the Worker installer."""
    try:
        for line in unit_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("ExecStart="):
                for arg in shlex.split(line.split("=", 1)[1]):
                    if arg.endswith(f":{NOVNC_PORT}"):
                        host = arg.rsplit(":", 1)[0].strip("[]")
                        if not host:
                            return False
                        addresses = socket.getaddrinfo(host, NOVNC_PORT, type=socket.SOCK_STREAM)
                        # The managed unit permits loopback and Controller clients.
                        # A self-connection to the private IP otherwise uses that IP as its source.
                        return any(novnc_http_ready(endpoint[0], NOVNC_PORT,
                                                   source_address=("::1" if family == socket.AF_INET6 else "127.0.0.1", 0))
                                   for family, _, _, _, endpoint in addresses)
    except (OSError, ValueError):
        return False
    return False


def manage_local_vnc(*, force_restart: bool = False) -> dict:
    """Ensure managed desktop services; restart only unhealthy components."""
    units = (
        "gms-worker-xvfb.service",
        "gms-worker-x11vnc.service",
        "gms-worker-novnc.service",
    )
    unit_root = Path.home() / ".config/systemd/user"
    if not all((unit_root / unit).is_file() for unit in units):
        return {
            "x11vnc_running": False,
            "websockify_listening": False,
            "rfb_ok": False,
            "error": "managed noVNC systemd units are missing; redeploy this Worker",
        }

    def health() -> tuple[bool, bool]:
        return _rfb_handshake_ok(), _managed_novnc_healthy(unit_root / units[2])

    def run(action: str, targets: tuple[str, ...], timeout: int = 10):
        return run_checked_command(["systemctl", "--user", action, *targets], timeout=timeout)

    def wait_health(attempts: int = 4) -> tuple[bool, bool]:
        for attempt in range(attempts):
            state = health()
            if all(state) or attempt == attempts - 1:
                return state
            time.sleep(0.5)
        raise AssertionError("unreachable")

    if not _VNC_SERVICE_LOCK.acquire(blocking=False):
        return {"rfb_ok": False, "websockify_listening": False, "error": "VNC operation already in progress"}
    try:
        completed = None
        if force_restart:
            completed = run("restart", units, timeout=20)
        else:
            rfb_ok, web_ok = health()
            if rfb_ok and web_ok:
                return {
                    "x11vnc_running": True, "websockify_listening": True,
                    "rfb_ok": True, "message": "VNC 服务已在运行",
                }
            # start is idempotent and leaves already-active units running.
            completed = run("start", units)
            rfb_ok, web_ok = wait_health()
            unhealthy = tuple(unit for unit, ok in zip(units[1:], (rfb_ok, web_ok)) if not ok)
            if unhealthy:
                completed = run("restart", unhealthy)
        rfb_ok, web_ok = wait_health()
        error = (completed.stderr or "").strip()
        if not (rfb_ok and web_ok):
            error = error or "VNC RFB handshake or noVNC port is not ready"
        return {
            "x11vnc_running": rfb_ok,
            "websockify_listening": web_ok,
            "rfb_ok": rfb_ok,
            "systemd_exit_code": getattr(
                completed, "code", getattr(completed, "returncode", 0)
            ),
            "message": "VNC 服务已就绪" if rfb_ok and web_ok else "",
            "error": error,
        }
    finally:
        _VNC_SERVICE_LOCK.release()


def restart_local_vnc() -> dict:
    """Explicit administrator-requested restart of all managed units."""
    return manage_local_vnc(force_restart=True)


def stop_local_worker_services() -> None:
    """Stop this host's managed Worker services after Controller ACK."""
    units = [
        "gms-worker-agent.service",
        "gms-worker-xvfb.service",
        "gms-worker-x11vnc.service",
        "gms-worker-novnc.service",
    ]
    run_checked_command(
        ["systemctl", "--user", "disable", "--now", *units], timeout=30, check=False,
    )


def _port_listening(port: int) -> bool:
    result = run_checked_command(["ss", "-ltn"], timeout=5, check=False)
    return f":{port} " in result.stdout


def _safe_adb_proxy_status() -> dict:
    try:
        return execute_adb_proxy_action("status")
    except Exception as exc:
        logger.warning("ADB Proxy status probe failed: %s", exc)
        return {
            "transport_state": "failed",
            "protocol_state": "unknown",
            "readiness": "not_ready",
            "error": str(exc),
        }


class WorkerAgent:
    def __init__(self, config: WorkerConfig):
        self.config = config
        self.client = ControllerClient(config)
        self.runtime = WorkerRuntime(config)
        self.runtime.prune_inactive_fences()
        # Device-affecting commands are journaled on the Worker too, so a
        # restart cannot invent an exit for a side effect it never observed.
        bind_remote_execution_journal(default_remote_execution_journal(config.data_root))
        reconcile_persisted_remote_executions()
        self.session_id = f"worker-session-{uuid.uuid4().hex}"
        self.suites = []
        self.last_suite_scan = 0.0
        self.next_usbip_recovery_at = 0.0
        self.usbip_operation_lock = threading.Lock()
        self.usbip_recovery_in_flight = threading.Event()
        self._heartbeat_lock = threading.Lock()
        self._heartbeat_wake = threading.Event()
        self._heartbeat_stop = threading.Event()
        self._registered_event = threading.Event()
        self._usb_monitor = None

    def registration(self):
        try:
            _aapt2_path()
            has_aapt2 = True
        except RuntimeError:
            has_aapt2 = False
        adb_proxy = adb_proxy_capability_status()
        process_inventory = process_inventory_capability_status()
        tradefed_families = tradefed_launcher_families(self.config.suite_roots)
        aoa_status = aoa_capabilities()
        has_adb = aoa_status["aoa_record_input_v1"]
        capabilities = {"execution_options_v1": True,
                        "module_progress_v1": True,
                        "suite_cache_sha256_v1": True,
                        "vnc_ensure_v2": True,
                        "wake_screen_state_v1": True,
            "wifi_verification_v1": True,
                        **aoa_status,
                        "manual_gsi_aoa_v1": True,
                        "adb": has_adb,
                        "fastboot": shutil.which("fastboot") is not None,
                        "tradefed": bool(tradefed_families),
                        "cts": "cts" in tradefed_families,
                        "gts": "gts" in tradefed_families,
                        "vts": "vts" in tradefed_families,
                        "sts": "sts" in tradefed_families,
                        "device_inspection": True,
                        "usbip_client": (
                            shutil.which("usbip") is not None
                            and os.access("/usr/local/libexec/gms-worker-usbip", os.X_OK)
                        ),
                        "usbip_preflight": True,
                        "aapt2": has_aapt2,
                        "adb_proxy": bool(adb_proxy.get("installed")),
                        "adb_proxy_version": str(adb_proxy.get("version") or ""),
                        "adb_proxy_logs": True,
                        "process_inventory_backend": process_inventory["backend"],
                        "process_inventory_contract_version": process_inventory[
                            "contract_version"
                        ],
                        "adb_proxy_source_only": self.config.source_only,
                        "ssh_user": self.config.ssh_user or getpass.getuser()}
        if self.config.source_only:
            capabilities.update({
                "fastboot": False,
                "tradefed": False,
                "cts": False,
                "gts": False,
                "vts": False,
                "sts": False,
                "device_inspection": False,
                "aoa_record_input_v1": False,
                "aoa_usb_hid_v1": False,
                "aoa_identity_fencing_v1": False,
                "aoa_playback_control_v1": False,
                "aoa_hid_modes_v1": False,
                "aoa_per_command_v1": False,
                "aoa_affine_mapping_v2": False,
                "aoa_calibration_focus_v1": False,
                "aoa_semantic_v1": False,
                "aoa_visual_capture_v1": False,
                "aoa_capture_bindings": {},
                "firmware_aoa_recovery_v1": False,
                "manual_gsi_aoa_v1": False,
                "usbip_client": False,
                "usbip_preflight": False,
                "aapt2": False,
            })
        # noVNC 能力要求端口开放且 RFB 握手有效。
        if _port_listening(NOVNC_PORT) and _rfb_handshake_ok():
            capabilities["novnc_port"] = NOVNC_PORT
        return {"worker_id": self.config.worker_id, "name": self.config.name,
                "hostname": socket.gethostname(),
                "address": self.config.address or socket.gethostname(),
                "agent_version": AGENT_VERSION, "max_jobs": self.config.max_jobs,
                "session_id": self.session_id,
                "capabilities": capabilities}

    def heartbeat(self):
        with self._heartbeat_lock:
            self._heartbeat_locked()

    def _heartbeat_locked(self):
        proxy_recovery = recover_adb_proxy_state(secret=self.config.token)
        if proxy_recovery["recovered"]:
            logger.info(
                "recovered ADB Proxy roles: %s",
                ", ".join(proxy_recovery["recovered"]),
            )
        if proxy_recovery["errors"]:
            logger.debug(
                "ADB Proxy recovery pending: %s",
                "; ".join(proxy_recovery["errors"]),
            )
        if time.monotonic() >= self.next_usbip_recovery_at:
            # attach 恢复最长 180s（device_actions.py 的 SSH attach 超时），
            # 内联执行会让心跳缺口超过 Controller 的
            # worker_offline_seconds（默认 45s），运行中的任务被误判
            # worker_lost。后台线程执行，in-flight 标记防止重入叠跑。
            self._start_usbip_recovery_background()
        now = time.monotonic()
        include_suites = not self.suites or now - self.last_suite_scan >= self.config.suite_scan_interval
        if include_suites:
            self.suites = scan_suites(self.config)
            self.last_suite_scan = now
        managed_jobs = self.runtime.running_jobs()
        running_jobs = managed_jobs + discover_tradefed_processes(managed_jobs)
        command_states = self.runtime.unsynced_commands()
        payload = {"agent_version": AGENT_VERSION, **host_metrics(self.config),
                   "running_jobs": running_jobs, "devices": probe_devices(include_details=True),
                   "adb_proxy": _safe_adb_proxy_status(),
                   "session_id": self.client.session_id or self.session_id,
                   "connection_generation": self.client.connection_generation,
                   "command_states": command_states}
        if include_suites:
            payload["suites"] = self.suites
        response = self.client.heartbeat(payload)
        for attempt_id in response.get("revoked_attempt_ids", []):
            self.runtime.revoke_attempt(
                str(attempt_id),
                "Controller revoked the expired or superseded device claim",
            )
        reconciled = set(response.get("reconciled_command_ids", []))
        self.runtime.mark_commands_synced([state for state in command_states if state["id"] in reconciled])

    def _ack_command(
        self, command_id: str, status: str, result: dict | None = None, error: str = ""
    ) -> bool:
        """Best-effort Controller delivery for an already durable terminal state.

        ACK failures never change terminal command state or retry inline.
        Heartbeat reconciliation replays unsynced command states.
        """
        try:
            (
                self.client.ack(command_id, status, error=error)
                if result is None
                else self.client.ack(command_id, status, result, error)
            )
            self.runtime.mark_commands_synced([{"id": command_id, "status": status, "result": result, "error": error}])
            return True
        except Exception:
            logger.warning("command %s ACK delivery failed; will retry", command_id, exc_info=True)
            return False

    def _worker_allowed_roots(self) -> list[Path]:
        """Worker 本机文件读白名单：数据根 + 套件根。"""
        return [
            Path(self.config.data_root).expanduser().resolve(),
            *[root.expanduser().resolve() for root in self.config.suite_roots],
        ]

    def _file_browse_roots(self) -> list[Path]:
        """文件浏览白名单：数据根 + 套件根 + 环境变量追加的额外根。"""
        roots = self._worker_allowed_roots()
        configured = env_get("GMS_WORKER_FILE_BROWSE_EXTRA_ROOTS", "")
        roots.extend(
            Path(item).expanduser().resolve()
            for item in configured.split(":")
            if item.strip()
        )
        return roots

    @_trace_worker_command
    def handle(self, command):
        previous = self.runtime.previous_command(command["id"])
        if previous:
            # Controller 可能重复投递，运行中的命令不得再次执行。
            # 仅在首投递已到终态时才释放 fencing：running 中释放会拆掉
            # 仍在执行的独占租约，让另一 attempt 形成并发设备操作。
            previous_result = previous.get("result") or {}
            if (
                command.get("command_type") == "device_action"
                and previous["status"] in {"completed", "failed"}
                and previous_result.get("remote_confirmation") != "unconfirmed"
                and not previous_result.get("retain_device_lock")
            ):
                self.runtime.release_fencing(command)
            self._ack_command(command["id"], previous["status"], previous["result"], previous["error"])
            return
        release_after_command = command.get("command_type") == "device_action"
        try:
            self.runtime.validate_fencing(command)
            kind = command["command_type"]
            if kind == "refresh_devices":
                result = {"devices": probe_devices(include_details=True)}
            elif kind == "refresh_suites":
                self.suites = scan_suites(self.config)
                self.last_suite_scan = time.monotonic()
                result = {"suites": self.suites}
            elif kind in {"device_action", "connect_vpn", "ensure_vnc", "restart_vnc"}:
                # 长耗时命令（设备动作 adb 序列可到 120-180s、nmcli up
                # 60s）：后台线程执行，主循环立即返回继续心跳/poll。
                # 同步执行会让心跳缺口超过 Controller 的
                # worker_offline_seconds（默认 45s），运行中的任务会被
                # 误判 worker_lost（usbip 同款处理，
                # 见 test_usbip_command_runs_in_background_so_heartbeats_are_not_blocked）。
                execution_id = (command.get("payload") or {}).get("remote_execution_id")
                receipt = {"execution_id": execution_id} if kind == "device_action" and execution_id else {}
                self.runtime.save_command(command["id"], "running", receipt)
                self._ack_command(command["id"], "running", receipt)
                threading.Thread(
                    target=self.run_slow_command,
                    args=(command,),
                    name=f"Slow-{kind}-{command['id']}",
                    daemon=True,
                ).start()
                return
            elif kind == "adb_proxy":
                # target_connect 最长 120s（adb_proxy.py 按 action 定传输
                # 超时），pair_code 还要先与 Controller 交互：同步执行会让
                # 心跳缺口超过 worker_offline_seconds（默认 45s），运行中
                # 的任务被误判 worker_lost（device_action 同款处理，
                # 见 run_slow_command）。
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(
                    target=self.run_adb_proxy_command,
                    args=(command,),
                    name=f"ADBProxy-{command['id']}",
                    daemon=True,
                ).start()
                return
            elif kind in {"usbip_attach", "usbip_detach"}:
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(
                    target=self.run_usbip_action,
                    args=(command,),
                    name=f"USBIP-{command['id']}",
                    daemon=True,
                ).start()
                return
            elif kind == "usbip_preflight":
                payload = command.get("payload", {})
                source_host = str(payload.get("source_host") or "").strip().strip("[]")
                probe_host = _validate_usbip_source_host(source_host)
                result = {
                    "network_quality": probe_tcp_quality(probe_host, 3240)
                }
            elif kind == "serial_console":
                from worker.serial_console import execute_serial_console_action

                result = execute_serial_console_action(command.get("payload") or {})
            elif kind == "suite_action":
                if command.get("payload", {}).get("action") in {"download_url", "extract"}:
                    self.runtime.save_command(command["id"], "running", {})
                    self._ack_command(command["id"], "running", {})
                    threading.Thread(target=self.run_suite_action,
                                     args=(command,), name=f"SuiteAction-{command['id']}", daemon=True).start()
                    return
                result = execute_suite_action(self.config, command.get("payload", {}))
            elif kind == "suite_export":
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(target=self.run_suite_export,
                                 args=(command,), name=f"SuiteExport-{command['id']}", daemon=True).start()
                return
            elif kind == "file_transfer":
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(target=self.run_file_transfer,
                                 args=(command,), name=f"FileTransfer-{command['id']}", daemon=True).start()
                return
            elif kind == "file_browse":
                payload = command.get("payload") or {}
                # 浏览限制在套件根/数据根之内（GMS_WORKER_FILE_BROWSE_EXTRA_ROOTS
                # 可追加白名单），默认打开第一个存在的套件根。
                default_dir = next(
                    (root for root in self.config.suite_roots
                     if Path(root).expanduser().exists()),
                    None,
                )
                result = browse_directory(
                    str(payload.get("path") or ""),
                    default_path=default_dir,
                    allowed_roots=self._file_browse_roots(),
                )
            elif kind == "report_import":
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(target=self.run_report_import,
                                 args=(command,), name=f"ReportImport-{command['id']}", daemon=True).start()
                return
            elif kind == "device_export":
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(target=self.run_device_export,
                                 args=(command,), name=f"DeviceExport-{command['id']}", daemon=True).start()
                return
            elif kind in {"flash_firmware", "flash_gsi"}:
                self.runtime.save_command(command["id"], "running", {})
                self._ack_command(command["id"], "running", {})
                threading.Thread(target=self.run_firmware_flash, args=(command,),
                                 name=f"Firmware-{command['id']}", daemon=True).start()
                return
            elif kind == "start_test":
                result = self.runtime.start_process(command)
                self.runtime.save_command(command["id"], "running", result)
                self._ack_command(command["id"], "running", result)
                threading.Thread(
                    target=copy_context().run,
                    args=(self.monitor_job, command["id"], result["worker_job_id"]),
                    name=f"JobMonitor-{result['worker_job_id']}", daemon=True,
                ).start()
                return
            elif kind == "stop_test":
                result = self.runtime.stop_process(command.get("payload", {}).get("worker_job_id", ""))
                if result["status"] not in {"cancelled", "completed", "failed"}:
                    raise RuntimeError("worker job has no confirmed terminal state")
                stop_exec_id = str((command.get("payload") or {}).get("remote_execution_id") or "")
                if stop_exec_id:
                    result = {
                        **result,
                        "execution_id": stop_exec_id,
                        "stop_requested": True,
                        "remote_confirmation": "stop_confirmed",
                    }
            elif kind == "aoa_playback_control":
                # AOA 回放过程控制（远端 Worker 路径）：改写执行线程
                # 进程内的控制注册表，毫秒级生效；本机 Worker 由
                # Controller 直接调用 aoa_control.request，不经此命令。
                from . import aoa_control

                payload = command.get("payload", {})
                control_id = str(payload.get("control_id") or "")
                if not control_id:
                    raise ValueError("aoa_playback_control requires control_id")
                target = self.runtime.previous_command(str(payload.get("target_command_id") or ""))
                if target and target["status"] in {"completed", "failed", "cancelled"}:
                    result = {"finished": True}
                else:
                    result = aoa_control.request(control_id, str(payload.get("action") or ""),
                                                 revision=payload.get("revision"))
            elif kind == "check_vpn":
                try:
                    proc = run_checked_command(
                        ['nmcli', '-t', '-f', 'NAME,TYPE,STATE', 'connection', 'show', '--active'], timeout=3,
                    )
                    if proc.code != 0:
                        raise RuntimeError(
                            (proc.stderr or proc.stdout or "nmcli status check failed").strip()
                        )
                    result = {"connected": bool(parse_vpn_connection_names(proc.stdout))}
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise RuntimeError("nmcli status check failed") from exc
            elif kind == "list_vpn_connections":
                # 列出本机 NetworkManager 中预配置的全部 VPN 连接（含未激活），
                # 供控制台"连接VPN"弹框按所选 Worker 主机展示账号。
                try:
                    proc = run_checked_command(
                        ['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'], timeout=5,
                    )
                    if proc.code != 0:
                        raise RuntimeError(
                            (proc.stderr or proc.stdout or "nmcli connection listing failed").strip()
                        )
                    result = {"connections": parse_vpn_connection_names(proc.stdout)}
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise RuntimeError("nmcli connection listing failed") from exc
            elif kind == "uninstall_agent":
                # 先确认回执，再停止服务，确保 Controller 能移除注册记录。
                result = {"stopping": True, "removed_data": False}
                self.runtime.save_command(command["id"], "completed", result)
                self._ack_command(command["id"], "completed", result)
                threading.Thread(
                    target=stop_local_worker_services,
                    name="StopWorkerAgent",
                    daemon=True,
                ).start()
                return
            elif kind == "get_config":
                result = self.read_worker_config()
            elif kind == "update_config":
                result = self.update_worker_config(command.get("payload", {}))
            else:
                raise ValueError(f"unsupported command type: {kind}")
            self.runtime.save_command(command["id"], "completed", result)
            if release_after_command:
                self.runtime.release_fencing(command)
            self._ack_command(command["id"], "completed", result)
        except Exception as exc:
            logger.exception("command %s failed", command.get("id"))
            if command.get('command_type') == 'start_test' and (command.get('payload', {}).get('execution_spec') or {}).get('preparations'):
                try:
                    events = self.runtime.preparation_failure_events(command)
                    if events:
                        self.client.events(command['job_id'], command['attempt_id'], events)
                except Exception:
                    logger.debug('Preparation failure telemetry could not be uploaded', exc_info=True)
            self.runtime.save_command(command["id"], "failed", error=str(exc))
            if release_after_command:
                self.runtime.release_fencing(command)
            self._ack_command(command["id"], "failed", error=str(exc))

    @_trace_worker_command
    def run_slow_command(self, command: dict):
        """后台执行设备操作、VPN 和 VNC 命令。

        fencing 已在 handle() 校验通过后才派发本线程；完成语义与
        handle() 同步路径一致：save 终态 → （device_action 释放
        fencing）→ ack 终态。任何异常都必须收敛终态，避免命令永久
        停留在 running。
        """
        release_after = command.get("command_type") == "device_action"
        device_execution = None
        try:
            kind = command["command_type"]
            if kind == "device_action":
                payload = command.get("payload", {})
                tokens = payload.get("lease_tokens") or []
                primary_token = tokens[0] if tokens and isinstance(tokens[0], dict) else {}
                # The device claim's generation is the only generation this
                # command holds; the task identity is recorded without one
                # rather than duplicating the claim's as its own authority.
                device_execution = begin_remote_execution(
                    "aoa_remote" if str(payload.get("action") or "") == "aoa_sequence"
                    else f"device_action:{payload.get('action') or 'unknown'}",
                    execution_id=str(payload.get("remote_execution_id") or ""),
                    claim_id=str(primary_token.get("lease_id") or ""),
                    claim_generation=primary_token.get("generation"),
                    task_id=str(command.get("id") or ""),
                    source_id=str(payload.get("claim_source_id") or ""),
                )
                payload = {**payload, "_validate_fencing": lambda: self.runtime.check_current_fencing(command)}
                if str(payload.get("action") or "") == "aoa_sequence":
                    # AOA 会话期抑制主机 adb daemon 的前置：本机无
                    # Tradefed 任务（含外部进程）且无 ADB Proxy 导入。
                    # 杀 adb server 换来 pyusb 独占 USB（18d1:2D0x
                    # accessory 的 adb 接口会与 daemon 抢设备，实机
                    # RK3576 复现 reset 风暴）；条件不满足时保持现状。
                    running = self.runtime.running_jobs()
                    payload["suppress_adb_daemon"] = (
                        not running
                        and not bool(discover_tradefed_processes(running))
                        and not _adb_proxy_imports_active()
                    )
                    # AOA 长旅程回放逐条上报进度（复用烧写日志的
                    # command events 通道）：浏览器拉取后可高亮执行到
                    # 哪一步。回调只入队，HTTP 上传在独立线程。
                    uploader = CommandEventUploader(
                        lambda batch: self.client.command_events(command["id"], batch))

                    event_sequence = 0

                    def _report_aoa_event(event: dict) -> None:
                        nonlocal event_sequence
                        event_sequence += 1
                        text = str(event.get("command") or "")
                        uploader.submit({
                            "sequence": event_sequence, "event_type": "progress", "source": "aoa", "level": "info",
                            "message": f"{event.get('index')}/{event.get('total')} {event.get('phase')} {text}"[:500],
                            "payload": {**event, "command": text[:1000]},
                        })

                    def _report_aoa_progress(index: int, total: int, text: str) -> None:
                        _report_aoa_event({"phase": "completed", "index": index, "total": total, "command": text})

                    try:
                        result = execute_device_action(
                            payload.get("action", ""), payload.get("devices", []),
                            payload, progress_callback=_report_aoa_progress, progress_event_callback=_report_aoa_event)
                    finally:
                        uploader.flush()
                else:
                    result = execute_device_action(
                        payload.get("action", ""), payload.get("devices", []), payload)
            elif kind == "ensure_vnc":
                result = manage_local_vnc()
            elif kind == "restart_vnc":
                result = restart_local_vnc()
            else:
                result = self._connect_vpn_result(command)
            stop_requested = bool((command.get("payload") or {}).get("stop_requested"))
            device_execution, status, outcome = finalize_device_execution(
                device_execution,
                result=result,
                stop_requested=stop_requested,
            )
            retain_lock = outcome["retain_lock"]
            if isinstance(result, dict):
                result = {
                    **result,
                    **({"retain_device_lock": True, "reconcile_required": True} if retain_lock else {}),
                    **outcome["remote_fields"],
                }
            error_msg = str(result.get("error") or "") if (status == "failed" and isinstance(result, dict)) else ""
            self.runtime.save_command(command["id"], status, result, error=error_msg)
            if release_after and not retain_lock:
                self.runtime.release_fencing(command)
            self._ack_command(command["id"], status, result, error=error_msg)
        except Exception as exc:
            logger.exception("slow command %s failed", command.get("id"))
            stop_requested = bool((command.get("payload") or {}).get("stop_requested"))
            device_execution, status, outcome = finalize_device_execution(
                device_execution,
                exc=exc,
                stop_requested=stop_requested,
            )
            cleanup_errors = outcome["cleanup_errors"]
            retain_lock = outcome["retain_lock"]
            remote_fields = outcome["remote_fields"]
            base_result = (
                {**getattr(exc, "aoa_result", {}), "success": False,
                 # 与集群执行路径一致：仅退出未确认或清理失败才需要人工对账。
                 "reconcile_required": bool(cleanup_errors) or retain_lock,
                 "cleanup_errors": cleanup_errors}
                if (command.get("payload") or {}).get("action") == "aoa_sequence"
                else {}
            )
            result = {
                **base_result,
                **({"retain_device_lock": retain_lock} if retain_lock else {}),
                **remote_fields,
            }
            self.runtime.save_command(command["id"], status, result, error=str(exc))
            if release_after and not retain_lock:
                self.runtime.release_fencing(command)
            self._ack_command(command["id"], status, result, error=str(exc))

    @_trace_worker_command
    def run_adb_proxy_command(self, command: dict):
        """后台执行 adb_proxy 命令（target_connect 最长 120s）。

        完成语义与 handle() 历史同步路径一致：执行动作 →（target 侧变更
        先发心跳公布 adb-hub 库存）→ save 终态 → ack 终态。
        """
        try:
            payload = command.get("payload", {})
            action = str(payload.get("action") or "")
            pair_code = ""
            if action == "source_start":
                pair_code = pair_code_from_grant(
                    self.config.token,
                    str(payload.get("access_token") or ""),
                )
            elif action == "target_connect":
                pair_code = self.client.adb_proxy_pair_code(
                    str(payload.get("source_worker_id") or ""),
                    str(payload.get("access_token") or ""),
                )
            result = execute_adb_proxy_action(
                action,
                payload,
                pair_code=pair_code,
            )
            if action in {"target_connect", "target_disconnect"}:
                try:
                    # Publish the changed adb-hub inventory before the
                    # command ACK, so the Controller/UI can refresh at once.
                    self.heartbeat()
                except Exception:
                    logger.warning(
                        "failed to publish ADB Proxy inventory immediately",
                        exc_info=True,
                    )
            self.runtime.save_command(command["id"], "completed", result)
            self._ack_command(command["id"], "completed", result)
        except Exception as exc:
            logger.exception("adb_proxy command %s failed", command.get("id"))
            self.runtime.save_command(command["id"], "failed", error=str(exc))
            self._ack_command(command["id"], "failed", error=str(exc))

    @staticmethod
    def _connect_vpn_result(command: dict) -> dict:
        # 在本机 NetworkManager 上激活指定 VPN 连接（凭据由
        # NetworkManager 保存，无需回传密码）。
        vpn_name = str((command.get("payload") or {}).get("vpn_name") or "").strip()
        if not vpn_name:
            raise ValueError("vpn_name is required")
        try:
            proc = run_checked_command(['nmcli', 'connection', 'up', vpn_name], timeout=60)
            if proc.code != 0:
                raise RuntimeError(
                    (proc.stderr or proc.stdout or "nmcli connect failed").strip()
                )
            return {"connected": True, "vpn_connection_name": vpn_name}
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"nmcli connect timed out: {vpn_name}") from exc
        except OSError as exc:
            raise RuntimeError("nmcli connect failed") from exc

    # ---- 可配置参数读写（通过 Controller 远程下发） ----

    def _config_path(self) -> Path:
        return worker_config_path()

    def read_worker_config(self) -> dict:
        """Return the configurable fields exposed to the cluster UI."""
        return read_runtime_config(self._config_path())

    def update_worker_config(self, updates: dict) -> dict:
        """Persist and apply whitelisted fields without restarting the Agent."""
        changed = update_runtime_config(updates, self._config_path())
        if "max_jobs" in changed:
            self.config.max_jobs = changed["max_jobs"]
        if changed:
            logger.info("worker config updated and applied: %s", changed)
        return {"updated": changed, "applied": bool(changed), "restarted": False}

    def monitor_job(self, command_id: str, worker_job_id: str):
        row = None
        result = None
        try:
            # Resolve controller identifiers from the durable jobs table.
            with self.runtime.connect() as conn:
                row = conn.execute(
                    """SELECT job_id,attempt_id,work_dir,trace_id,operation_id,devices_json
                       FROM jobs WHERE worker_job_id=?""",
                                   (worker_job_id,)).fetchone()
            if row:
                sequence = 0
                # 任务开始时上报设备指纹（"测的包 ≠ 刷的包"一眼识别），
                # 每条指纹占用一个 sequence，日志从其后继续编号。
                sequence += self._report_device_fingerprints(row)
                offsets = {"stdout.log": 0, "stderr.log": 0}
                # 上传失败时指数退避（0.5s→8s 封顶），避免 Controller
                # 不可达期间每 0.5s 一条 warning 刷屏。
                log_backoff = 0.5
                while self.runtime.process_poll(worker_job_id) is None:
                    try:
                        sequence = self._flush_log_events(row, offsets, sequence)
                        log_backoff = 0.5
                    except Exception:
                        if log_backoff <= 0.5:
                            logger.warning(
                                "log upload temporarily unavailable for %s",
                                worker_job_id)
                        else:
                            logger.debug(
                                "log upload retry in %.1fs for %s",
                                log_backoff, worker_job_id)
                        time.sleep(log_backoff)
                        log_backoff = min(log_backoff * 4, 8.0)
                        continue
                    time.sleep(0.5)
                sequence = self._drain_log_events(row, offsets, sequence)
            result = self.runtime.wait_process(worker_job_id)
            status = result["status"]
            error = "" if status in {"completed", "cancelled"} else f"process exited with {result['exit_code']}"
            if row:
                work_dir = Path(row["work_dir"])
                # 识别 tradefed "No matched tradefed modules"，把
                # "process exited with N" 的误导性错误替换为结构化根因。
                stdout_log = work_dir / "stdout.log"
                if status == "failed" and stdout_log.is_file():
                    try:
                        tail = stdout_log.read_text(
                            encoding="utf-8", errors="replace")[-256 * 1024:]
                    except OSError:
                        tail = ""
                    from .module_validation import detect_no_matched_modules

                    no_match_error = detect_no_matched_modules(tail)
                    if no_match_error:
                        error = no_match_error
                        result = {**result, "error": no_match_error}
                for log_name in ("stdout.log", "stderr.log"):
                    log_path = work_dir / log_name
                    if log_path.exists():
                        self._retry(lambda path=log_path: self.client.upload_artifact(
                            row["job_id"], row["attempt_id"], path, "log"))
                self._upload_tradefed_results(row, work_dir)
                # 失败任务自动采集设备现场证据（logcat + 快照），
                # 尽力而为，采集/上传失败不影响结果上报。
                if status == "failed":
                    try:
                        from .failure_evidence import collect_failure_evidence

                        serials = self._job_device_serials(row)
                        collect_failure_evidence(
                            row["job_id"], row["attempt_id"], serials, work_dir,
                            self.client.upload_artifact, self._retry,
                        )
                    except Exception:
                        logger.exception("failure evidence collection error")
            self.runtime.save_command(command_id, status, result, error)
            self._ack_command(command_id, status, result, error)
        except Exception as exc:
            logger.exception("job monitor failed for %s", worker_job_id)
            if result is None:
                result = {"remote_exit_confirmed": False}
            status = result.get("status", "failed")
            self.runtime.save_command(command_id, status, result, error=str(exc))
            self._ack_command(command_id, status, result, error=str(exc))
        finally:
            if row and result is not None and not device_result_unconfirmed(result):
                self.runtime.release_attempt_fencing(str(row["attempt_id"] or ""))

    @_trace_worker_command
    def run_suite_action(self, command: dict):
        try:
            def report_progress(progress: dict):
                self.runtime.save_command(command["id"], "running", progress)
                try:
                    self._ack_command(command["id"], "running", progress)
                except Exception:
                    logger.debug("suite progress update failed", exc_info=True)

            result = execute_suite_action(self.config, command.get("payload", {}), report_progress)
            self.runtime.save_command(command["id"], "completed", result)
            self._ack_command(command["id"], "completed", result)
            self.suites = scan_suites(self.config)
            self.last_suite_scan = time.monotonic()
        except Exception as exc:
            logger.exception("suite action %s failed", command.get("id"))
            error = str(exc)
            self.runtime.save_command(command["id"], "failed", error=error)
            self._ack_command(command["id"], "failed", error=error)

    @_trace_worker_command
    def run_usbip_action(self, command: dict):
        try:
            payload = command.get("payload", {})
            kind = command.get("command_type", "")
            with self.usbip_operation_lock:
                requested_generation = int(payload.get("generation") or 0)
                source_value = str(payload.get("source_host") or "")
                selected_busids = {str(item) for item in payload.get("busids") or []}
                newer = [
                    item for item in self.runtime.usbip_assignments()
                    if str(item.get("source_host") or "") == source_value
                    and str(item.get("busid") or "") in selected_busids
                    and int(item.get("generation") or 0) > requested_generation
                ]
                if newer:
                    raise TransportOperationError(
                        "TRANSPORT_STALE_GENERATION",
                        "已拒绝过期的USB/IP操作结果",
                        details={"generation": requested_generation},
                    )
                execute_args = [
                    "attach" if kind == "usbip_attach" else "detach",
                    str(payload.get("source_host") or ""),
                    list(payload.get("busids") or []),
                    str(payload.get("adb_server_socket") or "") or None,
                ]
                generation = int(payload.get("generation") or 0)
                result = (
                    execute_usbip_action(*execute_args, generation)
                    if generation
                    else execute_usbip_action(*execute_args)
                )
                source_host = str(payload.get("source_host") or "")
                busids = list(payload.get("busids") or [])
                if kind == "usbip_attach":
                    self.runtime.remember_usbip_assignments(
                        source_host,
                        busids,
                        str(payload.get("adb_server_socket") or ""),
                        int(payload.get("generation") or 0),
                    )
                else:
                    self.runtime.forget_usbip_assignments(source_host, busids)
                self.next_usbip_recovery_at = (
                    time.monotonic() + 60
                    if self.runtime.usbip_assignments()
                    else float("inf")
                )
            self.runtime.save_command(command["id"], "completed", result)
            self._ack_command(command["id"], "completed", result)
        except Exception as exc:
            logger.exception("USB/IP command %s failed", command.get("id"))
            error = str(exc)
            error_result = (
                exc.as_dict() if isinstance(exc, TransportOperationError) else {}
            )
            self.runtime.save_command(
                command["id"], "failed", error_result, error=error
            )
            self._ack_command(
                command["id"], "failed", error_result, error=error
            )
        finally:
            self.runtime.release_fencing(command)

    def _start_usbip_recovery_background(self):
        """在后台线程执行 USB/IP 恢复，心跳线程立即返回。"""
        if self.usbip_recovery_in_flight.is_set():
            return
        self.usbip_recovery_in_flight.set()

        def _recover():
            try:
                usbip_recovery = self.recover_usbip_assignments()
                if usbip_recovery["recovered"]:
                    logger.info(
                        "recovered USB/IP assignments: %s",
                        ", ".join(usbip_recovery["recovered"]),
                    )
                if usbip_recovery["errors"]:
                    logger.warning(
                        "USB/IP recovery pending: %s",
                        "; ".join(usbip_recovery["errors"]),
                    )
                    self.next_usbip_recovery_at = time.monotonic() + 30
                else:
                    self.next_usbip_recovery_at = (
                        time.monotonic() + 60
                        if self.runtime.usbip_assignments()
                        else float("inf")
                    )
            finally:
                self.usbip_recovery_in_flight.clear()

        threading.Thread(target=_recover, name="UsbipRecovery", daemon=True).start()

    def recover_usbip_assignments(self) -> dict[str, list[str]]:
        recovered: list[str] = []
        errors: list[str] = []
        if not self.usbip_operation_lock.acquire(blocking=False):
            return {
                "recovered": [],
                "errors": ["USB/IP operation is already in progress"],
            }
        try:
            grouped: dict[tuple[str, str, int], list[str]] = {}
            for assignment in self.runtime.usbip_assignments():
                key = (
                    str(assignment.get("source_host") or ""),
                    str(assignment.get("adb_server_socket") or ""),
                    int(assignment.get("generation") or 0),
                )
                grouped.setdefault(key, []).append(
                    str(assignment.get("busid") or "")
                )
            for (
                source_host,
                adb_server_socket,
                generation,
            ), busids in grouped.items():
                selected = [busid for busid in busids if busid]
                if not source_host or not selected:
                    continue
                try:
                    execute_args = [
                        "attach", source_host, selected, adb_server_socket or None
                    ]
                    if generation:
                        execute_usbip_action(*execute_args, generation)
                    else:
                        execute_usbip_action(*execute_args)
                    recovered.extend(
                        f"{source_host}:{busid}" for busid in selected
                    )
                except Exception as exc:
                    errors.append(
                        f"{source_host} ({', '.join(selected)}): {exc}"
                    )
        finally:
            self.usbip_operation_lock.release()
        return {"recovered": recovered, "errors": errors}

    @_trace_worker_command
    def run_suite_export(self, command: dict):
        path = None
        temporary = False
        try:
            payload = command.get("payload", {})
            path, temporary = prepare_suite_export(self.config, payload)
            self.client.upload_transfer(payload["transfer_id"], path)
            summary = {"transfer_id": payload["transfer_id"], "filename": path.name,
                       "size_bytes": path.stat().st_size}
            self.runtime.save_command(command["id"], "completed", summary)
            self._ack_command(command["id"], "completed", summary)
        except Exception as exc:
            logger.exception("suite export %s failed", command.get("id"))
            self.runtime.save_command(command["id"], "failed", error=str(exc))
            try:
                self._ack_command(command["id"], "failed", error=str(exc))
            except Exception:
                logger.exception("failed to acknowledge suite export failure")
        finally:
            if temporary and path is not None:
                path.unlink(missing_ok=True)

    @_trace_worker_command
    def run_file_transfer(self, command: dict):
        """Upload one Worker-local file to a Controller transfer (cross-Worker GSI pull)."""
        try:
            payload = command.get("payload", {})
            source_path = Path(str(payload.get("source_path") or "")).expanduser()
            transfer_id = str(payload.get("transfer_id") or "")
            if not source_path.is_file():
                raise ValueError("source file not found on Worker")
            # file_transfer 面向跨 Worker 的 GSI/固件搬运：只允许 Worker
            # 数据根与套件根下的文件外传，防止半可信 Controller 借此读走
            # Agent 凭据等任意本地文件（token 位于 ~/.local/state）。
            resolved = source_path.resolve()
            allowed_roots = [Path(self.config.data_root).expanduser().resolve()]
            allowed_roots += [
                root.expanduser().resolve() for root in self.config.suite_roots
            ]
            if not any(root == resolved or root in resolved.parents
                       for root in allowed_roots):
                raise ValueError("source path is outside Worker-allowed roots")
            max_bytes = int(env_get(
                "GMS_WORKER_FILE_TRANSFER_MAX_BYTES", str(80 * 1024 ** 3)))
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(resolved, flags)
            with os.fdopen(descriptor, "rb") as source:
                source_stat = os.fstat(source.fileno())
                if not stat.S_ISREG(source_stat.st_mode):
                    raise ValueError("source path is not a regular file")
                if source_stat.st_size > max_bytes:
                    raise ValueError("source file exceeds Worker transfer size limit")
                self.client.upload_transfer(
                    transfer_id, resolved, source=source,
                )
            summary = {"transfer_id": transfer_id, "filename": resolved.name,
                       "size_bytes": source_stat.st_size}
            self.runtime.save_command(command["id"], "completed", summary)
            self._ack_command(command["id"], "completed", summary)
        except Exception as exc:
            logger.exception("file transfer %s failed", command.get("id"))
            self.runtime.save_command(command["id"], "failed", error=str(exc))
            try:
                self._ack_command(command["id"], "failed", error=str(exc))
            except Exception:
                logger.exception("failed to acknowledge file transfer failure")

    @_trace_worker_command
    def run_report_import(self, command: dict):
        directory = None
        owns_directory = False
        try:
            payload = command.get("payload", {})
            transfer_id = str(payload.get("transfer_id") or "")
            if not re.fullmatch(r"transfer-[a-f0-9]{32}", transfer_id):
                raise ValueError("invalid report copy transfer")
            directory = self.config.data_root / "report-copies" / transfer_id
            try:
                directory.mkdir(parents=True, exist_ok=False)
            except FileExistsError as exc:
                # 同 transfer 并发重投递：目录归另一命令所有，绝不能在
                # finally 里把它删掉（会拆掉对方正在下载的 staging）。
                raise ValueError("report copy staging already owned by another command") from exc
            owns_directory = True
            archive = directory / "report.zip"
            self.client.download(
                f"/api/cluster/workers/{quote(self.config.worker_id)}/report-copies/{transfer_id}",
                archive,
                max_bytes=int(payload.get("size_bytes") or 0) + (64 * 1024 * 1024),
            )
            digest = hashlib.sha256()
            with archive.open("rb") as source:
                while block := source.read(4 * 1024 * 1024):
                    digest.update(block)
            if (
                archive.stat().st_size != int(payload.get("size_bytes") or 0)
                or digest.hexdigest() != str(payload.get("sha256") or "")
            ):
                raise ValueError("report archive checksum mismatch")
            result = import_suite_report(
                self.config,
                archive,
                str(payload.get("target_suite_path") or ""),
                str(payload.get("report_name") or ""),
            )
            self.runtime.save_command(command["id"], "completed", result)
            self._ack_command(command["id"], "completed", result)
        except Exception as exc:
            logger.exception("report import %s failed", command.get("id"))
            error = str(exc)
            self.runtime.save_command(command["id"], "failed", error=error)
            try:
                self._ack_command(command["id"], "failed", error=error)
            except Exception:
                logger.exception("failed to acknowledge report import failure")
        finally:
            if directory is not None and owns_directory:
                shutil.rmtree(directory, ignore_errors=True)

    @_trace_worker_command
    def run_device_export(self, command: dict):
        path = None
        try:
            payload = command.get("payload", {})
            path = prepare_device_export(payload)
            self.client.upload_transfer(
                payload["transfer_id"], path, filename=Path(payload["path"]).name
            )
            summary = {
                "transfer_id": payload["transfer_id"],
                "filename": Path(payload["path"]).name,
                "size_bytes": path.stat().st_size,
                "device": payload["devices"][0],
            }
            self.runtime.save_command(command["id"], "completed", summary)
            self._ack_command(command["id"], "completed", summary)
        except Exception as exc:
            logger.exception("device export %s failed", command.get("id"))
            self.runtime.save_command(command["id"], "failed", error=str(exc))
            try:
                self._ack_command(command["id"], "failed", error=str(exc))
            except Exception:
                logger.exception("failed to acknowledge device export failure")
        finally:
            self.runtime.release_fencing(command)
            if path is not None:
                path.unlink(missing_ok=True)

    @_trace_worker_command
    def run_firmware_flash(self, command: dict):
        directory = None
        owns_directory = False
        uploader = None
        try:
            from foundation.devices.firmware_flash_policy import validate_staged_firmware_options

            payload = command.get("payload", {})
            validate_staged_firmware_options(payload, gsi=command.get("command_type") == "flash_gsi")
            stage_id = str(payload.get("stage_id") or "")
            # Controller 侧 staging id 形如 fw-<32hex>（features/cluster/transfers/staging.py）。
            # Worker 侧同样强制校验：否则路径穿越可把 finally 的 rmtree
            # 变成任意目录删除。
            if not re.fullmatch(r"fw-[a-f0-9]{32}", stage_id):
                raise ValueError("invalid firmware staging id")
            directory = self.config.data_root / "firmware" / stage_id
            directory.mkdir(parents=True, exist_ok=False)
            owns_directory = True
            # 烧写过程逐行上报 command events，浏览器可实时
            # 看到镜像准备、fastbootd 切换与 fastboot/upgrade_tool 输出
            # （不再是结束后一次性 20KB）。输出回调只入队，HTTP 上传在
            # 独立 uploader 线程执行——日志上报绝不能阻塞 child process
            # stdout 消费，否则 pipe 填满会把 fastboot/upgrade_tool 卡死。
            event_sequence = [0]
            event_sequence_lock = threading.Lock()
            uploader = CommandEventUploader(
                lambda batch: self.client.command_events(command["id"], batch))

            from foundation.tradefed.common_utils import strip_ansi_codes

            def _report_flash_output(line: str, _is_stderr: bool) -> None:
                clean = strip_ansi_codes(line).strip()
                if not clean:
                    return
                with event_sequence_lock:
                    sequence = event_sequence[0]
                    event_sequence[0] += 1
                uploader.submit({
                    "sequence": sequence,
                    "event_type": "log",
                    "source": "burn",
                    "level": "info",
                    "message": clean[:2000],
                    "payload": {},
                })

            specs = list(payload.get("files") or [])
            if not specs and "filename" in payload:
                specs = [{"filename": payload["filename"],
                          "size_bytes": payload["size_bytes"], "sha256": payload["sha256"],
                          "kind": "firmware"}]
            # local_sources: 镜像已在本 Worker 磁盘上（如集群模式从 Worker 目录
            # 选择 GSI），拷贝进烧写 staging 并校验后直接使用，无需回传 Controller。
            for source in payload.get("local_sources") or []:
                kind = str(source.get("kind") or "")
                if kind not in {"system", "vendor"}:
                    raise ValueError("invalid local GSI source kind")
                source_path = str(source.get("path") or "")
                target = directory / f"{kind}.img"
                max_bytes = int(env_get(
                    "GMS_WORKER_GSI_STAGE_MAX_BYTES", str(20 * 1024 ** 3)))
                _report_flash_output(
                    f"正在准备本机镜像 ({kind}): {Path(source_path).name}...",
                    False,
                )
                staged = copy_image_into(
                    source_path,
                    target,
                    max_bytes,
                    allowed_roots=self._worker_allowed_roots(),
                )
                _report_flash_output(
                    f"本机镜像准备完成 ({kind}): {target.name} "
                    f"({int(staged['size_bytes']) / (1024 * 1024):.1f} MB)",
                    False,
                )
                specs.append({"kind": kind, "filename": target.name, "local": True, **staged})
            downloaded = {}
            for spec in specs:
                target = directory / Path(spec["filename"]).name
                if spec.get("local"):
                    downloaded[spec["kind"]] = target
                    continue
                endpoint = (f"/api/cluster/workers/{quote(self.config.worker_id)}/firmware/"
                            f"{quote(payload['stage_id'])}?{urlencode({'filename': spec['filename']})}")
                # 边下边限：声明大小 + 64MB 余量，防止超大响应填满磁盘。
                from foundation.storage.files import sha256_file

                _report_flash_output(
                    f"正在下载暂存镜像 ({spec['kind']}): {spec['filename']} "
                    f"({int(spec['size_bytes']) / (1024 * 1024):.1f} MB)...",
                    False,
                )
                streamed_digest = self.client.download(
                    endpoint, target,
                    max_bytes=int(spec["size_bytes"]) + (64 * 1024 * 1024),
                )
                actual_digest = (
                    streamed_digest
                    if isinstance(streamed_digest, str) and re.fullmatch(r"[a-f0-9]{64}", streamed_digest)
                    else sha256_file(target)
                )
                if target.stat().st_size != int(spec["size_bytes"]) or actual_digest != spec["sha256"]:
                    raise ValueError("staged image checksum mismatch")
                if payload.get("aoa_firmware_sha256"):
                    from foundation.aoa.recovery_policy import require_firmware_digest

                    require_firmware_digest({"sha256": payload["aoa_firmware_sha256"]}, actual_digest)
                _report_flash_output(
                    f"暂存镜像校验完成 ({spec['kind']}): {spec['filename']}",
                    False,
                )
                downloaded[spec["kind"]] = target

            recovery = payload.get("aoa_recovery")
            manual_gsi = command["command_type"] == "flash_gsi" and bool(recovery)
            if recovery:
                from .firmware_recovery import validate_preflash

                if not payload.get("lease_tokens"):
                    raise ValueError("firmware AOA recovery requires active device fencing")
                if manual_gsi:
                    from .firmware_recovery import validate_manual_gsi_preflash

                    validate_manual_gsi_preflash(recovery, payload.get("devices", []),
                        lambda: self.runtime.check_current_fencing(command), probe_devices,
                        {spec["kind"]: spec["sha256"] for spec in specs}, payload.get("gki"), run_local_command)
                else:
                    validate_preflash(recovery, payload.get("devices", []),
                                      lambda: self.runtime.check_current_fencing(command), probe_devices,
                                      firmware_sha256=payload.get("sha256", ""))
            ats_gsi = command["command_type"] == "flash_gsi" and bool(payload.get("automation_run_id"))
            gsi_options = {}
            if ats_gsi or manual_gsi:
                if not payload.get("lease_tokens"):
                    raise ValueError("ATS GSI requires active device fencing")
                gsi_options = {
                    "usb_port_path": str(payload.get("usb_port_path") or ""),
                    "expected_sha256": {spec["kind"]: spec["sha256"] for spec in specs},
                    "validate_fencing": lambda: self.runtime.check_current_fencing(command),
                }
            result = (flash_gsi(self.config, downloaded.get("system"), downloaded.get("vendor"), payload.get("devices", []),
                                on_output=_report_flash_output, gki=payload.get("gki"), **gsi_options)
                      if command["command_type"] == "flash_gsi" else
                      flash_firmware(self.config, downloaded["firmware"], payload.get("devices", []),
                                     on_output=_report_flash_output))
            if recovery and result.get("success"):
                from .firmware_recovery import recover_after_flash

                running = self.runtime.running_jobs()

                def _suppression_gate() -> bool:
                    # 抑制武装瞬间重新检查：等待期间可能新起 Tradefed
                    # 任务或导入 ADB Proxy，此时必须放弃抑制。
                    live = self.runtime.running_jobs()
                    return (not live
                            and not bool(discover_tradefed_processes(live))
                            and not _adb_proxy_imports_active())

                # 恢复路径传门控而非静态判定：flash 后还有最长数分钟
                # boot 等待，武装瞬间必须重查并发任务。外层布尔仅作
                # 快路径预过滤（为假时门控不评估、不抑制）。
                if manual_gsi:
                    from .firmware_recovery import recover_manual_gsi

                    recover = recover_manual_gsi
                else:
                    recover = recover_after_flash
                from foundation.aoa.recovery_policy import format_aoa_recovery_log_line

                def _report_aoa_recovery_log(event: dict) -> None:
                    line = format_aoa_recovery_log_line(event)
                    if line:
                        _report_flash_output(line, False)

                result = recover(
                    result, recovery, payload.get("devices", []),
                    lambda: self.runtime.check_current_fencing(command), execute_device_action,
                    _report_aoa_recovery_log,
                    suppress_adb_daemon=(not running and not discover_tradefed_processes(running)
                                         and not _adb_proxy_imports_active()),
                    suppress_adb_daemon_gate=_suppression_gate)
            if recovery and not manual_gsi and result.get("success"):
                from .firmware_recovery import base_image_evidence

                evidence = base_image_evidence(recovery, payload, probe_devices, run_local_command)
                if evidence:
                    result["base_image_evidence"] = evidence
            if recovery:
                # 恢复收尾（restore_native_mode 重枚举 + adb 会话结束）刚落定：
                # 周期心跳（可能数分钟）内的库存快照仍停留在 accessory 窗口的
                # usb_only，完成事件触发的设备列表刷新会拉到它。立即强制上报
                # 一次终态清单，让完成刷新与下一次心跳都看到 ADB 就绪。
                try:
                    self.heartbeat()
                except Exception:
                    logger.warning("post-flash inventory heartbeat failed", exc_info=True)
            uploader.flush()  # 收尾：有界等待排空剩余事件
            status = "completed" if result.get("success") else "failed"
            error = "" if status == "completed" else result.get("error") or result.get("output", "firmware flash failed")
            self.runtime.save_command(command["id"], status, result, error)
            self._ack_command(command["id"], status, result, error)
        except Exception as exc:
            logger.exception("firmware command %s failed", command.get("id"))
            error = str(exc)
            if uploader is not None:
                # 异常路径同样有界排空已产生的过程日志：烧写中途失败的
                # 输出证据不能随 daemon uploader 线程丢弃。
                uploader.flush()
            self.runtime.save_command(command["id"], "failed", error=error)
            self._ack_command(command["id"], "failed", error=error)
        finally:
            self.runtime.release_fencing(command)
            if directory is not None and owns_directory:
                shutil.rmtree(directory, ignore_errors=True)

    _JOB_EVENT_MAX_MESSAGE_CHARS = 4096

    def _flush_log_events(self, row, offsets: dict[str, int], sequence: int) -> int:
        events = []
        new_offsets = dict(offsets)
        row_keys = set(row.keys())
        batch_bytes = max(4096, int(env_get("GMS_WORKER_LOG_BATCH_CHARS", str(256 * 1024))))
        for log_name in ("stdout.log", "stderr.log"):
            path = Path(row["work_dir"]) / log_name
            if not path.exists():
                continue
            with path.open("rb") as handle:
                handle.seek(offsets[log_name])
                # 限制长时间测试的日志转发内存占用，按行边界切分避免截断半行或多字节 UTF-8。
                raw = handle.read(batch_bytes)
                if len(raw) == batch_bytes:
                    if b"\n" in raw:
                        raw = raw[:raw.rfind(b"\n") + 1]
                    else:
                        # 避免超长无换行单行在多字节 UTF-8 字符中间被硬切产生 U+FFFD
                        tail_start = len(raw) - 1
                        min_start = max(0, len(raw) - 4)
                        while tail_start > min_start and (raw[tail_start] & 0xC0) == 0x80:
                            tail_start -= 1
                        lead = raw[tail_start]
                        if lead >= 0xC0:
                            expected = 2 if lead < 0xE0 else (3 if lead < 0xF0 else 4)
                            if len(raw) - tail_start < expected and tail_start > 0:
                                raw = raw[:tail_start]
                new_offsets[log_name] = offsets[log_name] + len(raw)
            if not raw:
                continue
            text = raw.decode("utf-8", errors="replace")
            for line in text.splitlines():
                progress = parse_progress_line(line)
                chunks = [
                    line[i:i + self._JOB_EVENT_MAX_MESSAGE_CHARS]
                    for i in range(0, len(line), self._JOB_EVENT_MAX_MESSAGE_CHARS)
                ] or [""]
                for idx, chunk in enumerate(chunks):
                    events.append({"sequence": sequence, "event_type": "log",
                                   "source": log_name.removesuffix(".log"),
                                   "level": "error" if log_name == "stderr.log" else "info",
                                   "message": chunk, "payload": {
                                       "job_id": row["job_id"],
                                       "attempt_id": row["attempt_id"],
                                       "trace_id": row["trace_id"] if "trace_id" in row_keys else "",
                                       "operation_id": (
                                           row["operation_id"]
                                           if "operation_id" in row_keys else ""
                                       ),
                                       "worker_id": self.config.worker_id,
                                   }})
                    if progress and idx == 0:
                        events[-1]['event_type'] = 'module_progress'
                        events[-1]['payload']['progress'] = progress
                    sequence += 1
        if events:
            self.client.events(row["job_id"], row["attempt_id"], events)
            offsets.update(new_offsets)
        elif new_offsets != offsets:
            offsets.update(new_offsets)
        return sequence

    def _drain_log_events(
        self, row, offsets: dict[str, int], sequence: int,
        *, max_retries: int = 10, max_batches: int = 256,
    ) -> int:
        """进程退出后循环排干 stdout/stderr 直到 EOF，避免结尾 Summary 丢尾。"""
        failures = 0
        for _ in range(max_batches):
            before = dict(offsets)
            try:
                sequence = self._flush_log_events(row, offsets, sequence)
                failures = 0
            except Exception:
                failures += 1
                if failures >= max_retries:
                    logger.warning(
                        "post-exit log drain stopped after %d failures for %s",
                        failures, row["job_id"],
                    )
                    break
                time.sleep(1)
                continue
            if offsets == before:
                break
        else:
            logger.warning(
                "post-exit log drain reached max_batches=%d for %s; trailing logs may be truncated",
                max_batches, row["job_id"],
            )
        return sequence

    @staticmethod
    def _retry(action, attempts: int = 30, delay: float = 1.0):
        last_error = None
        for attempt in range(attempts):
            try:
                return action()
            except Exception as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                time.sleep(delay)
        raise last_error or RuntimeError("operation failed")

    def _job_device_serials(self, row) -> list[str]:
        """从 jobs 表的 devices_json 解析设备序列号。"""
        try:
            keys = set(row.keys())
            raw = row["devices_json"] if "devices_json" in keys else "[]"
            devices = json.loads(raw or "[]")
        except Exception as exc:
            # 解析失败不能静默：指纹/失败取证会因此整体缺失，至少留 warning。
            logger.warning(
                "failed to parse devices_json for job %s: %s",
                row.get("job_id") if isinstance(row, dict) else row,
                exc,
            )
            devices = []
        serials = []
        for item in devices if isinstance(devices, list) else []:
            serial = str(item or "").strip()
            # 形如 "worker:serial" 的前缀去掉（与 _device_serials 约定一致）。
            if ":" in serial:
                serial = serial.split(":", 1)[1]
            if serial:
                serials.append(serial)
        return serials

    def _report_device_fingerprints(self, row) -> int:
        """任务开始时上报设备指纹事件，返回已占用的 sequence 数。

        事件表 UNIQUE(attempt_id, sequence)：多台设备若都从 0 开始会互相
        静默覆盖（INSERT OR IGNORE），还会吃掉第一条 stdout 日志，因此
        sequence 必须连续递增。
        """
        used = 0
        try:
            from .failure_evidence import collect_device_fingerprint

            for serial in self._job_device_serials(row):
                fingerprint = collect_device_fingerprint(serial)
                if not any(fingerprint.values()):
                    continue
                self._retry(lambda s=serial, f=fingerprint, seq=used: self.client.events(
                    row["job_id"], row["attempt_id"],
                    [{
                        "sequence": seq,
                        "event_type": "device_fingerprint",
                        "source": "worker",
                        "level": "info",
                        "message": f"device fingerprint for {s}",
                        "payload": {"serial": s, **f},
                    }],
                ))
                used += 1
        except Exception:
            logger.exception("device fingerprint report failed")
        return used

    _RESULT_DIR_RE = re.compile(r"RESULT DIRECTORY\s*:\s*(\S+)")
    _FINAL_LOG_RE = re.compile(r"process final logs:\s*(/\S+)")
    _RESULT_PATH_RE = re.compile(
        r"(/[^\s]+/results/\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+_\d+)?)"
    )

    def _find_tradefed_result_dir(self, stdout: str) -> Path | None:
        """Locate the Tradefed result directory from stdout.

        CTS/GTS print ``RESULT DIRECTORY:`` directly. VTS instead prints
        ``process final logs:`` pointing at a temp inv directory whose
        ``end_host_log_*.txt`` file contains the real results path.
        """
        # 1. CTS/GTS — direct RESULT DIRECTORY line
        for match in reversed(self._RESULT_DIR_RE.findall(stdout)):
            path = Path(match).expanduser().resolve()
            if path.is_dir():
                return path

        # 2. VTS — follow process final logs into the inv dir, then read the
        #    end_host_log file for the actual results/<timestamp> path.
        for match in reversed(self._FINAL_LOG_RE.findall(stdout)):
            final_path = Path(match).expanduser().resolve()
            result = self._result_dir_from_host_log(final_path)
            if result:
                return result
            inv_dir = final_path.parent if final_path.is_file() else final_path
            if inv_dir.is_dir():
                result = self._result_dir_from_inv_dir(inv_dir)
                if result:
                    return result
        return None

    def _result_dir_from_host_log(self, log_path: Path) -> Path | None:
        if not log_path.is_file():
            return None
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for match in self._RESULT_PATH_RE.finditer(text):
            candidate = Path(match.group(1)).resolve()
            if candidate.is_dir():
                return candidate
        return None

    def _result_dir_from_inv_dir(self, inv_dir: Path) -> Path | None:
        try:
            entries = list(inv_dir.iterdir())
        except OSError:
            return None
        for entry in entries:
            if entry.name.startswith("end_host_log_") and entry.suffix == ".txt":
                result = self._result_dir_from_host_log(entry)
                if result:
                    return result
        return None

    def _upload_tradefed_results(self, row, work_dir: Path) -> None:
        stdout_path = work_dir / "stdout.log"
        if not stdout_path.is_file():
            return
        with stdout_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 4 * 1024 * 1024))
            stdout = handle.read().decode("utf-8", errors="replace")
        result_dir = self._find_tradefed_result_dir(stdout)
        if result_dir is None:
            # row 可能是 sqlite3.Row（无 .get）；用下标访问并容忍缺列。
            # sqlite3.Row 的 __contains__ 匹配列值而非列名，必须用 .keys()。
            logger.info(
                "no tradefed result directory found in stdout for job %s",
                row["job_id"] if "job_id" in row.keys() else "<unknown>",  # noqa: SIM118
            )
            return
        if not any(
            root.exists() and result_dir.is_relative_to(root.resolve())
            for root in self.config.suite_roots
        ):
            logger.warning("ignored result directory outside suite roots: %s", result_dir)
            return
        # VTS does not print "RESULT DIRECTORY:" in stdout; append it so the
        # controller can resolve the report name from the uploaded stdout.log.
        if "RESULT DIRECTORY" not in stdout:
            with stdout_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\nRESULT DIRECTORY: {result_dir}\n")
            self._retry(lambda: self.client.upload_artifact(
                row["job_id"], row["attempt_id"], stdout_path, "log"))
        for name in ("test_result.xml", "test_result.html", "test_result_failures.html"):
            path = result_dir / name
            if path.is_file():
                self._retry(lambda p=path: self.client.upload_artifact(
                    row["job_id"], row["attempt_id"], p, "report"))
        archive_base = work_dir / "tradefed-results"
        archive_path = Path(shutil.make_archive(str(archive_base), "zip", result_dir))
        self._retry(lambda: self.client.upload_artifact(
            row["job_id"], row["attempt_id"], archive_path, "report-archive"))

    def _on_usb_snapshot_changed(self, _snapshot: dict[str, str], _diff: dict) -> None:
        """Wake the decoupled heartbeat thread immediately on any USB protocol change."""
        self._heartbeat_wake.set()

    def _start_usb_monitor(self) -> None:
        if self._usb_monitor is not None:
            return
        try:
            from foundation.devices.usb_monitor import USBMonitor

            monitor = USBMonitor(
                device_getter=lambda: probe_devices(
                    include_details=False,
                    check_liveness=False,
                ),
                on_snapshot_changed=self._on_usb_snapshot_changed,
                check_interval=2.0,
                use_udev=True,
                thread_name=f"WorkerUSB-{self.config.worker_id}",
            )
            monitor.start()
            self._usb_monitor = monitor
        except Exception:
            logger.warning("Worker USBMonitor startup failed; continuing with periodic heartbeat", exc_info=True)

    def _stop_usb_monitor(self) -> None:
        monitor = self._usb_monitor
        self._usb_monitor = None
        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                logger.debug("Worker USBMonitor stop raised", exc_info=True)

    def _heartbeat_loop(self) -> None:
        """Dedicated heartbeat loop decoupled from commands/poll long-poll blocking."""
        while not self._heartbeat_stop.is_set():
            if not self._registered_event.wait(timeout=1.0):
                continue
            if self._heartbeat_stop.is_set():
                return
            woken = self._heartbeat_wake.wait(timeout=self.config.heartbeat_interval)
            if self._heartbeat_stop.is_set():
                return
            if woken:
                self._heartbeat_wake.clear()
            if not self._registered_event.is_set():
                continue
            try:
                self.heartbeat()
            except Exception:
                logger.warning("background heartbeat failed; main loop will re-register", exc_info=True)
                self._registered_event.clear()
                self._heartbeat_stop.wait(timeout=2.0)

    def run(self):
        registered = False
        recovered = False
        initial_heartbeat_sent = False
        self._heartbeat_stop.clear()
        self._registered_event.clear()
        self._start_usb_monitor()
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"WorkerHeartbeat-{self.config.worker_id}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            while True:
                try:
                    # 后台心跳线程失败时会清空 _registered_event；主循环必须
                    # 同步感知该标志，避免 poll() 未报错时心跳线程永久停摆。
                    if not registered or not self._registered_event.is_set():
                        self.client.register(self.registration())
                        # 注册后的首次心跳强制重新上报设备/套件清单。
                        # 用 -inf 而不是 0：刚开机的主机 time.monotonic() 可能
                        # 小于 suite_scan_interval（如 CI 容器 ~40s < 300s），
                        # `now - 0.0 >= interval` 不成立会导致首次心跳缺失
                        # suites，Controller 短暂显示"Worker 在线但没有套件"。
                        self.last_suite_scan = float("-inf")
                        registered = True
                        initial_heartbeat_sent = False
                        logger.info("registered as %s", self.config.worker_id)
                    if not recovered:
                        recoverable_jobs = self.runtime.recoverable_jobs()
                        for item in self.runtime.fail_interrupted_commands():
                            self._ack_command(
                                item["id"], item["status"], item["result"], item["error"]
                            )
                        for job in recoverable_jobs:
                            threading.Thread(target=self.monitor_recovered_job, args=(job,),
                                             name=f"Recovered-{job['worker_job_id']}", daemon=True).start()
                        recovered = True
                    if not initial_heartbeat_sent:
                        self.heartbeat()
                        initial_heartbeat_sent = True
                        self._registered_event.set()
                    for command in self.client.poll():
                        self.handle(command)
                except KeyboardInterrupt:
                    return
                except Exception:
                    logger.exception("controller loop failed")
                    registered = False
                    initial_heartbeat_sent = False
                    self._registered_event.clear()
                    time.sleep(5)
        finally:
            self._heartbeat_stop.set()
            self._heartbeat_wake.set()
            self._stop_usb_monitor()

    def monitor_recovered_job(self, job: dict):
        with correlated_logs(str(job.get("command_id") or ""), str(job.get("trace_id") or "")):
            self._monitor_recovered_job(job)

    def _monitor_recovered_job(self, job: dict):
        row = {"job_id": job["job_id"], "attempt_id": job["attempt_id"],
               "work_dir": job["work_dir"], "trace_id": job.get("trace_id", ""),
               "operation_id": job.get("operation_id", ""),
               "devices_json": job.get("devices_json", "[]")}
        status = "failed"
        result: dict = {}
        error = "recovered job monitor crashed"
        try:
            status, result, error = self._finish_recovered_job(job, row)
        except Exception as exc:
            # 恢复路径与常规 monitor_job 一样必须收敛终态：任何异常都不
            # 能让命令停留在 running / attempt fencing 永久占用。
            logger.exception("recovered job monitor failed for %s",
                             job["worker_job_id"])
            result, error = {"remote_exit_confirmed": False}, f"recovered job monitor crashed: {exc}"
        finally:
            self.runtime.save_command(job["command_id"], status, result, error)
            self._ack_command(job["command_id"], status, result, error)
            if not device_result_unconfirmed(result):
                self.runtime.release_attempt_fencing(str(job.get("attempt_id") or ""))

    def _finish_recovered_job(self, job: dict, row: dict) -> tuple[str, dict, str]:
        offsets = {"stdout.log": 0, "stderr.log": 0}
        # 恢复重放与 monitor_job 一样先占用设备指纹 sequence 槽位：
        # 事件表 UNIQUE(attempt_id, sequence) + INSERT OR IGNORE，若从 0
        # 重放，任务开头的日志会被重启前已存在的指纹事件静默吞掉。
        sequence = self._report_device_fingerprints(row)
        # 与 monitor_job 相同的指数退避，Controller 不可达时不刷屏。
        log_backoff = 0.5
        while self.runtime.pid_alive(int(job["pid"])):
            try:
                sequence = self._flush_log_events(row, offsets, sequence)
                log_backoff = 0.5
            except Exception:
                if log_backoff <= 0.5:
                    logger.warning(
                        "recovered log upload unavailable for %s",
                        job["worker_job_id"])
                time.sleep(log_backoff)
                log_backoff = min(log_backoff * 4, 8.0)
                continue
            time.sleep(0.5)
        for _ in range(10):
            if (Path(job["work_dir"]) / "exit_code").exists():
                break
            time.sleep(0.2)
        sequence = self._drain_log_events(row, offsets, sequence)
        result = self.runtime.finish_recovered_job(job["worker_job_id"])
        status = result["status"]
        error = result["error"]
        work_dir = Path(job["work_dir"])
        try:
            for log_name in ("stdout.log", "stderr.log"):
                path = work_dir / log_name
                if path.exists():
                    self._retry(lambda p=path: self.client.upload_artifact(
                        job["job_id"], job["attempt_id"], p, "log"))
            self._upload_tradefed_results(row, work_dir)
        except Exception:
            logger.exception("recovered job artifact delivery failed for %s", job["worker_job_id"])
            error = error or "recovered job artifact delivery failed"
        return status, result, error


def main():
    """Backward-compatible shim; deployment should use ``worker.entrypoint``."""
    from .entrypoint import main as entrypoint_main
    entrypoint_main()


if __name__ == "__main__":
    main()
