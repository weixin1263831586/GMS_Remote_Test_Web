"""Assistant turns keep a cancel request distinct from the observed exit."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from features.assistant.turn_task import (
    handoff_assistant_turn,
    release_assistant_turn,
    request_stop_assistant_turn,
    start_assistant_turn,
)
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry


class AssistantTurnTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        bind_task_registry(self.registry)

    def tearDown(self):
        bind_task_registry(None)
        self.temp.cleanup()

    def test_handoff_keeps_the_turn_until_the_background_exit(self):
        session = {'session_id': 'session-1', 'owner_id': 'owner-a'}
        start_assistant_turn(session, 'actor-a')
        handoff_assistant_turn('session-1')
        release_assistant_turn('session-1', 'completed', owner='request')
        records = self.registry.list_tasks(owner_id='owner-a', kind='assistant_turn')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, 'running')
        self.assertEqual(records[0].actor_id, 'actor-a')
        request_stop_assistant_turn('session-1')
        requested = self.registry.get(records[0].task_id, owner_id='owner-a')
        self.assertEqual(requested.status, 'stopping')
        self.assertIsNone(requested.finished_at)
        release_assistant_turn('session-1', 'cancelled', owner='background')
        confirmed = self.registry.get(records[0].task_id, owner_id='owner-a')
        self.assertEqual(confirmed.status, 'cancelled')
        self.assertIsNotNone(confirmed.finished_at)

    def test_a_request_without_handoff_closes_when_the_request_finishes(self):
        session = {'session_id': 'session-2', 'owner_id': 'owner-a'}
        start_assistant_turn(session, 'actor-a')
        release_assistant_turn('session-2', 'completed', owner='request')
        record = self.registry.list_tasks(owner_id='owner-a', kind='assistant_turn')[0]
        self.assertEqual(record.status, 'completed')
        self.assertEqual(self.registry.list_tasks(owner_id='', kind='assistant_turn'), [])


if __name__ == '__main__':
    unittest.main()
