"""Build status reaches the shared registry only after the domain transaction commits."""

from features.build.repository import BuildStore
from foundation.storage.database import connect_sqlite, open_write_sqlite
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox, stage_task_mirror
from foundation.task_runtime.registry import TaskRegistry


def test_committed_build_is_projected_and_a_rollback_is_not(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = BuildStore(tmp_path / 'build.sqlite3')
        store.create_job({'id': 'job-1', 'owner': 'owner-a', 'actor_id': 'actor-a', 'status': 'queued'})
        records = registry.list_tasks(owner_id='owner-a', kind='build_job')
        assert [(record.status, record.actor_id) for record in records] == [('queued', 'actor-a')]

        conn = open_write_sqlite(store.db_path)
        conn.execute('BEGIN')
        stage_task_mirror(conn, 'build_job', 'job-1', owner_id='owner-a', actor_id='actor-a', status='running')
        conn.rollback()
        conn.close()
        flush_task_outbox(store.db_path)

        records = registry.list_tasks(owner_id='owner-a', kind='build_job')
        assert [record.status for record in records] == ['queued']
    finally:
        bind_task_registry(None)


def test_automated_build_dispatch_is_idempotent_across_store_instances(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import pytest

    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        path = tmp_path / 'build.sqlite3'
        stores = [BuildStore(path), BuildStore(path)]
        gate = Barrier(2)
        job = {
            'owner': 'owner-a',
            'actor_id': 'automation:run-a',
            'automation_run_id': 'run-a',
            'source_key': 'automation-build:run-a',
            'server_id': 'server',
            'template_id': 'template',
            'status': 'queued',
            'parameters_json': '{"target":"demo"}',
        }

        def submit(index):
            gate.wait(timeout=5)
            return stores[index].create_job({**job, 'id': f'build-{index}'})

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (0, 1)))
        assert results[0]['id'] == results[1]['id']
        assert len(stores[0].list_jobs(owner='owner-a')) == 1
        (record,) = registry.list_tasks(owner_id='owner-a', kind='build_job')
        assert record.actor_id == 'automation:run-a'
        with pytest.raises(ValueError, match='idempotency conflict'):
            stores[1].create_job({**job, 'id': 'other', 'owner': 'owner-b'})
        with pytest.raises(ValueError, match='actor conflict'):
            stores[1].create_job({**job, 'id': 'other', 'actor_id': 'other-actor'})
        with pytest.raises(ValueError, match='requires owner, actor'):
            stores[1].create_job({**job, 'id': 'missing-actor', 'actor_id': ''})
        # A job that names no acting principal is refused outright: it has no
        # shared record to belong to, so there is nothing to project or skip.
        with pytest.raises(ValueError, match='explicit Owner and Actor'):
            stores[0].create_job({
                'id': 'owner-only', 'owner': 'owner-a', 'actor_id': '', 'status': 'queued',
            })
        assert len(registry.list_tasks(owner_id='owner-a', kind='build_job')) == 1
        with pytest.raises(ValueError, match='identity is immutable'):
            stores[0].update_job(results[0]['id'], owner='owner-b')
        assert flush_task_outbox(path) == 0
    finally:
        bind_task_registry(None)


def test_quarantined_build_completion_is_redelivered_only_by_the_business_repair(tmp_path):
    """A permanent outbox conflict stays until the build store repairs the cause."""
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = BuildStore(tmp_path / 'build.sqlite3')
        store.create_job({
            'id': 'job-1', 'owner': 'owner-a', 'actor_id': 'actor-a', 'status': 'queued',
        })
        (record,) = registry.list_tasks(owner_id='owner-a', kind='build_job')
        assert record.status == 'queued'
        with connect_sqlite(store.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                "UPDATE build_jobs SET status='completed', started_at=? WHERE id=?",
                ('2026-01-01T00:00:00Z', 'job-1'),
            )
            stage_task_mirror(
                conn, 'build_job', 'job-1',
                owner_id='owner-a', actor_id='actor-a', status='completed',
            )
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                'SELECT seq, conflict_reason FROM task_status_outbox'
            ).fetchone()
        assert reason
        assert store.repair_outbox_conflict(seq=seq, expected_reason='wrong') is False
        assert registry.get(record.task_id, owner_id='owner-a').status == 'queued'
        with connect_sqlite(store.db_path) as conn:
            retained = conn.execute(
                'SELECT seq, conflict_reason FROM task_status_outbox'
            ).fetchone()
        assert tuple(retained) == (seq, reason)
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is True
        assert registry.get(record.task_id, owner_id='owner-a').status == 'completed'
        with connect_sqlite(store.db_path) as conn:
            assert conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0] == 0
    finally:
        bind_task_registry(None)


def test_build_repair_does_not_invent_a_start_the_domain_never_recorded(tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    try:
        store = BuildStore(tmp_path / 'build.sqlite3')
        store.create_job({
            'id': 'job-1', 'owner': 'owner-a', 'actor_id': 'actor-a', 'status': 'queued',
        })
        (record,) = registry.list_tasks(owner_id='owner-a', kind='build_job')
        with connect_sqlite(store.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("UPDATE build_jobs SET status='completed' WHERE id=?", ('job-1',))
            stage_task_mirror(
                conn, 'build_job', 'job-1',
                owner_id='owner-a', actor_id='actor-a', status='completed',
            )
        assert flush_task_outbox(store.db_path) == 0
        with connect_sqlite(store.db_path) as conn:
            seq, reason = conn.execute(
                'SELECT seq, conflict_reason FROM task_status_outbox'
            ).fetchone()
        assert store.repair_outbox_conflict(seq=seq, expected_reason=reason) is False
        assert registry.get(record.task_id, owner_id='owner-a').status == 'queued'
        with connect_sqlite(store.db_path) as conn:
            assert conn.execute(
                'SELECT conflict_reason FROM task_status_outbox'
            ).fetchone()[0] == reason
    finally:
        bind_task_registry(None)
