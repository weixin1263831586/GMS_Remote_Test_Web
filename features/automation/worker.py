"""后台 worker 驱动自动化流水线。

定期执行状态机推进和构建任务轮询，重操作通过 asyncio.to_thread
在独立线程运行避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from typing import Any

from foundation.config import config_manager
from foundation.config.runtime_env import env_get
from foundation.observability.timestamps import elapsed_seconds, utc_iso
from foundation.ports.automation import AutomationWorkerStatus
from foundation.task_runtime.tasks import run_periodic, start_background_task
from foundation.tradefed.execution_options import validate_execution_options


logger = logging.getLogger(__name__)

_task: asyncio.Task | None = None
_advancement_task: asyncio.Task | None = None
_advancement_tasks: list[asyncio.Task] = []
_advancement_stop = threading.Event()
_stale_swept: bool = False
_last_build_poll_at: float = 0.0
_last_ops_sweep_at: float = 0.0
_last_disk_hygiene_at: float = 0.0
_last_tick_at: float = 0.0
_last_tick_result: dict[str, Any] = {}


def _load_worker_config() -> dict[str, Any]:
    """从 config.json 加载 automation_worker 配置，支持环境变量覆盖。"""
    cfg = config_manager.load_config().get("automation_worker", {})
    return {
        "enabled": str(env_get("ATS_WORKER_ENABLED", str(cfg.get("enabled", True)))).lower()
        not in ("0", "false", "no", "off"),
        "interval_seconds": max(1, int(env_get("ATS_WORKER_INTERVAL", cfg.get("interval_seconds", 5)))),
        "build_poll_interval_seconds": max(1, int(
            env_get("ATS_WORKER_BUILD_POLL_INTERVAL", cfg.get("build_poll_interval_seconds", 5))
        )),
        "max_concurrency": max(1, min(8, int(
            env_get("ATS_WORKER_MAX_CONCURRENCY", cfg.get("max_concurrency", 2))
        ))),
        "executor": env_get("ATS_WORKER_EXECUTOR", cfg.get("executor", "http")),
        "stale_build_seconds": max(1, int(env_get("ATS_STALE_BUILD_SECONDS", cfg.get("stale_build_seconds", 7200)))),
        "stale_run_seconds": max(1, int(env_get("ATS_STALE_RUN_SECONDS", cfg.get("stale_run_seconds", 86400)))),
        "waiting_device_timeout_seconds": max(1, int(
            env_get("ATS_WAITING_DEVICE_TIMEOUT", cfg.get("waiting_device_timeout_seconds", 1800))
        )),
        "test_timeout_seconds": max(1, int(
            env_get("ATS_TEST_TIMEOUT", cfg.get("test_timeout_seconds", 86400))
        )),
        "report_collection_timeout_seconds": max(1, int(
            env_get(
                "ATS_REPORT_COLLECTION_TIMEOUT",
                cfg.get("report_collection_timeout_seconds", 1800),
            )
        )),
    }


def _resolve_services():
    """惰性解析模块级 service 单例。"""
    try:
        from features.automation.runtime import get_automation_service
        from features.build import get_build_service
    except Exception:  # pragma: no cover - import guard
        return None, None
    return get_automation_service(), get_build_service()


def run_options(run: dict) -> dict:
    try:
        value = json.loads(run.get('test_plan_json') or '{}')
        return validate_execution_options(value if isinstance(value, dict) else {})
    except (ValueError, TypeError):
        return validate_execution_options({})


def _list_active_runs(
    service: Any,
    *,
    statuses: tuple[str, ...] | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Prefer SQL-filtered active runs; fall back to list_runs for lightweight test fakes."""
    active_fn = getattr(service, "list_active_runs", None)
    if callable(active_fn):
        return list(active_fn(statuses=statuses, limit=limit))
    from features.automation.models import TERMINAL_STATUSES

    runs = list(service.list_runs(limit=limit))
    if statuses:
        allowed = set(statuses)
        return [run for run in runs if run.get("status") in allowed]
    return [run for run in runs if run.get("status") not in TERMINAL_STATUSES]


