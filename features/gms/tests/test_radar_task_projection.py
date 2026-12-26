"""Radar scan status reaches the registry only after the domain transaction commits."""

import pytest
from pydantic import ValidationError

from features.gms.radar.models import RadarConfig
from features.gms.radar.repository import ACCOUNT_SCOPE, SYSTEM_SCOPE, RadarStore
from foundation.observability.timestamps import parse_utc
from foundation.storage.database import open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def test_committed_radar_scan_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        run_id = store.claim('manual', owner_id='owner-a', username='user-a', actor_id='actor-a', scope=ACCOUNT_SCOPE)
        records = registry.list_tasks(owner_id='owner-a', kind='radar_scan')
        assert [(record.status, record.actor_id) for record in records] == [('running', 'actor-a')]

        conn = open_write_sqlite(store.path)
        conn.execute('BEGIN')
        stage_task_mirror(conn, 'radar_scan', str(run_id), owner_id='owner-a', actor_id='actor-a', status='completed')
        conn.rollback()
        conn.close()
        flush_task_outbox(store.path)

        records = registry.list_tasks(owner_id='owner-a', kind='radar_scan')
        assert [record.status for record in records] == ['running']
    finally:
        bind_task_registry(None)


def test_radar_outbox_preserves_creation_actor_after_restart(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(None)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        finished = store.claim('manual', owner_id='owner-a', actor_id='actor-a', scope=ACCOUNT_SCOPE)
        store.finish(finished, 'completed', {}, [])
        interrupted = store.claim('manual', owner_id='owner-a', actor_id='actor-b', scope=ACCOUNT_SCOPE)
        reopened = RadarStore(store.path)
        reopened.recover()
        bind_task_registry(registry)
        assert flush_task_outbox(store.path) == 4
        records = registry.list_tasks(owner_id='owner-a', kind='radar_scan')
        assert {(record.actor_id, record.status) for record in records} == {
            ('actor-a', 'completed'),
            ('actor-b', 'interrupted'),
        }
        assert 'actor_id' not in reopened.run(interrupted)
    finally:
        bind_task_registry(None)


def test_scheduled_scan_keeps_configured_actor_after_settings_change(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        config = RadarConfig(enabled=True, recipients=['radar@example.com']).model_dump(mode='json')
        settings = store.save_settings(config, owner_id='owner-a', actor_id='actor-a', scope=ACCOUNT_SCOPE)
        run_id = store.claim('schedule', now=parse_utc(settings['next_run_at']))
        assert run_id is not None
        store.save_settings(config, owner_id='owner-b', actor_id='actor-b', scope=ACCOUNT_SCOPE)
        store.finish(run_id, 'completed', {}, [])
        records = registry.list_tasks(owner_id='owner-a', kind='radar_scan')
        assert [(record.actor_id, record.status) for record in records] == [('actor-a', 'completed')]
        assert registry.list_tasks(owner_id='owner-b', kind='radar_scan') == []
    finally:
        bind_task_registry(None)


def test_invalid_schedule_does_not_commit_configuration(tmp_path):
    store = RadarStore(tmp_path / 'radar.sqlite3')
    before = store.settings()
    invalid = RadarConfig().model_dump(mode='json')
    invalid['enabled'] = True
    with pytest.raises(ValidationError, match='开启每日扫描前请填写收件人'):
        store.save_settings(invalid, owner_id='owner-a', actor_id='actor-a', scope=ACCOUNT_SCOPE)
    assert store.settings() == before


def test_deployment_radar_is_registered_without_fabricating_an_account(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        run_id = store.claim('manual', scope=SYSTEM_SCOPE)
        store.finish(run_id, 'completed', {}, [])
        assert registry.list_tasks(owner_id='', kind='radar_scan') == []
        records = registry.list_tasks(owner_id='', kind='radar_system_scan')
        assert [(record.owner_id, record.actor_id, record.status) for record in records] == [
            ('', '', 'completed'),
        ]
    finally:
        bind_task_registry(None)


def test_fresh_radar_settings_row_initializes_system_scope_and_validates_explicit_scope(tmp_path):
    from foundation.web.error_model import ApiError

    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        with store.connect() as conn:
            row = conn.execute('SELECT scope, owner_id, actor_id FROM radar_settings WHERE id=1').fetchone()
        assert tuple(row) == (SYSTEM_SCOPE, '', '')

        # Scope is always explicitly declared, never inferred from empty owner.
        for bad_kwargs in (
            {'scope': ''},
            {'scope': 'unknown'},
            {'scope': ACCOUNT_SCOPE, 'owner_id': 'owner-a', 'actor_id': ''},
            {'scope': ACCOUNT_SCOPE, 'owner_id': '', 'actor_id': 'actor-a'},
            {'scope': SYSTEM_SCOPE, 'owner_id': 'owner-a'},
            {'scope': SYSTEM_SCOPE, 'actor_id': 'actor-a'},
        ):
            with pytest.raises(ApiError) as exc:
                store.claim('manual', **bad_kwargs)
            assert exc.value.status_code == 403
            with pytest.raises(ApiError) as exc:
                store.save_settings(RadarConfig().model_dump(mode='json'), **bad_kwargs)
            assert exc.value.status_code == 403
        assert registry.list_tasks(owner_id='', kind='radar_system_scan') == []
        assert registry.list_tasks(owner_id='', kind='radar_scan') == []
    finally:
        bind_task_registry(None)


def test_default_system_scope_supports_period_rollup_before_settings_save(tmp_path):
    from datetime import datetime, timezone

    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        day = datetime(2026, 11, 2, 4, 0, tzinfo=timezone.utc)
        run_id = store.claim('manual', now=day, scope=SYSTEM_SCOPE)
        store.finish(run_id, 'completed', {'categories': {}, 'errors': {}, 'changes_total': 0}, [], now=day)
        with store.connect() as conn, conn:
            # Enable schedule directly on row 1 (retaining default scope='system')
            cfg = RadarConfig(enabled=True, recipients=['team@example.test']).model_dump(mode='json')
            import json

            conn.execute('UPDATE radar_settings SET config=? WHERE id=1', (json.dumps(cfg),))
        created = store.prepare_periods(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))
        assert created
        records = registry.list_tasks(owner_id='', kind='radar_system_scan')
        assert len(records) == 1 + len(created)
        assert all(record.owner_id == '' and record.actor_id == '' for record in records)
    finally:
        bind_task_registry(None)


def test_radar_repair_outbox_conflict_verifies_run_and_redelivers(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = RadarStore(tmp_path / 'radar.sqlite3')
        run_id = store.claim('manual', owner_id='owner-a', actor_id='actor-a', scope=ACCOUNT_SCOPE)
        with store.connect() as conn, conn:
            conn.execute(
                """INSERT INTO task_status_outbox(
                    kind, task_id, owner_id, actor_id, status, retry_at, conflict_reason
                ) VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (
                    'radar_scan', str(run_id), 'owner-a', 'actor-a', 'running', 'test-conflict',
                ),
            )
            seq = int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])

        assert not store.repair_outbox_conflict(seq=seq, expected_reason='wrong-reason')
        assert store.repair_outbox_conflict(seq=seq, expected_reason='test-conflict')

        with store.connect() as conn:
            remaining = conn.execute('SELECT COUNT(*) FROM task_status_outbox WHERE seq=?', (seq,)).fetchone()[0]
        assert remaining == 0
    finally:
        bind_task_registry(None)
