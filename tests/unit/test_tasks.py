"""Public scheduling contract: wall-clock triggers with a missed-run policy."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from foundation.observability import timestamps
from foundation.observability.timestamps import as_utc, local_zone
from foundation.task_runtime.tasks import MissedRunPolicy, WallClockTrigger, run_periodic


SHANGHAI = ZoneInfo('Asia/Shanghai')


def local(zone, text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=zone)


def trigger(hour=2, minute=0, **options) -> WallClockTrigger:
    options.setdefault('retry_delay', 60)
    return WallClockTrigger(clock=time(hour, minute), zone=SHANGHAI, **options)


def test_catch_up_fires_on_the_first_tick_at_or_after_the_scheduled_time():
    schedule = trigger()
    assert schedule.due(local(SHANGHAI, '2026-12-04T01:59:50')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:00:00')) == as_utc(local(SHANGHAI, '2026-12-04T02:00:00'))
    # A tick delayed past the scheduled minute still finds the occurrence due.
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:03:00')) == as_utc(local(SHANGHAI, '2026-12-04T02:00:00'))


def test_catch_up_runs_a_missed_occurrence_when_the_service_comes_back():
    schedule = trigger()
    # First tick of a process started long after the scheduled time.
    assert schedule.due(local(SHANGHAI, '2026-12-04T09:30:00')) == as_utc(local(SHANGHAI, '2026-12-04T02:00:00'))
    schedule.started()
    assert schedule.due(local(SHANGHAI, '2026-12-04T23:59:00')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:00:10')) == as_utc(local(SHANGHAI, '2026-12-05T02:00:00'))
    schedule.started()
    # An occurrence is offered once per tick until the caller closes it.
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:00:20')) is None


def test_skip_policy_only_fires_inside_the_scheduled_minute():
    schedule = trigger(policy=MissedRunPolicy.SKIP)
    assert schedule.due(local(SHANGHAI, '2026-12-04T09:30:00')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:00:59')) == as_utc(local(SHANGHAI, '2026-12-05T02:00:00'))
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:01:00')) is None


def test_first_skip_tick_inside_scheduled_minute_is_due():
    schedule = trigger(policy=MissedRunPolicy.SKIP)
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:00:30')) is not None


def test_old_pending_is_discarded_after_sleep_and_latest_occurrence_is_offered():
    schedule = trigger()
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:00:00')) is not None
    schedule.failed(local(SHANGHAI, '2026-12-04T02:00:00'))
    now = local(SHANGHAI, '2026-12-08T03:00:00')
    assert schedule.due(now) == as_utc(local(SHANGHAI, '2026-12-08T02:00:00'))


def test_failed_start_is_retried_with_pacing_up_to_the_attempt_limit():
    schedule = trigger(max_attempts=2)
    due_at = schedule.due(local(SHANGHAI, '2026-12-04T02:00:00'))
    schedule.failed(local(SHANGHAI, '2026-12-04T02:00:00'))
    # Inside the retry delay nothing is offered, so a busy owner is not hammered.
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:00:30')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:01:00')) == due_at
    schedule.failed(local(SHANGHAI, '2026-12-04T02:01:00'))
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:02:00')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-04T12:00:00')) is None
    # The abandoned occurrence stays abandoned; tomorrow's is still scheduled.
    assert schedule.due(local(SHANGHAI, '2026-12-05T02:00:00')) == as_utc(local(SHANGHAI, '2026-12-05T02:00:00'))


def test_an_occurrence_older_than_the_catch_up_window_is_not_owed():
    schedule = trigger()
    # The previous day's run finished before a restart the following night.
    assert schedule.due(local(SHANGHAI, '2026-12-05T01:30:00')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-05T13:59:00')) == as_utc(local(SHANGHAI, '2026-12-05T02:00:00'))
    narrow = trigger(catch_up_window=timedelta(hours=3))
    assert narrow.due(local(SHANGHAI, '2026-12-05T05:00:00')) == as_utc(local(SHANGHAI, '2026-12-05T02:00:00'))
    assert trigger(catch_up_window=timedelta(hours=3)).due(local(SHANGHAI, '2026-12-05T05:00:01')) is None
    with pytest.raises(ValueError, match='catch_up_window'):
        trigger(catch_up_window=timedelta(0))


def test_started_after_a_successful_run_closes_the_occurrence():
    schedule = trigger()
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:00:30')) is not None
    schedule.started()
    assert schedule.due(local(SHANGHAI, '2026-12-04T02:00:40')) is None


def test_configure_recomputes_only_a_pending_future_occurrence():
    schedule = trigger()
    now = local(SHANGHAI, '2026-12-04T01:00:00')
    assert schedule.due(now) is None
    schedule.configure(clock=time(23, 30), zone=SHANGHAI)
    assert schedule.due(local(SHANGHAI, '2026-12-04T23:00:00')) is None
    assert schedule.due(local(SHANGHAI, '2026-12-04T23:30:00')) == as_utc(local(SHANGHAI, '2026-12-04T23:30:00'))
    schedule.started()
    # Unchanged settings keep the pending occurrence and its retry budget.
    schedule.configure(clock=time(23, 30), zone=SHANGHAI)
    assert schedule.due(local(SHANGHAI, '2026-12-05T23:29:00')) is None
    # Changed settings are evaluated against the new schedule on the next tick.
    schedule.configure(clock=time(23, 45), zone=SHANGHAI)
    assert schedule.due(local(SHANGHAI, '2026-12-05T23:50:00')) == as_utc(local(SHANGHAI, '2026-12-05T23:45:00'))


def test_weekday_schedules_skip_other_days_and_resolve_dst_by_shared_rule():
    berlin = ZoneInfo('Europe/Berlin')
    schedule = WallClockTrigger(
        clock=time(2, 30), zone=berlin, weekdays={6}, gap_policy='forward', retry_delay=60,
    )
    # 2026-03-29 is a Sunday whose 02:30 does not exist (DST gap) and is mapped forward.
    due_at = schedule.due(local(berlin, '2026-03-28T10:00:00'))
    assert due_at is None
    due_at = schedule.due(local(berlin, '2026-03-29T03:30:00'))
    assert due_at == as_utc(local(berlin, '2026-03-29T03:30:00'))
    schedule.started()
    assert schedule.due(local(berlin, '2026-03-30T03:30:00')) is None
    assert schedule.due(local(berlin, '2026-04-05T02:30:00')) == as_utc(local(berlin, '2026-04-05T02:30:00'))


def test_trigger_rejects_invalid_limits_and_naive_ticks():
    with pytest.raises(ValueError, match='max_attempts'):
        trigger(max_attempts=0)
    with pytest.raises(ValueError, match='retry_delay'):
        trigger(retry_delay=-1)
    with pytest.raises(ValueError, match='timezone-aware'):
        trigger().due(datetime(2026, 12, 4, 2, 0))


def test_local_zone_follows_the_host_zone(monkeypatch):
    monkeypatch.setenv('TZ', 'Asia/Tokyo')
    timestamps.local_zone.cache_clear()
    try:
        assert str(local_zone()) == 'Asia/Tokyo'
        assert local_zone().key == 'Asia/Tokyo'
    finally:
        monkeypatch.delenv('TZ')
        timestamps.local_zone.cache_clear()


@pytest.mark.asyncio
async def test_run_periodic_keeps_ticking_after_a_failure_and_uses_the_tick_interval():
    ticks: list[float | None] = []

    async def tick():
        ticks.append(None)
        if len(ticks) == 1:
            raise RuntimeError('first tick fails')
        return 0 if len(ticks) >= 3 else None

    def stopped():
        return len(ticks) >= 3

    await asyncio.wait_for(
        run_periodic(tick, interval=0.001, error_delay=0.001, logger=logging.getLogger('tasks.test'),
                     name='periodic tick', stopped=stopped),
        timeout=5,
    )
    assert len(ticks) == 3


def test_wall_clock_values_are_not_affected_by_utc_conversion():
    schedule = trigger()
    # 2026-12-04T02:00 Asia/Shanghai is 2026-12-03T18:00Z.
    assert schedule.due(datetime(2026, 12, 3, 17, 59, tzinfo=timezone.utc)) is None
    assert schedule.due(datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc)) == datetime(
        2026, 12, 3, 18, 0, tzinfo=timezone.utc,
    )