def enforce_extra_timeouts(service, cfg: dict) -> int:
    cancelled = 0
    for run in _list_active_runs(service, statuses=("queued", "test_running"), limit=500):
        options = run_options(run)
        reason = ''
        if run['status'] == 'queued' and options['queue_timeout_seconds']:
            ages = [elapsed_seconds(run.get(key) or '') for key in ('created_at', 'not_before')]
            age = min((value for value in ages if value is not None), default=None)
            if age is not None and age > options['queue_timeout_seconds']:
                reason = 'Run queue timeout exceeded'
        elif run['status'] == 'test_running' and options['output_idle_timeout_seconds'] and run.get('cluster_job_id'):
            from foundation.ports import cluster as cluster_port

            try:
                cluster = cluster_port.get_cluster_service()
                job = cluster_port.job_record(cluster, run['cluster_job_id'])
                if not job or job.get('current_attempt_id') != run.get('attempt_id') or job.get('owner_id') != run.get('created_by'):
                    continue
                last = cluster_port.job_last_output_at(cluster, job['id'], run['attempt_id'])
                if not last:
                    # Start measuring at test acceptance, rather than firmware/build time.
                    last = next((event['created_at'] for event in service.list_events(run['id'])
                                 if event.get('stage') == 'test_running'), '')
                age = elapsed_seconds(last)
                if age is not None and age > options['output_idle_timeout_seconds']:
                    reason = 'Test output idle timeout exceeded'
            except (RuntimeError, AttributeError):
                continue
        if reason:
            try:
                service.orchestrator(cfg['executor']).cancel_run(run['id'], reason=reason, cleanup=True)
                cancelled += 1
            except Exception:
                logger.exception("failed to cancel timed-out run %s", run.get("id"))
    return cancelled


def stale_sweep_once(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
    build_service: Any | None = None,
) -> dict[str, Any]:
    """将重启前遗留的 in-flight 构建任务和自动化 run 标记为失败/取消。"""
    auto_svc = automation_service
    build_svc = build_service
    if auto_svc is None or build_svc is None:
        auto_svc, build_svc = _resolve_services()
    if auto_svc is None or build_svc is None:
        return {"builds_marked": 0, "runs_cancelled": 0}

    from features.automation.models import TERMINAL_STATUSES
    from features.build import JOB_CANCELLED, JOB_FAILED, JOB_QUEUED, JOB_RUNNING

    threshold_build = cfg["stale_build_seconds"]
    threshold_run = cfg["stale_run_seconds"]
    builds_marked = 0
    runs_cancelled = 0

    for status, terminal in ((JOB_RUNNING, JOB_FAILED), (JOB_QUEUED, JOB_CANCELLED)):
        for job in build_svc.list_jobs(status=status, limit=500):
            age = elapsed_seconds(job.get("started_at") or job.get("created_at") or "")
            if age is None or age <= threshold_build:
                continue
            # Close the generation that was listed. A completion that lands
            # first keeps its status, and an unclaimed queue entry is cancelled.
            updated = build_svc.store.update_job(
                job["id"],
                expected_status=status,
                expected_generation=job.get("attempt_generation"),
                expected_token=str(job.get("execution_token") or ""),
                status=terminal,
                error="stale before worker start",
                finished_at=utc_iso(),
            )
            if updated and updated.get("status") == terminal:
                builds_marked += 1

    for run in _list_active_runs(auto_svc, limit=500):
        if run["status"] in TERMINAL_STATUSES:
            continue
        age = elapsed_seconds(run.get("updated_at") or run.get("created_at") or "")
        if age is not None and age > threshold_run:
            try:
                auto_svc.orchestrator(cfg["executor"]).cancel_run(
                    run["id"], reason="stale before worker start", cleanup=True
                )
                runs_cancelled += 1
            except Exception:
                logger.exception("failed to cancel stale run %s", run.get("id"))

    logger.info(
        "[AutomationWorker] stale sweep marked %d build job(s), cancelled %d run(s)",
        builds_marked,
        runs_cancelled,
    )
    return {"builds_marked": builds_marked, "runs_cancelled": runs_cancelled}


