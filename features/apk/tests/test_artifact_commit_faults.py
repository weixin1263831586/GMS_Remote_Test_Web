"""Fault-injection tests for APK artifact publication and explicit actor identity."""

from __future__ import annotations

import asyncio
import errno
import os
import sqlite3
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.apk import api as apk_api
from features.apk import runtime
from features.apk import service as apk
from features.apk.store import ApkTaskStore
from features.auth import CurrentUser
from foundation.transfer import TransferStore
from foundation.transfer.artifact_commit import (
    backup_path,
    pending_path,
    publish_directory,
    reconcile_published_directory,
)


class _FakeJadxProcess:
    def __init__(self, returncode: int = 0, stderr: bytes = b''):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return (b'', self._stderr)


def _setup_runtime(tmp_path, monkeypatch, *, max_tasks: int = 20):
    uploads = tmp_path / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    store = ApkTaskStore(uploads / 'tasks.sqlite3')
    state = SimpleNamespace(
        apk_analysis_tasks={},
        apk_analysis_tasks_lock=threading.RLock(),
        apk_upload_locks={},
        apk_upload_locks_lock=threading.RLock(),
        background_tasks=set(),
    )
    monkeypatch.setattr(runtime, 'global_state', state)
    monkeypatch.setattr(runtime, 'apk_task_store', store)
    monkeypatch.setattr(runtime, 'apk_upload_dir', uploads)
    monkeypatch.setattr(runtime, 'apk_max_tasks', max_tasks)
    monkeypatch.setattr(runtime, 'apk_max_file_size', 10 * 1024 * 1024)
    monkeypatch.setattr(runtime, 'apk_max_source_file_size', 1024 * 1024)
    monkeypatch.setattr(runtime, 'jadx_timeout', 10)
    monkeypatch.setattr(runtime, 'config_manager', None)
    monkeypatch.setattr(runtime, 'jadx_path', 'jadx')
    from foundation.task_runtime import mirror as task_mirror
    from foundation.task_runtime.registry import TaskRegistry

    monkeypatch.setattr(task_mirror, '_registry', TaskRegistry(tmp_path / 'task-registry.sqlite3'))
    transfer_store = TransferStore(tmp_path / 'transfers')
    monkeypatch.setattr(apk_api, 'get_active_transfer_store', lambda: transfer_store)
    return uploads, store, state


def _seed_task(uploads, store, state, task_id: str, *, owner_id: str = 'alice', actor_id: str = 'actor-alice'):
    task_dir = uploads / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    apk_path = task_dir / 'app.apk'
    apk_path.write_bytes(b'PK\x03\x04apk')
    output_dir = task_dir / 'jadx_output'
    apk.create_apk_task(task_id, str(apk_path), 'app.apk', owner_id, actor_id=actor_id)
    with state.apk_analysis_tasks_lock:
        execution = apk.claim_apk_analysis_locked(task_id, str(output_dir))
    return apk_path, output_dir, execution


def _write_java(root, rel: str, content: str) -> None:
    path = root / 'sources' / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


def test_create_apk_task_requires_explicit_actor_even_without_store(tmp_path, monkeypatch):
    uploads = tmp_path / 'uploads'
    state = SimpleNamespace(
        apk_analysis_tasks={},
        apk_analysis_tasks_lock=threading.RLock(),
    )
    monkeypatch.setattr(runtime, 'global_state', state)
    monkeypatch.setattr(runtime, 'apk_task_store', None)
    monkeypatch.setattr(runtime, 'apk_upload_dir', uploads)
    task_id = str(uuid.uuid4())
    apk_path = str(uploads / task_id / 'app.apk')

    with pytest.raises(TypeError):
        apk.create_apk_task(task_id, apk_path, 'app.apk', 'alice')  # type: ignore[call-arg]
    with pytest.raises(ValueError, match='actor_id'):
        apk.create_apk_task(task_id, apk_path, 'app.apk', 'alice', actor_id='   ')
    assert state.apk_analysis_tasks == {}


