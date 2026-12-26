"""Byte-window reads of decompiled APK source: raw bytes, digest, paging, guards."""

from __future__ import annotations

import base64
import hashlib
import threading
import uuid
from dataclasses import fields, replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from features.apk import api as apk_api
from features.apk import runtime
from features.apk import service as apk
from features.apk.runtime import ApkRuntime
from features.auth import CurrentUser
from foundation.storage import files as evidence_files


# NUL, a malformed UTF-8 byte pair, and a multi-byte character cut in half:
# anything decoded as text would either fail or be rewritten here.
RAW_PAYLOAD = (
    b'class Raw {\n'
    b'\x00\x01\x02'
    b'\xff\xfe'
    + '中文源码'.encode()[:7]
    + b'\n}'
)


@pytest.fixture()
def apk_env(tmp_path):
    uploads = tmp_path / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    state = SimpleNamespace(
        apk_analysis_tasks={},
        apk_analysis_tasks_lock=threading.RLock(),
        apk_upload_locks={},
        apk_upload_locks_lock=threading.RLock(),
        background_tasks=set(),
    )
    from foundation.task_runtime import mirror as task_mirror
    from foundation.task_runtime.registry import TaskRegistry

    previous = replace(runtime.get_runtime())
    previous_registry = task_mirror._registry
    task_mirror._registry = TaskRegistry(tmp_path / 'task-registry.sqlite3')
    # Bind through the runtime contract instead of setting module attributes,
    # which would shadow the dataclass for later tests in the same process.
    runtime.configure_runtime(
        global_state=state,
        apk_upload_dir=uploads,
        apk_max_tasks=20,
        apk_max_file_size=10 * 1024 * 1024,
        apk_max_source_file_size=1024 * 1024,
        jadx_path='jadx',
        jadx_timeout=10,
        config_manager=None,
    )

    app = FastAPI()

    @app.middleware('http')
    async def identity(request, call_next):
        owner = request.headers.get('x-test-owner', 'alice')
        request.state.current_user = CurrentUser(
            id=owner,
            username=owner,
            role=request.headers.get('x-test-role', 'user'),
        )
        return await call_next(request)

    app.include_router(apk_api.router)
    try:
        with TestClient(app) as client:
            yield SimpleNamespace(
                client=client,
                store=runtime.get_runtime().apk_task_store,
                state=state,
                uploads=uploads,
            )
    finally:
        task_mirror._registry = previous_registry
        for field in fields(ApkRuntime):
            setattr(runtime.get_runtime(), field.name, getattr(previous, field.name))


def _completed_task(env, files: dict[str, bytes], *, owner_id: str = 'alice') -> str:
    """Create an owner-scoped APK task whose published sources hold ``files``."""
    task_id = str(uuid.uuid4())
    task_dir = env.uploads / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    apk_path = task_dir / 'app.apk'
    apk_path.write_bytes(b'PK\x03\x04apk')
    apk.create_apk_task(task_id, str(apk_path), 'app.apk', owner_id, actor_id=f'actor-{owner_id}')
    output_dir = task_dir / 'jadx_output'
    for rel, content in files.items():
        target = output_dir / 'sources' / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    stored = env.store.get(task_id)
    env.store.upsert(
        task_id,
        {**stored, 'status': 'completed', 'progress': 100, 'output_dir': str(output_dir)},
    )
    # Drop the stale in-memory 'uploaded' record so reads load the completed one.
    with env.state.apk_analysis_tasks_lock:
        env.state.apk_analysis_tasks.pop(task_id, None)
    return task_id


def _read(env, task_id: str, *, owner: str = 'alice', **params):
    params.setdefault('path', 'com/example/Raw.java')
    return env.client.get(
        f'/api/apk/source-read/{task_id}',
        params=params,
        headers={'x-test-owner': owner},
    )


def test_bytes_read_returns_raw_payload_digest_and_coverage(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})

    response = _read(apk_env, task_id, unit='bytes', limit=65536)

    assert response.status_code == 200
    data = response.json()['data']
    assert data['task_id'] == task_id
    assert data['path'] == 'com/example/Raw.java'
    assert data['sha256'] == hashlib.sha256(RAW_PAYLOAD).hexdigest()
    assert data['encoding'] == 'base64'
    # Byte-exact: NUL, malformed UTF-8 and the split multi-byte char survive.
    assert base64.b64decode(data['content']) == RAW_PAYLOAD
    assert b'\x00' in base64.b64decode(data['content'])
    coverage = data['coverage']
    assert coverage == {
        'unit': 'bytes',
        'start': 0,
        'end': len(RAW_PAYLOAD),
        'total': len(RAW_PAYLOAD),
        'source_complete': True,
        'response_complete': True,
        'next_offset': None,
    }


