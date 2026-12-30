from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from bootstrap.dependencies import AppServices
from features.cluster import get_cluster_service, start_local_bridge, stop_local_bridge
from features.devices.manager import device_manager
from features.devices.monitor import (
    init_usb_monitor,
    invalidate_device_cache,
    start_usb_monitor,
    stop_usb_monitor,
)
from features.devices.reconnect import (
    filter_suppressed_usbip_devices,
    reconcile_observed_usbip_devices,
    schedule_usbip_reconnect_for_missing_devices,
    schedule_usbip_reconnect_for_removed_devices,
    stop_usbip_reconnect_tasks,
)
from features.devices.serial.service import serial_console_service
from features.redmine.scheduler import (
    start_redmine_agent_scheduler,
    stop_redmine_agent_scheduler,
)
from features.system.notifications import bind_event_bus_loop, unbind_event_bus_loop
from features.system.state import global_state
from foundation.config import CLEANUP_INTERVAL_SECONDS
from foundation.devices.locks import device_lock_manager
from foundation.diagnosis import DiagnosisRepository, bind_diagnosis_repository
from foundation.net.remote_execution import (
    bind_remote_claim_verifier,
    bind_remote_execution_journal,
    default_remote_execution_journal,
    reconcile_persisted_remote_executions,
)
from foundation.observability.timestamps import utc_iso
from foundation.proc.loop_watchdog import start_loop_watchdog, stop_loop_watchdog
from foundation.proc.sync import controller_process_lock
from foundation.task_runtime.background_supervisor import (
    BackgroundSupervisor,
    startup_reconciler_registry,
)
from foundation.task_runtime.mirror import flush_registered_task_outboxes
from foundation.task_runtime.tasks import run_owned_thread, run_periodic
from foundation.transfer.staging_registry import staging_namespace_registry


logger = logging.getLogger(__name__)


def initialize_runtime_data(services: AppServices) -> None:
    data_root = services.settings.data_root
    data_root.mkdir(parents=True, exist_ok=True)

    # SQLite 不创建父目录，启动时统一补齐运行目录。
    for sub in (
        'apk_uploads', 'automation', 'build', 'cluster', 'cluster/artifacts',
        'cluster/artifact-uploads', 'cluster/transfers',
        'config_explorer_cache', 'devices_console', 'gerrit', 'gerrit/by_user', 'knowledge',
        'knowledge/attachments', 'notes', 'notes/uploads', 'notifications',
        'redmine', 'redmine/attachments', 'redmine/by_user', 'redmine/docs',
        'reports', 'secrets', 'test_execution', 'transfers', 'uploads', 'uploads/gms_uploads',
        'user_prefs',
    ):
        (data_root / sub).mkdir(parents=True, exist_ok=True)

    # Redmine 仓库按用户隔离在 data/redmine/by_user/<owner>/ 下按需建库。
    (data_root / 'redmine/by_user').mkdir(parents=True, exist_ok=True)

    from features.automation import get_automation_service
    from features.gms import initialize_gms_update
    from features.reports import test_report_db
    from foundation.config import settings as runtime_settings

    # 当 data_root 与运行期默认路径一致时，直接复用各域权威单例完成建表，
    # 避免抛弃型实例化导致配置/租约参数双路径漂移；仅在测试传入隔离
    # tmp_path 时按指定路径独立初始化。
    if data_root.resolve() == runtime_settings.data_root.resolve():
        _ = get_automation_service().store
        _ = get_cluster_service().repository
        _ = test_report_db
    else:
        from features.automation.repository import AutomationStore
        from features.cluster import ClusterConfig
        from features.cluster.repository import ClusterRepository
        from features.reports.repository import TestReportDB

        AutomationStore(data_root / 'automation/automation.sqlite3')
        cluster_config = ClusterConfig.load()
        ClusterRepository(
            data_root / 'cluster/cluster.sqlite3',
            claim_lease_ttl_seconds=cluster_config.lease_ttl_seconds,
        )
        TestReportDB(str(data_root / 'reports/reports.sqlite3'))

    initialize_gms_update(data_root / 'gms_update.sqlite3')


