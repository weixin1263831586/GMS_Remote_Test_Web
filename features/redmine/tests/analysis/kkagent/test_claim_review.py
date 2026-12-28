"""Publication requires complete, report-bound claim review with real evidence."""

import json
from unittest.mock import AsyncMock

import pytest

from features.redmine.analysis.kkagent.analyzer import KkAgentRedmineAnalyzer, _merge_traces, _StreamFallback
from features.redmine.analysis.kkagent.claim_review import (
    report_digest,
    report_units,
    review_prompt,
    structured_review_actions,
    validate_review,
)
from features.redmine.analysis.kkagent.evidence_gate import evaluate_evidence_gate, gate_errors
from features.redmine.analysis.kkagent.native_summary import native_evidence_repair_prompt, native_summary_result
from features.redmine.analysis.kkagent.preflight import McpHealthProbe
from features.redmine.analysis.kkagent.trace import ToolTrace, consume_line
from features.redmine.reference_recall import reference_check_summary
from features.redmine.tests.analysis.kkagent.review_support import review_payload, review_trace
from features.redmine.tests.analysis.kkagent.test_native_summary import ENTRY, complete_trace, final_trace


SUMMARY_ENTRY = {**ENTRY, "output_style": "summary"}
SUMMARY = "测试进程分配失败后中止。\n\n高内存占用的起因与责任方待验证。"



def candidate(report=SUMMARY):
    trace = complete_trace(report=report)
    return trace, native_summary_result(trace, SUMMARY_ENTRY)


def test_structured_review_actions_restrict_unproven_claims_and_source_scope():
    findings = [
        "P001: 不应把推断当成事实",
        "P002: 遗漏预采集的官方参考",
        "P003: 缺少源码 packages/SystemUI/src/com/example/Activity.java",
        "P004: APK identity 与版本无法核实",
    ]
    actions = structured_review_actions(None, findings)
    assert [row["action"] for row in actions] == [
        "rewrite_only", "reuse_existing_evidence", "targeted_source", "mark_unverified",
    ]
    assert "packages/SystemUI" in actions[2]["target"]
    assert structured_review_actions(
        {"actions": [{"action": "targeted_source", "target": "unknown"}]}, findings
    )[0]["action"] == "mark_unverified"
    assert structured_review_actions(
        {"actions": [{"action": "rm -rf /", "target": "frameworks/base"}]}, findings
    ) == actions



def test_gate_gaps_map_to_bounded_gather_actions():
    """Runtime gate findings must allow exactly the missing evidence kind."""
    findings = [
        "history search only used 0 distinct successful query/queries; at least 2 distinct history searches are required",
        "test-suite failure: no successful source-level evidence call was made (gms_rt_sdk_* or gms_rt_apk_*); the kernel-missing-patch vs upstream-behavior-change directions must be distinguished with source evidence before claiming a root cause",
        "official references were not checked; call gms_rt_redmine_references on this issue's snapshot",
        "official web_documents references were omitted; discuss applicability and cite EV-002",
        "结论引用未经提供或不存在的 evidence ID: EV-006",
    ]
    actions = structured_review_actions(None, findings)
    assert [row["action"] for row in actions] == [
        "gather_history", "gather_source", "gather_references",
        "reuse_existing_evidence", "rewrite_only",
    ]
    assert all(row["target"] == "" for row in actions)


def test_structured_review_actions_accepts_json_stream_message():
    findings = ["缺少源码 frameworks/base/core/java/android/app/Activity.java"]
    actions = [
        {"action": "rewrite_only", "unit_id": "P001", "target": "",
         "reason": "结论降级，无须取证"},
        {"action": "reuse_existing_evidence", "unit_id": "P002", "target": "",
         "reason": "预采集参考已存在"},
    ]
    # The process stream exposes the final JSON as text, not a parsed dict.
    value = json.dumps({"status": "needs_revision", "actions": actions})
    parsed = structured_review_actions(value, findings)
    assert [item["action"] for item in parsed] == [
        "rewrite_only", "reuse_existing_evidence",
    ]
    assert [item["unit_id"] for item in parsed] == ["P001", "P002"]
    assert not any(item["action"] == "targeted_source" for item in parsed)
    assert structured_review_actions("{invalid-json", findings)[0]["action"] == "targeted_source"