def test_duplicate_task_id_returns_409_not_429(tmp_path, monkeypatch):
    _setup_runtime(tmp_path, monkeypatch, max_tasks=10)
    app = FastAPI()

    @app.middleware('http')
    async def auth(request, call_next):
        request.state.current_user = CurrentUser(id='alice', username='alice', role='user')
        return await call_next(request)

    app.include_router(apk_api.router)
    task_id = str(uuid.uuid4())
    transfer = apk_api.get_active_transfer_store().ingest_bytes_stream(
        iter([b'apk-bytes']),
        owner_id='owner:alice',
        filename='app.apk',
        size_bytes=len(b'apk-bytes'),
    )
    with TestClient(app) as client:
        first = client.post(
            '/api/apk/upload',
            data={'transfer_id': transfer.transfer_id, 'upload_id': task_id, 'file_name': 'app.apk'},
        )
        assert first.status_code == 200
        # Remove in-memory check bypass or simulate race where task_id already exists at create_apk_task.
        with patch.object(apk_api, '_task_id_in_use', return_value=False):
            dup = client.post(
                '/api/apk/upload',
                data={'transfer_id': transfer.transfer_id, 'upload_id': task_id, 'file_name': 'app.apk'},
            )
    assert dup.status_code == 409
    assert dup.json()['code'] == 'STATE_CONFLICT'


def test_old_generation_jadx_finishing_after_new_generation_takeover_cannot_publish(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    assert gen1 is not None and gen1.generation == 1

    # New generation takes over while gen1 is still decompiling.
    with state.apk_analysis_tasks_lock:
        gen2 = apk.claim_apk_analysis_locked(task_id, str(output_dir), recovery=True)
    assert gen2 is not None and gen2.generation == 2

    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)
    staged2 = apk._jadx_tmp_output_dir(str(output_dir), gen2)

    async def exercise():
        async def fake_exec_gen1(*_args, **_kwargs):
            _write_java(uploads / task_id / os.path.basename(staged1), 'Old.java', 'class Old {}')
            return _FakeJadxProcess(0)

        async def fake_exec_gen2(*_args, **_kwargs):
            _write_java(uploads / task_id / os.path.basename(staged2), 'New.java', 'class New {}')
            return _FakeJadxProcess(0)

        with patch('asyncio.create_subprocess_exec', new=fake_exec_gen2):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen2)
        with patch('asyncio.create_subprocess_exec', new=fake_exec_gen1):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen1)

    asyncio.run(exercise())

    persisted = store.get(task_id)
    assert persisted is not None
    assert persisted['status'] == 'completed'
    assert persisted['generation'] == 2
    assert (output_dir / 'sources' / 'New.java').read_text(encoding='utf-8') == 'class New {}'
    assert not (output_dir / 'sources' / 'Old.java').exists()
    assert not os.path.exists(staged1)
    assert not os.path.exists(staged2)


def test_completed_status_requires_published_sources_to_read_back(tmp_path, monkeypatch):
    """The swapped directory is read again before the task can be completed."""
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, execution = _seed_task(uploads, store, state, task_id)
    assert execution is not None
    real_has_sources = apk._jadx_output_has_sources

    def hide_published_tree(path: str) -> bool:
        if os.path.abspath(path) == os.path.abspath(str(output_dir)):
            return False
        return real_has_sources(path)

    async def exercise():
        async def fake_exec(*_args, **_kwargs):
            staged = apk._jadx_tmp_output_dir(str(output_dir), execution)
            _write_java(uploads / task_id / os.path.basename(staged), 'Fresh.java', 'class Fresh {}')
            return _FakeJadxProcess(0)

        monkeypatch.setattr(apk, '_jadx_output_has_sources', hide_published_tree)
        with patch('asyncio.create_subprocess_exec', new=fake_exec):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=execution)

    asyncio.run(exercise())
    persisted = store.get(task_id)
    assert persisted is not None
    assert persisted['status'] == 'error'
    assert not (output_dir / 'sources' / 'Fresh.java').exists()


def test_crash_after_directory_rename_before_db_commit_recovers_and_cleans_stale_temps(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    _apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    assert gen1 is not None

    # Existing valid output before interrupted publication.
    _write_java(output_dir, 'Prev.java', 'class Prev {}')
    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)
    os.makedirs(staged1, exist_ok=True)
    _write_java(uploads / task_id / os.path.basename(staged1), 'Interrupted.java', 'class Interrupted {}')

    # Simulate directory swap succeeded, then process crashed before DB commit.
    os.rename(str(output_dir), backup_path(staged1))
    os.rename(staged1, str(output_dir))
    assert store.get(task_id)['status'] == 'analyzing'

    async def fake_exec_gen2(*_args, **_kwargs):
        persisted = store.get(task_id)
        gen2 = apk.apk_execution(task_id, persisted)
        staged2 = apk._jadx_tmp_output_dir(str(output_dir), gen2)
        _write_java(uploads / task_id / os.path.basename(staged2), 'Recovered.java', 'class Recovered {}')
        return _FakeJadxProcess(0)

    async def exercise():
        with patch('asyncio.create_subprocess_exec', new=fake_exec_gen2):
            recovered = apk.recover_apk_analysis_tasks()
            assert len(recovered) == 1
            await asyncio.gather(*recovered)

    asyncio.run(exercise())

    persisted = store.get(task_id)
    assert persisted['status'] == 'completed'
    assert persisted['generation'] == 2
    assert (output_dir / 'sources' / 'Recovered.java').is_file()
    assert not (output_dir / 'sources' / 'Prev.java').exists()
    assert not os.path.exists(backup_path(staged1))
    # Stale temp tree from gen1 is cleaned once gen2 completes.
    assert not os.path.exists(staged1)


