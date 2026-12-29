"""Knowledge import lifecycle uses native business transitions and owner scope."""

import asyncio
import contextvars
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from features.knowledge import upload_progress as progress
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


@pytest.fixture(autouse=True)
def isolated_task_registry(monkeypatch, tmp_path):
    registry = TaskRegistry(tmp_path / 'tasks.db')
    bind_task_registry(registry)
    monkeypatch.setattr(progress, '_registry', lambda: registry)
    try:
        yield registry
    finally:
        bind_task_registry(None)



def _recorder():
    """The receipt hook the tracked import passes into storage."""
    from features.knowledge.upload_progress import current_import_receipt_recorder

    return current_import_receipt_recorder()

def test_import_transition_and_stale_context_cannot_change_new_upload():
    upload_id = 'a' * 32
    with progress.track_upload('owner', upload_id, actor_id='owner'):
        progress.report_upload('parsing', 30)
        old_context = contextvars.copy_context()
        progress.report_parser_progress({'phase': 'converting', 'total': 5})
        progress.report_upload('saving', 85)
        progress.report_parser_progress({'phase': 'exporting', 'total': 5})
        assert progress.upload_status('owner', upload_id) == {'phase': 'saving', 'percent': 85}
        progress.report_upload('finalizing', 95)
        progress.finish_upload('partial')
        progress.finish_upload('completed')
        assert progress.upload_status('owner', upload_id) == {'phase': 'partial', 'percent': 95}
    with pytest.raises(ApiError) as duplicate, progress.track_upload('owner', upload_id, actor_id='owner'):
        pytest.fail('duplicate upload must not execute')
    assert duplicate.value.status_code == 409
    next_upload_id = 'b' * 32
    with progress.track_upload('owner', next_upload_id, actor_id='owner'):
        old_context.run(progress.report_upload, 'parsing', 30)
        assert progress.upload_status('owner', next_upload_id) == {'phase': 'received', 'percent': 25}
        assert progress.upload_status('other', next_upload_id) is None
    assert progress.upload_status('owner', upload_id) is None


def test_missing_client_id_cannot_bypass_import_capacity(monkeypatch):
    monkeypatch.setattr(progress, '_MAX_ACTIVE', 1)
    with progress.track_upload('owner', None, actor_id='owner'):
        with pytest.raises(ApiError) as error, progress.track_upload('other', None, actor_id='other'):
            pytest.fail('capacity exceeded')
        assert error.value.status_code == 429
    with progress.track_upload('owner', None, actor_id='owner'):
        pass


def test_same_browser_token_isolated_between_owners(isolated_task_registry):
    token = 'c' * 32
    with progress.track_upload('owner-a', token, actor_id='owner-a'):
        progress.report_upload('parsing', 30)
        with progress.track_upload('owner-b', token, actor_id='owner-b'):
            progress.report_upload('parsing', 40)
            assert progress.upload_status('owner-a', token)['percent'] == 30
            assert progress.upload_status('owner-b', token)['percent'] == 40
    first = isolated_task_registry.list_tasks(owner_id='owner-a')[0]
    second = isolated_task_registry.list_tasks(owner_id='owner-b')[0]
    assert first.task_id != second.task_id
    assert first.progress == 30 and second.progress == 40


def test_import_records_explicit_actor_and_rejects_empty_identity(isolated_task_registry):
    for owner, actor in (('', 'actor'), ('owner', '')):
        with pytest.raises(ApiError) as error, progress.track_upload(owner, '4' * 32, actor_id=actor):
            pytest.fail('missing identity must not start import')
        assert error.value.status_code == 403
    with progress.track_upload('owner', '4' * 32, actor_id='creator'):
        (record,) = isolated_task_registry.list_tasks(owner_id='owner')
        assert record.actor_id == 'creator'
        assert record.owner_id == 'owner'
    assert not isolated_task_registry.list_tasks(owner_id='creator')


