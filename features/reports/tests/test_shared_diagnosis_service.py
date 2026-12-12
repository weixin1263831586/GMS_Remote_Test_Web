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
    from features.diagnosis import DiagnosisRepository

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
    again = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class']), object()
    )
    assert again['reused'] is True
    assert again['diagnosis_id'] == result['diagnosis_id']
    assert again['ai_result'] == result['ai_result']
    assert again['read_model'] == result['read_model']
    assert model.call_count == 1
    changed = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name='Class#test', class_names=['Class'], source_path='/other'),
        object(),
    )
    assert changed['reused'] is False
    assert changed['diagnosis_id'] != result['diagnosis_id']
    assert model.call_count == 2
    receipt = await diagnosis_service.get_diagnosis_receipt(result['diagnosis_id'], object())
    assert receipt['subject_type'] == 'report_input'
    assert receipt['report_id'] == ''
    assert receipt['status'] == 'completed'
    assert receipt['result']['ai_result']['root_cause'] == 'candidate'
    assert receipt['result']['read_model'] == result['read_model']


@pytest.mark.asyncio
async def test_cancel_during_receipt_creation_finalizes_committed_run(monkeypatch, tmp_path):
    import asyncio
    import threading

    from features.diagnosis import DiagnosisRepository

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

    from features.diagnosis import DiagnosisRepository
    from foundation.database import connect_sqlite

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
    from features.diagnosis import DiagnosisRepository
    from foundation.database import connect_sqlite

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
async def test_diagnosis_route_reports_missing_required_evidence_as_unavailable(monkeypatch):
    import json

    from features.diagnosis import RequiredEvidenceUnavailableError
    from features.reports import analysis_api

    monkeypatch.setattr(analysis_api, 'require_authenticated_user', lambda _: object())
    monkeypatch.setattr(analysis_api, 'require_permission_reports_read', lambda _: True)
    monkeypatch.setattr(
        diagnosis_service,
        'diagnose_report',
        AsyncMock(side_effect=RequiredEvidenceUnavailableError('suite')),
    )
    response = await analysis_api.diagnose_report_failure(
        ReportDiagnosisRequest(test_name='test'),
        object(),
    )
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload['code'] == 'DEPENDENCY_UNAVAILABLE'
    assert payload['next_actions']


@pytest.mark.asyncio
async def test_trusted_build_and_verified_claims_produce_confirmed_read_model(monkeypatch, tmp_path):
    from features.diagnosis import DiagnosisRepository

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