def poll_running_builds_sync(build_service: Any | None = None) -> int:
    """轮询 running 构建任务的远程 .done 文件并更新状态。"""
    build_svc = build_service or _resolve_services()[1]
    if build_svc is None:
        return 0
    # Promote queued jobs whose server now has free capacity.
    try:
        build_svc.start_queued_jobs()
    except Exception:
        logger.exception("failed to promote queued build jobs")
    polled = 0
    for job in build_svc.list_jobs(status="running", limit=100):
        try:
            build_svc.poll_job(job["id"])
            polled += 1
        except Exception:
            logger.exception("build poll failed for %s", job.get("id"))
    return polled


def _batch_stage_entry_times(
    automation_service: Any, runs: list[dict[str, Any]], stage: str
) -> dict[str, str] | None:
    """Resolve stage entry timestamps in one batch query when supported by the service."""
    batch_fn = getattr(automation_service, "first_stage_event_times", None)
    if not callable(batch_fn) or not runs:
        return None
    try:
        result = batch_fn([run["id"] for run in runs if run.get("id")], stage)
        return result if isinstance(result, dict) else None
    except Exception:
        logger.debug("failed to batch-resolve %s entry times", stage, exc_info=True)
        return None


def sweep_waiting_device_timeouts(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
) -> int:
    """Cancel ``waiting_device`` runs that have waited past the timeout."""
    auto_svc = automation_service or _resolve_services()[0]
    if auto_svc is None:
        return 0
    runs = list(auto_svc.list_runs(status="waiting_device", limit=100))
    batch_entries = _batch_stage_entry_times(auto_svc, runs, "waiting_device")
    cancelled = 0
    for run in runs:
        timeout = run_options(run)['queue_timeout_seconds'] or cfg['waiting_device_timeout_seconds']
        # 从 waiting_device 状态进入事件开始计时，不受轮询刷新影响
        if batch_entries is not None:
            entered_at = batch_entries.get(run["id"], "")
        else:
            entered_at = ""
            try:
                entered_at = next(
                    (
                        event.get("created_at") or ""
                        for event in auto_svc.list_events(run["id"])
                        if event.get("stage") == "waiting_device"
                    ),
                    "",
                )
            except Exception:
                logger.debug("failed to resolve waiting_device entry time", exc_info=True)
        age = elapsed_seconds(entered_at or run.get("updated_at") or "")
        if age is not None and age > timeout:
            try:
                auto_svc.orchestrator(cfg["executor"]).cancel_run(
                    run["id"], reason="device selection timed out"
                )
                cancelled += 1
            except Exception:
                logger.exception("failed to cancel waiting_device run %s", run.get("id"))
    return cancelled


def _stage_entry_age_seconds(
    automation_service: Any,
    run: dict[str, Any],
    stage: str,
    *,
    batch_entries: dict[str, str] | None = None,
) -> float | None:
    """返回当前阶段的停留时间，不受轮询事件影响。"""
    if batch_entries is not None:
        entered_at = batch_entries.get(run["id"], "")
    else:
        entered_at = ""
        try:
            entered_at = next(
                (
                    event.get("created_at") or ""
                    for event in automation_service.list_events(run["id"])
                    if event.get("stage") == stage
                ),
                "",
            )
        except Exception:
            logger.debug("failed to resolve %s entry time", stage, exc_info=True)
    return elapsed_seconds(entered_at or run.get("updated_at") or "")


