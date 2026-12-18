from unittest.mock import AsyncMock, Mock

import pytest

from features.assistant import failure_analysis


@pytest.mark.asyncio
async def test_apk_source_enrichment_uses_each_diagnosed_group(monkeypatch):
    failures = [
        {"name": "TestA", "module": "First"},
        {"name": "TestA", "module": "First"},
        {"name": "TestB", "module": "Second"},
        {"name": "TestC", "module": "Third"},
    ]
    monkeypatch.setattr(failure_analysis, "_analyze_saved_report", AsyncMock(return_value={
        "failures": failures, "summary": {"fail": 9},
    }))
    monkeypatch.setattr(failure_analysis, "_diagnose_report_failure", AsyncMock(side_effect=[
        None, {"summary": "second diagnosis"}, {"summary": "third diagnosis"},
    ]))
    apk = AsyncMock(side_effect=[
        {"task_id": "2", "snippet": {"snippet": "source text"}},
        {"task_id": "3", "snippet": None},
    ])
    monkeypatch.setattr(failure_analysis, "_run_apk_source_analysis", apk)
    monkeypatch.setattr(failure_analysis, "_append_message", Mock())

    result = await failure_analysis._run_failure_analysis_pipeline(
        {}, {"policy": {"apk_source_analysis": True}}, {"timestamp": "report"}, object(),
    )

    assert [call.args[3]["index"] for call in apk.await_args_list] == [2, 3]
    assert apk.await_args_list[0].kwargs["deadline"] == apk.await_args_list[1].kwargs["deadline"]
    assert [item["failure_indices"] for item in result["diagnoses"]] == [[0, 1], [2], [3]]
    assert result["diagnosis_coverage"]["total_failures"] == 9
    assert result["diagnosis_coverage"]["unparsed_failures"] == 5
    assert result["diagnosis_coverage"]["diagnosed_failures"] == 2
    assert result["diagnoses"][1]["apk_source_status"] == "source_found"
    assert result["diagnoses"][2]["apk_source_status"] == "source_unavailable"
    assert result["apk_source_analysis"]["task_id"] == "2"


@pytest.mark.asyncio
async def test_failure_analysis_pipeline_checkpoints_and_resumes_completed_groups(monkeypatch):
    failures = [
        {"name": "TestA", "module": "First"},
        {"name": "TestB", "module": "Second"},
    ]
    monkeypatch.setattr(failure_analysis, "_analyze_saved_report", AsyncMock(return_value={
        "failures": failures, "summary": {"fail": 2},
    }))
    diagnose = AsyncMock(side_effect=[
        {"summary": "first diagnosis"},
        None,
        {"summary": "second diagnosis on resume"},
    ])
    apk = AsyncMock(side_effect=[
        {"task_id": "1", "snippet": {"snippet": "first snippet"}},
        {"task_id": "2", "snippet": {"snippet": "second snippet"}},
    ])
    monkeypatch.setattr(failure_analysis, "_diagnose_report_failure", diagnose)
    monkeypatch.setattr(failure_analysis, "_run_apk_source_analysis", apk)
    monkeypatch.setattr(failure_analysis, "_append_message", Mock())

    session = {}
    policy = {"policy": {"apk_source_analysis": True}}
    first = await failure_analysis._run_failure_analysis_pipeline(
        session, policy, {"timestamp": "rep-resume"}, object(),
    )
    assert first["diagnosis_coverage"]["completed_groups"] == 1
    assert first["diagnosis_coverage"]["resumed_groups"] == 0

    resumed = await failure_analysis._run_failure_analysis_pipeline(
        session, policy, {"timestamp": "rep-resume"}, object(),
    )
    assert resumed["diagnosis_coverage"]["completed_groups"] == 2
    assert resumed["diagnosis_coverage"]["resumed_groups"] == 1
    assert diagnose.await_count == 3
    assert apk.await_count == 2