def test_db_commits_then_raises_keeps_new_tree_and_removes_backup(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    _write_java(output_dir, 'Old.java', 'class Old {}')
    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)

    original_upsert = store.upsert

    def commit_then_raise(tid, payload, **kwargs):
        original_upsert(tid, payload, **kwargs)
        if payload.get('status') == 'completed':
            raise sqlite3.OperationalError('post-commit outbox flush failed')

    monkeypatch.setattr(store, 'upsert', commit_then_raise)

    async def fake_exec(*_args, **_kwargs):
        _write_java(uploads / task_id / os.path.basename(staged1), 'Committed.java', 'class Committed {}')
        return _FakeJadxProcess(0)

    async def exercise():
        with patch('asyncio.create_subprocess_exec', new=fake_exec):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen1)

    asyncio.run(exercise())

    assert store.get(task_id)['status'] == 'completed'
    assert state.apk_analysis_tasks[task_id]['status'] == 'completed'
    assert (output_dir / 'sources' / 'Committed.java').is_file()
    assert not (output_dir / 'sources' / 'Old.java').exists()
    assert not os.path.exists(staged1)
    assert not os.path.exists(backup_path(staged1))


def test_enospc_on_rename_restores_previous_tree_without_losing_data(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    _write_java(output_dir, 'Old.java', 'class Old {}')
    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)

    real_rename = os.rename

    def enospc_on_staged_swap(src, dst):
        if src == staged1 and dst == str(output_dir):
            raise OSError(errno.ENOSPC, 'No space left on device')
        return real_rename(src, dst)

    async def fake_exec(*_args, **_kwargs):
        _write_java(uploads / task_id / os.path.basename(staged1), 'New.java', 'class New {}')
        return _FakeJadxProcess(0)

    async def exercise():
        with (
            patch('asyncio.create_subprocess_exec', new=fake_exec),
            patch('foundation.transfer.artifact_commit.os.rename', side_effect=enospc_on_staged_swap),
        ):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen1)

    asyncio.run(exercise())

    assert store.get(task_id)['status'] == 'error'
    assert (output_dir / 'sources' / 'Old.java').read_text(encoding='utf-8') == 'class Old {}'
    assert not (output_dir / 'sources' / 'New.java').exists()
    assert not os.path.exists(backup_path(staged1))
    assert not os.path.exists(staged1)


def test_enospc_on_db_commit_rolls_back_published_directory(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    _write_java(output_dir, 'Old.java', 'class Old {}')
    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)

    original_upsert = store.upsert

    def fail_on_complete(tid, payload, **kwargs):
        if payload.get('status') == 'completed':
            raise sqlite3.OperationalError('database or disk is full')
        return original_upsert(tid, payload, **kwargs)

    monkeypatch.setattr(store, 'upsert', fail_on_complete)

    async def fake_exec(*_args, **_kwargs):
        _write_java(uploads / task_id / os.path.basename(staged1), 'New.java', 'class New {}')
        return _FakeJadxProcess(0)

    async def exercise():
        with patch('asyncio.create_subprocess_exec', new=fake_exec):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen1)

    asyncio.run(exercise())

    assert store.get(task_id)['status'] == 'error'
    assert (output_dir / 'sources' / 'Old.java').read_text(encoding='utf-8') == 'class Old {}'
    assert not (output_dir / 'sources' / 'New.java').exists()
    assert not os.path.exists(backup_path(staged1))


