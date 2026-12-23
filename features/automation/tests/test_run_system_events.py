"""Run-scoped system events: bounded storage, sanitization and read access."""

import asyncio
import json
import sqlite3

import pytest
from starlette.requests import Request

from features.auth import CurrentUser
from features.automation import api
from features.automation.models import AutomationRunCreateRequest
from features.automation.repository import AutomationStore
from features.automation.run_system_events import (
    sanitize_payload,
    sanitize_system_message,
)
from features.automation.service import AutomationService
from features.automation.tests.run_seed import seed_run
from foundation.error_model import ApiError
from foundation.system_event_port import (
    configure_run_system_event_recorder,
    record_run_system_event,
)


def _request_for(owner='alice'):
    request = Request({'type': 'http', 'method': 'GET', 'path': '/', 'headers': []})
    request.state.current_user = CurrentUser(
        id=owner, username=owner, role='user', resource_owner_id=owner,
    )
    request.state.auth_method = 'session'
    return request


def _run(run_id='ats_sys_events'):
    payload = AutomationRunCreateRequest(
        artifact_path='/tmp/update.img',
        devices=['RK3588SERIAL1'],
        test_plan={'test_type': 'CTS'},
    ).to_run_dict(run_id)
    payload.update(created_by='alice', actor_id='alice', created_by_username='alice')
    return payload


@pytest.fixture
def service(tmp_path):
    store = AutomationStore(tmp_path / 'automation.sqlite3')
    store.create_run(_run())
    instance = AutomationService(store=store, profiles_path=tmp_path / 'profiles.json')
    return instance


def test_message_and_payload_sanitize_credentials_paths_and_serials():
    message = sanitize_system_message(
        'flash failed /home/alice/private/update.img token=abc123 '
        'Bearer eyJsecret RK3588SERIAL1 cmd-keep123'
    )
    assert 'abc123' not in message and 'eyJsecret' not in message
    assert '/home/alice' not in message and 'RK3588SERIAL1' not in message
    assert 'cmd-keep123' in message
    payload = sanitize_payload({
        'path': '/tmp/stage/update.img',
        'password': 'secret-value',
        'devices': ['RK3588SERIAL1'],
        'status': 'failed',
        'command_id': 'cmd-keep123',
    })
    assert payload['path'] == '/…'
    assert payload['password'] == '***'
    assert payload['devices'] == ['***']
    assert payload['status'] == 'failed'
    assert payload['command_id'] == 'cmd-keep123'


def test_system_events_are_deduplicated_filtered_and_paginated(service):
    for index in range(5):
        assert service.record_system_event(
            run_id='ats_sys_events',
            component='worker',
            stage='flashing',
            level='error' if index % 2 else 'warning',
            source='command_ack',
            message=f'command event {index}',
            dedup_key=f'key-{index}',
        )
    assert service.record_system_event(
        run_id='ats_sys_events', component='worker', stage='flashing',
        level='error', source='command_ack', message='duplicate', dedup_key='key-0',
    ) is False

    page = service.list_system_events('ats_sys_events', level='error', limit=1, offset=0)
    assert page['total'] == 2 and len(page['items']) == 1 and page['has_more'] is True
    assert page['items'][0]['level'] == 'error'
    second = service.list_system_events('ats_sys_events', level='error', limit=1, offset=1)
    assert len(second['items']) == 1 and second['items'][0]['id'] != page['items'][0]['id']
    searched = service.list_system_events('ats_sys_events', query='event 3')
    assert [item['message'] for item in searched['items']] == ['command event 3']


def test_system_event_stream_keeps_only_the_latest_bounded_rows(service, monkeypatch):
    monkeypatch.setattr(
        'features.automation.repository.MAX_RUN_SYSTEM_EVENTS', 3,
    )
    for index in range(5):
        service.record_system_event(
            run_id='ats_sys_events', component='controller', stage='recovery',
            level='warning', source='lease', message=f'entry {index}',
            dedup_key=f'bounded-{index}',
        )
    page = service.list_system_events('ats_sys_events', limit=10)
    assert page['total'] == 3
    assert [item['message'] for item in page['items']] == ['entry 4', 'entry 3', 'entry 2']