def test_bytes_pagination_walks_whole_file_without_gaps(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})
    expected_digest = hashlib.sha256(RAW_PAYLOAD).hexdigest()

    collected = b''
    offset = 0
    windows = 0
    while offset is not None:
        response = _read(apk_env, task_id, unit='bytes', offset=offset, limit=5)
        assert response.status_code == 200
        data = response.json()['data']
        coverage = data['coverage']
        assert coverage['start'] == offset
        assert data['sha256'] == expected_digest
        collected += base64.b64decode(data['content'])
        assert coverage['end'] == coverage['start'] + len(base64.b64decode(data['content']))
        assert coverage['response_complete'] is (coverage['start'] == 0 and coverage['end'] == len(RAW_PAYLOAD))
        offset = coverage['next_offset']
        windows += 1

    assert collected == RAW_PAYLOAD
    assert windows == -(-len(RAW_PAYLOAD) // 5)


def test_bytes_default_limit_and_offset_past_eof(apk_env):
    oversized = bytes(range(256)) * 300  # 76800 bytes > 65536 default page
    task_id = _completed_task(apk_env, {'com/example/Big.bin': oversized})

    first = _read(apk_env, task_id, path='com/example/Big.bin', unit='bytes')
    assert first.status_code == 200
    coverage = first.json()['data']['coverage']
    assert (coverage['start'], coverage['end']) == (0, apk_api.SOURCE_READ_DEFAULT_BYTES)
    assert coverage['total'] == len(oversized)
    assert coverage['next_offset'] == apk_api.SOURCE_READ_DEFAULT_BYTES

    beyond = _read(apk_env, task_id, path='com/example/Big.bin', unit='bytes', offset=len(oversized) + 10)
    assert beyond.status_code == 200
    tail = beyond.json()['data']
    assert base64.b64decode(tail['content']) == b''
    assert tail['coverage']['start'] == len(oversized)
    assert tail['coverage']['next_offset'] is None
    assert tail['coverage']['response_complete'] is False


def test_bytes_streams_files_beyond_the_line_read_cap(apk_env):
    large = b'\x00\xff' * (700 * 1024)  # 1.4MB, over the 1MB in-memory line cap
    task_id = _completed_task(apk_env, {'com/example/Large.java': large})

    lines = _read(apk_env, task_id, path='com/example/Large.java')
    assert lines.status_code == 413

    collected = b''
    offset = 0
    while offset is not None:
        response = _read(
            apk_env, task_id, path='com/example/Large.java', unit='bytes', offset=offset, limit=262144
        )
        assert response.status_code == 200
        data = response.json()['data']
        assert data['sha256'] == hashlib.sha256(large).hexdigest()
        collected += base64.b64decode(data['content'])
        offset = data['coverage']['next_offset']

    assert collected == large


def test_expected_sha256_matches_and_conflicts(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})
    digest = hashlib.sha256(RAW_PAYLOAD).hexdigest()

    matched = _read(apk_env, task_id, unit='bytes', expected_sha256=digest.upper())
    assert matched.status_code == 200
    assert matched.json()['data']['sha256'] == digest

    stale = _read(apk_env, task_id, unit='bytes', expected_sha256='0' * 64)
    assert stale.status_code == 409
    body = stale.json()
    assert body['code'] == 'STATE_CONFLICT'
    assert body['details'] == {'expected_sha256': '0' * 64, 'actual_sha256': digest}


def test_expected_sha256_is_bytes_only_and_must_be_hex(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})
    digest = hashlib.sha256(RAW_PAYLOAD).hexdigest()

    with_lines = _read(apk_env, task_id, expected_sha256=digest)
    assert with_lines.status_code == 422
    assert with_lines.json()['code'] == 'INVALID_SEMANTICS'

    malformed = _read(apk_env, task_id, unit='bytes', expected_sha256='not-a-digest')
    assert malformed.status_code == 422
    assert malformed.json()['code'] == 'INVALID_SEMANTICS'


def test_byte_limits_and_unit_validation(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})

    bad_unit = _read(apk_env, task_id, unit='nibbles')
    assert bad_unit.status_code == 422
    assert bad_unit.json()['code'] == 'INVALID_SEMANTICS'
    over_line_cap = _read(apk_env, task_id, limit=apk_api.SOURCE_READ_MAX_LINES + 1)
    assert over_line_cap.status_code == 422
    assert over_line_cap.json()['code'] == 'INVALID_SEMANTICS'
    assert _read(apk_env, task_id, unit='bytes', limit=apk_api.SOURCE_READ_MAX_BYTES + 1).status_code == 422

    at_cap = _read(apk_env, task_id, unit='bytes', limit=apk_api.SOURCE_READ_MAX_BYTES)
    assert at_cap.status_code == 200
    assert at_cap.json()['data']['coverage']['end'] == len(RAW_PAYLOAD)


def test_source_replaced_during_read_is_reported_as_conflict(apk_env, monkeypatch):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})
    target = apk_env.uploads / task_id / 'jadx_output' / 'sources' / 'com' / 'example' / 'Raw.java'
    real_sha256_stream = evidence_files.sha256_stream

    def mutating_digest(source):
        digest = real_sha256_stream(source)
        # Simulate a re-analysis swapping the artifact after the digest ran.
        target.write_bytes(RAW_PAYLOAD + b'// regenerated\n')
        return digest

    monkeypatch.setattr(evidence_files, 'sha256_stream', mutating_digest)

    response = _read(apk_env, task_id, unit='bytes')

    assert response.status_code == 409
    assert response.json()['code'] == 'STATE_CONFLICT'