def _sweep_transfer_store(
    *,
    dry_run: bool = False,
    max_age: int = 24 * 60 * 60,
) -> dict[str, int]:
    """Single transfer-store reclamation entry point shared by ops & periodic sweeps."""
    from foundation.transfer import get_active_transfer_store

    store = get_active_transfer_store()
    if hasattr(store, "sweep_stale_detailed"):
        stats = store.sweep_stale_detailed(max_age, dry_run=dry_run)
        return {
            "removed_sessions": int(stats.get("removed", 0)),
            "freed_bytes": int(stats.get("freed_bytes", 0)),
        }
    if dry_run:
        return {"removed_sessions": 0, "freed_bytes": 0}
    removed = int(store.sweep_stale(max_age) or 0)
    return {"removed_sessions": removed, "freed_bytes": 0}


def register_transfer_store_janitor() -> None:
    """Wire unified transfer store reclamation into the ops sweeper (ADR 0030)."""
    from foundation.ports.ops import configure_upload_staging_janitor

    configure_upload_staging_janitor(_sweep_transfer_store)


def _register_default_staging_namespaces() -> None:
    """Register managed upload/staging namespaces for unified startup & periodic reconciliation."""
    staging_namespace_registry.clear()

    def _reconcile_apk_uploads():
        from features.apk import runtime as apk_runtime

        store = apk_runtime.apk_task_store
        return store.reconcile_orphan_uploads() if store is not None else None

    def _reconcile_knowledge_uploads():
        from features.knowledge.api import purge_staged_uploads

        return purge_staged_uploads()

    def _reconcile_build_log_archives():
        from features.build import get_build_service

        report = get_build_service().sweep_log_archive_storage()
        if report["removed_parts"] or report["orphan_attempts"]:
            logger.info("Build archive storage reconciliation: %s", report)
        return report

    staging_namespace_registry.register(
        "apk_uploads",
        relative_dir="apk_uploads",
        reconciler=_reconcile_apk_uploads,
        run_on_startup=True,
        run_periodically=True,
    )
    staging_namespace_registry.register(
        "knowledge_uploads",
        relative_dir="knowledge/attachments",
        reconciler=_reconcile_knowledge_uploads,
        run_on_startup=True,
        run_periodically=True,
    )
    def _reconcile_transfers():
        return _sweep_transfer_store()

    def _reconcile_cluster_artifact_uploads():
        from features.cluster.artifacts_api import purge_orphan_artifact_uploads

        return purge_orphan_artifact_uploads()

    staging_namespace_registry.register(
        "build_log_archives",
        relative_dir="build",
        reconciler=_reconcile_build_log_archives,
        run_on_startup=False,
        run_periodically=True,
    )
    staging_namespace_registry.register(
        "transfers",
        relative_dir="transfers",
        reconciler=_reconcile_transfers,
        run_on_startup=False,
        run_periodically=True,
    )
    staging_namespace_registry.register(
        "cluster_artifact_uploads",
        relative_dir="cluster/artifact-uploads",
        reconciler=_reconcile_cluster_artifact_uploads,
        run_on_startup=False,
        run_periodically=True,
    )


def _register_default_startup_reconcilers(diagnosis_repository: DiagnosisRepository) -> None:
    """Register domain startup interrupted-task reconcilers under one uniform loop."""
    startup_reconciler_registry.clear()

    def _reconcile_cluster_local_actions():
        return get_cluster_service().repository.fail_stale_local_device_actions(max_age_seconds=0)

    def _reconcile_redmine_evidence():
        from features.redmine.evidence.fetch import reconcile_interrupted_fetches

        return reconcile_interrupted_fetches()

    def _reconcile_knowledge_registry():
        from features.knowledge.api import reconcile_registry_tasks

        return reconcile_registry_tasks()

    def _recover_apk_tasks():
        from features.apk.service import recover_apk_analysis_tasks

        return recover_apk_analysis_tasks()

    def _recover_suite_tasks():
        from features.test_execution.transfers_api import recover_suite_tasks

        return recover_suite_tasks()

    startup_reconciler_registry.register("cluster_local_device_actions", _reconcile_cluster_local_actions)
    startup_reconciler_registry.register("diagnosis_runs", diagnosis_repository.reconcile_interrupted)
    startup_reconciler_registry.register("redmine_evidence_fetches", _reconcile_redmine_evidence)
    startup_reconciler_registry.register("knowledge_registry_tasks", _reconcile_knowledge_registry)
    startup_reconciler_registry.register("apk_analysis_tasks", _recover_apk_tasks)
    startup_reconciler_registry.register("suite_transfer_tasks", _recover_suite_tasks)