def sweep_active_stage_timeouts(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
) -> dict[str, int]:
    """取消超时可安全中断的 ATS 阶段。"""
    auto_svc = automation_service or _resolve_services()[0]
    counts = {"testing": 0, "test_running": 0, "report_collecting": 0, "analyzing": 0}
    if auto_svc is None:
        return counts

    stages = (
        (
            "testing",
            int(cfg.get("test_start_timeout_seconds", 600)),
            "GMS test dispatch timed out",
        ),
        (
            "test_running",
            int(cfg.get("test_timeout_seconds", cfg.get("stale_run_seconds", 86400))),
            "GMS test timed out",
        ),
        (
            "report_collecting",
            int(cfg.get("report_collection_timeout_seconds", 1800)),
            "report collection timed out",
        ),
        (
            "analyzing",
            int(cfg.get("analysis_timeout_seconds", 900)),
            "report analysis timed out",
        ),
    )
    for stage, timeout, reason in stages:
        runs = list(auto_svc.list_runs(status=stage, limit=500))
        batch_entries = _batch_stage_entry_times(auto_svc, runs, stage)
        for run in runs:
            effective_timeout = (run_options(run)['execution_timeout_seconds'] if stage == 'test_running' else 0) or timeout
            age = _stage_entry_age_seconds(auto_svc, run, stage, batch_entries=batch_entries)
            if age is None or age <= effective_timeout:
                continue
            try:
                auto_svc.orchestrator(cfg["executor"]).cancel_run(
                    run["id"], reason=f"{reason} after {effective_timeout}s", cleanup=True
                )
                counts[stage] += 1
            except Exception:
                logger.exception("failed to cancel timed-out %s run %s", stage, run.get("id"))
    return counts


def run_maintenance_sync(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
    build_service: Any | None = None,
) -> dict[str, Any]:
    """轮询构建任务和超时清理，独立于 run 推进。"""
    auto_svc = automation_service
    build_svc = build_service
    if auto_svc is None or build_svc is None:
        auto_svc, build_svc = _resolve_services()
    if auto_svc is None or build_svc is None:
        return {
            "polled_builds": 0,
            "device_timeouts": 0,
            "stage_timeouts": {"testing": 0, "test_running": 0, "report_collecting": 0, "analyzing": 0},
            "skipped": True,
        }

    cleanup_store = getattr(auto_svc, "store", None)
    candidates = getattr(cleanup_store, "completed_cleanup_candidates", None)
    cleanup = getattr(auto_svc, "release_completed_resources", None)
    if callable(candidates) and callable(cleanup):
        try:
            for run_id in candidates():
                try:
                    cleanup(run_id, executor_name=cfg["executor"])
                except Exception:
                    logger.warning("Completed Run cleanup will retry: %s", run_id, exc_info=True)
        except Exception:
            logger.warning("Completed Run cleanup scan will retry", exc_info=True)

    # 过期且注册表已不再确认的 claim 必须回收，否则该 run 永久停在
    # 不可续租的租约上；回收按凭据精确匹配，不会动当前胜者。
    try:
        orchestrator = auto_svc.orchestrator(cfg["executor"]) if hasattr(auto_svc, "orchestrator") else None
        caller = getattr(orchestrator, "release_orphaned_claims", None)
        if callable(caller):
            released = caller()
            if released:
                logger.warning("[AutomationWorker] released %s orphaned claim(s)", len(released))
    except Exception:
        logger.warning("[AutomationWorker] orphaned claim reconciliation will retry", exc_info=True)

    global _stale_swept
    if not _stale_swept:
        try:
            stale_sweep_once(cfg, automation_service=auto_svc, build_service=build_svc)
            _stale_swept = True
        except Exception:
            logger.exception("[AutomationWorker] stale sweep failed; will retry on next tick")

    global _last_build_poll_at
    polled_builds = 0
    build_poll_interval = max(1, int(cfg.get("build_poll_interval_seconds", 10)))
    now = time.monotonic()
    if not _last_build_poll_at or now - _last_build_poll_at >= build_poll_interval:
        _last_build_poll_at = now
        try:
            polled_builds = poll_running_builds_sync(build_svc)
        except Exception:
            logger.exception("[AutomationWorker] build poll loop failed")

    device_timeouts = 0
    try:
        device_timeouts = sweep_waiting_device_timeouts(cfg, automation_service=auto_svc)
    except Exception:
        logger.exception("[AutomationWorker] waiting_device sweep failed")

    stage_timeouts = {"testing": 0, "test_running": 0, "report_collecting": 0, "analyzing": 0}
    try:
        stage_timeouts = sweep_active_stage_timeouts(cfg, automation_service=auto_svc)
    except Exception:
        logger.exception("[AutomationWorker] active-stage timeout sweep failed")
    try:
        enforce_extra_timeouts(auto_svc, cfg)
    except Exception:
        logger.exception('[AutomationWorker] per-run timeout sweep failed')
    global _last_ops_sweep_at, _last_disk_hygiene_at
    ops_now = time.monotonic()
    # 告警扫描（评估 + 投递重试）分钟级：worker offline / 磁盘压力 /
    # 连败告警延迟 1 小时对无人值守场景不可接受。
    if not _last_ops_sweep_at or ops_now - _last_ops_sweep_at >= 60:
        _last_ops_sweep_at = ops_now
        try:
            from foundation.ports.ops import run_alert_sweep

            run_alert_sweep()
        except Exception:
            logger.exception('[AutomationWorker] ops alert sweep failed')
    # 磁盘清扫与告警扫描拆成独立周期，仍按小时执行。
    if not _last_disk_hygiene_at or ops_now - _last_disk_hygiene_at >= 3600:
        _last_disk_hygiene_at = ops_now
        try:
            from foundation.ports.ops import run_disk_hygiene

            # 无人值守清扫：只动 .part 残片与过期上传临时目录；暂存固件
            # 保留给管理员显式清理（可能仍被排队回放引用）。
            run_disk_hygiene(dry_run=False, include_stage=False)
        except Exception:
            logger.exception('[AutomationWorker] ops disk hygiene failed')
        try:
            from features.automation.build_artifact_transfer import sweep_stale_artifact_staging
            from features.automation.models import TERMINAL_STATUSES

            store = getattr(auto_svc, "store", None)
            active_ids_fn = getattr(store, "active_run_ids", None)
            if callable(active_ids_fn):
                active_runs = {str(run_id) for run_id in active_ids_fn() if run_id}
            else:
                active_runs = {
                    str(run.get("id") or "") for run in auto_svc.list_runs(limit=500)
                    if run.get("status") not in TERMINAL_STATUSES
                }
            report = sweep_stale_artifact_staging(active_run_ids=active_runs)
            if report["removed_files"]:
                logger.info(
                    "[AutomationWorker] removed %d stale staging partial(s), %d bytes",
                    report["removed_files"], report["freed_bytes"],
                )
        except Exception:
            logger.exception('[AutomationWorker] staging cleanup failed')

    control_plane = _run_control_plane_sync(
        automation_service=auto_svc,
        stop_requested=_advancement_stop,
    )
    return {
        "polled_builds": polled_builds,
        "device_timeouts": device_timeouts,
        "stage_timeouts": stage_timeouts,
        **control_plane,
    }


