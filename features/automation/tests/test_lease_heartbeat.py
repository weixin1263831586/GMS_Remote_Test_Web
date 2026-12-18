"""Lease heartbeat behavior for long automation stages."""

from __future__ import annotations

import time

from features.automation import orchestrator as orchestrator_module
from features.automation.models import AutomationRunCreateRequest
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.repository import AutomationStore
from features.automation.tests.run_seed import seed_run


def _heartbeat_store(tmp_path):
    store = AutomationStore(tmp_path / 'automation.sqlite3')
    store.create_run(AutomationRunCreateRequest().to_run_dict('ats_hb'))
    seed_run(store, 'ats_hb', status='flashing', current_stage='flashing')
    return store, store.get_run('ats_hb')


def _wait_for_system_event(store, run_id, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        items = store.list_system_events(run_id)['items']
        if items:
            return items
        time.sleep(0.02)
    return []


def test_repeated_renewal_failures_stop_the_attempt_and_are_logged(tmp_path, monkeypatch):
    store, run = _heartbeat_store(tmp_path)
    monkeypatch.setattr(orchestrator_module, 'HEARTBEAT_INTERVAL_SECONDS', 0.01)
    monkeypatch.setattr(orchestrator_module, 'HEARTBEAT_FAILURE_LIMIT', 2)
    orchestration = AutomationOrchestrator(store, executor=None)
    calls = []

    def renew_claim(*_args, **_kwargs):
        calls.append(_args)
        raise RuntimeError('database is locked')

    store.renew_claim = renew_claim
    orchestration._advance_run = lambda current: _wait_for_system_event(store, 'ats_hb') and current

    orchestration._advance_with_heartbeat(run)
    assert len(calls) == 2
    items = store.list_system_events('ats_hb')['items']
    event = next(item for item in items if item['source'] == 'lease')
    assert '续期连续失败' in event['message']
    assert event['level'] == 'warning'
    assert event['stage'] == 'flashing'
    assert event['payload']['failures'] == 2


def test_lost_claim_is_logged_once_with_the_generation(tmp_path, monkeypatch):
    store, run = _heartbeat_store(tmp_path)
    monkeypatch.setattr(orchestrator_module, 'HEARTBEAT_INTERVAL_SECONDS', 0.01)
    orchestration = AutomationOrchestrator(store, executor=None)
    store.renew_claim = lambda *_args, **_kwargs: False
    orchestration._advance_run = lambda current: _wait_for_system_event(store, 'ats_hb') and current

    orchestration._advance_with_heartbeat(run)
    items = store.list_system_events('ats_hb')['items']
    event = next(item for item in items if item['source'] == 'lease')
    assert '租约已失效' in event['message']
    assert event['payload']['status'] == 'flashing'
    assert 'generation' in event['payload']