def test_secondary_system_table_backfills_key_existing_run_events(tmp_path):
    path = tmp_path / 'automation.sqlite3'
    store = AutomationStore(path)
    store.create_run(_run())
    store.append_event(
        'ats_sys_events', 'recovery', 'warning', 'Controller reclaimed lease',
        {'generation': 2}, event_type='run.recovered', operation_id='op-1',
    )
    store.append_event(
        'ats_sys_events', 'flashing', 'info', 'Starting firmware flash',
        {}, event_type='run.transition', operation_id='op-2',
    )
    store.append_event(
        'ats_sys_events', 'flashing', 'info', 'Firmware flash is still running',
        {}, event_type='stage.poll', operation_id='op-3',
    )
    with sqlite3.connect(path) as conn:
        conn.execute('DROP TABLE automation_run_system_events')
    reopened = AutomationStore(path)
    items = reopened.list_system_events('ats_sys_events')['items']
    assert [item['source'] for item in items] == ['state_machine', 'lease']
    recovery = next(item for item in items if item['source'] == 'lease')
    assert recovery['component'] == 'controller'
    assert 'Controller reclaimed lease' not in recovery['message']
    transition = next(item for item in items if item['source'] == 'state_machine')
    assert transition['level'] == 'info'
    assert 'Starting firmware flash' in transition['message']


def test_stage_transitions_are_kept_while_info_polls_stay_in_the_run_log(service):
    service.store.append_event(
        'ats_sys_events', 'flashing', 'info', 'Starting firmware flash',
        {'from_status': 'device_locked', 'to_status': 'flashing'},
        event_type='run.transition',
    )
    service.store.append_event(
        'ats_sys_events', 'flashing', 'info', 'Firmware flash is still running',
        {}, event_type='stage.poll',
    )
    service.store.append_event(
        'ats_sys_events', 'flashing', 'warning', 'Firmware flash is still running',
        {'error': 'poll timed out'}, event_type='stage.poll',
    )
    page = service.list_system_events('ats_sys_events')
    assert [item['source'] for item in page['items']] == ['poll', 'state_machine']
    transition = next(item for item in page['items'] if item['source'] == 'state_machine')
    assert transition['stage'] == 'flashing'
    assert 'device_locked -> flashing' in transition['message']


def test_recovery_event_names_the_stage_and_expired_lease(service):
    store = service.store
    store.create_run(_run('ats_recovery'))
    seed_run(store, 'ats_recovery', status='flashing', lease_owner='dead', lease_expires_at='2000-01-01T00:00:00Z')
    from features.automation.execution_fence import issue_fence

    assert store.claim_run('ats_recovery', issue_fence) is not None
    page = store.list_system_events('ats_recovery')
    recovery = next(item for item in page['items'] if item['source'] == 'lease')
    assert recovery['payload']['status'] == 'flashing'
    assert recovery['payload']['recovery_count'] == 1
    assert recovery['payload']['lease_expired_seconds'] > 0


def test_mapping_upgrade_rebuilds_only_derived_rows(tmp_path, monkeypatch):
    path = tmp_path / 'automation.sqlite3'
    store = AutomationStore(path)
    store.create_run(_run())
    store.append_event(
        'ats_sys_events', 'flashing', 'info', 'Starting firmware flash',
        {}, event_type='run.transition', operation_id='op-1',
    )
    store.record_system_event(
        run_id='ats_sys_events', component='cluster', stage='flash_firmware',
        level='error', source='command_ack', message='Worker 命令 flash_firmware failed',
        dedup_key='command:cmd-1:ack:failed',
    )
    monkeypatch.setattr('features.automation.repository.SYSTEM_EVENT_MAPPING_VERSION', 1)
    store._init_schema()
    first = store.list_system_events('ats_sys_events')['items']
    assert sorted(item['source'] for item in first) == ['command_ack', 'state_machine']
    monkeypatch.setattr('features.automation.repository.SYSTEM_EVENT_MAPPING_VERSION', 2)
    store._init_schema()
    # A repeated open at the current version keeps exactly the same rows.
    store._init_schema()
    second = store.list_system_events('ats_sys_events')['items']
    assert sorted(item['source'] for item in second) == ['command_ack', 'state_machine']