def test_rollback_failure_preserves_backup_and_reconciles_on_recovery(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    _write_java(output_dir, 'Old.java', 'class Old {}')
    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)

    original_upsert = store.upsert

    def fail_commit(tid, payload, **kwargs):
        if payload.get('status') == 'completed':
            raise sqlite3.OperationalError('database or disk is full')
        return original_upsert(tid, payload, **kwargs)

    monkeypatch.setattr(store, 'upsert', fail_commit)
    real_rename = os.rename

    def fail_restore(src, dst):
        if src == backup_path(staged1) and dst == str(output_dir):
            raise OSError(errno.ENOSPC, 'No space left on device during rollback')
        return real_rename(src, dst)

    async def fake_exec(*_args, **_kwargs):
        _write_java(uploads / task_id / os.path.basename(staged1), 'New.java', 'class New {}')
        return _FakeJadxProcess(0)

    async def exercise():
        with (
            patch('asyncio.create_subprocess_exec', new=fake_exec),
            patch('foundation.transfer.artifact_commit.os.rename', side_effect=fail_restore),
        ):
            await apk.run_jadx_analysis(task_id, str(apk_path), str(output_dir), execution=gen1)

    asyncio.run(exercise())

    # Unreconciled backup must stay intact and task must stay analyzing (not error),
    # so startup recovery can restore Old.java cleanly once disk pressure clears.
    assert store.get(task_id)['status'] == 'analyzing'
    assert os.path.isdir(backup_path(staged1))
    assert os.path.isdir(staged1)
    assert not output_dir.exists()

    # Now disk recovers; restore store.upsert and run recovery.
    monkeypatch.setattr(store, 'upsert', original_upsert)

    async def fake_exec_gen2(*_args, **_kwargs):
        gen2 = apk.apk_execution(task_id, store.get(task_id))
        staged2 = apk._jadx_tmp_output_dir(str(output_dir), gen2)
        _write_java(uploads / task_id / os.path.basename(staged2), 'Final.java', 'class Final {}')
        return _FakeJadxProcess(0)

    async def recover():
        with patch('asyncio.create_subprocess_exec', new=fake_exec_gen2):
            recovered = apk.recover_apk_analysis_tasks()
            assert len(recovered) == 1
            await asyncio.gather(*recovered)

    asyncio.run(recover())
    assert store.get(task_id)['status'] == 'completed'
    assert (output_dir / 'sources' / 'Final.java').is_file()
    assert not os.path.exists(backup_path(staged1))
    assert not os.path.exists(staged1)