def test_failed_registration_never_starts_import(monkeypatch):
    from unittest.mock import Mock

    registry = Mock()
    registry.get.return_value = None
    registry.register.side_effect = OSError('disk unavailable')
    monkeypatch.setattr(progress, '_registry', lambda: registry)
    monkeypatch.setattr('foundation.task_runtime.execution.bound_task_registry', lambda: registry)
    with pytest.raises(ApiError) as error, progress.track_upload('owner', 'd' * 32, actor_id='owner'):
        pytest.fail('unregistered import must not execute')
    assert error.value.status_code == 503
    assert error.value.code == 'DEPENDENCY_UNAVAILABLE'
    assert error.value.message == '上传任务登记失败'
    assert not progress._active


def test_import_cannot_enter_saving_after_fence_is_lost(isolated_task_registry):
    from foundation.storage.database import connect_sqlite

    with progress.track_upload('owner', 'e' * 32, actor_id='owner'):
        progress.report_upload('parsing', 30)
        record = isolated_task_registry.list_tasks(owner_id='owner')[0]
        with connect_sqlite(isolated_task_registry.path) as conn:
            conn.execute('UPDATE tasks SET fence_token=? WHERE task_id=?', ('revoked', record.task_id))
        with pytest.raises(ApiError) as error:
            progress.report_upload('saving', 85)
        assert error.value.message == '上传任务执行权已失效'
        stored = isolated_task_registry.get(record.task_id, owner_id='owner')
        assert stored.status == 'parsing'
        assert stored.progress == 30


