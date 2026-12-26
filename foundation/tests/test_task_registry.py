"""The durable task registry is the single record behind the task contracts."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from foundation.task_runtime import lifecycle as task_lifecycle
from foundation.task_runtime.execution import OwnedExecution
from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    register_task_kind,
    task_kind,
    unregister_task_kind,
)
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import (
    TaskCapacityError,
    TaskRecord,
    TaskRegistry,
    TaskRegistryConflictError,
    TaskRegistryError,
)


_REGISTRY_PROBE = TaskKindContract(
    kind='registry_probe',
    scope=TaskScope.ACCOUNT,
    transitions={'queued': {'running', 'cancelled'}, 'running': {'done', 'failed', 'cancelled'}},
    phases={
        'queued': TaskPhase.QUEUED,
        'running': TaskPhase.RUNNING,
        'done': TaskPhase.SUCCEEDED,
        'failed': TaskPhase.FAILED,
        'cancelled': TaskPhase.CANCELLED,
    },
    terminal=frozenset({'done', 'failed', 'cancelled'}),
    global_targets=frozenset({'failed', 'cancelled'}),
    cancellable=frozenset({'queued', 'running'}),
    progress_field='percent',
    idempotent_updates=True,
)
_STOP_PROBE = TaskKindContract(
    kind='stop_probe',
    scope=TaskScope.ACCOUNT,
    transitions={
        'queued': {'running', 'stopping', 'checkpoint'},
        'running': {'stopping', 'checkpoint', 'completed'},
        'checkpoint': {'completed', 'stopping'},
        'stopping': {'cancelled', 'completed'},
    },
    phases={
        'queued': TaskPhase.QUEUED,
        'running': TaskPhase.RUNNING,
        'checkpoint': TaskPhase.RUNNING,
        'stopping': TaskPhase.STOPPING,
        'completed': TaskPhase.SUCCEEDED,
        'cancelled': TaskPhase.CANCELLED,
        'failed': TaskPhase.FAILED,
    },
    terminal=frozenset({'completed', 'cancelled', 'failed'}),
    resumable=frozenset({'checkpoint'}),
    cancellable=frozenset({'queued', 'running', 'checkpoint'}),
    global_targets=frozenset({'failed'}),
)


def setUpModule():
    registry_patch = patch.dict(task_lifecycle._CONTRACTS)
    registry_patch.start()
    unittest.addModuleCleanup(registry_patch.stop)
    register_task_kind(_REGISTRY_PROBE)
    register_task_kind(_STOP_PROBE)


class TaskRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')

    def tearDown(self):
        self.temp.cleanup()

    def _register(self, key='request-1', owner='owner-a'):
        record, created = self.registry.register(
            'registry_probe',
            owner_id=owner,
            actor_id=owner,
            key=key,
        )
        self.assertTrue(created)
        return record

    def test_same_request_returns_the_same_task(self):
        first = self._register()
        again, created = self.registry.register(
            'registry_probe',
            owner_id='owner-a',
            actor_id='owner-a',
            key='request-1',
        )
        self.assertFalse(created)
        self.assertEqual(again.task_id, first.task_id)
        self.assertEqual(len(self.registry.list_tasks(owner_id='owner-a', kind='registry_probe')), 1)

    def test_execution_is_private_to_creator_and_bound_to_task_generation(self):
        first = self._register('first')
        second = self._register('second')
        self.assertIsNotNone(first.execution)
        self.assertIsNotNone(second.execution)
        self.assertNotEqual(first.execution.token, second.execution.token)
        self.assertIsNone(self.registry.get(first.task_id, owner_id='owner-a').execution)
        self.assertNotIn('execution', first.as_dict())
        repeated, created = self.registry.register(
            'registry_probe', owner_id='owner-a', actor_id='owner-a', key='first'
        )
        self.assertFalse(created)
        self.assertIsNone(repeated.execution)
        for execution in (None, second.execution, replace(first.execution, generation=2)):
            self.assertFalse(self.registry.refresh_lease(first.task_id, owner_id='owner-a', execution=execution))
            with self.assertRaisesRegex(TaskRegistryError, 'execution fence'):
                self.registry.update(first.task_id, owner_id='owner-a', execution=execution, status='running')
        self.assertEqual(self.registry.get(first.task_id, owner_id='owner-a').status, 'queued')
        self.registry.update(first.task_id, owner_id='owner-a', execution=first.execution, status='running')

    def test_owned_execution_cancel_failure_revokes_handle(self):
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)
        handle = OwnedExecution('registry_probe', 'owner-a', 'actor-a')
        handle.open()
        self.assertTrue(handle.engaged)
        try:
            with (
                patch.object(self.registry, 'cancel', side_effect=TaskRegistryError('execution fence lost')),
                self.assertRaisesRegex(TaskRegistryError, 'execution fence lost'),
            ):
                handle.request_cancel()
            self.assertFalse(handle.engaged)
            with self.assertRaisesRegex(TaskRegistryError, 'fence is no longer current'):
                handle.mark('running')
            with self.assertRaisesRegex(TaskRegistryError, 'fence is no longer current'):
                handle.request_cancel()
            self.assertEqual(self.registry.get(handle.task_id, owner_id='owner-a').status, 'queued')
        finally:
            handle._stop_heartbeat()

    def test_normalized_idempotency_key_cannot_bypass_exact_owner_scope(self):
        first = self._register()
        with self.assertRaisesRegex(TaskRegistryError, 'different principal'):
            self.registry.register('registry_probe', owner_id='owner-a ', actor_id='owner-a ', key='request-1')
        self.assertIsNone(self.registry.get(first.task_id, owner_id='owner-a '))
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a '), [])
        self.assertEqual(self.registry.get(first.task_id, owner_id='owner-a'), first)

    def test_idempotency_cannot_cross_creator_identity(self):
        first, created = self.registry.register(
            'registry_probe',
            owner_id='owner-a',
            actor_id='actor-a',
            key='delegated',
        )
        self.assertTrue(created)
        for actor in ('actor-b', ''):
            with self.assertRaisesRegex(TaskRegistryError, 'different actor|explicit Owner and Actor'):
                self.registry.register(
                    'registry_probe',
                    owner_id='owner-a',
                    actor_id=actor,
                    key='delegated',
                )
        repeated, created = self.registry.register(
            'registry_probe',
            owner_id='owner-a',
            actor_id='actor-a',
            key='delegated',
        )
        self.assertFalse(created)
        self.assertEqual(repeated.task_id, first.task_id)
        self.assertEqual(repeated.actor_id, 'actor-a')
        self.assertIsNone(repeated.execution)

    def test_strict_domain_projection_progress_is_not_a_state_transition(self):
        kind = 'registry_strict_projection_probe'
        register_task_kind(
            replace(
                task_kind('registry_probe'),
                kind=kind,
                idempotent_updates=False,
            )
        )
        self.addCleanup(unregister_task_kind, kind)
        record, _ = self.registry.register(
            kind,
            owner_id='owner-a',
            actor_id='owner-a',
            status='running',
            projection_only=True,
        )
        updated = self.registry.project_committed_state(
            record.task_id,
            owner_id='owner-a',
            progress=60,
        )
        self.assertEqual(updated.progress, 60)
        events = self.registry.events(record.task_id, owner_id='owner-a')
        for progress in (30, 60):
            self.assertEqual(
                self.registry.project_committed_state(
                    record.task_id,
                    owner_id='owner-a',
                    progress=progress,
                ).progress,
                60,
            )
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a'), events)
        with self.assertRaises(TaskRegistryError):
            self.registry.project_committed_state(
                record.task_id,
                owner_id='owner-a',
                status='queued',
            )

    def test_open_quota_is_atomic_across_registry_instances(self):
        other = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        gate = Barrier(2)

        def register_one(registry, owner):
            gate.wait(timeout=5)
            try:
                record, created = registry.register(
                    'registry_probe',
                    owner_id=owner,
                    actor_id=owner,
                    key='same',
                    max_open=1,
                )
                self.assertTrue(created)
                return record
            except TaskCapacityError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(register_one, self.registry, 'owner-a')
            second = pool.submit(register_one, other, 'owner-b')
            records = [first.result(timeout=10), second.result(timeout=10)]
        winners = [record for record in records if record is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.registry.count_open('registry_probe'), 1)
        winner = winners[0]
        repeated, created = other.register(
            'registry_probe',
            owner_id=winner.owner_id,
            actor_id=winner.actor_id,
            key='same',
            max_open=1,
        )
        self.assertFalse(created)
        self.assertEqual(repeated.task_id, winner.task_id)
        self.registry.cancel(winner.task_id, owner_id=winner.owner_id)
        self.assertEqual(self.registry.count_open('registry_probe'), 0)
        _, created = other.register(
            'registry_probe',
            owner_id='owner-c',
            actor_id='owner-c',
            key='new',
            max_open=1,
        )
        self.assertTrue(created)

    def test_progress_is_monotonic_and_terminal_is_frozen(self):
        record = self._register()
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', status='running', progress=60
        )
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', progress=25
        )  # late callback
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').progress, 60)

        self.registry.update(
            record.task_id,
            execution=record.execution,
            owner_id='owner-a',
            status='done',
            progress=100,
            result={'rows': 3},
        )
        final = self.registry.get(record.task_id, owner_id='owner-a')
        self.assertTrue(final.terminal)
        self.assertEqual(final.result, {'rows': 3})
        events = self.registry.events(record.task_id, owner_id='owner-a')
        for _ in range(100):
            self.assertEqual(
                self.registry.update(
                    record.task_id,
                    execution=record.execution,
                    owner_id='owner-a',
                    status='done',
                    progress=100,
                    result={'rows': 3},
                ),
                final,
            )
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a'), events)
        with self.assertRaises(TaskRegistryError):
            self.registry.update(
                record.task_id, execution=record.execution, owner_id='owner-a', status='done', result={'rows': 4}
            )
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a'), final)
        with self.assertRaises(TaskRegistryError):
            self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')

    def test_registration_progress_and_event_use_the_native_field(self):
        record, created = self.registry.register(
            'registry_probe', owner_id='owner-a', actor_id='owner-a', payload={'percent': 25}
        )
        self.assertTrue(created)
        self.assertEqual(record.progress, 25)
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a')[0]['progress'], 25)

    def test_invalid_initial_status_is_not_persisted(self):
        for status in ('unknown', 'done'):
            with self.assertRaises(TaskRegistryError):
                self.registry.register('registry_probe', owner_id='owner-a', actor_id='owner-a', status=status)
        self.assertEqual(self.registry.list_tasks(owner_id='owner-a'), [])

    def test_contract_rejects_an_unknown_transition(self):
        record = self._register()
        with self.assertRaises(TaskRegistryError):
            self.registry.update(
                record.task_id, execution=record.execution, owner_id='owner-a', status='done'
            )  # queued -> done is not allowed

    def test_owner_scoped_reads_and_writes(self):
        record = self._register(owner='owner-a')
        self.assertIsNone(self.registry.get(record.task_id, owner_id='owner-b'))
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-b'), [])
        self.assertTrue(self.registry.events(record.task_id, owner_id='owner-a'))
        with self.assertRaises(TaskRegistryError):
            self.registry.update(record.task_id, execution=record.execution, status='running', owner_id='owner-b')

    def test_events_are_recorded_in_order(self):
        record = self._register()
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', status='running', progress=40
        )
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', status='done', progress=100
        )
        history = self.registry.events(record.task_id, owner_id='owner-a')
        self.assertEqual([event['status'] for event in history], ['queued', 'running', 'done'])
        self.assertEqual([event['progress'] for event in history[1:]], [40, 100])
        self.assertEqual(self.registry.events(record.task_id, owner_id='owner-a', after=history[1]['seq']), history[2:])

    def test_cancel_uses_the_contract_cancellable_set(self):
        queued = self._register(key='queued-cancel')
        with self.assertRaises(TaskRegistryError):
            self.registry.cancel(queued.task_id, owner_id='owner-b')
        self.assertEqual(self.registry.get(queued.task_id, owner_id='owner-a').status, 'queued')
        self.assertEqual(self.registry.cancel(queued.task_id, owner_id='owner-a').status, 'cancelled')
        with self.assertRaises(TaskRegistryError):
            self.registry.cancel(queued.task_id, owner_id='owner-a')  # terminal tasks are not cancellable

        running = self._register(key='running-no-stopping')
        self.registry.update(running.task_id, execution=running.execution, owner_id='owner-a', status='running')
        with self.assertRaisesRegex(TaskRegistryError, 'stopping transition'):
            self.registry.cancel(running.task_id, owner_id='owner-a')
        self.assertEqual(self.registry.get(running.task_id, owner_id='owner-a').status, 'running')

    def _detach_executor(
        self, task_id, *, process_id='999999999', process_start='1', lease='9999-01-01T00:00:00+00:00'
    ):
        from foundation.storage.database import connect_sqlite

        with connect_sqlite(self.registry.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE tasks SET process_id=?, process_start=?, lease_expires_at=? WHERE task_id=?',
                (process_id, process_start, lease, task_id),
            )

    def test_inherited_executor_tokens_cannot_renew_another_pid_lease(self):
        from foundation.storage.database import connect_readonly

        record = self._register(key='foreign-pid')
        lease = '2000-01-01T00:00:00+00:00'
        self._detach_executor(record.task_id, lease=lease)
        self.registry.refresh_lease(record.task_id, execution=record.execution, owner_id='owner-a')
        with self.assertRaisesRegex(TaskRegistryError, 'execution fence'):
            self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'queued')
        # Domain receipts must never advance an executor-owned task, even
        # when the receipt names the correct Owner.
        with self.assertRaises(TaskRegistryError):
            self.registry.project_committed_state(record.task_id, owner_id='owner-b', status='running')
        with self.assertRaisesRegex(TaskRegistryError, 'executor-owned'):
            self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='running')
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'queued')
        with connect_readonly(self.registry.path) as conn:
            row = conn.execute('SELECT lease_expires_at FROM tasks WHERE task_id=?', (record.task_id,)).fetchone()
        self.assertEqual(row['lease_expires_at'], lease)

    def test_idempotency_cannot_cross_execution_modes(self):
        for projection_only in (False, True):
            key = f'mode-{projection_only}'
            record, created = self.registry.register(
                'registry_probe',
                owner_id='owner-a',
                actor_id='owner-a',
                key=key,
                projection_only=projection_only,
            )
            self.assertTrue(created)
            with self.assertRaisesRegex(TaskRegistryError, 'different execution mode'):
                self.registry.register(
                    'registry_probe',
                    owner_id='owner-a',
                    actor_id='owner-a',
                    key=key,
                    projection_only=not projection_only,
                )
            same, created = self.registry.register(
                'registry_probe',
                owner_id='owner-a',
                actor_id='owner-a',
                key=key,
                projection_only=projection_only,
            )
            self.assertFalse(created)
            self.assertEqual(same.task_id, record.task_id)

    def test_domain_projection_cannot_acquire_execution_or_cancel_directly(self):
        from foundation.storage.database import connect_readonly

        record, created = self.registry.register(
            'registry_probe',
            owner_id='owner-a',
            actor_id='owner-a',
            key='domain-projection',
            projection_only=True,
        )
        self.assertTrue(created)
        with connect_readonly(self.registry.path) as conn:
            row = conn.execute(
                'SELECT process_id,executor_id,fence_token,process_start,lease_expires_at FROM tasks WHERE task_id=?',
                (record.task_id,),
            ).fetchone()
            self.assertEqual(tuple(row), ('', '', '', '', ''))
        self.assertFalse(self.registry.refresh_lease(record.task_id, execution=record.execution, owner_id='owner-a'))
        with self.assertRaisesRegex(TaskRegistryError, 'domain-owned'):
            self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')
        with self.assertRaisesRegex(TaskRegistryError, 'domain-owned'):
            self.registry.cancel(record.task_id, owner_id='owner-a')
        self.assertEqual(self.registry.reconcile_interrupted(), [])
        self.registry.project_committed_state(record.task_id, owner_id='owner-a', status='running')
        self.assertEqual(self.registry.reconcile_interrupted(), [])
        final = self.registry.project_committed_state(
            record.task_id,
            owner_id='owner-a',
            status='done',
        )
        self.assertEqual(final.status, 'done')

    def test_expired_executor_lease_cannot_be_revived(self):
        from foundation.storage.database import connect_sqlite

        record = self._register(key='expired-executor')
        self.assertTrue(self.registry.refresh_lease(record.task_id, execution=record.execution, owner_id='owner-a'))
        self.assertFalse(self.registry.refresh_lease(record.task_id, execution=record.execution, owner_id='owner-b'))
        deadline = '2000-01-01T00:00:00+00:00'
        with connect_sqlite(self.registry.path) as conn:
            conn.execute('UPDATE tasks SET lease_expires_at=? WHERE task_id=?', (deadline, record.task_id))
        self.assertFalse(self.registry.refresh_lease(record.task_id, execution=record.execution, owner_id='owner-a'))
        with self.assertRaisesRegex(TaskRegistryError, 'execution lease expired'):
            self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'queued')
        with connect_sqlite(self.registry.path) as conn:
            stored = conn.execute('SELECT lease_expires_at FROM tasks WHERE task_id=?', (record.task_id,)).fetchone()
        self.assertEqual(stored['lease_expires_at'], deadline)

    def test_restart_event_preserves_last_committed_progress(self):
        record = self._register(key='interrupted-progress')
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', status='running', progress=45
        )
        self._detach_executor(record.task_id)
        self.assertEqual(self.registry.reconcile_interrupted(), [record.task_id])
        stored = self.registry.get(record.task_id, owner_id='owner-a')
        event = self.registry.events(record.task_id, owner_id='owner-a')[-1]
        self.assertEqual((stored.status, stored.progress), ('failed', 45))
        self.assertEqual((event['status'], event['progress']), ('failed', 45))

    def test_live_owner_is_not_interrupted(self):
        running = self._register(key='still-running')
        self.registry.update(running.task_id, execution=running.execution, owner_id='owner-a', status='running')
        self.assertEqual(self.registry.reconcile_interrupted(), [])
        self.assertEqual(self.registry.get(running.task_id, owner_id='owner-a').status, 'running')

    def test_restart_reconciliation_never_revives_a_terminal_task(self):
        running = self._register(key='still-running')
        self.registry.update(running.task_id, execution=running.execution, owner_id='owner-a', status='running')
        finished = self._register(key='finished')
        self.registry.update(finished.task_id, execution=finished.execution, owner_id='owner-a', status='running')
        self.registry.update(
            finished.task_id, execution=finished.execution, owner_id='owner-a', status='done', progress=100
        )
        self._detach_executor(running.task_id)

        interrupted = self.registry.reconcile_interrupted()
        self.assertEqual(interrupted, [running.task_id])
        reopened = self.registry.get(running.task_id, owner_id='owner-a')
        self.assertEqual((reopened.status, reopened.error), ('failed', 'controller_restart'))
        self.assertTrue(reopened.terminal)
        self.assertEqual(self.registry.get(finished.task_id, owner_id='owner-a').status, 'done')
        self.assertEqual(self.registry.reconcile_interrupted(), [])

    def test_reused_pid_is_not_treated_as_the_original_executor(self):
        import os
        from pathlib import Path

        if not Path(f'/proc/{os.getpid()}/stat').is_file():
            self.skipTest('process start token requires /proc')
        running = self._register(key='reused-pid')
        self.registry.update(running.task_id, execution=running.execution, owner_id='owner-a', status='running')
        self._detach_executor(running.task_id, process_id=str(os.getpid()), process_start='0')
        self.assertEqual(self.registry.reconcile_interrupted(), [running.task_id])
        self.assertEqual(self.registry.get(running.task_id, owner_id='owner-a').status, 'failed')

    def test_records_survive_a_new_owner_instance(self):
        record = self._register()
        self.registry.update(
            record.task_id, execution=record.execution, owner_id='owner-a', status='running', progress=55
        )
        reopened = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        stored: TaskRecord = reopened.get(record.task_id, owner_id='owner-a')
        self.assertEqual((stored.status, stored.progress, stored.phase), ('running', 55, TaskPhase.RUNNING))

    def test_registry_path_is_built_from_the_data_root(self):
        from foundation.task_runtime.registry import default_registry_path

        self.assertEqual(default_registry_path('/data'), Path('/data/tasks/task_registry.db'))


class CancellationAndReclaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')

    def tearDown(self):
        self.temp.cleanup()

    def _register(self, key='stop-1'):
        record, created = self.registry.register(
            'stop_probe',
            owner_id='owner-a',
            actor_id='actor-a',
            key=key,
        )
        self.assertTrue(created)
        return record

    def _detach(self, task_id):
        from foundation.storage.database import connect_sqlite

        with connect_sqlite(self.registry.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE tasks SET process_id=?, process_start=? WHERE task_id=?',
                ('999999999', '1', task_id),
            )

    def test_stop_confirmation_requires_prior_stop_request(self):
        record = self._register()
        self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')
        with self.assertRaisesRegex(TaskRegistryError, 'pending stop request'):
            self.registry.confirm_stopped(
                record.task_id,
                owner_id='owner-a',
                execution=record.execution,
                outcome='completed',
            )
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'running')
        self.registry.cancel(record.task_id, owner_id='owner-a')
        completed = self.registry.confirm_stopped(
            record.task_id,
            owner_id='owner-a',
            execution=record.execution,
            outcome='completed',
        )
        self.assertEqual(completed.status, 'completed')
        with self.assertRaisesRegex(TaskRegistryError, 'pending stop request'):
            self.registry.confirm_stopped(
                record.task_id,
                owner_id='owner-a',
                execution=record.execution,
                outcome='completed',
            )

    def test_cancel_request_stays_open_until_stop_is_confirmed(self):
        record = self._register()
        self.registry.update(record.task_id, execution=record.execution, owner_id='owner-a', status='running')
        requested = self.registry.cancel(record.task_id, owner_id='owner-a')
        self.assertEqual(requested.status, 'stopping')
        self.assertIsNone(requested.finished_at)
        self.assertEqual(self.registry.count_open('stop_probe'), 1)
        repeated = self.registry.cancel(record.task_id, owner_id='owner-a')
        self.assertEqual(repeated.status, 'stopping')
        with self.assertRaises(TaskRegistryError):
            self.registry.confirm_stopped(
                record.task_id,
                owner_id='owner-a',
                execution=None,
                outcome='cancelled',
            )
        confirmed = self.registry.confirm_stopped(
            record.task_id,
            owner_id='owner-a',
            execution=record.execution,
            outcome='cancelled',
        )
        self.assertEqual(confirmed.status, 'cancelled')
        self.assertIsNotNone(confirmed.finished_at)
        self.assertEqual(self.registry.count_open('stop_probe'), 0)
        reasons = [event['detail'].get('reason') for event in self.registry.events(record.task_id, owner_id='owner-a')]
        self.assertEqual(reasons[-2:], ['cancel_requested', 'stop_confirmed'])

    def test_old_executor_cannot_cancel_reclaimed_checkpoint(self):
        record = self._register('stale-cancel')
        self.registry.update(
            record.task_id,
            execution=record.execution,
            owner_id='owner-a',
            status='checkpoint',
        )
        self._detach(record.task_id)
        reclaimed = self.registry.reclaim_execution(
            record.task_id,
            owner_id='owner-a',
            actor_id='actor-a',
        )
        with self.assertRaisesRegex(TaskRegistryError, 'execution fence'):
            self.registry.cancel(
                record.task_id,
                owner_id='owner-a',
                execution=record.execution,
            )
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'checkpoint')
        requested = self.registry.cancel(
            record.task_id,
            owner_id='owner-a',
            execution=reclaimed.execution,
        )
        self.assertEqual(requested.status, 'stopping')
        self.registry.confirm_stopped(
            record.task_id,
            owner_id='owner-a',
            execution=reclaimed.execution,
        )

    def test_resumable_checkpoint_survives_restart_and_rejects_the_old_fence(self):
        record = self._register()
        self.registry.update(
            record.task_id,
            execution=record.execution,
            owner_id='owner-a',
            status='checkpoint',
            result={'summary': {'total': 2}},
        )
        self._detach(record.task_id)
        self.assertEqual(self.registry.reconcile_interrupted(kind='stop_probe'), [])
        self.assertEqual(self.registry.get(record.task_id, owner_id='owner-a').status, 'checkpoint')
        with self.assertRaisesRegex(TaskRegistryError, 'different actor'):
            self.registry.reclaim_execution(record.task_id, owner_id='owner-a', actor_id='actor-b')
        reclaimed = self.registry.reclaim_execution(record.task_id, owner_id='owner-a', actor_id='actor-a')
        self.assertEqual(reclaimed.attempt, 2)
        self.assertEqual(reclaimed.execution.generation, 2)
        self.assertEqual(reclaimed.result['summary']['total'], 2)
        with self.assertRaisesRegex(TaskRegistryError, 'execution fence'):
            self.registry.update(
                record.task_id,
                execution=record.execution,
                owner_id='owner-a',
                status='completed',
            )
        finished = self.registry.update(
            record.task_id,
            execution=reclaimed.execution,
            owner_id='owner-a',
            status='completed',
        )
        self.assertEqual(finished.status, 'completed')
        live = self._register('live')
        self.registry.update(live.task_id, execution=live.execution, owner_id='owner-a', status='checkpoint')
        with self.assertRaisesRegex(TaskRegistryError, 'still live'):
            self.registry.reclaim_execution(live.task_id, owner_id='owner-a', actor_id='actor-a')

    def test_system_scope_rejects_account_identity_and_reclaim_requires_actor(self):
        register_task_kind(
            TaskKindContract(
                kind='registry_system_probe',
                scope=TaskScope.SYSTEM,
                transitions={'queued': {'running'}, 'running': {'done'}},
                phases={'queued': TaskPhase.QUEUED, 'running': TaskPhase.RUNNING, 'done': TaskPhase.SUCCEEDED},
                terminal=frozenset({'done'}),
            )
        )
        self.addCleanup(unregister_task_kind, 'registry_system_probe')
        self.assertTrue(issubclass(TaskRegistryConflictError, TaskRegistryError))
        for owner, actor in (('owner-a', ''), ('', 'actor-a'), ('owner-a', 'actor-a')):
            with self.assertRaisesRegex(TaskRegistryError, 'system task must not carry Owner or Actor'):
                self.registry.register('registry_system_probe', owner_id=owner, actor_id=actor)
        record, created = self.registry.register('registry_system_probe')
        self.assertTrue(created)
        self.assertEqual((record.owner_id, record.actor_id), ('', ''))

        resumable = self._register('reclaim-actor')
        self.registry.update(
            resumable.task_id,
            execution=resumable.execution,
            owner_id='owner-a',
            status='checkpoint',
        )
        self._detach(resumable.task_id)
        with self.assertRaisesRegex(TaskRegistryError, 'explicit Actor'):
            self.registry.reclaim_execution(resumable.task_id, owner_id='owner-a', actor_id='')


class DomainFenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        register_task_kind(
            TaskKindContract(
                kind='domain_fence_probe',
                scope=TaskScope.ACCOUNT,
                transitions={'uploaded': {'analyzing'}, 'analyzing': {'analyzing', 'completed'}, 'completed': set()},
                phases={
                    'uploaded': TaskPhase.QUEUED,
                    'analyzing': TaskPhase.RUNNING,
                    'completed': TaskPhase.SUCCEEDED,
                },
                terminal=frozenset({'completed'}),
                resumable=frozenset({'uploaded', 'analyzing'}),
            )
        )
        self.addCleanup(unregister_task_kind, 'domain_fence_probe')

    def tearDown(self):
        self.temp.cleanup()

    def _project(self, key='apk-1'):
        record, created = self.registry.register(
            'domain_fence_probe',
            owner_id='owner-a',
            actor_id='actor-a',
            key=key,
            status='uploaded',
            projection_only=True,
        )
        self.assertTrue(created)
        self.assertIsNone(record.execution)
        return record

    def test_projection_fence_is_issued_once_per_generation_and_rejects_a_forged_token(self):
        record = self._project()
        first = self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=1,
        )
        repeated = self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=1,
        )
        self.assertEqual(first, repeated)
        self.assertTrue(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', generation=1, token=first.token,
        ))
        self.assertFalse(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', generation=1, token='forged-token',
        ))
        second = self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=2,
        )
        self.assertEqual(second.generation, 2)
        self.assertNotEqual(second.token, first.token)
        self.assertFalse(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', generation=1, token=first.token,
        ))
        self.assertTrue(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', generation=2, token=second.token,
        ))
        with self.assertRaisesRegex(TaskRegistryError, 'not the next attempt'):
            self.registry.issue_domain_fence(
                record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=4,
            )
        with self.assertRaises(TaskRegistryConflictError):
            self.registry.issue_domain_fence(
                record.task_id, owner_id='owner-a', actor_id='other-actor', expected_generation=3,
            )
        with self.assertRaisesRegex(TaskRegistryError, 'explicit Actor'):
            self.registry.issue_domain_fence(
                record.task_id, owner_id='owner-a', actor_id='', expected_generation=3,
            )

    def test_executor_owned_row_does_not_take_a_domain_fence(self):
        record, _created = self.registry.register(
            'domain_fence_probe', owner_id='owner-a', actor_id='actor-a', key='live', status='uploaded',
        )
        with self.assertRaisesRegex(TaskRegistryError, 'executor-owned'):
            self.registry.issue_domain_fence(
                record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=1,
            )

    def test_first_fence_adopts_a_domain_generation_counted_before_the_issuer(self):
        record = self._project('legacy')
        issued = self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=4,
        )
        self.assertEqual(issued.generation, 4)
        self.assertTrue(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', generation=4, token=issued.token,
        ))

    def test_projection_state_reports_the_current_attempt_and_refuses_foreign_owners(self):
        record = self._project('projection-state')
        self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=1,
        )
        state = self.registry.domain_projection_state(record.task_id, owner_id='owner-a')
        self.assertEqual(state['generation'], 1)
        self.assertTrue(state['fence_token'])
        self.assertIsNone(self.registry.domain_projection_state(record.task_id, owner_id='owner-b'))
        missing = self.registry.domain_projection_state('no-such-task', owner_id='owner-a')
        self.assertIsNone(missing)

    def test_projection_state_fails_closed_when_database_cannot_open(self):
        from unittest.mock import patch

        with patch("foundation.task_runtime.registry.connect_readonly", side_effect=OSError("unavailable")):
            self.assertIsNone(self.registry.domain_projection_state("task", owner_id="owner-a"))

    def test_domain_fence_verification_fails_closed_on_storage_failure(self):
        from unittest.mock import patch

        record = self._project('unavailable-fence')
        issued = self.registry.issue_domain_fence(
            record.task_id, owner_id='owner-a', actor_id='actor-a', expected_generation=1,
        )
        kwargs = {'generation': issued.generation, 'token': issued.token}
        self.assertFalse(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-b', **kwargs,
        ))
        with patch("foundation.task_runtime.registry.connect_readonly", side_effect=OSError("unavailable")):
            self.assertFalse(self.registry.domain_fence_matches(
                record.task_id, owner_id='owner-a', **kwargs,
            ))
        self.assertTrue(self.registry.domain_fence_matches(
            record.task_id, owner_id='owner-a', **kwargs,
        ))

    def test_projection_state_is_none_for_an_executor_owned_row(self):
        record, _created = self.registry.register(
            'domain_fence_probe', owner_id='owner-a', actor_id='actor-a', key='live-state',
            status='uploaded',
        )
        self.assertIsNone(self.registry.domain_projection_state(record.task_id, owner_id='owner-a'))


if __name__ == '__main__':
    unittest.main()
