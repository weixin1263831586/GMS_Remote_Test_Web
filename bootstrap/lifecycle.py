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
from foundation.task_runtime.mirror import flush_registered_task_outboxes
from foundation.task_runtime.tasks import run_owned_thread, run_periodic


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
        'reports', 'secrets', 'test_execution', 'uploads', 'uploads/gms_uploads',
        'user_prefs',
    ):
        (data_root / sub).mkdir(parents=True, exist_ok=True)

    # Redmine 仓库管理自身结构、文档和附件目录。
    services.redmine.repository.init_db()
    (data_root / 'redmine/attachments').mkdir(parents=True, exist_ok=True)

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
        # APK 上传孤儿目录对账：无任务行且无活跃上传会话的目录
        # 超过冷却期即清理（失败只记日志，不影响其余清理项）。
        try:
            from features.apk import runtime as apk_runtime

            store = apk_runtime.apk_task_store
            if store is not None:
                store.reconcile_orphan_uploads()
        except Exception:
            logger.debug('APK orphan upload reconcile skipped', exc_info=True)
        # 知识导入暂存文件对账：进程在请求清理前退出留下的遗留文件
        # 超过冷却期即删除（失败只记日志）。
        try:
            from features.knowledge.api import purge_staged_uploads

            purge_staged_uploads()
        except Exception:
            logger.debug('Knowledge staged upload purge skipped', exc_info=True)
        try:
            from features.build import get_build_service

            report = get_build_service().sweep_log_archive_storage()
            if report["removed_parts"] or report["orphan_attempts"]:
                logger.info("Build archive storage reconciliation: %s", report)
        except Exception:
            logger.exception("Build archive storage reconciliation failed")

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

    def _transform(items):
        return [
            _mask_usb_serial(serial)
            if (holder := lock_owners.get(str(serial))) and holder != owner_id
            else serial
            for serial in (items or ())
        ]

    return {
        **event,
        "devices": _transform(event.get("devices")),
        "connected": _transform(event.get("connected")),
        "disconnected": _transform(event.get("disconnected")),
    }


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