def test_system_event_api_enforces_run_access_level_and_redaction(service, monkeypatch):
    monkeypatch.setattr(api, 'automation_service', service)
    service.record_system_event(
        run_id='ats_sys_events', component='controller', stage='flash',
        level='error', source='command_ack',
        message='Authorization: Bearer topsecret /home/alice/update.img',
        payload={'command_id': 'cmd-1', 'path': '/tmp/private/file'},
        dedup_key='api-1',
    )
    allowed = asyncio.run(api.get_automation_run_system_events(
        'ats_sys_events', _request_for('alice'), level='error', query='', limit=10, offset=0,
    ))
    assert allowed['success'] is True
    assert allowed['data']['total'] == 1
    serialized = json.dumps(allowed)
    assert 'topsecret' not in serialized and '/home/alice' not in serialized
    assert '/tmp/private' not in serialized

    with pytest.raises(ApiError) as rejected:
        asyncio.run(api.get_automation_run_system_events(
            'ats_sys_events', _request_for('alice'), level='debug', query='', limit=10, offset=0,
        ))
    assert rejected.value.status_code == 400

    foreign = asyncio.run(api.get_automation_run_system_events(
        'ats_sys_events', _request_for('bob'), level='', query='', limit=10, offset=0,
    ))
    # Team Web readers may inspect a colleague's evidence chain, redacted.
    assert foreign['success'] is True


def test_system_event_port_is_best_effort_and_clears():
    seen = []

    def recorder(**event):
        seen.append(event)
        return True

    configure_run_system_event_recorder(recorder)
    try:
        assert record_run_system_event(
            run_id='run-1', component='controller', stage='flash',
            level='error', message='failed', dedup_key='k',
        ) is True
        assert seen and seen[0]['run_id'] == 'run-1'
        assert record_run_system_event(run_id='', component='controller', message='x') is False

        def broken(**_event):
            raise RuntimeError('storage down')

        configure_run_system_event_recorder(broken)
        assert record_run_system_event(run_id='run-1', component='controller', message='x') is False
    finally:
        configure_run_system_event_recorder(None)
    assert record_run_system_event(run_id='run-1', component='controller', message='x') is False


def test_cluster_command_lifecycle_and_error_log_feed_the_run_stream(tmp_path):
    from features.cluster.repository import ClusterRepository

    repository = ClusterRepository(tmp_path / 'cluster.sqlite3')
    repository.register_worker({
        'worker_id': 'worker-a', 'name': 'a', 'hostname': 'host-a',
        'address': '127.0.0.1', 'agent_version': '1', 'capabilities': {},
    })
    captured = []

    def recorder(**event):
        captured.append(event)
        return True

    configure_run_system_event_recorder(recorder)
    try:
        command = repository.create_command({
            'worker_id': 'worker-a',
            'command_type': 'flash_firmware',
            'actor_id': 'alice',
            'payload': {
                'owner_id': 'alice',
                'automation_run_id': 'ats_sys_events',
                'devices': ['RK3588SERIAL1'],
            },
        })
        repository.ack_command('worker-a', command['id'], {
            'status': 'failed',
            'result': {'success': False},
            'error': 'flash failed /home/alice/update.img bearer topsecret',
        })
        repository.append_command_events('worker-a', command['id'], [
            {'sequence': 0, 'event_type': 'log', 'source': 'burn',
             'level': 'info', 'message': 'loading firmware'},
            {'sequence': 1, 'event_type': 'log', 'source': 'burn',
             'level': 'error', 'message': 'device disconnected'},
        ])
    finally:
        configure_run_system_event_recorder(None)

    messages = [(item['source'], item['level'], item['message']) for item in captured]
    assert any(source == 'command_queue' and item_run == 'ats_sys_events'
               for item_run, (source, _level, _message) in zip(
                   [item['run_id'] for item in captured], messages))
    assert all(item['run_id'] == 'ats_sys_events' for item in captured)
    ack = next(item for item in captured if item['source'] == 'command_ack')
    assert ack['level'] == 'error' and 'flash failed' in ack['message']
    worker_logs = [item for item in captured if item['source'].startswith('worker_log:')]
    assert [item['message'] for item in worker_logs] == ['device disconnected']


