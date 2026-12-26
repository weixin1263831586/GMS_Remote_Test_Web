"""Serial capture keeps the stop request open until the reader thread exits."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from features.devices.serial.service import SerialConsoleService
from features.devices.serial.task_contract import begin_device_log, capture_execution_current, finish_device_log
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


class DeviceLogTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        bind_task_registry(self.registry)
        self.service = SerialConsoleService(
            Path(self.temp.name),
            udev_context_factory=lambda: None,
        )
        self.service._ensure_worker = lambda _key: None
        self.service._stop_worker = lambda _key: None
        self.service.store.upsert(
            'ttyUSB0',
            {
                'label': 'board',
                'baudrate': 115200,
                'capture_enabled': False,
                'newline': 'cr',
            },
        )

    def tearDown(self):
        from foundation.diagnosis import bind_diagnosis_repository

        bind_diagnosis_repository(None)
        finish_device_log('ttyUSB0', worker_stopped=True)
        bind_task_registry(None)
        self.temp.cleanup()

    def test_stop_is_not_complete_while_the_reader_is_alive(self):
        self.service._worker_stopped = lambda _key: False
        started = self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        self.assertTrue(started['capture_enabled'])
        self.assertTrue(started.get('capture_task_id'))
        record = self.registry.list_tasks(owner_id='owner-a', kind='device_log')[0]
        self.assertEqual(record.status, 'running')
        self.assertEqual(record.actor_id, 'actor-a')
        stopped = self.service.set_capture('ttyUSB0', False, owner_id='owner-a', actor_id='actor-a')
        self.assertFalse(stopped['capture_enabled'])
        pending = self.registry.get(record.task_id, owner_id='owner-a')
        self.assertEqual(pending.status, 'stopping')
        self.assertIsNone(pending.finished_at)
        self.service._worker_stopped = lambda _key: True
        self.service._close_capture_task('ttyUSB0')
        confirmed = self.registry.get(record.task_id, owner_id='owner-a')
        self.assertEqual(confirmed.status, 'completed')
        self.assertIsNotNone(confirmed.finished_at)
        self.assertEqual(self.registry.list_tasks(owner_id='', kind='device_log'), [])

    def test_stop_pending_cannot_be_restarted_by_another_actor(self):
        self.service._worker_stopped = lambda _key: False
        self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        self.service.set_capture('ttyUSB0', False, owner_id='owner-a', actor_id='actor-a')
        with self.assertRaises(ApiError) as conflict:
            self.service.set_capture('ttyUSB0', True, owner_id='owner-b', actor_id='actor-b')
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertFalse(self.service.store.get('ttyUSB0')['capture_enabled'])
        self.assertEqual(self.registry.list_tasks(owner_id='owner-b', kind='device_log'), [])

    def test_bound_registry_requires_explicit_capture_identity(self):
        with self.assertRaises(ApiError) as forbidden:
            self.service.set_capture('ttyUSB0', True)
        self.assertEqual(forbidden.exception.status_code, 403)
        self.assertFalse(self.service.store.get('ttyUSB0')['capture_enabled'])

    def test_failed_binding_write_compensates_the_capture_registration(self):
        with patch.object(self.service.store, 'upsert', side_effect=OSError('disk unavailable')), \
                self.assertRaises(OSError):
            self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        self.assertFalse(self.service.store.get('ttyUSB0')['capture_enabled'])
        records = self.registry.list_tasks(owner_id='owner-a', kind='device_log')
        self.assertEqual([record.status for record in records], ['failed'])
        self.assertEqual(records[0].error, 'binding_write_failed')
        handle = begin_device_log('ttyUSB0', 'owner-a', 'actor-a')
        self.assertNotEqual(handle.task_id, records[0].task_id)


    def test_persisted_enabled_binding_without_execution_is_not_capture_authority(self):
        self.service.store.upsert('ttyUSB0', {
            'label': 'board', 'baudrate': 115200, 'capture_enabled': True, 'newline': 'cr',
            'capture_task_id': 'stale-task', 'capture_owner_id': 'owner-a',
            'capture_actor_id': 'actor-a',
        })
        self.assertFalse(self.service._desired('ttyUSB0'))
        self.assertFalse(capture_execution_current('ttyUSB0', 'stale-task'))
        self.service._physical_ports = lambda: []
        with patch('features.devices.serial.service.pyudev.Monitor.from_netlink', side_effect=OSError):
            self.service.start()
        binding = self.service.store.get('ttyUSB0')
        self.assertNotEqual(binding['capture_task_id'], 'stale-task')
        self.assertTrue(self.service._desired('ttyUSB0'))
        record = self.registry.get(binding['capture_task_id'], owner_id='owner-a')
        self.assertEqual((record.actor_id, record.status), ('actor-a', 'running'))

    def test_revoked_fence_blocks_log_append_before_next_heartbeat(self):
        started = self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        task_id = started['capture_task_id']
        runtime = self.service._runtime('ttyUSB0')
        with connect_sqlite(self.registry.path) as conn:
            token = conn.execute(
                "SELECT fence_token FROM tasks WHERE task_id=?", (task_id,),
            ).fetchone()[0]
            conn.execute("UPDATE tasks SET fence_token='revoked' WHERE task_id=?", (task_id,))
        try:
            with patch.object(self.service, '_append_log') as append:
                self.service._record_data('ttyUSB0', runtime, b'blocked')
                append.assert_not_called()
            self.assertFalse(capture_execution_current('ttyUSB0', task_id))
        finally:
            with connect_sqlite(self.registry.path) as conn:
                conn.execute("UPDATE tasks SET fence_token=? WHERE task_id=?", (token, task_id))
        with patch.object(self.service, '_append_log') as append:
            self.service._record_data('ttyUSB0', runtime, b'allowed')
            append.assert_called_once_with('ttyUSB0', runtime, b'allowed')

    def test_registry_stop_request_blocks_log_append_without_local_status_change(self):
        started = self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        task_id = started['capture_task_id']
        self.registry.cancel(task_id, owner_id='owner-a')
        with patch.object(self.service, '_append_log') as append:
            self.service._record_data('ttyUSB0', self.service._runtime('ttyUSB0'), b'blocked')
            append.assert_not_called()
        self.assertEqual(self.registry.get(task_id, owner_id='owner-a').status, 'stopping')

    def test_confirmed_stop_stores_a_diagnosis_receipt(self):
        from foundation.diagnosis import DiagnosisRepository, bind_diagnosis_repository

        repository = DiagnosisRepository(Path(self.temp.name) / 'diagnosis.sqlite3')
        bind_diagnosis_repository(repository)
        self.service._worker_stopped = lambda _key: True
        started = self.service.set_capture('ttyUSB0', True, owner_id='owner-a', actor_id='actor-a')
        task_id = started['capture_task_id']
        attempt = self.registry.get(task_id, owner_id='owner-a').attempt
        self.service.set_capture('ttyUSB0', False, owner_id='owner-a', actor_id='actor-a')
        self.service._close_capture_task('ttyUSB0')
        found = repository.find_reusable(
            'owner-a', 'actor-a', task_id, str(attempt),
            subject_type='device_log', subject_id=task_id,
        )
        self.assertIsNotNone(found)
        self.assertEqual(found['result']['outcome'], 'completed')
        self.assertIsNone(repository.find_reusable(
            'owner-a', 'actor-b', task_id, str(attempt),
            subject_type='device_log', subject_id=task_id,
        ))


if __name__ == '__main__':
    unittest.main()
