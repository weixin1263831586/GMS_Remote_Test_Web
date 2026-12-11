"""Domain tasks project into the registry through the committed-receipt outbox.

Every receipt names an explicit (owner, actor) for account-scoped kinds; the
projection layer never derives one from the other.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from foundation.database import connect_sqlite
from foundation.task_lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    register_task_kind,
    unregister_task_kind,
)
from foundation.task_mirror import (
    bind_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    reconcile_task_outbox_conflict,
    stage_task_mirror,
)
from foundation.task_registry import TaskCapacityError, TaskRegistry, TaskRegistryError


def _register_probe_contracts() -> None:
    register_task_kind(
        TaskKindContract(
            kind='mirror_probe',
            scope=TaskScope.ACCOUNT,
            transitions={'queued': {'running'}, 'running': {'done', 'failed'}},
            phases={
                'queued': TaskPhase.QUEUED,
                'running': TaskPhase.RUNNING,
                'done': TaskPhase.SUCCEEDED,
                'failed': TaskPhase.FAILED,
            },
            terminal=frozenset({'done', 'failed'}),
            progress_field='progress',
            idempotent_updates=True,
        )
    )
    register_task_kind(
        TaskKindContract(
            kind='mirror_probe_system',
            scope=TaskScope.SYSTEM,
            transitions={'queued': {'running'}, 'running': {'done', 'failed'}},
            phases={
                'queued': TaskPhase.QUEUED,
                'running': TaskPhase.RUNNING,
                'done': TaskPhase.SUCCEEDED,
                'failed': TaskPhase.FAILED,
            },
            terminal=frozenset({'done', 'failed'}),
        )
    )


class TaskMirrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _register_probe_contracts()

    @classmethod
    def tearDownClass(cls):
        unregister_task_kind('mirror_probe')
        unregister_task_kind('mirror_probe_system')

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registry = TaskRegistry(self.root / 'tasks.db')
        bind_task_registry(None)

    def tearDown(self):
        bind_task_registry(None)
        self.temp.cleanup()

    def journal(self, name: str = 'domain.db') -> Path:
        path = self.root / name
        with connect_sqlite(path) as conn:
            ensure_task_outbox(conn)
        return path

    @staticmethod
    def stage(
        path: Path,
        task_id: str,
        status: str,
        *,
        owner_id: str = 'owner-a',
        actor_id: str = 'actor-a',
        progress: int | None = None,
        kind: str = 'mirror_probe',
    ) -> None:
        """Commit one receipt exactly as a domain transaction would."""
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            stage_task_mirror(
                conn, kind, task_id, owner_id=owner_id, actor_id=actor_id, status=status, progress=progress
            )

    def project(self, path: Path, task_id: str, status: str, **identity) -> bool:
        """Commit and deliver one receipt; return whether delivery succeeded."""
        self.stage(path, task_id, status, **identity)
        return flush_task_outbox(path) == 1

    def test_unbound_process_delivers_nothing(self):
        path = self.journal()
        self.stage(path, 'job-1', 'queued')
        self.assertEqual(flush_task_outbox(path), 0)
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])

    def test_bound_receipt_tracks_status_without_registering_an_executor(self):
        bind_task_registry(self.registry)
        path = self.journal()
        self.assertTrue(self.project(path, 'job-1', 'queued'))
        self.assertTrue(self.project(path, 'job-1', 'running', progress=40))
        self.assertTrue(self.project(path, 'job-1', 'running', progress=40))
        stored = self.registry.list_tasks(owner_id='owner-a', kind='mirror_probe')
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].status, 'running')
        self.assertEqual(stored[0].progress, 40)
        self.assertFalse(self.registry.refresh_lease(stored[0].task_id, owner_id='owner-a', execution=None))
        with connect_sqlite(self.registry.path) as conn:
            row = conn.execute(
                'SELECT projection_only,executor_id,lease_expires_at FROM tasks WHERE task_id=?',
                (stored[0].task_id,),
            ).fetchone()
            self.assertEqual(tuple(row), (1, '', ''))
        self.assertEqual(self.registry.reconcile_interrupted(kind='mirror_probe'), [])
        self.assertEqual(stored[0].status, self.registry.get(stored[0].task_id, owner_id='owner-a').status)

    def test_account_receipt_requires_explicit_actor(self):
        bind_task_registry(self.registry)
        path = self.journal()
        # An incomplete identity fails the caller's domain transaction: a task
        # whose owner or actor is missing cannot be addressed by the registry,
        # so the domain write must not commit either.
        for owner, actor in (('owner-a', ''), ('', 'actor-a'), ('', '')):
            with self.assertRaises(ValueError):
                self.stage(path, 'job-1', 'queued', owner_id=owner, actor_id=actor)
            with connect_sqlite(path) as conn:
                self.assertEqual(
                    conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0],
                    0,
                )
        # A receipt that predates the identity contract stays undeliverable
        # instead of being attributed to its owner (journal written directly).
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                """INSERT INTO task_status_outbox (kind,task_id,owner_id,actor_id,status)
                   VALUES('mirror_probe','legacy','owner-a','','queued')"""
            )
        self.assertEqual(flush_task_outbox(path), 0)
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])
        with connect_sqlite(path) as conn:
            row = conn.execute('SELECT conflict_reason FROM task_status_outbox').fetchone()
        self.assertEqual(row['conflict_reason'], 'actor is required')

    def test_system_receipt_needs_no_account_identity(self):
        bind_task_registry(self.registry)
        path = self.journal()
        self.stage(path, 'scan-1', 'queued', owner_id='', actor_id='', kind='mirror_probe_system')
        self.assertEqual(flush_task_outbox(path), 1)
        (record,) = self.registry.list_tasks(owner_id='', kind='mirror_probe_system')
        self.assertEqual((record.owner_id, record.actor_id, record.status), ('', '', 'queued'))

    def test_committed_receipts_never_extend_the_registering_process_lease(self):
        bind_task_registry(self.registry)
        path = self.journal()
        self.assertTrue(self.project(path, 'lease', 'queued'))
        record = self.registry.list_tasks(owner_id='owner-a')[0]
        deadline = '2000-01-01T00:00:00+00:00'
        with connect_sqlite(self.registry.path) as conn:
            conn.execute(
                'UPDATE tasks SET lease_expires_at=? WHERE task_id=?',
                (deadline, record.task_id),
            )
        # Neither a new domain status nor progress nor an idempotent replay
        # may be mistaken for a live executor heartbeat.
        for progress in (10, 20, 20):
            self.assertTrue(self.project(path, 'lease', 'running', progress=progress))
            with connect_sqlite(self.registry.path) as conn:
                row = conn.execute(
                    'SELECT lease_expires_at FROM tasks WHERE task_id=?',
                    (record.task_id,),
                ).fetchone()
            self.assertEqual(row['lease_expires_at'], deadline)

    def test_same_status_progress_uses_contract_field_and_is_monotonic(self):
        bind_task_registry(self.registry)
        path = self.journal()
        for progress in (10, 65, 20):
            self.assertTrue(self.project(path, 'job-3', 'running', progress=progress))
        stored = self.registry.list_tasks(owner_id='owner-a', kind='mirror_probe')
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].progress, 65)

    def test_outbox_rollback_does_not_publish_and_retry_keeps_order(self):
        bind_task_registry(self.registry)
        path = self.journal()
        with self.assertRaisesRegex(RuntimeError, 'rollback'), connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            stage_task_mirror(conn, 'mirror_probe', 'rollback', owner_id='owner-a', actor_id='actor-a', status='queued')
            raise RuntimeError('rollback')
        self.assertEqual(flush_task_outbox(path), 0)
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])

        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status in ('queued', 'running', 'done'):
                stage_task_mirror(conn, 'mirror_probe', 'job-4', owner_id='owner-a', actor_id='actor-a', status=status)
        with patch.object(self.registry, 'project_committed_state', side_effect=OSError('registry unavailable')):
            self.assertEqual(flush_task_outbox(path), 1)
        record = self.registry.list_tasks(owner_id='owner-a')[0]
        self.assertEqual(record.status, 'queued')
        self.assertEqual(record.actor_id, 'actor-a')
        with connect_sqlite(path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0], 2)
            conn.execute('UPDATE task_status_outbox SET retry_at=0')
        self.assertEqual(flush_task_outbox(path), 2)
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'done')
        history = self.registry.events(record.task_id, owner_id='owner-a')
        self.assertEqual([e['status'] for e in history], ['queued', 'running', 'done'])
        # A crash after registry delivery but before deleting the journal row
        # may replay a terminal receipt. It must not append a new event.
        self.assertTrue(self.project(path, 'job-4', 'done'))
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a'), history)
        self.assertEqual(flush_task_outbox(path), 0)

    def test_actor_conflicts_never_advance_or_acknowledge_a_receipt(self):
        bind_task_registry(self.registry)
        path = self.journal()
        self.assertTrue(self.project(path, 'actor-check', 'queued', actor_id='actor-a'))
        record = self.registry.list_tasks(owner_id='owner-a')[0]
        history = self.registry.events(record.task_id, owner_id='owner-a')
        for status in ('queued', 'running'):
            self.assertFalse(self.project(path, 'actor-check', status, actor_id='actor-b'))
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a'), history)
        with connect_sqlite(path) as conn:
            conn.execute('DELETE FROM task_status_outbox')
        for status in ('running', 'done'):
            self.assertTrue(self.project(path, 'actor-check', status, actor_id='actor-a'))
        self.assertFalse(self.project(path, 'actor-check', 'done', actor_id='actor-b'))
        final = self.registry.get(record.task_id, owner_id='owner-a')
        self.assertEqual((final.actor_id, final.status), ('actor-a', 'done'))

    def test_conflicting_actor_outbox_does_not_block_unrelated_task(self):
        bind_task_registry(self.registry)
        path = self.journal()
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for job, actor, status in (
                ('first', 'actor-a', 'queued'),
                ('first', 'actor-b', 'running'),
                ('first', 'actor-a', 'done'),
                ('second', 'actor-b', 'queued'),
                ('second', 'actor-b', 'running'),
            ):
                stage_task_mirror(conn, 'mirror_probe', job, owner_id='owner-a', actor_id=actor, status=status)
        self.assertEqual(flush_task_outbox(path), 3)
        records = self.registry.list_tasks(owner_id='owner-a', kind='mirror_probe')
        self.assertEqual(
            {(record.actor_id, record.status) for record in records}, {('actor-a', 'queued'), ('actor-b', 'running')}
        )
        with connect_sqlite(path) as conn:
            rows = conn.execute('SELECT actor_id,status FROM task_status_outbox ORDER BY seq').fetchall()
            self.assertEqual([tuple(row) for row in rows], [('actor-b', 'running'), ('actor-a', 'done')])
            conflicts = conn.execute('SELECT conflict_reason FROM task_status_outbox ORDER BY seq').fetchall()
            self.assertTrue(conflicts[0][0])
            self.assertEqual(conflicts[1][0], '')
            conn.execute('UPDATE task_status_outbox SET retry_at=0')
        # A quarantined conflict must not hammer the registry on each replay.
        with patch.object(self.registry, 'register', side_effect=AssertionError('conflict retried')):
            self.assertEqual(flush_task_outbox(path), 0)

    def test_conflict_reconciliation_rechecks_original_receipt(self):
        bind_task_registry(self.registry)
        path = self.journal('reconcile-domain.db')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status in ('queued', 'done'):
                stage_task_mirror(conn, 'mirror_probe', 'job', owner_id='owner-a', actor_id='actor-a', status=status)
        self.assertEqual(flush_task_outbox(path), 1)
        with connect_sqlite(path) as conn:
            row = conn.execute('SELECT seq,conflict_reason FROM task_status_outbox').fetchone()
        seq, reason = tuple(row)
        self.assertTrue(reason)
        self.assertFalse(reconcile_task_outbox_conflict(path, seq=seq, expected_reason='wrong'))
        self.assertFalse(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason))
        (record,) = self.registry.list_tasks(owner_id='owner-a')
        self.assertEqual(record.status, 'queued')
        # Simulate verified repair of the missing predecessor, not a bypass
        # of the quarantined receipt or an edit to its immutable identity.
        self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='running')
        self.assertTrue(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason))
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'done')
        with connect_sqlite(path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0], 0)

    def test_terminal_progress_conflict_retains_receipt(self):
        bind_task_registry(self.registry)
        path = self.journal('terminal-domain.db')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status, progress in (('queued', 0), ('running', 30), ('done', 60)):
                stage_task_mirror(
                    conn,
                    'mirror_probe',
                    'job',
                    owner_id='owner-a',
                    actor_id='actor-a',
                    status=status,
                    progress=progress,
                )
        self.assertEqual(flush_task_outbox(path), 3)
        (record,) = self.registry.list_tasks(owner_id='owner-a')
        history = self.registry.events(record.task_id, owner_id='owner-a')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for progress in (50, 60, 100):
                stage_task_mirror(
                    conn,
                    'mirror_probe',
                    'job',
                    owner_id='owner-a',
                    actor_id='actor-a',
                    status='done',
                    progress=progress,
                )
        self.assertEqual(flush_task_outbox(path), 2)
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').progress, 60)
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a'), history)
        with connect_sqlite(path) as conn:
            row = conn.execute(
                'SELECT seq,progress,conflict_reason FROM task_status_outbox',
            ).fetchone()
        self.assertEqual((row['progress'], row['conflict_reason']), (100, 'terminal progress conflict'))
        self.assertFalse(
            reconcile_task_outbox_conflict(
                path,
                seq=row['seq'],
                expected_reason=row['conflict_reason'],
            )
        )
        self.assertEqual(flush_task_outbox(path), 0)

    def test_conflict_reconciliation_lock_failure_retains_receipt(self):
        bind_task_registry(self.registry)
        path = self.journal('lock-domain.db')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status in ('queued', 'done'):
                stage_task_mirror(conn, 'mirror_probe', 'job', owner_id='owner-a', actor_id='actor-a', status=status)
        self.assertEqual(flush_task_outbox(path), 1)
        with connect_sqlite(path) as conn:
            row = conn.execute('SELECT seq,conflict_reason FROM task_status_outbox').fetchone()
        seq, reason = tuple(row)
        with patch('foundation.task_mirror.try_acquire_sync_lock', side_effect=OSError('lock unavailable')):
            self.assertFalse(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason))
        with connect_sqlite(path) as conn:
            retained = conn.execute('SELECT seq,conflict_reason FROM task_status_outbox').fetchone()
        self.assertEqual(tuple(retained), (seq, reason))

    def test_blocked_head_does_not_consume_other_tasks_replay_budget(self):
        bind_task_registry(self.registry)
        path = self.journal()
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status in ('queued', 'running', 'done'):
                stage_task_mirror(
                    conn, 'mirror_probe', 'blocked', owner_id='owner-a', actor_id='actor-a', status=status
                )
            stage_task_mirror(
                conn, 'mirror_probe', 'independent', owner_id='owner-b', actor_id='actor-b', status='queued'
            )
        register = self.registry.register

        def failing_registration(kind, **kwargs):
            if kwargs['owner_id'] == 'owner-a':
                raise OSError('temporarily unavailable')
            return register(kind, **kwargs)

        with patch.object(self.registry, 'register', side_effect=failing_registration):
            self.assertEqual(flush_task_outbox(path, limit=2), 1)
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])
        (record,) = self.registry.list_tasks(owner_id='owner-b')
        self.assertEqual(record.status, 'queued')
        with connect_sqlite(path) as conn:
            pending = conn.execute('SELECT status,retry_at FROM task_status_outbox ORDER BY seq').fetchall()
            self.assertEqual([row['status'] for row in pending], ['queued', 'running', 'done'])
            self.assertGreater(pending[0]['retry_at'], 0)
            self.assertEqual(pending[1]['retry_at'], 0)
            conn.execute('UPDATE task_status_outbox SET retry_at=0')
        self.assertEqual(flush_task_outbox(path), 3)
        (record,) = self.registry.list_tasks(owner_id='owner-a')
        self.assertEqual(record.status, 'done')

    def test_old_outbox_schema_is_upgraded_without_losing_receipts(self):
        bind_task_registry(self.registry)
        path = self.root / 'old-domain.db'
        with connect_sqlite(path) as conn:
            conn.execute("""CREATE TABLE task_status_outbox (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                task_id TEXT NOT NULL, owner_id TEXT NOT NULL, actor_id TEXT NOT NULL,
                status TEXT NOT NULL, progress INTEGER, retry_at INTEGER NOT NULL DEFAULT 0
            )""")
            conn.execute('BEGIN IMMEDIATE')
            stage_task_mirror(conn, 'mirror_probe', 'old', owner_id='owner-a', actor_id='actor-a', status='queued')
        self.assertEqual(flush_task_outbox(path), 1)
        (record,) = self.registry.list_tasks(owner_id='owner-a', kind='mirror_probe')
        self.assertEqual(record.status, 'queued')
        with connect_sqlite(path) as conn:
            self.assertIn('conflict_reason', [row[1] for row in conn.execute('PRAGMA table_info(task_status_outbox)')])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM task_status_outbox').fetchone()[0], 0)

    def test_unknown_status_does_not_create_a_registry_record(self):
        bind_task_registry(self.registry)
        path = self.journal()
        with self.assertRaises(ValueError):
            self.stage(path, 'invalid', 'not-a-status')
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])

    def test_unknown_kind_is_quarantined_not_retried(self):
        bind_task_registry(self.registry)
        path = self.journal()
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                """INSERT INTO task_status_outbox (kind,task_id,owner_id,actor_id,status)
                   VALUES('missing_kind','job-2','owner-a','actor-a','queued')"""
            )
        self.assertEqual(flush_task_outbox(path), 0)
        with connect_sqlite(path) as conn:
            self.assertEqual(
                conn.execute('SELECT conflict_reason FROM task_status_outbox').fetchone()[0],
                'unknown task contract',
            )

    def test_registry_rejects_account_task_without_actor(self):
        with self.assertRaises(TaskRegistryError):
            self.registry.register('mirror_probe', owner_id='owner-a', actor_id='', projection_only=True)
        with self.assertRaises(TaskRegistryError):
            self.registry.register('mirror_probe', owner_id='', actor_id='actor-a', projection_only=True)
        record, created = self.registry.register(
            'mirror_probe_system',
            owner_id='',
            actor_id='',
            projection_only=True,
        )
        self.assertTrue(created)
        self.assertEqual((record.owner_id, record.actor_id), ('', ''))

    def test_system_receipt_with_account_identity_is_rejected_and_quarantined(self):
        bind_task_registry(self.registry)
        path = self.journal('system-identity.db')
        for owner, actor in (('owner-a', ''), ('', 'actor-a'), ('owner-a', 'actor-a')):
            with self.assertRaisesRegex(ValueError, 'system task projection'):
                self.stage(path, 'sys-bad', 'queued', owner_id=owner, actor_id=actor, kind='mirror_probe_system')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                """INSERT INTO task_status_outbox (kind,task_id,owner_id,actor_id,status)
                   VALUES('mirror_probe_system','sys-bad','owner-a','','queued')"""
            )
        self.assertEqual(flush_task_outbox(path), 0)
        with connect_sqlite(path) as conn:
            reason = conn.execute('SELECT conflict_reason FROM task_status_outbox').fetchone()[0]
        self.assertEqual(reason, 'system task must not carry account identity')

    def test_capacity_error_is_transient_while_value_error_is_quarantined(self):
        bind_task_registry(self.registry)
        path = self.journal('classification.db')
        self.stage(path, 'quota-job', 'queued')
        with patch.object(self.registry, 'register', side_effect=TaskCapacityError('open task quota reached')):
            self.assertEqual(flush_task_outbox(path), 0)
        with connect_sqlite(path) as conn:
            row = conn.execute('SELECT retry_at, conflict_reason FROM task_status_outbox').fetchone()
            self.assertGreater(row['retry_at'], 0)
            self.assertEqual(row['conflict_reason'], '')
            conn.execute('UPDATE task_status_outbox SET retry_at=0')
        self.assertEqual(flush_task_outbox(path), 1)

        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                """INSERT INTO task_status_outbox (kind,task_id,owner_id,actor_id,status)
                   VALUES('mirror_probe','bad-value','owner-a','actor-a','queued')"""
            )
        with patch.object(self.registry, 'register', side_effect=ValueError('bad task payload')):
            self.assertEqual(flush_task_outbox(path), 0)
        with connect_sqlite(path) as conn:
            reason = conn.execute('SELECT conflict_reason FROM task_status_outbox').fetchone()[0]
        self.assertEqual(reason, 'bad task payload')

    def test_reconcile_requires_bound_registry_and_unblocks_trailing_receipts(self):
        bind_task_registry(self.registry)
        path = self.journal('reconcile-unbound.db')
        with connect_sqlite(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for status in ('queued', 'done', 'done'):
                stage_task_mirror(conn, 'mirror_probe', 'job', owner_id='owner-a', actor_id='actor-a', status=status)
        self.assertEqual(flush_task_outbox(path), 1)
        with connect_sqlite(path) as conn:
            seq, reason = conn.execute(
                'SELECT seq, conflict_reason FROM task_status_outbox ORDER BY seq LIMIT 1'
            ).fetchone()
        self.assertFalse(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=''))
        bind_task_registry(None)
        with self.assertRaisesRegex(TaskRegistryError, 'not available'):
            reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason)
        bind_task_registry(self.registry)
        (record,) = self.registry.list_tasks(owner_id='owner-a')
        self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='running')
        self.assertTrue(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason))
        with connect_sqlite(path) as conn:
            conn.execute('UPDATE task_status_outbox SET retry_at=0')
        self.assertEqual(flush_task_outbox(path), 1)
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'done')

    def test_reconcile_updates_conflict_reason_when_failure_cause_changes(self):
        bind_task_registry(self.registry)
        path = self.journal('reconcile-reason-change.db')
        self.assertTrue(self.project(path, 'job', 'queued', actor_id='actor-a'))
        (record,) = self.registry.list_tasks(owner_id='owner-a')
        self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='running')
        self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='done')
        self.stage(path, 'job', 'running', actor_id='actor-b')
        self.assertEqual(flush_task_outbox(path), 0)
        with connect_sqlite(path) as conn:
            seq, reason = conn.execute('SELECT seq, conflict_reason FROM task_status_outbox').fetchone()
        self.assertEqual(reason, 'actor conflict')
        with connect_sqlite(self.registry.path) as conn:
            conn.execute("UPDATE tasks SET actor_id='actor-b' WHERE task_id=?", (record.task_id,))
        self.assertFalse(reconcile_task_outbox_conflict(path, seq=seq, expected_reason=reason))
        with connect_sqlite(path) as conn:
            updated_reason = conn.execute(
                'SELECT conflict_reason FROM task_status_outbox WHERE seq=?', (seq,)
            ).fetchone()[0]
        self.assertEqual(updated_reason, 'terminal status conflict')

    def test_summarize_task_outbox_reports_pending_and_conflicted_counts(self):
        from foundation.task_mirror import summarize_task_outbox

        bind_task_registry(self.registry)
        path = self.journal('summary.db')
        self.assertTrue(self.project(path, 'job-ok', 'queued', actor_id='actor-a'))
        with patch('foundation.task_mirror._registry', None):
            self.stage(path, 'job-pending', 'queued', actor_id='actor-a')
        self.stage(path, 'job-ok', 'running', actor_id='actor-other')
        self.assertEqual(flush_task_outbox(path), 1)
        summary = summarize_task_outbox(path)
        self.assertEqual(summary['pending'], 1)
        self.assertEqual(summary['conflicted'], 1)
        self.assertEqual(summary['conflicts'][0]['conflict_reason'], 'actor conflict')

    def test_registered_outbox_discovery_and_flush(self):
        from foundation import task_mirror

        bind_task_registry(self.registry)
        with (
            patch.object(task_mirror, '_outbox_specs', []),
            patch.object(task_mirror, '_outbox_providers', []),
        ):
            task_mirror.register_task_outbox_path('domain/a.sqlite3')
            task_mirror.register_task_outbox_glob('by_user/*/b.sqlite3')
            db_a = self.journal('domain/a.sqlite3')
            db_b = self.journal('by_user/alice/b.sqlite3')
            with patch('foundation.task_mirror._registry', None):
                self.assertFalse(self.project(db_a, 'job-a', 'queued', actor_id='actor-a'))
                self.assertFalse(self.project(db_b, 'job-b', 'queued', actor_id='actor-a'))
            discovered = task_mirror.registered_task_outbox_paths(self.root)
            self.assertEqual(discovered, [db_a.resolve(), db_b.resolve()])
            self.assertEqual(task_mirror.flush_registered_task_outboxes(self.root), 2)
            self.assertEqual(len(self.registry.list_tasks(owner_id='owner-a')), 2)


if __name__ == '__main__':
    unittest.main()
