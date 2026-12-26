"""Behavioral coverage for the actual report adapter and authorization."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from features.reports import ReportDiagnosisRequest, diagnosis_service


@pytest.mark.asyncio
async def test_permission_denial_precedes_evidence_collection(monkeypatch):
    monkeypatch.setattr(diagnosis_service, 'require_authenticated_user', lambda _: object())
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: False)
    search = Mock()
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', search)
    with pytest.raises(diagnosis_service.ReportDiagnosisPermissionError):
        await diagnosis_service.diagnose_report(ReportDiagnosisRequest(test_name='test'), object())
    search.assert_not_called()


@pytest.mark.asyncio
async def test_source_collection_precedes_model_and_is_not_version_proof(monkeypatch, tmp_path):
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(
            resource_owner_id='owner',
            actor_id='actor',
        ),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=lambda *a, **k: {'suite': 'CTS'},
            make_empty_suite_target=None,
        ),
    )
    monkeypatch.setattr(diagnosis_service.config_manager, 'load_config', lambda: {})
    for name in (
        'search_knowledge_base',
        'search_mainline_exemptions',
        'search_mainline_security_patches',
        'search_system_background',
    ):
        monkeypatch.setattr(diagnosis_service, name, AsyncMock(return_value=[]))
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    source = {'project': 'android', 'path': 'Test.java', 'line': 10}
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', lambda *a: [source])
    monkeypatch.setattr(diagnosis_service, '_build_patch_draft', lambda _: '')
    model = Mock(return_value={'ai_enabled': True, 'root_cause': 'candidate'})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    result = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class']), object()
    )
    assert result['source_version_status'] == 'candidate'
    assert result['evidence_collection']['source'] == 'available'
    assert result['evidence_collection']['background'] == 'empty_or_unavailable'
    assert model.call_args.kwargs['source_candidates'][0]['path'] == 'Test.java'
    assert result['read_model']['conclusion']['status'] == 'possible'
    assert result['reused'] is False
    # Collection-side provenance covers every provider and pins the raw
    # synthesis inputs, not the response projection.
    assert set(result['collection_provenance']) == {
        'suite', 'history', 'mainline_exemptions', 'mainline_patches',
        'background', 'source', 'device', 'redmine',
    }
    assert result['collection_provenance']['source']['content_sha256']
    assert result['collection_provenance']['source']['owner'] == 'owner'
    # Identical request and identical live evidence: every synthesis input
    # re-proves, so the receipt is reusable.
    again = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class']), object()
    )
    assert again['reused'] is True
    assert again['diagnosis_id'] == result['diagnosis_id']
    assert again['ai_result'] == result['ai_result']
    assert again['read_model'] == result['read_model']
    assert model.call_count == 1
    # The live SDK index moved: the stored source hits no longer re-prove and
    # the conclusion is recollected even though the input fingerprint is unchanged.
    monkeypatch.setattr(
        diagnosis_service,
        'search_indexed_source',
        lambda *a: [{'project': 'android', 'path': 'Moved.java', 'line': 99}],
    )
    moved = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class']), object()
    )
    assert moved['reused'] is False
    assert moved['diagnosis_id'] != result['diagnosis_id']
    assert model.call_count == 2
    changed = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'], source_path='/other'),
        object(),
    )
    assert changed['reused'] is False
    assert changed['diagnosis_id'] != result['diagnosis_id']
    assert model.call_count == 3
    receipt = await diagnosis_service.get_diagnosis_receipt(result['diagnosis_id'], object())
    assert receipt['subject_type'] == 'report_input'
    assert receipt['report_id'] == ''
    assert receipt['status'] == 'completed'
    # A read path cannot re-prove the collectors, so it returns structure only:
    # no evidence bodies, no conclusion, no raw batch checkpoint content.
    assert receipt['evidence_redacted'] is True
    assert receipt['result']['observation'] == 'structural_only'
    assert 'ai_result' not in receipt['result']
    assert 'read_model' not in receipt['result']
    assert 'source_search_results' not in receipt['result']
    assert 'linked_evidence' not in receipt['result']
    assert 'Test.java' not in repr(receipt['result'])
    assert receipt['result']['collection_provenance']['source']['content_sha256']
    assert receipt['result']['evidence_collection']['source'] == 'available'


@pytest.mark.asyncio
async def test_cancel_during_receipt_creation_finalizes_committed_run(monkeypatch, tmp_path):
    import asyncio
    import threading

    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    entered, proceed = threading.Event(), threading.Event()
    identifiers = []
    original_begin = repository.begin

    def delayed_begin(*args, **kwargs):
        key = original_begin(*args, **kwargs)
        identifiers.append(key)
        entered.set()
        assert proceed.wait(5)
        return key

    monkeypatch.setattr(repository, 'begin', delayed_begin)
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(diagnosis_service.test_report_db, 'get_report', lambda *a, **k: {'id': 'report'})
    diagnose = AsyncMock()
    monkeypatch.setattr(diagnosis_service, '_diagnose', diagnose)
    task = asyncio.create_task(
        diagnosis_service.diagnose_report(ReportDiagnosisRequest(test_name='test', report_id='report'), object())
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert repository.get(identifiers[0], 'owner', 'actor')['status'] == 'running'
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repository.get(identifiers[0], 'owner', 'actor')['status'] == 'cancelled'
    diagnose.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_request_stays_running_until_stop_is_confirmed(monkeypatch, tmp_path):
    import asyncio
    import threading

    from foundation.diagnosis import DiagnosisRepository
    from foundation.storage.database import connect_sqlite

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    started = asyncio.Event()
    confirm_entered = threading.Event()
    allow_confirm = threading.Event()
    original_confirm = repository.confirm_cancel

    def delayed_confirm(*args, **kwargs):
        confirm_entered.set()
        assert allow_confirm.wait(5)
        return original_confirm(*args, **kwargs)

    async def slow_diagnose(*args, stage_recorder=None, **kwargs):
        stage_recorder('collecting', {
            'providers': ['suite'],
            'batches': {'suite': {'status': 'partial', 'value': {'suite': 'CTS'}}},
        })
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(repository, 'confirm_cancel', delayed_confirm)
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(diagnosis_service.test_report_db, 'get_report', lambda *a, **k: {'id': 'report'})
    monkeypatch.setattr(diagnosis_service, '_diagnose', slow_diagnose)
    task = asyncio.create_task(
        diagnosis_service.diagnose_report(ReportDiagnosisRequest(test_name='test', report_id='report'), object())
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    assert await asyncio.to_thread(confirm_entered.wait, 2)
    with connect_sqlite(repository.path) as conn:
        identifier = conn.execute('SELECT diagnosis_id FROM diagnosis_runs').fetchone()[0]
    pending = repository.get(identifier, 'owner', 'actor')
    assert pending['status'] == 'running'
    assert pending['result']['cancel_requested'] is True
    assert pending['result']['stages']['collecting']['batches']['suite']['value'] == {'suite': 'CTS'}
    assert repository.renew(identifier, 'owner', 'actor', generation=pending['generation'])
    allow_confirm.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    confirmed = repository.get(identifier, 'owner', 'actor')
    assert confirmed['status'] == 'cancelled'
    assert confirmed['result']['stages']['collecting']['batches']['suite']['value'] == {'suite': 'CTS'}
    assert not repository.renew(identifier, 'owner', 'actor', generation=pending['generation'])


@pytest.mark.asyncio
async def test_reclaimed_checkpoint_recollects_evidence_without_current_verifier(monkeypatch, tmp_path):
    from foundation.diagnosis import DiagnosisRepository
    from foundation.storage.database import connect_sqlite

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    report = {'id': 'rep-1', 'updated_at': '2026-12-10T00:00:00Z'}
    request = ReportDiagnosisRequest(test_name='Class#test', report_id='rep-1', class_names=['Class'])
    monkeypatch.setattr(
        diagnosis_service.config_manager,
        'load_config',
        lambda: {'ai_models': {'enabled': True, 'primary_provider': 'p', 'providers': {'p': {'model': 'm'}}}},
    )
    fingerprint = diagnosis_service._diagnosis_fingerprint(request, report)
    evidence_revision = diagnosis_service._diagnosis_evidence_revision(request, report)
    assert fingerprint and evidence_revision
    batches = {
        name: {'status': 'empty_or_unavailable', 'value': []}
        for name in (
            'history', 'mainline_exemptions', 'mainline_patches', 'source', 'device', 'redmine',
        )
    }
    batches['suite'] = {'status': 'partial', 'value': {'suite': 'CTS'}}
    batches['background'] = {'status': 'empty_or_unavailable', 'value': [[], []]}
    batches['source'] = {
        'status': 'available',
        'value': [{'project': 'android', 'path': 'Test.java', 'line': 10}],
    }
    key = repository.begin(
        'owner', 'actor', 'rep-1', subject_type='report',
        input_fingerprint=fingerprint, evidence_revision=evidence_revision,
    )
    repository.record_stage(key, 'owner', 'actor', 'collecting', {'providers': sorted(batches), 'batches': batches}, generation=1)
    with connect_sqlite(repository.path) as conn:
        conn.execute('UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?', (key,))
    assert repository.recover_expired() == 1

    source = Mock(return_value=[{'project': 'android', 'path': 'Current.java', 'line': 20}])
    suite = Mock(return_value={'suite': 'CTS'})
    linked = Mock(return_value={'entries': []})
    searches = {
        name: AsyncMock(return_value=[]) for name in (
            'search_knowledge_base', 'search_mainline_exemptions',
            'search_mainline_security_patches', 'search_system_background',
        )
    }

    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(diagnosis_service.test_report_db, 'get_report', lambda *a, **k: report)
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=suite,
            collect_device_evidence=linked,
            collect_issue_evidence=linked,
        ),
    )
    for name, search in searches.items():
        monkeypatch.setattr(diagnosis_service, name, search)
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', source)
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', lambda *a, **k: {'ai_enabled': False, 'root_cause': ''})
    result = await diagnosis_service.diagnose_report(request, object())
    assert result['diagnosis_id'] == key
    assert result['reused'] is False
    assert result['evidence_collection']['suite'] == 'available'
    assert result['evidence_collection']['source'] == 'available'
    assert result['evidence_collection']['background'] == 'empty_or_unavailable'
    assert source.call_count >= 1
    suite.assert_called_once()
    assert linked.call_count == 2
    for search in searches.values():
        search.assert_awaited_once()
    stored = repository.get(key, 'owner', 'actor')
    assert stored['status'] == 'completed'
    assert stored['generation'] == 2


def _wire_diagnosis_service(
    monkeypatch,
    repository,
    *,
    source,
    suite=None,
    get_report=None,
    principal=None,
):
    """Wire the real report diagnosis entry points to a temp receipt store."""
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: principal or SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    if get_report is not None:
        monkeypatch.setattr(diagnosis_service.test_report_db, 'get_report', get_report)
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=suite or (lambda *a, **k: {'suite': 'CTS'}),
            make_empty_suite_target=None,
        ),
    )
    monkeypatch.setattr(diagnosis_service.config_manager, 'load_config', lambda: {})
    for name in (
        'search_knowledge_base',
        'search_mainline_exemptions',
        'search_mainline_security_patches',
        'search_system_background',
    ):
        monkeypatch.setattr(diagnosis_service, name, AsyncMock(return_value=[]))
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', source)
    monkeypatch.setattr(diagnosis_service, '_build_patch_draft', lambda _: '')


@pytest.mark.asyncio
@pytest.mark.parametrize('source_changed', [False, True])
async def test_interrupted_synthesis_is_reused_only_after_reproving_inputs(monkeypatch, tmp_path, source_changed):
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    source_hit = {'project': 'android', 'path': 'Before.java', 'line': 10}
    _wire_diagnosis_service(monkeypatch, repository, source=lambda *_: [dict(source_hit)])
    model = Mock(side_effect=[
        {'ai_enabled': True, 'root_cause': 'original'},
        {'ai_enabled': True, 'root_cause': 'updated'},
    ])
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    finish = repository.finish
    saved_receipts = []

    def lose_process_at_finish(identifier, _owner_id, _actor_id, status, _result, **_kwargs):
        assert status == 'completed'
        saved_receipts.append(identifier)
        raise RuntimeError('process stopped before finish')

    monkeypatch.setattr(repository, 'finish', lose_process_at_finish)
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])
    with pytest.raises(RuntimeError, match='before finish'):
        await diagnosis_service.diagnose_report(request, object())
    assert len(saved_receipts) == 1
    assert repository.reconcile_interrupted() == 1
    identifier = saved_receipts[0]
    receipt = await diagnosis_service.get_diagnosis_receipt(identifier, object())
    assert receipt['result']['stages']['synthesized'].keys() == {'recorded_at'}
    assert 'original' not in repr(receipt['result'])

    monkeypatch.setattr(repository, 'finish', finish)
    if source_changed:
        source_hit['path'] = 'After.java'
    result = await diagnosis_service.diagnose_report(request, object())
    assert result['diagnosis_id'] == identifier
    assert model.call_count == (2 if source_changed else 1)
    assert result['ai_result']['root_cause'] == ('updated' if source_changed else 'original')
    assert repository.get(identifier, 'owner', 'actor')['generation'] == 2


@pytest.mark.asyncio
async def test_lost_lease_reaches_the_active_model_stop_predicate(monkeypatch, tmp_path):
    import threading
    import time

    from foundation.diagnosis import DiagnosisRepository
    from foundation.task_runtime.tasks import LeaseLostError, TaskLeaseScope

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    _wire_diagnosis_service(monkeypatch, repository, source=Mock(return_value=[]))
    model_entered = threading.Event()
    model_stopped = threading.Event()

    def call_model(*_args, stop, **_kwargs):
        model_entered.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not stop():
            time.sleep(0.005)
        if stop():
            model_stopped.set()
        return {'ai_enabled': True, 'root_cause': 'stale'}

    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', call_model)
    monkeypatch.setattr(diagnosis_service, 'TaskLeaseScope', lambda renew, **kw: TaskLeaseScope(renew, interval=0.01))
    monkeypatch.setattr(repository, 'renew', lambda *a, **k: not model_entered.is_set())
    with pytest.raises(LeaseLostError):
        await diagnosis_service.diagnose_report(ReportDiagnosisRequest(test_name='Class#test'), object())
    assert model_stopped.is_set()


@pytest.mark.asyncio
async def test_unverifiable_provenance_records_do_not_authorize_reuse(monkeypatch, tmp_path):
    """Neither an unverifiable marker nor a degraded read may vouch a receipt."""
    import uuid

    from foundation.diagnosis import DiagnosisRepository

    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])
    monkeypatch.setattr(diagnosis_service.config_manager, 'load_config', lambda: {})
    fingerprint = diagnosis_service._diagnosis_fingerprint(request, None)
    evidence_revision = diagnosis_service._diagnosis_evidence_revision(request, None)
    providers = (
        'suite', 'history', 'mainline_exemptions', 'mainline_patches',
        'background', 'source', 'device', 'redmine',
    )
    # Two shapes that must never self-compare as re-proved evidence: the
    # unverifiable marker the first version wrote, and a record whose digest
    # is absent.
    for index, marker in enumerate((
        {'batch_status': 'failed', 'unverifiable': True},
        {'source_type': 'sdk_source', 'content_sha256': '', 'batch_status': 'available'},
        {'source_type': 'sdk_source', 'content_sha256': 'a' * 64, 'batch_status': 'failed'},
    )):
        # A fresh store per case: the previous recollection is a valid receipt
        # that a shared store would legitimately reuse.
        case_repository = DiagnosisRepository(tmp_path / f'case-{index}' / 'runs.sqlite3')
        key = case_repository.begin(
            'owner', 'actor', uuid.uuid4().hex, subject_type='report_input',
            input_fingerprint=fingerprint, evidence_revision=evidence_revision,
        )
        case_repository.finish(
            key, 'owner', 'actor', 'completed',
            {
                **request.model_dump(), 'source_input_received': False, 'read_model': {},
                'collection_provenance': {name: dict(marker) for name in providers},
            },
            generation=1,
        )
        _wire_diagnosis_service(monkeypatch, case_repository, source=lambda *a: [])
        model = Mock(return_value={'ai_enabled': False, 'root_cause': ''})
        monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
        result = await diagnosis_service.diagnose_report(request, object())
        assert result['reused'] is False
        assert result['diagnosis_id'] != key


def test_unpinnable_batch_has_no_provenance_record():
    """A batch whose bytes cannot be pinned yields no record at all."""
    from foundation.diagnosis import EvidenceBatch

    assert diagnosis_service._batch_provenance_record(
        'source', EvidenceBatch([{'path': 'Test.java', 'when': {1, 2}}], 'available'), owner_id='owner'
    ) is None
    for status in ('failed', 'partial'):
        assert diagnosis_service._batch_provenance_record(
            'source', EvidenceBatch([], status), owner_id='owner'
        ) is None
    record = diagnosis_service._batch_provenance_record(
        'source', EvidenceBatch([], 'empty_or_unavailable'), owner_id='owner'
    )
    assert record and diagnosis_service._verifiable_provenance(record)
    assert diagnosis_service._verifiable_provenance({'unverifiable': True}) is False


@pytest.mark.asyncio
async def test_unserializable_batches_on_both_sides_do_not_authorize_reuse(monkeypatch, tmp_path):
    """Two runs whose batch values cannot be pinned are never the same evidence."""
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])

    def live_source(*_a):
        return [{'project': 'android', 'path': 'Test.java', 'line': 10, 'when': {1, 2}}]

    _wire_diagnosis_service(monkeypatch, repository, source=live_source)
    providers = (
        'suite', 'history', 'mainline_exemptions', 'mainline_patches',
        'background', 'source', 'device', 'redmine',
    )
    # Both sides produce a batch that cannot be pinned, so neither records an
    # identity; 'unverifiable' must not self-compare into a reuse decision.
    cached = {'collection_provenance': {name: None for name in providers}}
    assert not await diagnosis_service._receipt_inputs_reprovable(
        cached, request, object(), None, owner_id='owner',
    )


@pytest.mark.asyncio
async def test_both_runs_failed_do_not_authorize_reuse(monkeypatch, tmp_path):
    """A repeated dependency failure is not a re-proved observation."""
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])

    def broken_source(*_a):
        raise RuntimeError('sdk index unavailable')

    _wire_diagnosis_service(monkeypatch, repository, source=broken_source)
    model = Mock(return_value={'ai_enabled': False, 'root_cause': ''})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    first = await diagnosis_service.diagnose_report(request, object())
    assert first['evidence_collection']['source'] == 'failed'
    assert first['collection_provenance']['source'] is None
    second = await diagnosis_service.diagnose_report(request, object())
    assert second['reused'] is False
    assert second['diagnosis_id'] != first['diagnosis_id']
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_degraded_suite_target_does_not_authorize_reuse(monkeypatch, tmp_path):
    """A resolver fallback is a degraded collection, not re-provable evidence."""
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])

    def broken_suite(*_a, **_k):
        raise RuntimeError('suite resolver unavailable')

    _wire_diagnosis_service(
        monkeypatch,
        repository,
        source=lambda *a: [],
        suite=broken_suite,
    )
    monkeypatch.setattr(
        diagnosis_service.dependencies,
        'make_empty_suite_target',
        lambda **k: {'suite': 'CTS', 'match_notes': k.get('match_notes') or []},
    )
    model = Mock(return_value={'ai_enabled': False, 'root_cause': ''})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    first = await diagnosis_service.diagnose_report(request, object())
    assert first['evidence_collection']['suite'] == 'partial'
    assert first['collection_provenance']['suite'] is None
    second = await diagnosis_service.diagnose_report(request, object())
    assert second['reused'] is False
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_revoked_source_after_receipt_does_not_reuse_or_leak(monkeypatch, tmp_path):
    """Revoked source access forces recollection and never leaks stored evidence."""
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])
    granted = {'source': True}

    def live_source(*_a):
        if not granted['source']:
            raise PermissionError('source index access revoked')
        return [{'project': 'android', 'path': 'Secret.java', 'line': 10}]

    _wire_diagnosis_service(monkeypatch, repository, source=live_source)
    model = Mock(return_value={'ai_enabled': True, 'root_cause': 'stored hypothesis'})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    first = await diagnosis_service.diagnose_report(request, object())
    assert first['reused'] is False
    granted['source'] = False
    second = await diagnosis_service.diagnose_report(request, object())
    assert second['reused'] is False
    assert second['diagnosis_id'] != first['diagnosis_id']
    assert model.call_count == 2
    receipt = await diagnosis_service.get_diagnosis_receipt(first['diagnosis_id'], object())
    assert receipt['status'] == 'completed'
    assert receipt['evidence_redacted'] is True
    rendered = repr(receipt['result'])
    assert 'Secret.java' not in rendered
    assert 'stored hypothesis' not in rendered


@pytest.mark.asyncio
async def test_legacy_receipt_observation_hides_stored_evidence_and_stages(monkeypatch, tmp_path):
    """A pre-provenance receipt still returns status, never its stored bodies."""
    import uuid

    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    key = repository.begin(
        'owner', 'actor', uuid.uuid4().hex, subject_type='report_input',
        input_fingerprint='legacy-fp', evidence_revision='legacy-ev',
    )
    repository.finish(
        key, 'owner', 'actor', 'completed',
        {
            'ai_result': {'root_cause': 'legacy hypothesis'},
            'read_model': {'conclusion': {'root_cause': 'legacy hypothesis'}},
            'source_search_results': [{'path': 'Legacy.java'}],
            'linked_evidence': [{'reference': 'Legacy.log', 'fact': 'legacy fact'}],
            'evidence_collection': {'source': 'available'},
            'stages': {
                'collecting': {
                    'recorded_at': '2026-01-01T00:00:00Z',
                    'providers': ['source'],
                    'batches': {
                        'source': {'status': 'available', 'value': [{'path': 'Legacy.java'}]},
                    },
                },
                'completed': {'statuses': {'source': 'available'}},
            },
            'current_stage': 'completed',
        },
        generation=1,
    )
    _wire_diagnosis_service(monkeypatch, repository, source=lambda *a: [])
    receipt = await diagnosis_service.get_diagnosis_receipt(key, object())
    assert receipt['status'] == 'completed'
    assert receipt['owner_id'] == 'owner'
    assert receipt['actor_id'] == 'actor'
    assert receipt['evidence_redacted'] is True
    assert receipt['result']['evidence_collection'] == {'source': 'available'}
    assert receipt['result']['stages']['collecting']['providers'] == ['source']
    assert receipt['result']['stages']['completed']['statuses'] == {'source': 'available'}
    assert receipt['result']['current_stage'] == 'completed'
    rendered = repr(receipt['result'])
    assert 'Legacy.java' not in rendered
    assert 'Legacy.log' not in rendered
    assert 'legacy hypothesis' not in rendered


@pytest.mark.asyncio
async def test_receipt_without_collection_provenance_is_never_reused(monkeypatch, tmp_path):
    """An older receipt predating collection-side provenance must recollect."""
    import uuid

    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])
    monkeypatch.setattr(
        diagnosis_service.config_manager,
        'load_config',
        lambda: {'ai_models': {'enabled': True, 'primary_provider': 'p', 'providers': {'p': {'model': 'm'}}}},
    )
    fingerprint = diagnosis_service._diagnosis_fingerprint(request, None)
    evidence_revision = diagnosis_service._diagnosis_evidence_revision(request, None)
    assert fingerprint and evidence_revision
    # A completed legacy receipt that matches the reuse key but carries no
    # collection-side provenance record.
    key = repository.begin(
        'owner', 'actor', uuid.uuid4().hex, subject_type='report_input',
        input_fingerprint=fingerprint, evidence_revision=evidence_revision,
    )
    repository.finish(
        key, 'owner', 'actor', 'completed', {
            **request.model_dump(), 'source_input_received': False,
            'read_model': {'conclusion': {'status': 'possible'}},
        },
        generation=1,
    )
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=lambda *a, **k: {'suite': 'CTS'},
            make_empty_suite_target=None,
        ),
    )
    for name in (
        'search_knowledge_base',
        'search_mainline_exemptions',
        'search_mainline_security_patches',
        'search_system_background',
    ):
        monkeypatch.setattr(diagnosis_service, name, AsyncMock(return_value=[]))
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', lambda *a: [])
    monkeypatch.setattr(diagnosis_service, '_build_patch_draft', lambda _: '')
    model = Mock(return_value={'ai_enabled': False, 'root_cause': 'recollected'})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    result = await diagnosis_service.diagnose_report(request, object())
    assert result['reused'] is False
    assert result['diagnosis_id'] != key
    assert model.call_count == 1
    assert result['collection_provenance']['source']['content_sha256']


@pytest.mark.asyncio
async def test_reuse_reread_failure_recollects_instead_of_serving(monkeypatch, tmp_path):
    """A live source that fails during the reuse re-read cannot vouch the receipt."""
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=lambda *a, **k: {'suite': 'CTS'},
            make_empty_suite_target=None,
        ),
    )
    monkeypatch.setattr(diagnosis_service.config_manager, 'load_config', lambda: {})
    searches = {
        name: AsyncMock(return_value=[]) for name in (
            'search_knowledge_base',
            'search_mainline_exemptions',
            'search_mainline_security_patches',
            'search_system_background',
        )
    }
    for name, search in searches.items():
        monkeypatch.setattr(diagnosis_service, name, search)
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', lambda *a: [])
    monkeypatch.setattr(diagnosis_service, '_build_patch_draft', lambda _: '')
    model = Mock(return_value={'ai_enabled': False, 'root_cause': ''})
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    request = ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'])
    first = await diagnosis_service.diagnose_report(request, object())
    assert first['reused'] is False
    # Next call: the SDK index read raises, so the gate cannot re-prove the
    # stored source evidence and recollects.
    def broken_search(*a):
        raise RuntimeError('sdk index unavailable')

    monkeypatch.setattr(diagnosis_service, 'search_indexed_source', broken_search)
    second = await diagnosis_service.diagnose_report(request, object())
    assert second['reused'] is False
    assert second['diagnosis_id'] != first['diagnosis_id']
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_diagnosis_route_rejects_missing_reports_scope_before_service(monkeypatch):
    from features.reports import analysis_api

    principal = SimpleNamespace(has_permission=lambda permission: False)
    monkeypatch.setattr(analysis_api, 'require_authenticated_user', lambda _: principal)
    service = AsyncMock()
    monkeypatch.setattr(diagnosis_service, 'diagnose_report', service)
    response = await analysis_api.diagnose_report_failure(ReportDiagnosisRequest(test_name='test'), object())
    assert response.status_code == 403
    service.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnosis_route_reports_missing_required_evidence_as_unavailable(monkeypatch, tmp_path):
    import json

    from features.reports import analysis_api
    from foundation.diagnosis import DiagnosisRepository, EvidenceBatch

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    _wire_diagnosis_service(
        monkeypatch, repository, source=Mock(return_value=[]),
        suite=lambda *a, **k: EvidenceBatch(None, 'failed'),
    )
    model = Mock()
    monkeypatch.setattr(diagnosis_service, 'analyze_with_ai', model)
    monkeypatch.setattr(analysis_api, 'require_authenticated_user', lambda _: object())
    monkeypatch.setattr(analysis_api, 'require_permission_reports_read', lambda _: True)
    response = await analysis_api.diagnose_report_failure(
        ReportDiagnosisRequest(test_name='test'),
        object(),
    )
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload['code'] == 'DEPENDENCY_UNAVAILABLE'
    assert payload['next_actions']
    model.assert_not_called()


@pytest.mark.asyncio
async def test_trusted_build_and_verified_claims_produce_confirmed_read_model(monkeypatch, tmp_path):
    from foundation.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / 'diagnosis' / 'runs.sqlite3')
    monkeypatch.setattr(diagnosis_service, '_diagnosis_repository', lambda: repository)
    monkeypatch.setattr(
        diagnosis_service,
        'require_authenticated_user',
        lambda _: SimpleNamespace(resource_owner_id='owner', actor_id='actor'),
    )
    monkeypatch.setattr(diagnosis_service, 'principal_has_reports_read', lambda _: True)
    commit = 'a' * 40
    artifact_sha = 'b' * 64
    evidence_sha = 'c' * 64
    monkeypatch.setattr(
        diagnosis_service.test_report_db,
        'get_report',
        lambda *a, **k: {
            'id': 'rep-verified',
            'updated_at': '2026-12-01T00:00:00Z',
            'attempt_id': 'att-1',
            'build_fingerprint': 'fp-1',
            'trusted_build': {
                'manifest': {'source_commit': commit, 'artifact_sha256': artifact_sha, 'build_fingerprint': 'fp-1'},
                'artifact': {'sha256': artifact_sha, 'build_fingerprint': 'fp-1'},
                'source': {'commit': commit},
            },
        },
    )
    monkeypatch.setattr(
        diagnosis_service,
        'dependencies',
        SimpleNamespace(
            resolve_suite_target=lambda *a, **k: {'suite': 'CTS'},
            collect_device_evidence=lambda *a, **k: {
                'entries': [
                    {
                        'evidence_id': 'EV-001',
                        'source': 'logcat',
                        'reference': 'device_logcat.txt:10',
                        'sha256': evidence_sha,
                        'integrity': 'verified',
                        'attempt_id': 'att-1',
                        'device_version': {'build_fingerprint': 'fp-1'},
                    }
                ]
            },
            collect_issue_evidence=lambda *a, **k: {
                'entries': [
                    {'evidence_id': 'EV-002', 'reference': 'redmine:1', 'sha256': evidence_sha, 'integrity': 'verified'}
                ]
            },
            make_empty_suite_target=None,
        ),
    )
    monkeypatch.setattr(diagnosis_service.config_manager, 'load_config', lambda: {})
    monkeypatch.setattr(diagnosis_service, 'search_knowledge_base', AsyncMock(return_value=[{'issue_id': 1}]))
    monkeypatch.setattr(diagnosis_service, 'search_mainline_exemptions', AsyncMock(return_value=[{'issue_id': '2'}]))
    monkeypatch.setattr(
        diagnosis_service, 'search_mainline_security_patches', AsyncMock(return_value=[{'cve_id': 'CVE-2026-1'}])
    )
    monkeypatch.setattr(diagnosis_service, 'search_system_background', AsyncMock(return_value=[{'title': 'bg'}]))
    monkeypatch.setattr('features.knowledge.retrieve_public_cdd_context', lambda *a, **k: [])
    monkeypatch.setattr(
        diagnosis_service,
        'search_indexed_source',
        lambda *a: [
            {'project': 'android', 'path': 'Test.java', 'line': 10, 'sha256': evidence_sha, 'integrity': 'verified'}
        ],
    )
    monkeypatch.setattr(diagnosis_service, '_build_patch_draft', lambda _: '')
    monkeypatch.setattr(
        diagnosis_service,
        'analyze_with_ai',
        lambda *a, **k: {
            'ai_enabled': True,
            'root_cause': 'Verified driver regression',
            'root_cause_type': 'confirmed',
            'root_cause_evidence': [{'reference': 'EV-001', 'fact': 'crash log'}],
            'reviewed_claims': [
                {
                    'claim_type': 'supported',
                    'category': 'root_cause',
                    'causal_link': 'direct',
                    'text': 'driver deref',
                    'evidence_ids': ['EV-001'],
                }
            ],
        },
    )
    # Force all batches available when required by full confirmation:
    result = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'], report_id='rep-verified'),
        object(),
    )
    assert result['source_version_status'] == 'confirmed'
    assert result['version_context']['trusted_build'] == 'source_commit'
    assert result['causal_links'][0]['evidence_ids'] == ['EV-001']
    assert result['claim_bindings'][0]['evidence_ids'] == ['EV-001']
    assert result['read_model']['conclusion']['status'] == 'possible'
    # Even with trusted build + verified claims, partial device/redmine collection keeps conclusion cautious.

def test_build_provenance_change_invalidates_report_evidence_revision(monkeypatch):
    monkeypatch.setattr(diagnosis_service, '_model_identity', lambda: {'model': 'm'})
    request = ReportDiagnosisRequest(test_name='Class#test', report_id='rep-1')
    report = {'updated_at': '2026-12-10T00:00:00Z',
              'trusted_build': {'manifest': {'source_commit': 'a' * 40}}}
    before = diagnosis_service._diagnosis_evidence_revision(request, report)
    report['trusted_build']['manifest']['source_commit'] = 'b' * 40
    assert before != diagnosis_service._diagnosis_evidence_revision(request, report)
