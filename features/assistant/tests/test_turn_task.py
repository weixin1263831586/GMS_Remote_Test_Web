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

    def test_turn_on_close_waits_for_background_exit_and_runs_once(self):
        released = []
        session = {'session_id': 'session-3', 'owner_id': 'owner-a'}
        start_assistant_turn(session, 'actor-a', on_close=lambda: released.append('closed'))
        handoff_assistant_turn('session-3')
        release_assistant_turn('session-3', 'completed', owner='request')
        self.assertEqual(released, [])
        release_assistant_turn('session-3', 'completed', owner='background')
        release_assistant_turn('session-3', 'completed', owner='background')
        self.assertEqual(released, ['closed'])

    def test_agent_chat_holds_concurrency_slot_until_background_release(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch

        from fastapi import FastAPI
        from starlette.requests import Request

        from features.assistant import api as assistant_api

        assistant_api._assistant_turn_slots._by_owner.clear()
        assistant_api._assistant_turn_slots._total = 0

        def _req():
            scope = {
                'type': 'http', 'app': FastAPI(), 'headers': [], 'method': 'POST',
                'scheme': 'https', 'path': '/api/agent/chat', 'query_string': b'',
                'server': ('controller', 443), 'client': ('127.0.0.1', 50000),
            }
            req = Request(scope)
            req.state.current_user = SimpleNamespace(
                id='alice', username='alice', role='user', resource_owner_id='alice', actor_id='alice',
            )
            req.state.auth_method = 'session'
            return req

        counter = {'n': 0}

        async def _create_session(_sid, _cid, owner):
            counter['n'] += 1
            return {'session_id': f's-{counter["n"]}', 'owner_id': owner, 'messages': [], 'steps': []}

        async def _run_handoff(_request, _body, session, _msg):
            handoff_assistant_turn(session['session_id'])
            return assistant_api._finish_agent_chat(session)

        with (
            patch.object(assistant_api, '_get_or_create_session', _create_session),
            patch.object(assistant_api, '_run_agent_chat', _run_handoff),
            patch.object(assistant_api, 'owner_id_from_request', lambda _r: 'alice'),
            patch.object(assistant_api, 'get_client_id_from_request', lambda _r: 'c-1'),
            patch.object(assistant_api, 'require_human_principal_when_auth_required', lambda _r: None),
        ):
            r1 = asyncio.run(assistant_api.agent_chat(_req(), assistant_api.AgentChatRequest(message='hi 1')))
            r2 = asyncio.run(assistant_api.agent_chat(_req(), assistant_api.AgentChatRequest(message='hi 2')))
            r3 = asyncio.run(assistant_api.agent_chat(_req(), assistant_api.AgentChatRequest(message='hi 3')))
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            # Default per-user cap is 2: 3rd concurrent request is rejected while background runs stay open.
            self.assertEqual(r3.status_code, 429)
            release_assistant_turn('s-1', 'completed', owner='background')
            r4 = asyncio.run(assistant_api.agent_chat(_req(), assistant_api.AgentChatRequest(message='hi 4')))
            self.assertEqual(r4.status_code, 200)
            release_assistant_turn('s-2', 'completed', owner='background')
            release_assistant_turn('s-4', 'completed', owner='background')
            self.assertEqual(assistant_api._assistant_turn_slots._total, 0)

    def test_release_unbinds_turn_and_runs_on_close_when_registry_fails(self):
        from unittest.mock import patch

        from features.assistant import turn_task
        from foundation.task_runtime.registry import TaskRegistryError

        released = []
        session = {'session_id': 'session-err', 'owner_id': 'owner-a'}
        start_assistant_turn(session, 'actor-a', on_close=lambda: released.append('closed'))
        active = turn_task._turns['session-err']
        with patch.object(active.execution, 'mark', side_effect=TaskRegistryError('disk full')):
            release_assistant_turn('session-err', 'completed', owner='request')
        self.assertEqual(released, ['closed'])
        self.assertEqual(turn_task.turn_owner('session-err'), '')
        # Session is not permanently deadlocked with 409 conflict.
        start_assistant_turn(session, 'actor-a')
        release_assistant_turn('session-err', 'completed', owner='request')

    def test_project_agent_pre_start_cancellation_releases_turn_and_slot(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch

        from fastapi import FastAPI
        from starlette.requests import Request

        from features.assistant import project_agent, turn_task

        released = []
        session = {
            'session_id': 'session-pre-cancel',
            'owner_id': 'owner-a',
            'status': 'idle',
            'messages': [],
            'steps': [],
        }

        async def _fake_infer(*_args, **_kwargs):
            return SimpleNamespace(ok=True, text='{"type":"answer","text":"ok"}')

        async def _scenario():
            scope = {
                'type': 'http', 'app': FastAPI(), 'headers': [], 'method': 'POST',
                'scheme': 'https', 'path': '/api/agent/chat', 'query_string': b'',
                'server': ('controller', 443), 'client': ('127.0.0.1', 50000),
            }
            req = Request(scope)
            req.state.current_user = SimpleNamespace(
                id='owner-a', username='alice', role='user', resource_owner_id='owner-a', actor_id='actor-a',
            )
            body = SimpleNamespace(message='check status')
            start_assistant_turn(session, 'actor-a', on_close=lambda: released.append('closed'))
            with (
                patch.object(project_agent.recovery, 'resolve_assistant_backend', return_value=('native_ai', '', _fake_infer)),
                patch.object(project_agent, '_persist_transcript', lambda _s: None),
            ):
                started = await project_agent.start_project_turn(session, req, body)
                self.assertTrue(started)
                self.assertEqual(turn_task.turn_owner('session-pre-cancel'), 'background')
                # Cancel immediately before the scheduled coroutine enters its first step.
                project_agent.cancel_project_turn('session-pre-cancel')
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        asyncio.run(_scenario())
        self.assertEqual(released, ['closed'])
        self.assertEqual(turn_task.turn_owner('session-pre-cancel'), '')


if __name__ == '__main__':
    unittest.main()
