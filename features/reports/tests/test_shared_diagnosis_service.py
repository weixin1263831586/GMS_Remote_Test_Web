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
async def test_source_collection_precedes_model_and_is_not_version_proof(monkeypatch):
    monkeypatch.setattr(diagnosis_service, "require_authenticated_user", lambda _: object())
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