def test_reviewer_prompt_forbids_evidence_collection():
    trace, result = candidate()
    prompt = review_prompt(result, trace, SUMMARY_ENTRY)
    assert "do NOT call tools" in prompt
    assert "targeted_source action" in prompt


def test_review_requires_every_paragraph_and_exact_report_hash():
    trace, result = candidate()
    payload = review_payload(SUMMARY)
    assert validate_review(payload, result, trace, SUMMARY_ENTRY)[1] == []
    payload["units"].pop()
    assert any("every report paragraph" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])
    payload = review_payload(SUMMARY)
    payload["report_sha256"] = report_digest(SUMMARY + "不同结论")
    assert any("different report" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


def test_unknown_or_failed_evidence_cannot_support_a_claim():
    trace, result = candidate()
    trace.tool_calls.append(ToolTrace(tool_name="gms_rt_sdk_read", status="failed"))
    payload = review_payload(SUMMARY, assessment="supported", refs=["EV-006"])
    assert any("unsuccessful evidence" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


def test_downloaded_attachment_text_can_support_a_claim():
    """Analyzer greps the downloaded original, so the download is evidence."""
    trace, result = candidate()
    trace.tool_calls.append(ToolTrace(
        tool_call_id="download", tool_name="gms_rt_redmine_attachment_download",
        tool_input={"artifact_id": "art-bugreport"}, status="succeeded",
    ))
    payload = review_payload(SUMMARY, assessment="supported", refs=["EV-006"])
    assert validate_review(payload, result, trace, SUMMARY_ENTRY)[1] == []


def test_screenshot_and_shell_output_still_cannot_support_a_claim():
    trace, result = candidate()
    for identifier, name in (("shot", "ReadMediaFile"), ("shell", "Bash")):
        trace.tool_calls.append(ToolTrace(tool_call_id=identifier, tool_name=name, status="succeeded"))
    payload = review_payload(SUMMARY, assessment="supported", refs=["EV-006", "EV-007"])
    errors = validate_review(payload, result, trace, SUMMARY_ENTRY)[1]
    assert any("content-bearing evidence" in error for error in errors)
    # The message names the fix so a repair round can satisfy it.
    assert any("attachment download" in error for error in errors)


def test_reviewer_prompt_names_downloaded_attachments_as_evidence():
    trace, result = candidate()
    prompt = review_prompt(result, trace, SUMMARY_ENTRY)
    assert "downloaded" in prompt and "attachment" in prompt


def test_a_review_must_reject_a_contradicted_code_branch():
    report = "userdebug 分支应当没有调用栈。"
    trace, result = candidate(report)
    payload = review_payload(report, assessment="contradicted", category="mechanism")
    payload["units"][0]["reason"] = "已读取的条件分支对 userdebug 要求存在目标调用栈。"
    assert any("contradicts evidence" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


def test_successful_search_cannot_confirm_cause_or_owner():
    trace, result = candidate()
    trace.tool_calls[-1].tool_name = "gms_rt_sdk_search"
    payload = review_payload(SUMMARY, assessment="supported", category="responsibility")
    payload["units"][0]["causal_link"] = "direct"
    errors = validate_review(payload, result, trace, SUMMARY_ENTRY)[1]
    assert any("pinned source reads" in error for error in errors)


def test_unrelated_apk_source_is_not_evidence_for_a_native_module():
    trace = complete_trace()
    trace.tool_calls[-1].source_evidence_valid = False
    for identifier, name, args, output in [
        ("analyze", "gms_rt_apk_analyze", {"query": "CtsPerfettoTestCases"},
         {"task_id": "task-wrong", "module": "CtsPerfettoAtomHostTestCases", "suite_version": "17_r2"}),
        ("read", "gms_rt_apk_source_read", {"task_id": "task-wrong", "path": "PerfettoConfig.java"},
         {"task_id": "task-wrong", "text": "enum Counter { SW_CONTEXT_SWITCHES }"}),
    ]:
        consume_line(trace, json.dumps({"type": "tool_call", "tool_call_id": identifier,
                                       "tool_name": name, "input": args}))
        consume_line(trace, json.dumps({"type": "tool_result", "tool_call_id": identifier,
                                       "is_error": False, "output": {"data": output}}))
    entry = {**ENTRY, "subject": "CTS CtsPerfettoTestCases 测试中断"}
    gate = evaluate_evidence_gate(trace, entry)
    assert gate["source_evidence_tool_count"] == 1
    assert gate["relevant_source_evidence_count"] == 0
    assert not gate["source_evidence_checked"]
    assert gate["mismatched_source_tool_ids"] == ["read"]
    context = trace.evidence_ledger()[-1]["source_context"]
    assert context["module"] == "CtsPerfettoAtomHostTestCases" and context["suite_version"] == "17_r2"


@pytest.mark.parametrize("name,args,output", [
    ("gms_rt_sdk_read", {}, {"source": "frameworks_base", "text": "", "total": 40}),
    ("gms_rt_apk_search", {"mode": "name"}, {"total": 1, "files": [{"path": "PerfettoConfig.java"}]}),
])
def test_metadata_and_file_names_do_not_count_as_source_content(name, args, output):
    trace = final_trace()
    consume_line(trace, json.dumps({"type": "tool_call", "tool_call_id": "source",
                                   "tool_name": name, "input": args}))
    consume_line(trace, json.dumps({"type": "tool_result", "tool_call_id": "source",
                                   "is_error": False, "output": {"data": output}}))
    assert trace.source_evidence_tool_count == 0


def test_review_prompt_does_not_replace_source_results_with_metadata():
    trace, result = candidate()
    prompt = review_prompt(result, trace, SUMMARY_ENTRY)
    assert "actual successful tool results" in prompt
    assert "user/userdebug" in prompt and "Unsymbolized PCs" in prompt
    assert "one RSS snapshot" in prompt and "same SoC" in prompt
    assert all(unit["text"] in prompt for unit in report_units(SUMMARY))


@pytest.mark.asyncio
async def test_conversation_is_reviewed_before_publication(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    stream = AsyncMock(side_effect=[
        (complete_trace(report=SUMMARY), _StreamFallback(), False),
        (review_trace(SUMMARY), _StreamFallback(), False),
    ])
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert outcome.ok and outcome.result["detailed_report"] == SUMMARY
    assert outcome.result["analysis_review"]["status"] == "passed"
    assert len(outcome.result["claims"]) == 2 and outcome.result["needs_human_review"]
    assert stream.await_count == 2
    assert stream.await_args_list[1].args[0][stream.await_args_list[1].args[0].index("--resume") + 1] == "same"


@pytest.mark.asyncio
async def test_unsupported_verdict_is_repaired_and_reviewed_again(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    verified = "观察到测试进程中止。"
    contradiction = "这是上游测试缺陷，平台无责。"
    bad = verified + "\n\n" + contradiction
    rejection = review_payload(bad)
    rejection.update(status="needs_revision", findings=["P002: 缺少因果证据，不能排除平台责任。"])
    stream = AsyncMock(side_effect=[
        (complete_trace(report=bad), _StreamFallback(), False),
        (final_trace(report=json.dumps(rejection)), _StreamFallback(), False),
        (final_trace(report=SUMMARY), _StreamFallback(), False),
        (review_trace(SUMMARY), _StreamFallback(), False),
    ])
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert outcome.ok and outcome.result["detailed_report"] == SUMMARY
    assert stream.await_count == 4
    prompt = stream.await_args_list[2].args[0][-1]
    assert "缺少因果证据" in prompt
    assert report_digest(bad) in prompt and contradiction in prompt and '"unit_id": "P002"' in prompt
    assert verified not in prompt
    assert "Do not call tools" in prompt and "Complete only missing evidence checks" not in prompt


@pytest.mark.asyncio
async def test_failed_or_foreign_review_never_publishes_a_report(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    reviewer = review_trace(SUMMARY)
    reviewer.session_id = "foreign-session"
    monkeypatch.setattr(analyzer, "_run_stream", AsyncMock(side_effect=[
        (complete_trace(report=SUMMARY), _StreamFallback(), False),
        (reviewer, _StreamFallback(), False),
    ]))
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert not outcome.ok and outcome.result is None
    assert outcome.error_type == "claim_review_failed"


def test_moving_revision_labels_never_confirm_source_version():
    from foundation.diagnosis.version import SourceVersionMatch, resolve_source_version

    commit = "a" * 40
    entry = {"source_revision": "HEAD"}
    self_reported = {"revision": "HEAD", "commit": commit}
    assert resolve_source_version(self_reported, "", entry) is SourceVersionMatch.UNKNOWN
    assert resolve_source_version({"revision": "main"}, "", {"source_revision": "main"}) is SourceVersionMatch.UNKNOWN
    assert resolve_source_version({"commit": commit, "revision": "HEAD"}, "",
                                  {"source_revision": commit.upper()}) is SourceVersionMatch.SOURCE_COMMIT
    assert resolve_source_version({"commit": "b" * 40}, "",
                                  {"source_revision": commit}) is SourceVersionMatch.CONFLICT


def test_comparison_suite_version_cannot_confirm_the_reported_root_cause():
    trace, result = candidate()
    trace.tool_calls[-1].source_context = {"suite_version": "android-cts-17_r2"}
    payload = review_payload(SUMMARY, assessment="supported", category="root_cause")
    payload["target"] = {"suite_version": "17_r2"}
    entry = {**SUMMARY_ENTRY, "suite_version": "17_r3"}
    for unit in payload["units"]:
        unit["causal_link"] = "direct"
    assert any("reported version" in error for error in validate_review(payload, result, trace, entry)[1])
    trace.tool_calls[-1].source_context["suite_version"] = "android-cts-17_r3"
    assert any("reported version" in error for error in validate_review(payload, result, trace, entry)[1])
    trace.tool_calls[-1].source_context["commit"] = "a" * 40
    entry["source_revision"] = "a" * 40
    assert validate_review(payload, result, trace, entry)[1] == []

    # A model-provided matching version is not Controller-owned metadata.
    assert any("reported version" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


@pytest.mark.asyncio
async def test_repeated_unsupported_verdict_never_becomes_a_completed_report(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    report = "根因已确认，平台责任已排除。"
    rejection = review_payload(report)
    rejection.update(status="needs_revision", findings=["现有证据不足以排除平台因素。"])
    rounds = [(complete_trace(report=report), _StreamFallback(), False)]
    rounds.append((final_trace(report=json.dumps(rejection)), _StreamFallback(), False))
    for _ in range(2):
        rounds.append((final_trace(report=report), _StreamFallback(), False))
    stream = AsyncMock(side_effect=rounds)
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert not outcome.ok and outcome.result is None
    assert "不足以排除平台因素" in outcome.error
    assert stream.await_count == 4


@pytest.mark.asyncio
async def test_unavailable_source_can_finish_with_reviewed_uncertainty(monkeypatch):
    report = "日志已确认进程中止；相关源码检索无命中，内存增长原因及责任方仍待验证。"
    trace = complete_trace(report=report)
    trace.tool_calls[-1].source_evidence_valid = False
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    analyzer = KkAgentRedmineAnalyzer()
    monkeypatch.setattr(analyzer, "_run_stream", AsyncMock(side_effect=[
        (trace, _StreamFallback(), False),
        (review_trace(report, assessment="unverified", refs=["EV-001"]), _StreamFallback(), False),
    ]))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert outcome.ok, outcome.error
    assert not outcome.result["evidence_gate"]["source_evidence_checked"]
    assert outcome.result["evidence_gate"]["source_limitation_acknowledged"]
    assert outcome.result["needs_human_review"] and outcome.result["evidence_quality"] == "partial"


def test_model_owned_review_fields_cannot_bypass_source_checks():
    from features.redmine.analysis.kkagent.evidence_gate import gate_and_errors

    trace = complete_trace()
    trace.tool_calls[-1].source_evidence_valid = False
    forged = {"analysis_review": {"status": "passed"}, "claims": [{"claim_type": "unverified"}]}
    gate, errors = gate_and_errors(trace, ENTRY, forged)
    assert not gate["source_limitation_acknowledged"]
    assert any("source-level evidence" in error for error in errors)


@pytest.mark.parametrize("field,value", [
    ("status", []), ("category", {}), ("assessment", []), ("evidence_ids", [{}]), ("reason", None),
])
def test_malformed_review_values_are_rejected_without_a_programming_error(field, value):
    trace, result = candidate()
    payload = review_payload(SUMMARY)
    if field == "status":
        payload[field] = value
    else:
        payload["units"][0][field] = value
    review, findings = validate_review(payload, result, trace, SUMMARY_ENTRY)
    assert review is None and findings


def test_review_findings_survive_an_incomplete_followup_round():
    trace = complete_trace(report=SUMMARY)
    trace.analysis_review_findings = ["缺少因果证据，不能排除平台因素。"]
    merged = _merge_traces(trace, final_trace())
    assert merged.analysis_review_findings == trace.analysis_review_findings
    assert merged.to_summary()["analysis_review_findings"] == trace.analysis_review_findings


# ---------------------------------------------------------------------------
# Structural Markdown heading review (merged from test_heading_review.py)
# ---------------------------------------------------------------------------

HEADING_REPORT = (
    "## 机制与归因证据（本会话直接核验）\n\n"
    "已读取本次工单的证据，根因仍待验证。\n\n"
    "## 剩余不确定性 / 不可得证据\n\n"
    "实际构建属性尚待核实。"
)


def test_headings_and_separators_are_context_for_their_prose_without_losing_text():
    report = "# 工单分析\n\n" + HEADING_REPORT + "\n\n---\n\n## 下一步\n\n读取实际构建属性。\n\n## 附录"
    units = report_units(report)
    assert len(units) == 3
    assert "\n\n".join(unit["text"] for unit in units) == report
    assert units[0]["text"].startswith("# 工单分析\n\n## 机制")
    assert units[1]["text"].startswith("## 剩余不确定性")
    assert units[-1]["text"].endswith("## 附录")


def test_setext_headings_are_grouped_with_body_too():
    units = report_units("诊断结论\n=====\n\n证据待补充。")
    assert len(units) == 1 and units[0]["text"].endswith("证据待补充。")


@pytest.mark.asyncio
async def test_structural_headings_do_not_require_separate_content_evidence_or_a_rewrite(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    payload = review_payload(HEADING_REPORT, assessment="supported")
    for receipt, unit in zip(payload["units"], report_units(HEADING_REPORT), strict=True):
        if "\n" not in unit["text"] and unit["text"].startswith("#"):
            receipt.update(evidence_ids=[], reason="标题，无事实断言")
    stream = AsyncMock(side_effect=[
        (complete_trace(report=HEADING_REPORT), _StreamFallback(), False),
        (final_trace(report=json.dumps(payload)), _StreamFallback(), False),
    ])
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    outcome = await analyzer.analyze(SUMMARY_ENTRY)
    assert outcome.ok and outcome.result["detailed_report"] == HEADING_REPORT
    assert outcome.result["analysis_review"]["version"] == 2
    assert len(outcome.result["claims"]) == 2
    assert stream.await_count == 2


def test_assertions_in_headings_still_require_causal_evidence():
    report = "## 平台无责\n\n仅有一次 RSS 观测。"
    trace = complete_trace(report=report)
    result = native_summary_result(trace, SUMMARY_ENTRY)
    payload = review_payload(report, assessment="supported", category="responsibility")
    _review, errors = validate_review(payload, result, trace, SUMMARY_ENTRY)
    assert any("correlation cannot confirm" in error for error in errors)
    payload = review_payload(report, assessment="contradicted", category="responsibility")
    assert any("contradicts evidence" in error for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


@pytest.mark.parametrize("report", ["## 结论\n\n### 证据", "---"])
def test_a_report_with_only_structure_cannot_be_published(report):
    trace = complete_trace(report=report)
    result = native_summary_result(trace, SUMMARY_ENTRY)
    assert any("no substantive paragraphs" in error
               for error in validate_review(review_payload(report), result, trace, SUMMARY_ENTRY)[1])


def test_heading_like_code_is_not_exempt_from_evidence_requirements():
    report = "```text\n## 平台无责\n```"
    trace = complete_trace(report=report)
    result = native_summary_result(trace, SUMMARY_ENTRY)
    payload = review_payload(report, assessment="supported", refs=[])
    assert any("no content-bearing evidence" in error
               for error in validate_review(payload, result, trace, SUMMARY_ENTRY)[1])


# ---------------------------------------------------------------------------
# Official reference publication & revision budget (merged from test_reference_publication.py)
# ---------------------------------------------------------------------------

REFERENCE = "ref:mainline:security_patch:observed"
OFFICIAL = {
    "snapshot_id": "snap-123", "issue_id": 123, "coverage_complete": True,
    "sources": {"security_patches": {"status": "matched", "items": [{
        "reference": REFERENCE, "cve_id": "CVE-2026-58835", "mainline_module": "Bluetooth",
        "version_note": "Fix ag/40830952 is included in the October Bluetooth module.",
        "source_url": "https://example.com/official-release",
    }]}},
}
OFFICIAL_SUMMARY_ENTRY = {**ENTRY, "output_style": "summary", "_official_reference_context": OFFICIAL}


def official_trace(report):
    trace = complete_trace(report=report)
    trace.tool_calls.append(ToolTrace(
        tool_name="gms_rt_redmine_references", tool_call_id="official", status="succeeded",
        tool_input={"snapshot_id": "snap-123"}, reference_lookup=reference_check_summary(OFFICIAL),
    ))
    return trace


def mock_stream(monkeypatch, analyzer, responses):
    stream = AsyncMock(side_effect=[(trace, _StreamFallback(), False) for trace in responses])
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    monkeypatch.setattr("features.redmine.analysis.kkagent.analyzer.probe_kkagent_mcp_health",
                        AsyncMock(return_value=McpHealthProbe(ok=True, skipped=True)))
    return stream


def test_official_citation_accepts_the_actual_controller_evidence_id():
    report = "Mainline 发布记录列出 Bluetooth 修复；设备是否集成仍待验证（EV-006）。"
    trace = official_trace(report)
    result = native_summary_result(trace, OFFICIAL_SUMMARY_ENTRY)
    assert not any("omitted" in error for error in gate_errors(result["evidence_gate"], result))


@pytest.mark.parametrize("citation", ["EV-005", "EV-0060", "EV-999"])
def test_unrelated_or_invented_evidence_ids_do_not_satisfy_official_citations(citation):
    report = f"Mainline 已检查（{citation}）。"
    trace = official_trace(report)
    gate = evaluate_evidence_gate(trace, OFFICIAL_SUMMARY_ENTRY)
    assert any("omitted" in error for error in gate_errors(gate, {"detailed_report": report}))


def test_another_issues_official_call_does_not_satisfy_this_issues_citation():
    trace = official_trace("发布记录见 EV-007。")
    trace.tool_calls.append(ToolTrace(
        tool_name="gms_rt_redmine_references", status="succeeded", tool_call_id="other",
        tool_input={"snapshot_id": "snap-other"}, reference_lookup=reference_check_summary(OFFICIAL),
    ))
    gate = evaluate_evidence_gate(trace, OFFICIAL_SUMMARY_ENTRY)
    assert any("omitted" in error for error in gate_errors(gate, {"detailed_report": trace.final_event["message"]}))


@pytest.mark.asyncio
async def test_report_reference_gaps_are_repaired_before_claim_review(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    corrected = "官方发布记录列出修复，设备集成情况待验证（EV-006）。"
    stream = mock_stream(monkeypatch, analyzer, [
        official_trace("报告漏掉了官方资料。"), final_trace(report=corrected),
        review_trace(corrected, refs=["EV-006"]),
    ])
    outcome = await analyzer.analyze(OFFICIAL_SUMMARY_ENTRY)
    assert outcome.ok
    assert "skeptical evidence reviewer" not in stream.await_args_list[1].args[0][-1]
    assert "official" in stream.await_args_list[1].args[0][-1]
    assert "ag/40830952" in stream.await_args_list[1].args[0][-1]
    assert "skeptical evidence reviewer" in stream.await_args_list[2].args[0][-1]


def test_review_and_repair_receive_queried_content_not_only_reference_metadata():
    report = "是否已集成修复待验证（EV-006）。"
    trace = official_trace(report)
    result = native_summary_result(trace, OFFICIAL_SUMMARY_ENTRY)
    for prompt in (
        review_prompt(result, trace, OFFICIAL_SUMMARY_ENTRY),
        native_evidence_repair_prompt([], trace.evidence_ledger(), official_references=OFFICIAL),
    ):
        assert OFFICIAL["sources"]["security_patches"]["items"][0]["version_note"] in prompt
        assert "not proof" in prompt


@pytest.mark.asyncio
async def test_factual_revision_has_a_budget_after_output_repairs(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    bad = "SPL 声明保持 2026-10-01。"
    fixed = "实际 SPL 未知，先读取构建的 security_patch 属性再确定复测条件。"
    rejection = review_payload(bad)
    rejection.update(status="needs_revision", findings=["SPL 尚未读取，不能预设实际声明值。"])
    initial = complete_trace(report=bad)
    initial.last_round_visible_output = False
    empty = final_trace()
    empty.last_round_visible_output = False
    entry = {**ENTRY, "output_style": "summary"}
    stream = mock_stream(monkeypatch, analyzer, [
        initial, empty, final_trace(report=bad), final_trace(report=json.dumps(rejection)),
        final_trace(report=fixed), review_trace(fixed),
    ])
    outcome = await analyzer.analyze(entry)
    assert outcome.ok and outcome.result["detailed_report"] == fixed
    assert outcome.trace["analysis_review_findings"] == []
    assert "SPL 尚未读取" in stream.await_args_list[4].args[0][-1]
    assert stream.await_count == 6


@pytest.mark.asyncio
async def test_repeated_factual_revision_is_bounded_and_never_published(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    bad = "SPL 保持未核实的日期。"
    rejection = review_payload(bad)
    rejection.update(status="needs_revision", findings=["实际 SPL 未核实。"])
    responses = [complete_trace(report=bad), final_trace(report=json.dumps(rejection))]
    for _ in range(2):
        responses.append(final_trace(report=bad))
    stream = mock_stream(monkeypatch, analyzer, responses)
    outcome = await analyzer.analyze({**ENTRY, "output_style": "summary"})
    assert not outcome.ok and "实际 SPL 未核实" in outcome.error
    assert outcome.error_type == "claim_review_failed"
    assert stream.await_count == 4


@pytest.mark.asyncio
async def test_new_report_does_not_inherit_an_older_reports_review_findings(monkeypatch):
    analyzer = KkAgentRedmineAnalyzer()
    trace = official_trace("旧报告")
    trace.tool_calls = [call for call in trace.tool_calls if "sdk" not in call.tool_name]
    trace.analysis_review_findings = ["旧报告预设了 SPL。"]
    stream = AsyncMock(return_value=(final_trace(report="SPL 待核实，但未引用官方资料。"), _StreamFallback(), False))
    monkeypatch.setattr(analyzer, "_run_stream", stream)
    outcome, merged = await analyzer._repair({**OFFICIAL_SUMMARY_ENTRY, "subject": "BTS warning"}, trace,
                                             trace.analysis_review_findings)
    assert outcome is None
    assert merged.analysis_review_findings == []
    assert stream.await_count <= 4