def test_import_cannot_finalize_after_fence_is_lost(isolated_task_registry):
    from foundation.storage.database import connect_sqlite

    with progress.track_upload('owner', '1' * 32, actor_id='owner'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        (record,) = isolated_task_registry.list_tasks(owner_id='owner')
        with connect_sqlite(isolated_task_registry.path) as conn:
            conn.execute('UPDATE tasks SET fence_token=? WHERE task_id=?', ('revoked', record.task_id))
        with pytest.raises(ApiError) as error:
            progress.report_upload('finalizing', 95)
        assert error.value.code == 'DEPENDENCY_UNAVAILABLE'
        assert error.value.message == '上传任务执行权已失效'
        assert isolated_task_registry.get(record.task_id, owner_id='owner').status == 'saving'


def test_saved_document_receipt_survives_terminal_transition(isolated_task_registry):
    receipt = {
        'document_owner_id': 'owner',
        'doc_id': 'doc-1',
        'original_sha256': 'a' * 64,
        'markdown_sha256': 'b' * 64,
    }
    with progress.track_upload('owner', '3' * 32, actor_id='owner'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        progress.report_upload('finalizing', 95, result=receipt)
        (record,) = isolated_task_registry.list_tasks(owner_id='owner')
        assert record.result == receipt
        assert progress.finish_upload('completed')
    stored = isolated_task_registry.get(record.task_id, owner_id='owner')
    assert stored.status == 'completed'
    assert stored.result == receipt


def test_terminal_receipt_failure_is_not_reported_as_success(monkeypatch, isolated_task_registry):
    with progress.track_upload('owner', '2' * 32, actor_id='owner'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        progress.report_upload('finalizing', 95)
        monkeypatch.setattr(
            isolated_task_registry, 'update', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk unavailable'))
        )
        assert progress.finish_upload('completed') is False
        (record,) = isolated_task_registry.list_tasks(owner_id='owner')
        assert record.status == 'finalizing'


def test_decode_lease_loss_signals_worker_and_drains_it(monkeypatch, isolated_task_registry):
    from foundation.documents.progress import check_document_cancelled

    monkeypatch.setattr(progress, 'LEASE_TTL', timedelta(seconds=0.03))
    renew = isolated_task_registry.refresh_lease
    calls = 0

    def lose_after_first_renew(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return renew(*args, **kwargs)
        return False

    monkeypatch.setattr(isolated_task_registry, 'refresh_lease', lose_after_first_renew)
    stopped = []

    def decode():
        progress.report_upload('parsing', 30)
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                check_document_cancelled()
                time.sleep(0.005)
            pytest.fail('decoder was not notified of lease loss')
        finally:
            stopped.append(True)

    async def receive():
        await asyncio.Event().wait()

    async def exercise():
        with progress.track_upload('owner', 'f' * 32, actor_id='owner'):
            with pytest.raises(ApiError) as error:
                await progress.decode_upload(SimpleNamespace(receive=receive), decode)
            assert error.value.message == '上传任务执行权已失效'
            assert stopped == [True]

    asyncio.run(exercise())


@pytest.mark.parametrize('policy_import,expected_status', [(False, 'completed'), (True, 'partial')])
def test_committed_import_recovers_after_executor_exit(
    tmp_path,
    monkeypatch,
    isolated_task_registry,
    policy_import,
    expected_status,
):
    from features.knowledge.storage import POLICY_IMPORT_SOURCE, KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('original', encoding='utf-8')
    registry = isolated_task_registry
    with progress.track_upload('owner', '5' * 32, actor_id='creator'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        doc = store.create_doc(
            'owner',
            space_id=space,
            title='imported',
            content_md='parsed content',
            source_file=source.name,
            original_path=str(source),
            source=POLICY_IMPORT_SOURCE if policy_import else 'upload',
            receipt_recorder=_recorder(),
        )
        (record,) = registry.list_tasks(owner_id='owner')
        with connect_sqlite(store.db_path) as conn:
            receipt = conn.execute('SELECT * FROM knowledge_import_receipts').fetchone()
            assert receipt['task_id'] == record.task_id
            assert receipt['actor_id'] == 'creator'
            assert receipt['doc_id'] == doc['doc_id']
        # A live executor may not be reconciled, even with a committed receipt.
        assert progress.reconcile_interrupted_imports(store) == []
        assert registry.get(record.task_id, owner_id='owner').status == 'saving'
        monkeypatch.setattr(progress, 'finish_upload', lambda status: False)
    # Simulate the old Controller exiting after the domain commit.
    with connect_sqlite(registry.path) as conn:
        conn.execute("UPDATE tasks SET process_id='0' WHERE task_id=?", (record.task_id,))
    assert progress.reconcile_interrupted_imports(store) == [record.task_id]
    stored = registry.get(record.task_id, owner_id='owner')
    assert stored.status == expected_status
    assert stored.result['doc_id'] == doc['doc_id']
    assert stored.actor_id == 'creator'
    assert stored.attempt == record.attempt
    assert progress.reconcile_interrupted_imports(store) == []
    with connect_sqlite(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_import_receipts').fetchone()[0] == 0


def test_revoked_import_cannot_commit_document_or_receipt(tmp_path, isolated_task_registry):
    from features.knowledge.storage import KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('original', encoding='utf-8')
    with progress.track_upload('owner', '6' * 32, actor_id='creator'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        (record,) = isolated_task_registry.list_tasks(owner_id='owner')
        with connect_sqlite(isolated_task_registry.path) as conn:
            conn.execute("UPDATE tasks SET fence_token='revoked' WHERE task_id=?", (record.task_id,))
        with pytest.raises(ApiError) as error:
            store.create_doc(
                'owner',
                space_id=space,
                title='imported',
                content_md='parsed',
                source_file=source.name,
                original_path=str(source),
                source='upload',
            receipt_recorder=_recorder(),
        )
        assert error.value.message == '上传任务执行权已失效'
    with connect_sqlite(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_docs').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_import_receipts').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_attachments').fetchone()[0] == 0
    assert not any(path.is_file() for path in store.attachment_dir.rglob('*'))


def test_doc_commit_ok_task_finalize_write_fail_reconciles_cleanly(tmp_path, monkeypatch, isolated_task_registry):
    from features.knowledge.storage import KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('hello knowledge', encoding='utf-8')
    registry = isolated_task_registry
    original_update = registry.update

    def fail_finalize(task_id, *, status, **kwargs):
        if status == 'finalizing':
            raise OSError('task registry lock timeout')
        return original_update(task_id, status=status, **kwargs)

    monkeypatch.setattr(registry, 'update', fail_finalize)
    with (
        pytest.raises(ApiError) as error,
        progress.track_upload('owner', '7' * 32, actor_id='creator'),
    ):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        doc = store.create_doc(
            'owner',
            space_id=space,
            title='imported',
            content_md='parsed',
            source_file=source.name,
            original_path=str(source),
            source='upload',
            receipt_recorder=_recorder(),
        )
        progress.report_upload('finalizing', 95, result={'doc_id': doc['doc_id']})
    assert error.value.message == '上传任务执行权已失效'

    (record,) = registry.list_tasks(owner_id='owner')
    # Task must remain non-terminal ('saving') rather than being clobbered to 'failed'.
    assert record.status == 'saving'
    monkeypatch.setattr(registry, 'update', original_update)
    with connect_sqlite(registry.path) as conn:
        conn.execute("UPDATE tasks SET process_id='0' WHERE task_id=?", (record.task_id,))
    assert progress.reconcile_interrupted_imports(store) == [record.task_id]
    assert registry.get(record.task_id, owner_id='owner').status == 'completed'
    assert progress.reconcile_interrupted_imports(store) == []


def test_attachment_publish_fail_rolls_back_doc_fts_and_receipt(tmp_path, monkeypatch, isolated_task_registry):
    import shutil

    from features.knowledge.storage import KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('attachment content', encoding='utf-8')
    monkeypatch.setattr(shutil, 'copyfile', lambda *_a, **_k: (_ for _ in ()).throw(OSError('disk full')))

    with pytest.raises(OSError, match='disk full'), progress.track_upload('owner', '8' * 32, actor_id='creator'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        store.create_doc(
            'owner',
            space_id=space,
            title='imported',
            content_md='parsed',
            source_file=source.name,
            original_path=str(source),
            source='upload',
            receipt_recorder=_recorder(),
        )

    (record,) = isolated_task_registry.list_tasks(owner_id='owner')
    assert record.status == 'failed'
    with connect_sqlite(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_docs').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_attachments').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_fts').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_import_receipts').fetchone()[0] == 0
    assert not any(path.is_file() for path in store.attachment_dir.rglob('*'))


def test_fts_index_update_fail_rolls_back_doc_attachment_and_receipt(tmp_path, monkeypatch, isolated_task_registry):
    import sqlite3

    from features.knowledge.storage import KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('index fail content', encoding='utf-8')
    monkeypatch.setattr(
        store,
        '_replace_fts',
        lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError('fts update failed')),
    )

    with (
        pytest.raises(sqlite3.OperationalError, match='fts update failed'),
        progress.track_upload(
            'owner',
            '9' * 32,
            actor_id='creator',
        ),
    ):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        store.create_doc(
            'owner',
            space_id=space,
            title='imported',
            content_md='parsed',
            source_file=source.name,
            original_path=str(source),
            source='upload',
            receipt_recorder=_recorder(),
        )

    (record,) = isolated_task_registry.list_tasks(owner_id='owner')
    assert record.status == 'failed'
    with connect_sqlite(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_docs').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_attachments').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_import_receipts').fetchone()[0] == 0
    assert not any(path.is_file() for path in store.attachment_dir.rglob('*'))


def test_controller_crash_before_commit_and_after_finalizing(tmp_path, monkeypatch, isolated_task_registry):
    import hashlib

    from features.knowledge.storage import KnowledgeStore
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('crash test', encoding='utf-8')

    # Case 1: Controller crash during parsing (no commit).
    with progress.track_upload('owner', '0' * 32, actor_id='creator'):
        progress.report_upload('parsing', 30)
        (crashed,) = isolated_task_registry.list_tasks(owner_id='owner')
        monkeypatch.setattr(progress, 'finish_upload', lambda _status: False)
    with connect_sqlite(isolated_task_registry.path) as conn:
        conn.execute("UPDATE tasks SET process_id='0' WHERE task_id=?", (crashed.task_id,))
    reconciled = progress.reconcile_interrupted_imports(store)
    assert crashed.task_id in reconciled
    assert isolated_task_registry.get(crashed.task_id, owner_id='owner').status == 'failed'

    # Case 2: Crash after finalizing checkpoint (before finish_upload completed).
    monkeypatch.undo()
    monkeypatch.setattr(progress, '_registry', lambda: isolated_task_registry)
    with progress.track_upload('owner', 'a1' * 16, actor_id='creator'):
        progress.report_upload('parsing', 30)
        progress.report_upload('saving', 85)
        doc = store.create_doc(
            'owner',
            space_id=space,
            title='finalizing-crash',
            content_md='parsed',
            source_file=source.name,
            original_path=str(source),
            source='upload',
            receipt_recorder=_recorder(),
        )
        progress.report_upload(
            'finalizing',
            95,
            result={
                'document_owner_id': 'owner',
                'doc_id': doc['doc_id'],
                'original_sha256': doc['original_sha256'],
                'markdown_sha256': hashlib.sha256(str(doc['content_md'] or '').encode('utf-8')).hexdigest(),
                'updated_at': doc['updated_at'],
                'import_status': 'created',
            },
        )
        finalizing_rec = next(
            t for t in isolated_task_registry.list_tasks(owner_id='owner') if t.task_id != crashed.task_id
        )
    with connect_sqlite(isolated_task_registry.path) as conn:
        conn.execute("UPDATE tasks SET process_id='0' WHERE task_id=?", (finalizing_rec.task_id,))
    assert progress.reconcile_interrupted_imports(store) == [finalizing_rec.task_id]
    assert isolated_task_registry.get(finalizing_rec.task_id, owner_id='owner').status == 'completed'


def test_decode_cancel_and_lease_loss_right_before_receipt_stage_publish_nothing(
    tmp_path,
    isolated_task_registry,
):
    from features.knowledge.storage import KnowledgeStore
    from foundation.documents.progress import DocumentDecodeCancelledError
    from foundation.storage.database import connect_sqlite

    store = KnowledgeStore(tmp_path / 'knowledge.db', tmp_path / 'attachments')
    space = store.default_space_id('owner', 'gms')
    source = tmp_path / 'source.txt'
    source.write_text('cancel boundary', encoding='utf-8')

    async def run_disconnect_race():
        loop = asyncio.get_running_loop()
        disconnect = asyncio.Event()

        def decode_with_disconnect():
            progress.report_upload('parsing', 30)
            progress.report_upload('saving', 85)
            loop.call_soon_threadsafe(disconnect.set)
            # Wait deterministically until watch_disconnect sets record.cancel_event
            record = progress._live_record()
            assert record is not None and record.cancel_event is not None
            assert record.cancel_event.wait(timeout=2)
            store.create_doc(
                'owner',
                space_id=space,
                title='cancelled',
                content_md='parsed',
                source_file=source.name,
                original_path=str(source),
                source='upload',
            receipt_recorder=_recorder(),
        )

        async def receive():
            await disconnect.wait()
            return {'type': 'http.disconnect'}

        with (
            progress.track_upload('owner', 'b2' * 16, actor_id='creator'),
            pytest.raises((ApiError, DocumentDecodeCancelledError)),
        ):
            await progress.decode_upload(SimpleNamespace(receive=receive), decode_with_disconnect)

    asyncio.run(run_disconnect_race())
    with connect_sqlite(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM knowledge_docs').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM knowledge_import_receipts').fetchone()[0] == 0
    assert not any(path.is_file() for path in store.attachment_dir.rglob('*'))


def test_purge_removes_only_stale_files_staged_by_this_service(tmp_path, monkeypatch):
    import os

    from features.knowledge import api

    monkeypatch.setattr(api, "ATTACHMENT_DIR", tmp_path)
    now = time.time()
    stale = now - api.STAGED_UPLOAD_COOLDOWN_SECONDS - 60
    removed = tmp_path / "_tmp" / "owner-a" / "0123456789ab_guide.pdf"
    fresh = tmp_path / "_tmp" / "owner-a" / "ba9876543210_manual.pdf"
    foreign = tmp_path / "_tmp" / "owner-a" / "notes.txt"
    nested = tmp_path / "_tmp" / "owner-a" / "fedcba987654_bundle"
    other = tmp_path / "_tmp" / "owner-b" / "0123456789ab_guide.pdf"
    for path in (removed, fresh, foreign, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"staged")
    nested.mkdir()
    (nested / "index.html").write_text("bundle", encoding="utf-8")
    for path in (removed, foreign, nested, other):
        os.utime(path, (stale, stale))

    purged = api.purge_staged_uploads(now=now)

    assert sorted(purged) == sorted([str(removed), str(other)])
    assert not removed.exists() and not other.exists()
    assert not other.parent.exists(), "an emptied account directory is removed"
    assert fresh.exists() and foreign.exists()
    assert (nested / "index.html").exists(), "directories are never touched"


def test_purge_tolerates_a_missing_staging_root(tmp_path, monkeypatch):
    from features.knowledge import api

    monkeypatch.setattr(api, "ATTACHMENT_DIR", tmp_path / "absent")

    assert api.purge_staged_uploads() == []