def test_concurrent_redmine_and_upload_apk_imports_preserve_actors_and_quota(tmp_path, monkeypatch):
    uploads, store, _state = _setup_runtime(tmp_path, monkeypatch, max_tasks=4)
    barrier = threading.Barrier(2)
    errors = []

    def import_one(prefix: str, actor_id: str, index: int):
        try:
            barrier.wait(timeout=5)
            task_id = str(uuid.uuid4())
            task_dir = uploads / task_id
            task_dir.mkdir(parents=True, exist_ok=True)
            apk_file = task_dir / f'{prefix}_{index}.apk'
            apk_file.write_bytes(b'apk')
            apk.create_apk_task(
                task_id,
                str(apk_file),
                apk_file.name,
                'owner-alice',
                actor_id=actor_id,
            )
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=import_one, args=('redmine', 'agent:redmine-bot', 1)),
        threading.Thread(target=import_one, args=('upload', 'owner-alice', 2)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    persisted = store.list()
    assert len(persisted) == 2
    assert {item['actor_id'] for item in persisted.values()} == {'agent:redmine-bot', 'owner-alice'}
    assert {item['owner_id'] for item in persisted.values()} == {'owner-alice'}


def test_completed_task_recovery_cleans_previous_backup_and_stale_temps(tmp_path, monkeypatch):
    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    _apk_path, output_dir, gen1 = _seed_task(uploads, store, state, task_id)
    _write_java(output_dir, 'Done.java', 'class Done {}')
    with state.apk_analysis_tasks_lock:
        assert apk.transition_apk_task_locked(task_id, 'completed', execution=gen1, output_dir=str(output_dir))

    staged1 = apk._jadx_tmp_output_dir(str(output_dir), gen1)
    backup1 = backup_path(staged1)
    os.makedirs(backup1, exist_ok=True)
    stale_other = str(output_dir) + '.tmp-' + uuid.uuid4().hex
    os.makedirs(stale_other, exist_ok=True)

    assert apk.recover_apk_analysis_tasks() == []
    assert not os.path.exists(backup1)
    assert not os.path.exists(stale_other)
    assert (output_dir / 'sources' / 'Done.java').is_file()


def test_reconcile_rejects_symlinks_and_unreadable_committed_target(tmp_path):
    target = tmp_path / 'out'
    staged = tmp_path / ('out.tmp-' + 'a' * 32)
    backup = backup_path(str(staged))
    target.mkdir()
    os.makedirs(backup)
    with pytest.raises(OSError, match='not readable'):
        reconcile_published_directory(str(staged), str(target), committed=True, readable=lambda _p: False)

    evil_link = tmp_path / 'evil_staged'
    os.symlink(str(target), str(evil_link))
    os.makedirs(backup_path(str(evil_link)))
    with pytest.raises(OSError, match='Invalid artifact publication path'):
        reconcile_published_directory(str(evil_link), str(target), committed=False, readable=lambda _p: True)


def test_publish_directory_rejects_preexisting_backup(tmp_path):
    staged = tmp_path / 'staged'
    target = tmp_path / 'target'
    staged.mkdir()
    (tmp_path / 'staged.previous').mkdir()
    with pytest.raises(OSError, match='Unreconciled artifact backup'):
        publish_directory(str(staged), str(target), commit=lambda: True, committed=lambda: False)


def test_first_publication_crash_before_commit_is_recovered_from_its_marker(tmp_path):
    staged = tmp_path / ('out.tmp-' + 'b' * 32)
    target = tmp_path / 'out'
    staged.mkdir()
    (staged / 'sources').mkdir()
    (staged / 'sources' / 'New.java').write_text('class New {}', encoding='utf-8')

    def crash():
        raise OSError('process exited before the durable commit')

    with pytest.raises(OSError, match='process exited'):
        publish_directory(str(staged), str(target), commit=crash, committed=lambda: None)
    # No predecessor existed: recovery must still recognize the in-flight swap.
    assert os.path.isdir(pending_path(str(staged)))

    reconcile_published_directory(
        str(staged), str(target), committed=False, readable=lambda _p: True,
    )
    assert not os.path.exists(target)
    assert (staged / 'sources' / 'New.java').is_file()
    assert not os.path.lexists(pending_path(str(staged)))


def test_committed_first_publication_drops_its_marker(tmp_path):
    staged = tmp_path / ('out.tmp-' + 'c' * 32)
    target = tmp_path / 'out'
    staged.mkdir()
    (staged / 'sources').mkdir()
    (staged / 'sources' / 'New.java').write_text('class New {}', encoding='utf-8')

    assert publish_directory(str(staged), str(target), commit=lambda: True, committed=lambda: False)
    assert (target / 'sources' / 'New.java').is_file()
    assert not os.path.lexists(pending_path(str(staged)))
    # A completed first publication leaves nothing to reconcile.
    reconcile_published_directory(
        str(staged), str(target), committed=True, readable=lambda _p: True,
    )


def test_publication_sync_failure_preserves_previous_tree(tmp_path, monkeypatch):
    staged = tmp_path / 'new' / 'staged'
    target = tmp_path / 'visible' / 'out'
    _write_java(staged, 'New.java', 'class New {}')
    _write_java(target, 'Old.java', 'class Old {}')
    sync = os.fsync
    synced = []

    def fail_after_install(fd):
        path = os.readlink(f'/proc/self/fd/{fd}')
        synced.append(path)
        if path == str(target.parent) and (target / 'sources' / 'New.java').exists():
            raise OSError(errno.EIO, 'directory sync failed')
        sync(fd)

    def commit():
        pytest.fail('failed filesystem sync must prevent the durable receipt')

    monkeypatch.setattr(os, 'fsync', fail_after_install)
    with pytest.raises(OSError, match='directory sync failed'):
        publish_directory(str(staged), str(target), commit=commit, committed=lambda: False)
    assert synced[:3] == [str(staged / 'sources' / 'New.java'), str(staged / 'sources'), str(staged)]
    assert (target / 'sources' / 'Old.java').is_file()
    assert (staged / 'sources' / 'New.java').is_file()


def test_apk_registry_takeover_blocks_old_domain_write_before_domain_catches_up(tmp_path, monkeypatch):
    from foundation.task_runtime.lifecycle import idempotency_key
    from foundation.task_runtime.mirror import bound_task_registry

    uploads, store, state = _setup_runtime(tmp_path, monkeypatch)
    task_id = str(uuid.uuid4())
    _, _, previous = _seed_task(uploads, store, state, task_id)
    assert previous is not None
    registry = bound_task_registry()
    registry.issue_domain_fence(
        idempotency_key('apk_analysis', task_id, owner_id='alice'),
        owner_id='alice', actor_id='actor-alice', expected_generation=previous.generation + 1,
    )

    row = store.get(task_id)
    assert apk.apk_execution(task_id, row) == previous
    with pytest.raises(ValueError, match='no longer current'):
        store.upsert(task_id, {**row, 'status': 'completed'}, expected_execution=previous)
    assert store.get(task_id)['status'] == 'analyzing'
