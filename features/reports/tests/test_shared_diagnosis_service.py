"""Behavioral coverage for the actual report adapter and authorization."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from features.reports import ReportDiagnosisRequest, diagnosis_service


@pytest.mark.asyncio
async def test_permission_denial_precedes_evidence_collection(monkeypatch):
    monkeypatch.setattr(diagnosis_service, "require_authenticated_user", lambda _: object())
    monkeypatch.setattr(diagnosis_service, "principal_has_reports_read", lambda _: False)
    search = Mock()
    monkeypatch.setattr(diagnosis_service, "search_indexed_source", search)
    with pytest.raises(diagnosis_service.ReportDiagnosisPermissionError):
        await diagnosis_service.diagnose_report(ReportDiagnosisRequest(test_name="test"), object())
    search.assert_not_called()


@pytest.mark.asyncio
async def test_source_collection_precedes_model_and_is_not_version_proof(monkeypatch, tmp_path):
    from features.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    monkeypatch.setattr(diagnosis_service, "_diagnosis_repository", lambda: repository)
    monkeypatch.setattr(diagnosis_service, "require_authenticated_user", lambda _: SimpleNamespace(
        resource_owner_id="owner", actor_id="actor",
    ))
    monkeypatch.setattr(diagnosis_service, "principal_has_reports_read", lambda _: True)
    monkeypatch.setattr(diagnosis_service, "dependencies", SimpleNamespace(
        resolve_suite_target=lambda *a, **k: {"suite": "CTS"}, make_empty_suite_target=None,
    ))
    monkeypatch.setattr(diagnosis_service.config_manager, "load_config", lambda: {})
    for name in ("search_knowledge_base", "search_mainline_exemptions",
                 "search_mainline_security_patches", "search_system_background"):
        monkeypatch.setattr(diagnosis_service, name, AsyncMock(return_value=[]))
    monkeypatch.setattr("features.knowledge.retrieve_public_cdd_context", lambda *a, **k: [])
    source = {"project": "android", "path": "Test.java", "line": 10}
    monkeypatch.setattr(diagnosis_service, "search_indexed_source", lambda *a: [source])
    monkeypatch.setattr(diagnosis_service, "_build_patch_draft", lambda _: "")
    model = Mock(return_value={"ai_enabled": True, "root_cause": "candidate"})
    monkeypatch.setattr(diagnosis_service, "analyze_with_ai", model)
    result = await diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name="Class#test", class_names=["Class"]), object()
    )
    assert result["source_version_status"] == "candidate"
    assert result["evidence_collection"]["source"] == "available"
    assert result["evidence_collection"]["background"] == "empty_or_unavailable"
    assert model.call_args.kwargs["source_candidates"][0]["path"] == "Test.java"
    assert result["read_model"]["conclusion"]["status"] == "possible"
    receipt = await diagnosis_service.get_diagnosis_receipt(result["diagnosis_id"], object())
    assert receipt["subject_type"] == "report_input"
    assert receipt["report_id"] == ""
    assert receipt["status"] == "completed"


@pytest.mark.asyncio
async def test_cancel_during_receipt_creation_finalizes_committed_run(monkeypatch, tmp_path):
    import asyncio
    import threading

    from features.diagnosis import DiagnosisRepository

    repository = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    entered, proceed = threading.Event(), threading.Event()
    identifiers = []
    original_begin = repository.begin

    def delayed_begin(*args, **kwargs):
        key = original_begin(*args, **kwargs)
        identifiers.append(key)
        entered.set()
        assert proceed.wait(5)
        return key

    monkeypatch.setattr(repository, "begin", delayed_begin)
    monkeypatch.setattr(diagnosis_service, "_diagnosis_repository", lambda: repository)
    monkeypatch.setattr(diagnosis_service, "require_authenticated_user", lambda _: SimpleNamespace(
        resource_owner_id="owner", actor_id="actor"))
    monkeypatch.setattr(diagnosis_service, "principal_has_reports_read", lambda _: True)
    monkeypatch.setattr(diagnosis_service.test_report_db, "get_report", lambda *a, **k: {"id": "report"})
    diagnose = AsyncMock()
    monkeypatch.setattr(diagnosis_service, "_diagnose", diagnose)
    task = asyncio.create_task(diagnosis_service.diagnose_report(
        ReportDiagnosisRequest(test_name="test", report_id="report"), object()))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert repository.get(identifiers[0], "owner", "actor")["status"] == "running"
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repository.get(identifiers[0], "owner", "actor")["status"] == "cancelled"
    diagnose.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnosis_route_rejects_missing_reports_scope_before_service(monkeypatch):
    from features.reports import analysis_api

    principal = SimpleNamespace(has_permission=lambda permission: False)
    monkeypatch.setattr(analysis_api, "require_authenticated_user", lambda _: principal)
    service = AsyncMock()
    monkeypatch.setattr(diagnosis_service, "diagnose_report", service)
    response = await analysis_api.diagnose_report_failure(
        ReportDiagnosisRequest(test_name="test"), object()
    )
    assert response.status_code == 403
    service.assert_not_awaited()


@pytest.mark.asyncio
async def test_diagnosis_route_reports_missing_required_evidence_as_unavailable(monkeypatch):
    import json

    from features.diagnosis import RequiredEvidenceUnavailableError
    from features.reports import analysis_api

    monkeypatch.setattr(analysis_api, "require_authenticated_user", lambda _: object())
    monkeypatch.setattr(analysis_api, "require_permission_reports_read", lambda _: True)
    monkeypatch.setattr(
        diagnosis_service, "diagnose_report", AsyncMock(side_effect=RequiredEvidenceUnavailableError("suite")),
    )
    response = await analysis_api.diagnose_report_failure(
        ReportDiagnosisRequest(test_name="test"), object(),
    )
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload["code"] == "DEPENDENCY_UNAVAILABLE"
    assert payload["next_actions"]