def _run_control_plane_sync(
    *,
    automation_service: Any | None = None,
    stop_requested: threading.Event | None = None,
) -> dict[str, int]:
    """Run lightweight plan scheduling and convergence ticks without blocking on long runs."""
    if stop_requested is not None and stop_requested.is_set():
        return {}
    try:
        from foundation.ports.automation import advancement_paused

        if advancement_paused():
            return {"paused_by_kill_switch": 1}
    except Exception:
        logger.exception("[AutomationWorker] kill-switch check failed; withholding control plane")
        return {"paused_by_kill_switch": 1, "gate_error": 1}

    auto_svc = automation_service or _resolve_services()[0]
    if auto_svc is None:
        return {}
    schedule_tick = getattr(auto_svc, 'schedule_tick', None)
    if callable(schedule_tick):
        try:
            schedule_tick()
        except Exception:
            logger.exception('[AutomationWorker] plan scheduling failed')
    try:
        from features.automation.convergence import ConvergenceService

        if getattr(auto_svc, 'store', None) is not None:
            ConvergenceService(auto_svc).tick()
    except Exception:
        logger.exception('[AutomationWorker] convergence tick failed')
    return {}


def advance_runs_sync(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
    stop_requested: threading.Event | None = None,
    include_control_plane: bool = True,
) -> dict[str, int]:
    """在受控并发通道中推进持久化 run。

    kill-switch（ops 标志 ``advancement_paused``）打开时直接返回：不认领
    新 run、不触发计划调度；正在执行的当前步骤自然完成后停止。维护通道
    （``run_maintenance_sync``）不受影响——停机不等于冻结，超时清理、
    磁盘卫生与告警照常运行（ADR 0030）。
    """
    if stop_requested is not None and stop_requested.is_set():
        return {'advanced_runs': 0}
    try:
        from foundation.ports.automation import advancement_paused

        if advancement_paused():
            return {"advanced_runs": 0, "paused_by_kill_switch": 1}
    except Exception:
        logger.exception("[AutomationWorker] kill-switch check failed; withholding new work")
        return {"advanced_runs": 0, "paused_by_kill_switch": 1, "gate_error": 1}

    auto_svc = automation_service or _resolve_services()[0]
    if auto_svc is None:
        return {"advanced_runs": 0}
    if include_control_plane:
        _run_control_plane_sync(
            automation_service=auto_svc,
            stop_requested=stop_requested,
        )
    advanced_runs = 0
    cap = 25
    previous_signature: tuple[str, str] | None = None
    stayed_ids: set[str] = set()
    try:
        tick_params = inspect.signature(auto_svc.worker_tick).parameters
        has_var_kw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in tick_params.values()
        )
        supports_exclude_ids = "exclude_ids" in tick_params or has_var_kw
        supports_chain_instant = "chain_instant" in tick_params
    except (TypeError, ValueError):
        supports_exclude_ids = False
        supports_chain_instant = False
    while advanced_runs < cap:
        if stop_requested is not None and stop_requested.is_set():
            break
        # 每个认领边界都重查 kill-switch：暂停发生在循环中途时，
        # 不得继续认领后续 run。
        try:
            from foundation.ports.automation import advancement_paused

            if advancement_paused():
                break
        except Exception:
            logger.exception("[AutomationWorker] kill-switch recheck failed; stopping new claims")
            break
        if stayed_ids and not supports_exclude_ids:
            break
        try:
            tick_kwargs: dict[str, Any] = {}
            if stayed_ids:
                tick_kwargs["exclude_ids"] = stayed_ids
            if supports_chain_instant:
                tick_kwargs["chain_instant"] = True
            advanced = auto_svc.worker_tick(cfg["executor"], **tick_kwargs)
        except Exception:
            logger.exception("[AutomationWorker] worker_tick failed")
            break
        if not advanced:
            break
        advanced_runs += 1
        transitioned = getattr(auto_svc, "_last_worker_tick_transitioned", None)
        if isinstance(transitioned, bool) and not transitioned and advanced.get("id"):
            stayed_ids.add(str(advanced["id"]))
            continue
        signature = (str(advanced.get("id") or ""), str(advanced.get("status") or ""))
        # 轮询阶段会返回相同的持久状态，避免对同一 API 连续调用 25 次
        if signature == previous_signature:
            break
        previous_signature = signature

    return {"advanced_runs": advanced_runs}