async def _periodic_cleanup() -> None:
    def cleanup() -> None:
        global_state.cleanup_old_user_states()
        from features.system.host.ssh import ssh_manager

        ssh_manager.pool.prune()
        # 无 job 命令（device_action/flash）的实时日志事件只在
        # delete_job 清理，终态后仍会无限累积；按保留期定期裁剪。
        try:
            from features.cluster import get_cluster_service

            get_cluster_service().repository.prune_terminal_command_events()
        except Exception:
            logger.debug('command event prune skipped', exc_info=True)
        # 统一对账所有已注册的上传/暂存命名空间（APK / Knowledge / Build 日志归档等）
        staging_namespace_registry.reconcile_all(phase="periodic")

    async def tick() -> None:
        await run_owned_thread(cleanup)

    # Startup runs its own reconciliation; the periodic pass waits one interval first.
    await run_periodic(tick, interval=CLEANUP_INTERVAL_SECONDS, initial_delay=CLEANUP_INTERVAL_SECONDS,
                       error_delay=300, logger=logger, name='Periodic cleanup')


_knowledge_sync_cursor = 0


def _parse_knowledge_batch_size() -> int:
    from foundation.config.runtime_env import env_get

    raw = str(env_get("GMS_KNOWLEDGE_SYNC_BATCH_SIZE", "20") or "20").strip()
    try:
        value = int(raw)
    except ValueError:
        return 20
    return max(1, value)


def _sync_knowledge_sources() -> None:
    global _knowledge_sync_cursor
    from features.auth import auth_service
    from features.knowledge import sync_due_web_sources
    from features.redmine import redmine_index_jobs

    try:
        all_owners = sorted(
            str(row["id"]) for row in auth_service.list_users() if not row["disabled"]
        )
    except Exception:
        logger.exception('Knowledge index owner discovery failed')
        all_owners = []
    batch_size = _parse_knowledge_batch_size()
    if len(all_owners) > batch_size:
        start = _knowledge_sync_cursor % len(all_owners)
        owners = {
            all_owners[(start + idx) % len(all_owners)]
            for idx in range(batch_size)
        }
        _knowledge_sync_cursor = (start + batch_size) % len(all_owners)
    else:
        owners = set(all_owners)
        _knowledge_sync_cursor = 0
    sync_due_web_sources(owners=owners, owner_index_jobs=redmine_index_jobs)


async def _periodic_knowledge_sync() -> None:
    async def tick() -> None:
        await run_owned_thread(_sync_knowledge_sources)

    await run_periodic(tick, interval=300, initial_delay=15, logger=logger,
                       name='Periodic knowledge synchronization')


def _replay_task_outboxes(data_root: Path) -> None:
    """Retry committed task states even when no new business write occurs."""
    flush_registered_task_outboxes(data_root)


async def _periodic_task_recovery(repository: DiagnosisRepository, data_root: Path) -> None:
    async def tick() -> None:
        expired = await run_owned_thread(repository.recover_expired)
        if expired:
            logger.info('Diagnosis lease reconciliation closed %s expired run(s)', expired)
        await run_owned_thread(_replay_task_outboxes, data_root)

    await run_periodic(tick, interval=30, initial_delay=30, logger=logger, name='Task lease and outbox reconciliation')


async def _periodic_build_evidence() -> None:
    """Kick background artifact digest sealing for completed remote builds.

    Each pass only starts a daemon worker when one is idle; the worker streams
    artifact bytes over SSH and records the outcome durably, so the periodic
    tick never waits on that I/O.
    """
    from features.build import get_build_service

    async def tick() -> None:
        await run_owned_thread(get_build_service().start_build_evidence_sealing)

    await run_periodic(tick, interval=15, error_delay=30, logger=logger,
                       name="Build evidence reconciliation")


async def _periodic_build_log_archives() -> None:
    """Controller-owned archive reconciliation, independent of ATS enablement."""
    from features.build import get_build_service

    async def tick() -> None:
        await run_owned_thread(get_build_service().reconcile_log_archives)

    await run_periodic(tick, interval=15, error_delay=30, logger=logger,
                       name="Build log archive reconciliation")


