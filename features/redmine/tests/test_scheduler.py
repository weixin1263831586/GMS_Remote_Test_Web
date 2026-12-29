"""RedmineAgent daily scheduler: shared wall-clock trigger drives the scan."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from features.redmine import scheduler


SHANGHAI = ZoneInfo('Asia/Shanghai')
SETTINGS = {"scan_hour": 2, "scan_minute": 0, "scan_hours_window": 24, "scan_max_issues": 50}


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=SHANGHAI)


class FakeService:
    def __init__(self, outcomes: list[dict | Exception | None]):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.repository = self

    def reserve_scheduled_attempt(self, scan_day, now, *, retry_delay, max_attempts):
        return True

    async def start_run(self, *, hours, max_issues, mode, scheduled_day):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        return {"success": True, "run_id": f"run-{self.calls}"}


def run_ticks(service, clocks: list[datetime]) -> list[dict]:
    """Drive the scheduler loop body once per supplied clock reading."""
    results: list[dict] = []

    async def fake_periodic(tick, **kwargs):
        for clock in clocks:
            with patch.object(scheduler, 'local_clock', return_value=clock):
                try:
                    results.append(await tick())
                except RuntimeError:
                    # The periodic runner catches each failure and continues the loop.
                    continue

    async def scenario():
        with (
            patch.object(scheduler, 'run_periodic', side_effect=fake_periodic),
            patch.object(scheduler, '_load_scheduler_config', return_value=dict(SETTINGS)),
            patch.object(scheduler, 'local_zone', return_value=SHANGHAI),
        ):
            await scheduler._loop(service)

    asyncio.run(scenario())
    return results


@pytest.fixture(autouse=True)
def fresh_trigger():
    scheduler._trigger = None
    scheduler._owner_triggers.clear()
    yield
    scheduler._trigger = None
    scheduler._owner_triggers.clear()


def test_scan_starts_at_the_scheduled_time_and_only_once_per_day():
    service = FakeService([])
    run_ticks(service, [at('2026-12-04T01:59:30'), at('2026-12-04T02:00:10')])
    assert service.calls == 1
    run_ticks(service, [at('2026-12-04T02:00:40'), at('2026-12-04T09:00:00')])
    assert service.calls == 1
    run_ticks(service, [at('2026-12-05T02:00:00')])
    assert service.calls == 2


def test_service_down_at_the_scheduled_minute_catches_up_on_restart():
    service = FakeService([])
    # First tick after a restart three hours past the scheduled time.
    run_ticks(service, [at('2026-12-04T05:10:00')])
    assert service.calls == 1
    # The previous day's finished scan is not repeated by a much later start.
    scheduler._trigger = None
    run_ticks(service, [at('2026-12-05T01:30:00')])
    assert service.calls == 1


def test_busy_agent_keeps_the_occurrence_pending_until_a_paced_retry_succeeds():
    service = FakeService([{"success": False, "error": "RedmineAgent already running"}])
    run_ticks(service, [at('2026-12-04T02:00:00')])
    assert service.calls == 1
    # Inside the retry delay nothing is attempted; afterwards the start is retried.
    run_ticks(service, [at('2026-12-04T02:03:00')])
    assert service.calls == 1
    run_ticks(service, [at('2026-12-04T02:05:10')])
    assert service.calls == 2
    run_ticks(service, [at('2026-12-04T02:06:00'), at('2026-12-04T12:00:00')])
    assert service.calls == 2


def test_permanently_busy_agent_exhausts_the_budget_and_the_next_day_still_runs():
    busy = [{"success": False, "error": "RedmineAgent already running"} for _ in range(12)]
    service = FakeService(busy)
    run_ticks(service, [at('2026-12-04T02:00:00')])
    for index in range(scheduler._MAX_START_ATTEMPTS - 1):
        run_ticks(service, [at('2026-12-04T02:00:00') + timedelta(minutes=6 * (index + 1))])
    assert service.calls == scheduler._MAX_START_ATTEMPTS
    # Budget exhausted: the abandoned occurrence is not retried again that day.
    run_ticks(service, [at('2026-12-04T12:00:00')])
    assert service.calls == scheduler._MAX_START_ATTEMPTS
    run_ticks(service, [at('2026-12-05T02:00:00')])
    assert service.calls == scheduler._MAX_START_ATTEMPTS + 1


def test_startup_exception_consumes_an_attempt_and_applies_retry_delay():
    service = FakeService([RuntimeError("startup failed")])
    run_ticks(service, [at('2026-12-04T02:00:00'), at('2026-12-04T02:01:00')])
    assert service.calls == 1
    run_ticks(service, [at('2026-12-04T02:05:00')])
    assert service.calls == 2


def test_scheduler_keeps_the_injected_service_contract():
    assert 'service' in inspect.signature(scheduler.start_redmine_agent_scheduler).parameters
    assert 'features.redmine.api' not in inspect.getsource(scheduler)
    assert '_last_run_day' not in inspect.getsource(scheduler)


def test_multi_tenant_scheduler_dispatches_per_eligible_owner():
    services = {
        "alice": FakeService([]),
        "bob": FakeService([]),
    }

    async def fake_periodic(tick, **kwargs):
        with patch.object(scheduler, 'local_clock', return_value=at('2026-12-04T02:00:10')):
            await tick()

    async def scenario():
        with (
            patch.object(scheduler, 'run_periodic', side_effect=fake_periodic),
            patch.object(scheduler, '_iter_scheduled_owners', return_value=["alice", "bob"]),
            patch.object(scheduler, '_load_scheduler_config', return_value=dict(SETTINGS)),
            patch.object(scheduler, 'local_zone', return_value=SHANGHAI),
            patch('features.redmine.owner_services.get_redmine_service_for_owner', side_effect=services.__getitem__),
        ):
            await scheduler._loop(None)

    asyncio.run(scenario())
    assert services["alice"].calls == 1
    assert services["bob"].calls == 1