def test_run_timeline_merges_and_deduplicates_flash_gsi_and_aoa_command_events(
    service, tmp_path, monkeypatch,
):
    from features.cluster.repository import ClusterRepository
    from features.cluster.service import ClusterService

    cluster_repo = ClusterRepository(tmp_path / 'cluster.sqlite3')
    cluster_repo.register_worker({
        'worker_id': 'worker-a', 'name': 'a', 'hostname': 'host-a',
        'address': '127.0.0.1', 'agent_version': '1', 'capabilities': {},
    })
    cluster_service = ClusterService(cluster_repo)
    monkeypatch.setattr(api, 'automation_service', service)
    monkeypatch.setattr(api, 'get_cluster_service', lambda: cluster_service)

    configure_run_system_event_recorder(service.record_system_event)
    try:
        flash_cmd = cluster_repo.create_command({
            'worker_id': 'worker-a',
            'command_type': 'flash_firmware',
            'actor_id': 'alice',
            'payload': {'owner_id': 'alice', 'automation_run_id': 'ats_sys_events'},
        })
        aoa_cmd = cluster_repo.create_command({
            'worker_id': 'worker-a',
            'command_type': 'aoa_sequence',
            'actor_id': 'alice',
            'payload': {'owner_id': 'alice', 'automation_run_id': 'ats_sys_events'},
        })
        gsi_cmd = cluster_repo.create_command({
            'worker_id': 'worker-a',
            'command_type': 'flash_gsi',
            'actor_id': 'alice',
            'payload': {'owner_id': 'alice', 'automation_run_id': 'ats_sys_events'},
        })

        seed_run(
            service.store,
            'ats_sys_events',
            flash_command_id=flash_cmd['id'],
            aoa_command_id=aoa_cmd['id'],
            result_json=json.dumps({
                'gsi_receipt': {'command_id': gsi_cmd['id']},
            }),
        )

        cluster_repo.append_command_events('worker-a', flash_cmd['id'], [
            {'sequence': 0, 'event_type': 'log', 'source': 'burn',
             'level': 'info', 'message': 'upgrade_tool: download firmware 50%'},
            {'sequence': 1, 'event_type': 'log', 'source': 'burn',
             'level': 'warning', 'message': 'upgrade_tool: retry usb handshake token=secret123'},
        ])
        cluster_repo.append_command_events('worker-a', aoa_cmd['id'], [
            {'sequence': 0, 'event_type': 'progress', 'source': 'aoa',
             'level': 'info', 'message': 'AOA step 1/3: unlock screen'},
        ])
        cluster_repo.append_command_events('worker-a', gsi_cmd['id'], [
            {'sequence': 0, 'event_type': 'log', 'source': 'burn',
             'level': 'info', 'message': 'fastboot: flashing system.img'},
        ])
    finally:
        configure_run_system_event_recorder(None)

    response = asyncio.run(api.get_automation_run_timeline(
        'ats_sys_events', _request_for('alice'), limit=1000,
    ))
    assert response['success'] is True
    timeline_items = response['data']['items']
    worker_items = [item for item in timeline_items if item.get('domain') == 'worker']
    messages = [item['message'] for item in worker_items]

    assert 'upgrade_tool: download firmware 50%' in messages
    assert 'AOA step 1/3: unlock screen' in messages
    assert 'fastboot: flashing system.img' in messages
    # Warning row was mirrored to automation_run_system_events and must not appear twice.
    retry_items = [item for item in timeline_items if 'retry usb handshake' in item.get('message', '')]
    assert len(retry_items) == 1
    assert retry_items[0]['stage'] == 'flash_firmware'
    assert 'secret123' not in json.dumps(response)
    assert {item['stage'] for item in worker_items} == {
        'flash_firmware', 'aoa_sequence', 'flash_gsi',
    }