def run_tick_sync(
    cfg: dict[str, Any],
    *,
    automation_service: Any | None = None,
    build_service: Any | None = None,
) -> dict[str, Any]:
    """兼容/手动 tick，合并维护和推进。"""
    # test seam: exercised only by tests (worker loop uses run_maintenance_sync/advance_runs_sync).

    maintenance = run_maintenance_sync(
        cfg,
        automation_service=automation_service,
        build_service=build_service,
    )
    advancement = advance_runs_sync(
        cfg,
        automation_service=automation_service,
        include_control_plane=False,
    )
    return {**maintenance, **advancement}


async def _tick_once(cfg: dict[str, Any]) -> None:
    global _advancement_task, _advancement_tasks, _last_tick_at, _last_tick_result
    # 回收已完成的并发推进通道并汇总结果
    completed_advancement: dict[str, Any] = {}
    still_running: list[asyncio.Task] = []
    if _advancement_task is not None and _advancement_task not in _advancement_tasks:
        _advancement_tasks.append(_advancement_task)
    for lane in _advancement_tasks:
        if lane.done():
            try:
                res = lane.result()
                if isinstance(res, dict):
                    completed_advancement["advanced_runs"] = (
                        int(completed_advancement.get("advanced_runs", 0))
                        + int(res.get("advanced_runs", 0))
                    )
                    for k, v in res.items():
                        if k != "advanced_runs":
                            completed_advancement[k] = v
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("[AutomationWorker] advancement lane failed")
                completed_advancement["advancement_error"] = True
        else:
            still_running.append(lane)
    max_lanes = max(1, int(cfg.get("max_concurrency", 2)))
    while len(still_running) < max_lanes:
        lane_index = len(still_running) + 1
        still_running.append(
            start_background_task(
                asyncio.to_thread(
                    advance_runs_sync,
                    cfg,
                    stop_requested=_advancement_stop,
                    include_control_plane=False,
                ),
                name=f"automation-advancement-lane-{lane_index}",
                logger=logger,
            )
        )
    _advancement_tasks = still_running
    _advancement_task = still_running[0] if still_running else None
    # 维护与轻量控制面（定时计划/闭环收敛）每轮独立运行，不被长耗时推进通道阻塞
    maintenance = await asyncio.to_thread(run_maintenance_sync, cfg)
    _last_tick_at = time.monotonic()
    _last_tick_result = {
        **maintenance,
        **completed_advancement,
        "advancement_running": any(not lane.done() for lane in _advancement_tasks),
        "advancement_lanes": sum(1 for lane in _advancement_tasks if not lane.done()),
    }


