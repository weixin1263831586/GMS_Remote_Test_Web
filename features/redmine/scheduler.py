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


def _load_scheduler_config() -> dict[str, Any]:
    """Load scheduler settings from config.json redmine_agent section, with env overrides."""
    cfg = config_manager.load_config().get("redmine_agent", {})
    return {
        "scan_hour": int(env_get("REDMINE_AGENT_SCAN_HOUR", cfg.get("scan_hour", 0))),
        "scan_minute": int(env_get("REDMINE_AGENT_SCAN_MINUTE", cfg.get("scan_minute", 0))),
        "scan_hours_window": int(env_get("REDMINE_AGENT_SCAN_HOURS", cfg.get("scan_hours_window", 24))),
        "scan_max_issues": int(env_get("REDMINE_AGENT_MAX_ISSUES", cfg.get("max_issues_per_run", 50))),
    }


def _trigger_for(settings: dict[str, Any]) -> WallClockTrigger:
    """Return the trigger configured from the current scheduler settings."""
    global _trigger
    if _trigger is None:
        _trigger = WallClockTrigger(
            clock=time(settings["scan_hour"], settings["scan_minute"]), zone=local_zone(),
            retry_delay=_RETRY_DELAY_SECONDS, max_attempts=_MAX_START_ATTEMPTS,
        )
    else:
        _trigger.configure(clock=time(settings["scan_hour"], settings["scan_minute"]), zone=local_zone())
    return _trigger


async def _loop(service: RedmineService) -> None:
    async def tick() -> None:
        sc = _load_scheduler_config()
        now = local_clock()
        trigger = _trigger_for(sc)
        occurrence = trigger.due(now)
        if occurrence is None:
            return
        scan_day = occurrence.astimezone(local_zone()).date().isoformat()
        reserved = await asyncio.to_thread(
            service.repository.reserve_scheduled_attempt,
            scan_day,
            now.timestamp(),
            retry_delay=_RETRY_DELAY_SECONDS,
            max_attempts=_MAX_START_ATTEMPTS,
        )
        if not reserved:
            return
        logger.info(
            "[RedmineAgentScheduler] starting scheduled scan (scheduled_for=%s, window=%dh, max=%d)",
            occurrence.astimezone(local_zone()).isoformat(timespec="minutes"),
            sc["scan_hours_window"], sc["scan_max_issues"],
        )
        try:
            result = await service.start_run(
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
        logger.info("[RedmineAgentScheduler] scan start result: %s", result)

    await run_periodic(tick, interval=30, error_delay=60, logger=logger,
                       name='Redmine scheduler tick')


def start_redmine_agent_scheduler(
    service: RedmineService,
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