def _mask_usb_serial(serial: str) -> str:
    value = str(serial or "").strip()
    if not value:
        return ""
    if len(value) <= 6:
        return f"{value[:min(2, len(value) - 1)]}****"
    prefix_length = min(9, len(value) - 4)
    return f"{value[:prefix_length]}****{value[-2:]}"


def _scoped_usb_event_for_owner(event: dict, owner_id: str, lock_owners: dict[str, str]) -> dict:
    if not lock_owners or event.get("type") != "devices_changed":
        return event

    def _mask_key(serial: str) -> str:
        holder = lock_owners.get(str(serial))
        return _mask_usb_serial(serial) if holder and holder != owner_id else serial

    def _transform(items):
        return [_mask_key(serial) for serial in (items or ())]

    scoped = {
        **event,
        "devices": _transform(event.get("devices")),
        "connected": _transform(event.get("connected")),
        "disconnected": _transform(event.get("disconnected")),
    }
    if isinstance(event.get("device_states"), dict):
        scoped["device_states"] = {
            _mask_key(k): v for k, v in event["device_states"].items()
        }
    if isinstance(event.get("state_changed"), dict):
        scoped["state_changed"] = {
            _mask_key(k): v for k, v in event["state_changed"].items()
        }
    return scoped


async def _dispatch_usb_events(app) -> None:
    from foundation.devices.locks import device_lock_manager
    from foundation.net.websocket_registry import notification_owners, send_to_owner

    while True:
        try:
            event = await app.state.usb_event_queue.get()
            owners = notification_owners(global_state)
            if not owners:
                continue
            lock_owners: dict[str, str] = {}
            if event.get("type") == "devices_changed":
                all_serials = {
                    str(s)
                    for key in ("devices", "connected", "disconnected")
                    for s in (event.get(key) or ())
                    if s
                }
                for key in ("device_states", "state_changed"):
                    mapping = event.get(key)
                    if isinstance(mapping, dict):
                        all_serials.update(str(s) for s in mapping if s)
                for serial in all_serials:
                    claim = device_lock_manager.get_lock_status(serial)
                    if claim and claim.get("client_id"):
                        lock_owners[serial] = str(claim["client_id"])
            await asyncio.gather(
                *(
                    send_to_owner(
                        global_state,
                        owner,
                        _scoped_usb_event_for_owner(event, owner, lock_owners),
                    )
                    for owner in owners
                    if owner
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('USB event dispatcher failed')
            await asyncio.sleep(1)


def _start_local_vnc():
    """Start local x11vnc + websockify so the noVNC viewer is ready on boot."""

    def _start():
        try:
            from features.system.host.vnc import vnc_manager

            result = vnc_manager.ensure_local_vnc()
            if result.get("success"):
                logger.info("[VNC] Auto-started local VNC on boot")
            else:
                logger.warning("[VNC] Local VNC auto-start skipped: %s",
                               result.get("error", "unknown"))
        except Exception:
            logger.exception("[VNC] Local VNC auto-start failed")

    threading.Thread(target=_start, name="VNC-AutoStart", daemon=True).start()


def _start_usb_monitor(app, *, supervisor: BackgroundSupervisor | None = None):
    from foundation.devices.usb_classification import normalize_protocol_state
    from foundation.devices.usb_monitor import diff_device_snapshots
    from foundation.observability.events import EVENT_WORKER_DEVICES_CHANGED, event_bus

    loop = asyncio.get_running_loop()
    app.state.usb_event_queue = asyncio.Queue(maxsize=256)
    emit_state_lock = threading.Lock()
    last_emitted_by_worker: dict[str, dict[str, str]] = {}

    def _local_worker_id() -> str:
        try:
            from foundation.ports.cluster import get_local_worker_id

            return str(get_local_worker_id() or "")
        except Exception:
            return ""

    def _invalidate_host_inventory() -> None:
        try:
            from features.devices.inventory.host import invalidate_host_inventory_cache

            invalidate_host_inventory_cache()
        except Exception:
            logger.debug('Host inventory cache invalidation skipped', exc_info=True)

    def _wake_local_bridge() -> None:
        try:
            from features.cluster.local_bridge import wake_local_bridge

            wake_local_bridge()
        except Exception:
            logger.debug('Local worker bridge wake skipped', exc_info=True)

    def enqueue_usb_event(event):
        queue_ref = app.state.usb_event_queue
        if queue_ref.full():
            try:
                queue_ref.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue_ref.put_nowait(event)

    def submit_usb_event(event):
        try:
            loop.call_soon_threadsafe(enqueue_usb_event, event)
        except RuntimeError:
            logger.debug('USB event dropped because the application loop is closed')

    def _emit_deduped_devices_changed(
        worker_id: str,
        device_states: dict[str, str],
        *,
        connected: list[str] | None = None,
        disconnected: list[str] | None = None,
        state_changed: dict[str, dict[str, str]] | None = None,
        authoritative_liveness: bool = False,
    ) -> None:
        normalized_states = {
            str(serial): normalize_protocol_state(state)
            for serial, state in (device_states or {}).items()
            if str(serial).strip()
        }
        key = str(worker_id or "")
        with emit_state_lock:
            previous = last_emitted_by_worker.get(key)
            if not authoritative_liveness and previous is not None:
                for serial, state in list(normalized_states.items()):
                    if state == 'adb' and previous.get(serial) == 'unresponsive':
                        normalized_states[serial] = 'unresponsive'
            if previous is not None and previous == normalized_states:
                return
            computed = (
                diff_device_snapshots(previous, normalized_states)
                if previous is not None
                else None
            )
            last_emitted_by_worker[key] = dict(normalized_states)

        if computed is not None:
            out_connected = computed['connected']
            out_disconnected = computed['disconnected']
            out_state_changed = computed['state_changed']
        else:
            out_connected = list(connected or ())
            out_disconnected = list(disconnected or ())
            out_state_changed = {
                str(k): {
                    'from': normalize_protocol_state(v.get('from')),
                    'to': normalize_protocol_state(v.get('to')),
                }
                for k, v in (state_changed or {}).items()
                if isinstance(v, dict)
            }
        submit_usb_event(
            {
                'type': 'devices_changed',
                'worker_id': key,
                'devices': sorted(normalized_states),
                'device_states': normalized_states,
                'connected': out_connected,
                'disconnected': out_disconnected,
                'state_changed': out_state_changed,
                'timestamp': utc_iso(timespec='auto'),
            }
        )

    def on_usb_snapshot_changed(snapshot: dict[str, str], diff: dict):
        adb_devices = [
            serial for serial, state in snapshot.items()
            if normalize_protocol_state(state) == 'adb'
        ]
        reconcile_observed_usbip_devices(adb_devices)
        visible_devices = filter_suppressed_usbip_devices(sorted(snapshot))
        visible_set = set(visible_devices)
        visible_states = {k: v for k, v in snapshot.items() if k in visible_set}
        connected = [s for s in diff.get('connected') or () if s in visible_set]
        disconnected = list(diff.get('disconnected') or ())
        state_changed = {
            k: v for k, v in (diff.get('state_changed') or {}).items() if k in visible_set
        }
        if disconnected:
            schedule_usbip_reconnect_for_removed_devices(
                disconnected,
                reason='USB monitor detected disconnect',
            )
        invalidate_device_cache(global_state)
        _invalidate_host_inventory()
        _wake_local_bridge()
        _emit_deduped_devices_changed(
            _local_worker_id(),
            visible_states,
            connected=connected,
            disconnected=disconnected,
            state_changed=state_changed,
        )

    def on_worker_devices_changed(_event_type: str, payload: dict):
        worker_id = str(payload.get('worker_id') or '')
        device_states = dict(payload.get('device_states') or {})
        connected = list(payload.get('connected') or ())
        disconnected = list(payload.get('disconnected') or ())
        state_changed = dict(payload.get('state_changed') or {})
        if worker_id and worker_id == _local_worker_id():
            visible_set = set(filter_suppressed_usbip_devices(sorted(device_states)))
            device_states = {k: v for k, v in device_states.items() if k in visible_set}
            connected = [s for s in connected if s in visible_set]
            state_changed = {k: v for k, v in state_changed.items() if k in visible_set}
            invalidate_device_cache(global_state)
        _invalidate_host_inventory()
        _emit_deduped_devices_changed(
            worker_id,
            device_states,
            connected=connected,
            disconnected=disconnected,
            state_changed=state_changed,
            authoritative_liveness=True,
        )

    unsubscribe_worker_events = event_bus.subscribe(
        EVENT_WORKER_DEVICES_CHANGED,
        on_worker_devices_changed,
    )

    def start_monitor_in_background():
        try:
            initial_snapshot = device_manager.get_protocol_snapshot()
            initial_adb = {s for s, st in initial_snapshot.items() if st == 'adb'}
            schedule_usbip_reconnect_for_missing_devices(
                initial_adb,
                reason='startup persisted USB/IP source check',
            )
        except Exception:
            logger.exception('Failed to get initial devices')

        try:
            init_usb_monitor(
                device_getter=device_manager.get_protocol_snapshot,
                on_snapshot_changed=on_usb_snapshot_changed,
                check_interval=2.0,
                use_udev=True,
            )
            start_usb_monitor()
        except Exception:
            logger.exception('Failed to start USB monitor')

    threading.Thread(
        target=start_monitor_in_background,
        name='USBMonitor-Startup',
        daemon=True,
    ).start()

    async def _dispatch_with_cleanup() -> None:
        try:
            await _dispatch_usb_events(app)
        finally:
            unsubscribe_worker_events()

    if supervisor is not None:
        return supervisor.spawn("usb_event_dispatcher", _dispatch_with_cleanup())
    return asyncio.create_task(_dispatch_with_cleanup())


def create_lifespan(services: AppServices):
    @asynccontextmanager
    async def lifespan(app):
        with controller_process_lock(services.settings.data_root):
            app.state.services = services
            initialize_runtime_data(services)
            from foundation.task_runtime.mirror import bind_task_registry
            from foundation.task_runtime.registry import default_registry_path, task_registry

            bind_task_registry(task_registry(default_registry_path(services.settings.data_root)))
            bind_remote_execution_journal(default_remote_execution_journal(services.settings.data_root))
            bind_remote_claim_verifier(device_lock_manager.registry.claim_is_active)
            try:
                open_remote = reconcile_persisted_remote_executions()
                if open_remote:
                    logger.info("Remote execution restart left %s execution(s) unconfirmed", open_remote)
            except Exception:
                logger.exception("Remote execution restart reconciliation failed")
            await run_owned_thread(_replay_task_outboxes, services.settings.data_root)
            try:
                # Recoverable kinds declare startup recovery in their own task
                # contract; bootstrap only asks the registry to close each one.
                from bootstrap.task_kinds import register_task_kinds
                from foundation.task_runtime.lifecycle import startup_recovery_kinds
                from foundation.task_runtime.mirror import bound_task_registry

                register_task_kinds()
                registry = bound_task_registry()
                if registry is not None:
                    for kind in startup_recovery_kinds():
                        closed = registry.reconcile_interrupted(kind=kind)
                        if closed:
                            logger.info("Reconciled %s interrupted %s task(s)", len(closed), kind)
            except Exception:
                logger.exception("Executor task reconciliation failed")
            # The Controller owns the runtime lock before accepting requests.
            # Unfinished diagnosis receipts belong to the previous instance.
            diagnosis_repository = DiagnosisRepository(
                services.settings.data_root / 'diagnosis' / 'runs.sqlite3'
            )
            bind_diagnosis_repository(diagnosis_repository)
            serial_console_service.configure_data_root(services.settings.data_root)
            _register_default_staging_namespaces()
            staging_namespace_registry.reconcile_all(phase="startup")
            _register_default_startup_reconcilers(diagnosis_repository)
            startup_reconciler_registry.run_all()
            cluster = get_cluster_service()
            start_local_bridge(cluster.repository, cluster.config)
            event_loop = bind_event_bus_loop()
            from features.system.host.ssh import ssh_manager

            ssh_manager.start_pool()
            bg_supervisor = BackgroundSupervisor()
            bg_supervisor.spawn("periodic_cleanup", _periodic_cleanup())
            bg_supervisor.spawn("periodic_knowledge_sync", _periodic_knowledge_sync())
            bg_supervisor.spawn("periodic_build_log_archives", _periodic_build_log_archives())
            bg_supervisor.spawn("periodic_build_evidence", _periodic_build_evidence())
            bg_supervisor.spawn(
                "periodic_task_recovery",
                _periodic_task_recovery(diagnosis_repository, services.settings.data_root),
            )
            app.state.background_supervisor = bg_supervisor
            # 事件循环卡死观测：卡死 >30s 时由 C 级定时器 dump 全部线程栈
            # （见 foundation/proc/loop_watchdog.py 的模块注释）。
            loop_watchdog_task = await start_loop_watchdog()
            redmine_task = start_redmine_agent_scheduler()
            from features.system.host.desktop import create_novnc_client_session

            novnc_session = create_novnc_client_session()
            app.state.novnc_client_session = novnc_session
            try:
                _start_local_vnc()
            except Exception:
                logger.exception('Failed to auto-start local VNC')
            try:
                from foundation.web.static_routes import apply_static_routes_async

                apply_static_routes_async()
            except Exception:
                logger.exception('Failed to apply static routes')
            try:
                usb_dispatch_task = _start_usb_monitor(app, supervisor=bg_supervisor)
            except Exception:
                logger.exception('Failed to start USB monitor')
                usb_dispatch_task = None
            app.state.usb_dispatch_task = usb_dispatch_task
            try:
                serial_console_service.start()
            except Exception:
                logger.exception('Failed to start serial console service')
            automation_task = None
            try:
                from features.assistant.convergence_inbox import record_convergence_wake
                from features.automation.convergence_wake import default_wake_dispatcher

                default_wake_dispatcher.register_internal_handler("assistant", record_convergence_wake)
            except Exception:
                logger.exception('Failed to wire convergence assistant wake bridge')
            try:
                from features.automation.worker import start_automation_worker

                automation_task = start_automation_worker()
            except Exception:
                logger.exception('Failed to start automation worker')
            radar_task = None
            try:
                from features.gms.radar import start_radar

                radar_task = start_radar()
            except Exception:
                logger.exception('Failed to start update radar')
            try:
                yield
            finally:
                async def _run_async_cleanup(step_name: str, coro) -> None:
                    try:
                        await coro
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception('Shutdown step failed: %s', step_name)

                def _run_sync_cleanup(step_name: str, fn) -> None:
                    try:
                        fn()
                    except Exception:
                        logger.exception('Shutdown step failed: %s', step_name)

                from features.gms.radar import stop_radar

                await _run_async_cleanup('stop_radar', stop_radar(radar_task))
                await _run_async_cleanup('stop_loop_watchdog', stop_loop_watchdog(loop_watchdog_task))
                _run_sync_cleanup('unbind_event_bus_loop', lambda: unbind_event_bus_loop(event_loop))

                background_tasks = list(global_state.background_tasks)
                for task in background_tasks:
                    task.cancel()
                if background_tasks:
                    await _run_async_cleanup(
                        'background_tasks',
                        asyncio.gather(*background_tasks, return_exceptions=True),
                    )
                await _run_async_cleanup('periodic_tasks', bg_supervisor.shutdown())
                if automation_task:
                    from features.automation.worker import stop_automation_worker

                    await _run_async_cleanup('stop_automation_worker', stop_automation_worker())
                try:
                    from features.automation.convergence_wake import default_wake_dispatcher

                    default_wake_dispatcher.unregister_internal_handler("assistant")
                except Exception:
                    logger.exception('Shutdown step failed: unregister convergence assistant wake')
                try:
                    from features.automation.preflight import preflight_coordinator

                    preflight_coordinator.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    logger.exception('Shutdown step failed: preflight_coordinator.shutdown')
                if redmine_task:
                    await _run_async_cleanup('stop_redmine_agent_scheduler', stop_redmine_agent_scheduler())
                _run_sync_cleanup('serial_console_service.stop', serial_console_service.stop)
                _run_sync_cleanup('stop_local_bridge', stop_local_bridge)
                _run_sync_cleanup('stop_usbip_reconnect_tasks', stop_usbip_reconnect_tasks)
                _run_sync_cleanup('stop_usb_monitor', stop_usb_monitor)
                await _run_async_cleanup('ssh_manager.pool.close', asyncio.to_thread(ssh_manager.pool.close))
                await _run_async_cleanup('novnc_session.close', novnc_session.close())
                app.state.novnc_client_session = None
                _run_sync_cleanup('bind_remote_claim_verifier', lambda: bind_remote_claim_verifier(None))
                _run_sync_cleanup('bind_remote_execution_journal', lambda: bind_remote_execution_journal(None))
                try:
                    from foundation.security.audit import security_audit_logger

                    security_audit_logger.shutdown(timeout=5.0)
                except Exception:
                    logger.exception('Shutdown step failed: security_audit_logger.shutdown')

    return lifespan