def _start_usb_monitor(app):
    loop = asyncio.get_running_loop()
    app.state.usb_event_queue = asyncio.Queue(maxsize=256)
    state = {'previous_devices': set()}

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

    def on_usb_devices_changed(devices):
        reconcile_observed_usbip_devices(devices)
        visible_devices = filter_suppressed_usbip_devices(devices)
        current_devices = set(visible_devices)
        connected = list(current_devices - state['previous_devices'])
        disconnected = list(state['previous_devices'] - current_devices)
        state['previous_devices'] = current_devices
        if disconnected:
            schedule_usbip_reconnect_for_removed_devices(
                disconnected,
                reason='USB monitor detected disconnect',
            )
        invalidate_device_cache(global_state)
        submit_usb_event(
            {
                'type': 'devices_changed',
                'devices': visible_devices,
                'connected': connected,
                'disconnected': disconnected,
                'timestamp': utc_iso(timespec='auto'),
            }
        )

    def start_monitor_in_background():
        try:
            previous_devices = set(device_manager.get_connected_devices())
            state['previous_devices'] = previous_devices
            schedule_usbip_reconnect_for_missing_devices(
                previous_devices,
                reason='startup persisted USB/IP source check',
            )
        except Exception:
            logger.exception('Failed to get initial devices')

        try:
            init_usb_monitor(
                device_getter=device_manager.get_connected_devices,
                on_devices_changed=on_usb_devices_changed,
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
    return asyncio.create_task(_dispatch_usb_events(app))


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
            try:
                # 本地 device_action 跑在 Controller 进程线程内：启动时仍未
                # 收敛的行必然属于上一个进程，立即置 failed 并释放其设备
                # claim，而不是让设备锁等到完整 AOA 预算 + 120 秒才回收。
                orphaned = get_cluster_service().repository.fail_stale_local_device_actions(
                    max_age_seconds=0
                )
                if orphaned:
                    logger.info(
                        "Reconciled %s interrupted local device action(s) from the previous process",
                        len(orphaned),
                    )
            except Exception:
                logger.exception("Local device action startup reconciliation failed")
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
            interrupted = diagnosis_repository.reconcile_interrupted()
            if interrupted:
                logger.info('Diagnosis startup reconciliation closed %s interrupted run(s)', interrupted)
            # 证据抓取中断对账：重启后无执行者的 queued/fetching/
            # downloading 快照推进到 interrupted 终态，避免 wait_for_snapshot
            # 与状态轮询永久等待；失败绝不阻断启动。
            try:
                from features.redmine.evidence.fetch import reconcile_interrupted_fetches

                reconciled = reconcile_interrupted_fetches()
                if reconciled:
                    logger.info(
                        "Evidence startup reconciliation marked %s snapshot(s) interrupted",
                        len(reconciled),
                    )
            except Exception:
                logger.exception("Evidence startup reconciliation failed")
            serial_console_service.configure_data_root(services.settings.data_root)
            # APK 上传孤儿目录对账（与每小时周期清理同一套安全规则）：
            # 上传中断留下的无任务行目录在启动时即回收，冷却期内的跳过。
            try:
                from features.apk import runtime as apk_runtime

                store = apk_runtime.apk_task_store
                if store is not None:
                    store.reconcile_orphan_uploads()
            except Exception:
                logger.debug("APK orphan upload reconcile skipped", exc_info=True)
            # 知识导入暂存文件对账（与周期清理同一套安全规则）。
            try:
                from features.knowledge.api import purge_staged_uploads

                purge_staged_uploads()
            except Exception:
                logger.debug("Knowledge staged upload purge skipped", exc_info=True)
            # 持久任务登记对账：重启后仍非终态的任务按契约标记为
            # failed(interrupted)，不再永久停留 running。
            try:
                from features.knowledge.api import reconcile_registry_tasks

                reconciled = reconcile_registry_tasks()
                if reconciled:
                    logger.info(
                        "Task registry startup reconciliation marked %s task(s) interrupted",
                        len(reconciled),
                    )
            except Exception:
                logger.exception("Task registry startup reconciliation failed")
            cluster = get_cluster_service()
            start_local_bridge(cluster.repository, cluster.config)
            event_loop = bind_event_bus_loop()
            from features.system.host.ssh import ssh_manager

            ssh_manager.start_pool()
            cleanup_task = asyncio.create_task(_periodic_cleanup())
            knowledge_sync_task = asyncio.create_task(_periodic_knowledge_sync())
            build_log_archive_task = asyncio.create_task(_periodic_build_log_archives())
            build_evidence_task = asyncio.create_task(_periodic_build_evidence())
            task_recovery_task = asyncio.create_task(
                _periodic_task_recovery(diagnosis_repository, services.settings.data_root)
            )
            # 事件循环卡死观测：卡死 >30s 时由 C 级定时器 dump 全部线程栈
            # （见 foundation/proc/loop_watchdog.py 的模块注释）。
            loop_watchdog_task = await start_loop_watchdog()
            redmine_task = start_redmine_agent_scheduler(services.redmine)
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
                usb_dispatch_task = _start_usb_monitor(app)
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
            from features.apk.service import recover_apk_analysis_tasks

            recover_apk_analysis_tasks()
            from features.test_execution.transfers_api import recover_suite_tasks

            recover_suite_tasks()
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
                periodic_tasks = (cleanup_task, knowledge_sync_task, task_recovery_task,
                                  build_log_archive_task, build_evidence_task)
                for task in periodic_tasks:
                    task.cancel()
                await _run_async_cleanup(
                    'periodic_tasks',
                    asyncio.gather(*periodic_tasks, return_exceptions=True),
                )
                if usb_dispatch_task:
                    usb_dispatch_task.cancel()
                    await _run_async_cleanup('usb_dispatch_task', usb_dispatch_task)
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
