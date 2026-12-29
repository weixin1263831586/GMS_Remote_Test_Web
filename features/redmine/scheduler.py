"""Daily scheduler for RedmineAgent."""

from __future__ import annotations

import asyncio
import logging
from datetime import time
from typing import Any

from features.redmine.config import config_manager
from features.redmine.service import RedmineService
from foundation.config.runtime_env import env_get
from foundation.observability.timestamps import local_clock, local_zone
from foundation.task_runtime.tasks import WallClockTrigger, run_periodic, start_background_task


logger = logging.getLogger(__name__)

# A scheduled scan that cannot start (agent busy with a manual run) is retried
# every five minutes for an hour before the occurrence is abandoned.
_RETRY_DELAY_SECONDS = 300
_MAX_START_ATTEMPTS = 12

_task: asyncio.Task | None = None
_trigger: WallClockTrigger | None = None
_owner_triggers: dict[str, WallClockTrigger] = {}


def _load_scheduler_config(owner_id: str | None = None) -> dict[str, Any]:
    """Load scheduler settings from config.json redmine_agent section, with env overrides."""
    manager = config_manager.for_owner(owner_id) if owner_id else config_manager
    cfg = manager.load_config().get("redmine_agent", {})
    return {
        "scan_hour": int(env_get("REDMINE_AGENT_SCAN_HOUR", cfg.get("scan_hour", 0))),
        "scan_minute": int(env_get("REDMINE_AGENT_SCAN_MINUTE", cfg.get("scan_minute", 0))),
        "scan_hours_window": int(env_get("REDMINE_AGENT_SCAN_HOURS", cfg.get("scan_hours_window", 24))),
        "scan_max_issues": int(env_get("REDMINE_AGENT_MAX_ISSUES", cfg.get("max_issues_per_run", 50))),
    }


def _trigger_for(settings: dict[str, Any], owner_id: str | None = None) -> WallClockTrigger:
    """Return the trigger configured from the current scheduler settings."""
    if owner_id:
        existing = _owner_triggers.get(owner_id)
        if existing is None:
            existing = WallClockTrigger(
                clock=time(settings["scan_hour"], settings["scan_minute"]),
                zone=local_zone(),
                retry_delay=_RETRY_DELAY_SECONDS,
                max_attempts=_MAX_START_ATTEMPTS,
            )
            _owner_triggers[owner_id] = existing
        else:
            existing.configure(clock=time(settings["scan_hour"], settings["scan_minute"]), zone=local_zone())
        return existing
    global _trigger
    if _trigger is None:
        _trigger = WallClockTrigger(
            clock=time(settings["scan_hour"], settings["scan_minute"]), zone=local_zone(),
            retry_delay=_RETRY_DELAY_SECONDS, max_attempts=_MAX_START_ATTEMPTS,
        )
    else:
        _trigger.configure(clock=time(settings["scan_hour"], settings["scan_minute"]), zone=local_zone())
    return _trigger


def _iter_scheduled_owners() -> list[str]:
    """Return enabled non-admin accounts that have a configured Redmine base URL."""
    from features.auth import auth_service

    owners: list[str] = []
    try:
        users = auth_service.list_users()
    except Exception:
        logger.debug("[RedmineAgentScheduler] unable to list accounts", exc_info=True)
        return owners
    for entry in users or []:
        if not isinstance(entry, dict):
            continue
        if not entry.get("enabled", True):
            continue
        if str(entry.get("role") or "").strip() == "admin":
            continue
        owner_id = str(entry.get("id") or "").strip()
        if not owner_id:
            continue
        try:
            base_url = str(config_manager.for_owner(owner_id).get_redmine_base_url() or "").strip()
        except Exception:
            base_url = ""
        if base_url:
            owners.append(owner_id)
    return owners


async def _tick_service(
    target_service: RedmineService,
    *,
    owner_id: str | None = None,
) -> None:
    sc = _load_scheduler_config(owner_id) if owner_id else _load_scheduler_config()
    now = local_clock()
    trigger = _trigger_for(sc, owner_id=owner_id)
    occurrence = trigger.due(now)
    if occurrence is None:
        return
    scan_day = occurrence.astimezone(local_zone()).date().isoformat()
    reserved = await asyncio.to_thread(
        target_service.repository.reserve_scheduled_attempt,
        scan_day,
        now.timestamp(),
        retry_delay=_RETRY_DELAY_SECONDS,
        max_attempts=_MAX_START_ATTEMPTS,
    )
    if not reserved:
        return
    logger.info(
        "[RedmineAgentScheduler] starting scheduled scan (owner=%s, scheduled_for=%s, window=%dh, max=%d)",
        owner_id or "injected",
        occurrence.astimezone(local_zone()).isoformat(timespec="minutes"),
        sc["scan_hours_window"], sc["scan_max_issues"],
    )
    try:
        result = await target_service.start_run(
            hours=sc["scan_hours_window"],
            max_issues=sc["scan_max_issues"],
            mode="scheduled",
            scheduled_day=scan_day,
        )
    except Exception:
        trigger.failed(local_clock())
        raise
    if result.get("success"):
        trigger.started()
    else:
        # The occurrence stays pending: a busy agent is retried later, and
        # the attempt budget bounds how long the scheduler keeps trying.
        trigger.failed(local_clock())
    logger.info("[RedmineAgentScheduler] scan start result (owner=%s): %s", owner_id or "injected", result)


async def _loop(service: RedmineService | None = None) -> None:
    async def tick() -> None:
        if service is not None:
            await _tick_service(service)
            return
        from features.redmine.owner_services import get_redmine_service_for_owner

        for owner_id in _iter_scheduled_owners():
            try:
                owner_service = get_redmine_service_for_owner(owner_id)
                await _tick_service(owner_service, owner_id=owner_id)
            except Exception:
                logger.exception("[RedmineAgentScheduler] owner=%s tick failed", owner_id)

    await run_periodic(tick, interval=30, error_delay=60, logger=logger,
                       name='Redmine scheduler tick')


def start_redmine_agent_scheduler(
    service: RedmineService | None = None,
) -> asyncio.Task | None:
    global _task
    if _task and not _task.done():
        return _task
    _task = start_background_task(_loop(service), name="redmine-agent-scheduler", logger=logger)
    sc = _load_scheduler_config()
    logger.info(
        "[RedmineAgentScheduler] started (scan at %02d:%02d, window=%dh, max=%d)",
        sc["scan_hour"], sc["scan_minute"], sc["scan_hours_window"], sc["scan_max_issues"],
    )
    return _task


async def stop_redmine_agent_scheduler() -> None:
    global _task
    if not _task:
        return
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    _task = None
    logger.info("[RedmineAgentScheduler] stopped")


def get_scheduler_config() -> dict:
    """Return current scheduler configuration."""
    sc = _load_scheduler_config()
    return {
        **sc,
        "running": _task is not None and not _task.done(),
    }