def test_bytes_read_preserves_owner_scope_and_path_guards(apk_env):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})

    foreign = _read(apk_env, task_id, owner='bob', unit='bytes')
    assert foreign.status_code == 404

    escape = _read(apk_env, task_id, path='../../etc/passwd', unit='bytes')
    assert escape.status_code == 422
    assert escape.json()['error'] == '非法路径'

    # Agent principals still need a real token record; the byte path never
    # widens that boundary.
    untokened_agent = apk_env.client.get(
        f'/api/apk/source-read/{task_id}',
        params={'path': 'com/example/Raw.java', 'unit': 'bytes'},
        headers={'x-test-owner': 'alice', 'x-test-role': 'agent_service'},
    )
    assert untokened_agent.status_code == 401


def test_bytes_read_enforces_the_shared_apk_scope_before_reading(apk_env, monkeypatch):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})

    def deny(scope):
        def dependency(request):
            raise HTTPException(
                status_code=403,
                detail={'message': f"Agent token scope '{scope}' required", 'scope_required': scope},
            )

        return dependency

    def fail_if_read(source):
        raise AssertionError('byte read ran without the apk.analyze_own scope')

    monkeypatch.setattr(apk_api, 'require_agent_scope', deny)
    monkeypatch.setattr(evidence_files, 'sha256_stream', fail_if_read)

    response = _read(apk_env, task_id, unit='bytes')

    assert response.status_code == 403
    assert response.json()['detail']['scope_required'] == 'apk.analyze_own'


def test_line_read_default_shape_is_unchanged(apk_env):
    task_id = _completed_task(
        apk_env,
        {'com/example/Foo.java': b'class Foo {\n  void a() {}\n  void b() {}\n}\n'},
    )

    whole = _read(apk_env, task_id, path='com/example/Foo.java')
    assert whole.status_code == 200
    data = whole.json()['data']
    assert data['task_id'] == task_id
    assert data['path'] == 'com/example/Foo.java'
    assert data['total_lines'] == 4
    assert data['returned_lines'] == 4
    assert data['offset'] == 0
    assert data['next_offset'] is None
    assert data['truncated'] is False
    assert data['lines'][0] == {'line': 1, 'text': 'class Foo {'}
    assert 'content' not in data and 'sha256' not in data

    window = _read(apk_env, task_id, path='com/example/Foo.java', offset=1, limit=2)
    windowed = window.json()['data']
    assert windowed['total_lines'] == 4
    assert windowed['returned_lines'] == 2
    assert windowed['next_offset'] == 3
    assert windowed['truncated'] is True
    assert [item['line'] for item in windowed['lines']] == [2, 3]


def test_byte_reads_reuse_digest_only_for_same_file_version(apk_env, monkeypatch):
    task_id = _completed_task(apk_env, {'com/example/Raw.java': RAW_PAYLOAD})
    calls = 0
    original = evidence_files.sha256_stream

    def count_digest(source):
        nonlocal calls
        calls += 1
        return original(source)

    monkeypatch.setattr(evidence_files, 'sha256_stream', count_digest)
    assert _read(apk_env, task_id, unit='bytes', limit=5).status_code == 200
    assert _read(apk_env, task_id, unit='bytes', offset=5).status_code == 200
    assert calls == 1
    output = apk_env.uploads / task_id / 'jadx_output' / 'sources/com/example/Raw.java'
    output.write_bytes(RAW_PAYLOAD + b'changed')
    latest = _read(apk_env, task_id, unit='bytes')
    assert latest.json()['data']['sha256'] == hashlib.sha256(RAW_PAYLOAD + b'changed').hexdigest()
    assert calls == 2


def test_line_index_reuses_pages_and_invalidates_changed_file(tmp_path):
    target = tmp_path / 'source.java'
    lines = [f'line {i} 中文' for i in range(800)]
    target.write_bytes(('\r\n'.join(lines[:400]) + '\r' + '\n'.join(lines[400:])).encode())
    first = apk_api._read_source_lines(str(target), 'source.java', 255, 4)
    assert first['total_lines'] == 800
    assert [line['text'] for line in first['lines']] == lines[255:259]
    second = apk_api._read_source_lines(str(target), 'source.java', 700, 3)
    assert [line['text'] for line in second['lines']] == lines[700:703]
    assert second['next_offset'] == 703
    eof = apk_api._read_source_lines(str(target), 'source.java', 800, 3)
    assert eof['lines'] == []
    assert eof['next_offset'] is None
    target.write_bytes(b'changed\r\nlast')
    changed = apk_api._read_source_lines(str(target), 'source.java', 1, 3)
    assert changed['total_lines'] == 2
    assert changed['lines'] == [{'line': 2, 'text': 'last'}]
    assert changed['truncated'] is False