def _next_wake_interval_seconds(default_interval: int) -> float:
    """Shorten sleep when an active run has an imminent `not_before` retry deadline."""
    interval = max(1.0, float(default_interval))
    auto_svc = _resolve_services()[0]
    if auto_svc is None:
        return interval
    try:
        from features.automation.models import TERMINAL_STATUSES
        from foundation.observability.timestamps import parse_utc, utc_now

        now = utc_now()
        soonest = interval
        for run in _list_active_runs(auto_svc, limit=100):
            if run.get("status") in TERMINAL_STATUSES:
                continue
            not_before = str(run.get("not_before") or "").strip()
            if not not_before:
                continue
            target = parse_utc(not_before)
            if target is None:
                continue
            delta = (target - now).total_seconds()
            if 0 < delta < soonest:
                soonest = max(1.0, delta + 0.2)
        return soonest
    except Exception:
        return interval


async def _loop() -> None:
    cfg = _load_worker_config()
    logger.info(
        "[AutomationWorker] started (interval=%ds, executor=%s)",
        cfg["interval_seconds"],
        cfg["executor"],
    )

    async def tick() -> float:
        config = _load_worker_config()
        if config["enabled"]:
            await _tick_once(config)
            return _next_wake_interval_seconds(config["interval_seconds"])
        return config["interval_seconds"]

    await run_periodic(tick, interval=cfg["interval_seconds"], error_delay=60,
                       logger=logger, name='Automation worker tick')


def start_automation_worker() -> asyncio.Task | None:
    global _advancement_stop, _last_build_poll_at, _stale_swept, _task
    if _task and not _task.done():
        return _task
    cfg = _load_worker_config()
    if not cfg["enabled"]:
        logger.info("[AutomationWorker] disabled by config; not starting")
        return None
    _stale_swept = False
    _last_build_poll_at = 0.0
    _advancement_stop = threading.Event()
    _task = start_background_task(_loop(), name="automation-worker", logger=logger)
    return _task


async def stop_automation_worker() -> None:
    global _task
    # Cancelling asyncio.to_thread does not stop the running stage. Stop the
    # claim loop and keep tracking that stage so a new worker can reuse its lane.
    _advancement_stop.set()
    if _task:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
    _task = None
    logger.info("[AutomationWorker] stopped")


def get_worker_status() -> AutomationWorkerStatus:
    cfg = _load_worker_config()
    last_ago = (time.monotonic() - _last_tick_at) if _last_tick_at else None
    return {
        "running": _task is not None and not _task.done(),
        "enabled": cfg["enabled"],
        "interval_seconds": cfg["interval_seconds"],
        "executor": cfg["executor"],
        "last_tick_result": _last_tick_result,
        "last_tick_seconds_ago": round(last_ago, 1) if last_ago is not None else None,
        "advancement_running": (
            any(not lane.done() for lane in _advancement_tasks)
            or (_advancement_task is not None and not _advancement_task.done())
        ),
    }
