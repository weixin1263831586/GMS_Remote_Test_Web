"""Tests for parallel batch calls, --resume delta context, test_preflight_check, and auto-diagnosis."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from features.assistant import planning_recovery as recovery
from features.assistant import project_agent as pa
from features.assistant import session_registry
from features.assistant import workflow_execution as workflow
from features.assistant.execution_diagnosis import (
    classify_execution_diagnostics,
    diagnose_automation_run_data,
    format_auto_diagnosis_note,
)
from features.assistant.response import ToolResult
from features.assistant.tools import registry
from foundation.agent_runtime.turn_contract import AgentTurnResult


def _dummy_request(user_id: str = "alice", role: str = "user"):
    from features.auth import CurrentUser

    req = SimpleNamespace(
        headers={},
        cookies={},
        client=None,
        state=SimpleNamespace(
            current_user=CurrentUser(
                id=user_id,
                username=user_id,
                role=role,
            )
        ),
    )
    return req


def test_parse_accepts_batch_decision():
    parsed = pa._parse('{"type":"batch","calls":[{"tool":"devices_list","params":{}}]}')
    assert parsed["type"] == "batch"
    assert len(parsed["calls"]) == 1


def test_resolve_assistant_backend_honors_native_env(monkeypatch):
    monkeypatch.setenv("GMS_ASSISTANT_BACKEND", "native")
    monkeypatch.setattr(pa.native_runtime, "native_available", lambda: True)
    mode, detail, fn = recovery.resolve_assistant_backend()
    assert mode == "native_ai"
    assert detail == ""
    assert fn is pa.native_runtime.run_native_turn


@pytest.mark.asyncio
async def test_batch_runs_readonly_calls_in_parallel_and_blocks_writes(monkeypatch):
    monkeypatch.setenv("GMS_ASSISTANT_BACKEND", "kkagent")
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(pa.kkagent_bridge, "availability", lambda: {"available": True})

    captured_contexts: list[str] = []
    executed_tools: list[str] = []
    round_responses = [
        # Round 1: batch with 2 readonly tools + 1 forbidden write tool (must be blocked!)
        json.dumps({
            "type": "batch",
            "calls": [
                {"tool": "devices_list", "params": {}},
                {"tool": "test_status", "params": {}},
                {"tool": "assistant_preferences_set", "params": {"preferred_devices": ["DEV1"]}},
            ],
        }),
        # Round 2: finish with answer; context on this resumed round should be delta-slimmed!
        json.dumps({"type": "answer", "text": "已完成并发巡检。"}),
    ]

    async def fake_run_turn(prompt, *, session_id="", context="", timeout_seconds=120, stop=None):
        captured_contexts.append(context)
        text = round_responses.pop(0)
        return AgentTurnResult(ok=True, text=text, session_id=session_id or "kk-sess-1")

    async def fake_execute(session, request, tool_name, params):
        executed_tools.append(tool_name)
        return ToolResult(
            success=True,
            tool_name=tool_name,
            data={"ok": True, "tool": tool_name},
            formatted_text=f"{tool_name} ok",
        )

    monkeypatch.setattr(pa.kkagent_bridge, "run_turn", fake_run_turn)
    monkeypatch.setattr(pa.executor, "execute", fake_execute)

    session = {
        "session_id": "s-batch-delta",
        "owner_id": "alice",
        "status": "idle",
        "messages": [],
        "steps": [],
        "workspace_context": {},
    }
    req = SimpleNamespace(message="同时检查设备和测试状态", action="", params={}, execute=False)
    handled = await pa.handle_project_turn(session, _dummy_request(), req)

    assert handled is True
    assert set(executed_tools) == {"devices_list", "test_status"}
    assert "assistant_preferences_set" not in executed_tools
    assert session["messages"][-1]["content"] == "已完成并发巡检。"

    # Round 0 sent full context; Round 1 resumed session sent compact delta context.
    first_ctx = json.loads(captured_contexts[0])
    second_ctx = json.loads(captured_contexts[1])
    assert "protocol" in first_ctx and "tools" in first_ctx
    assert second_ctx.get("resumed") is True
    assert "protocol" not in second_ctx
    assert "tools" not in second_ctx
    assert any(
        "batch 仅允许并发执行只读工具" in str(item.get("error") or "")
        for item in second_ctx.get("new_observations") or []
    )


def test_classify_execution_diagnostics_covers_auth_python_and_module():
    auth_findings = classify_execution_diagnostics(
        module_error="ERROR[cause=MobileHarnessException: Test failed due to failed service account authentication]",
        log_tail='{"error":"invalid_grant","error_description":"Invalid JWT Signature."}',
    )
    assert any(item["category"] == "service_account_auth" for item in auth_findings)

    py_findings = classify_execution_diagnostics(
        log_tail="Host Python3 version 3.10.12 is lower than the required minimum version 3.12",
    )
    assert any(item["category"] == "python_version" for item in py_findings)

    mod_findings = classify_execution_diagnostics(
        error="module not found in suite: GtsBetocqAqtTests",
    )
    assert any(item["category"] == "module_not_found" for item in mod_findings)


def test_diagnose_automation_run_enforces_owner_and_reads_job_log(monkeypatch):
    class FakeATS:
        def get_run(self, run_id):
            return {
                "id": run_id,
                "created_by": "alice",
                "status": "completed",
                "current_stage": "completed",
                "cluster_job_id": "job-123",
                "report_timestamp": "2026.12.30_15.11.25",
                "error": "",
                "test_summary_json": json.dumps({
                    "outcome": "incomplete",
                    "modules_done": 0,
                    "modules_total": 1,
                    "module_error": "GtsBetocqAqtTests: failed service account authentication",
                }),
            }

    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr(
        "features.cluster.read_job_log_tail",
        lambda job_id, filename, **kw: (
            'POST https://accounts.google.com/o/oauth2/token {"error":"invalid_grant","error_description":"Invalid JWT Signature."}'
            if filename == "stdout.log" and kw.get("owner_id") == "alice"
            else ""
        ),
    )

    denied = diagnose_automation_run_data("run-1", owner_id="bob", is_admin=False)
    assert denied["found"] is False

    allowed = diagnose_automation_run_data("run-1", owner_id="alice", is_admin=False)
    assert allowed["found"] is True
    assert allowed["outcome"] == "incomplete"
    assert any(f["category"] == "service_account_auth" for f in allowed["findings"])
    note = format_auto_diagnosis_note(allowed)
    assert "自动诊断" in note
    assert "APE_API_KEY" in note


@pytest.mark.asyncio
async def test_monitor_workflow_run_appends_auto_diagnosis_on_incomplete(monkeypatch):
    session = {
        "session_id": "s-auto-diag",
        "owner_id": "alice",
        "status": "monitoring",
        "messages": [],
        "steps": [],
        "workspace_context": {},
        "active_run": {"automation_run_id": "run-inc", "monitor_token": "tok"},
    }
    session_registry._agent_sessions[session["session_id"]] = session

    class FakeATS:
        def get_run(self, run_id):
            return {
                "id": run_id,
                "created_by": "alice",
                "status": "completed",
                "cluster_job_id": "job-inc",
                "report_timestamp": "2026.12.30_15.21.08",
                "test_summary_json": json.dumps({
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "modules_done": 0,
                    "modules_total": 1,
                    "outcome": "incomplete",
                    "counts_complete": False,
                    "module_error": "GtsBetocqAqtTests: Host Python3 version 3.10.12 is lower than 3.12",
                }),
            }

    monkeypatch.setattr(workflow, "_save_session_anchor", lambda _s: None)
    monkeypatch.setattr(session_registry, "clear_session_anchor", lambda _s: None)
    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr(
        "features.cluster.read_job_log_tail",
        lambda job_id, filename, **kw: "Host Python3 version 3.10.12 is lower than the required minimum version 3.12"
        if filename == "stdout.log" else "",
    )
    try:
        await asyncio.wait_for(
            workflow.monitor_workflow_run(session["session_id"], _dummy_request(), "tok"),
            timeout=3,
        )
        assert session["status"] == "warning"
        msg = session["messages"][-1]
        assert "自动诊断" in msg["content"]
        assert "Python 3.12+" in msg["content"]
        assert msg["data"]["diagnosis"]["findings"][0]["category"] == "python_version"
    finally:
        session_registry._agent_sessions.pop(session["session_id"], None)


@pytest.mark.asyncio
async def test_preflight_check_tool_registered_and_builds_checklist(monkeypatch):
    assert registry.get("test_preflight_check") is not None
    assert registry.get("automation_run_diagnose") is not None
    assert registry.get("test_preflight_check").is_readonly is True
    assert registry.get("automation_run_diagnose").is_readonly is True

    fake_executor = SimpleNamespace(
        _load_device_summaries=AsyncMock(return_value=[
            {
                "device_id": "w1:RK3588GMS3",
                "serial_no": "RK3588GMS3",
                "worker_id": "w1",
                "status": "online",
                "protocol": "adb",
                "locked": False,
                "stale": False,
                "model": "rk3588_a17",
                "android_version": "17",
            },
        ]),
        execute=AsyncMock(return_value=ToolResult(
            success=True,
            tool_name="device_config_props",
            data={"props": {"ro.build.type": "user", "ro.debuggable": "1", "ro.build.version.sdk": "37"}},
            formatted_text="ok",
        )),
        _query_suite_modules=AsyncMock(return_value=ToolResult(
            success=True,
            tool_name="suite_modules",
            data={
                "modules": [
                    {
                        "suite_type": "GTS",
                        "suite_version": "android-gts-14-R3",
                        "module": "GtsBetocqAqtTests",
                    }
                ],
                "count": 1,
            },
            formatted_text="ok",
        )),
    )

    seen_lookup_args: list[tuple[str, str]] = []

    def fake_suite_lookup(test_type: str, worker_id: str | None):
        seen_lookup_args.append((test_type, str(worker_id or "")))
        assert test_type == "gts-interactive"
        assert worker_id == "w1"
        return {"ok": True, "detail": "/suites/android-gts-14-R3/android-gts/tools", "tools_path": "/suites/android-gts-14-R3/android-gts/tools"}

    monkeypatch.setattr(
        "features.assistant.workflow_execution.workflow_preflight_lookups",
        lambda _ws, _owner: {"suite_lookup": fake_suite_lookup},
    )
    monkeypatch.setattr(
        "features.cluster.get_worker_snapshot",
        lambda _wid: {
            "id": "w1", "status": "online", "disk_free_gb": 57.2, "disk_percent": 91, "running_jobs": 0
        },
    )

    from features.assistant.preflight import run_test_preflight_check

    result = await run_test_preflight_check(
        fake_executor,
        {"owner_id": "alice", "workspace_context": {}},
        _dummy_request(),
        {"device_serials": ["RK3588GMS3"], "test_type": "gts-interactive", "test_module": "GtsBetocqAqtTests"},
    )
    assert result.success is True
    assert seen_lookup_args == [("gts-interactive", "w1")]
    assert result.data["ready"] is True
    assert result.data["warnings"] == []
    assert result.data["suite"]["exact_module_matches"] == ["android-gts-14-R3:GtsBetocqAqtTests"]
    assert result.data["devices"][0]["sdk"] == "37"
    assert result.data["devices"][0]["build_type"] == "user"
    assert "| RK3588GMS3 |" in result.formatted_text
    assert "GtsBetocqAqtTests" in result.formatted_text


@pytest.mark.asyncio
async def test_preflight_uses_remote_worker_probe_and_warns_dozing_screen(monkeypatch):
    fake_executor = SimpleNamespace(
        _load_device_summaries=AsyncMock(return_value=[
            {
                "device_id": "remote-w2:DEV9",
                "serial_no": "DEV9",
                "worker_id": "remote-w2",
                "status": "online",
                "protocol": "adb",
                "locked": False,
                "stale": False,
                "model": "rk3588",
                "android_version": "17",
            },
        ]),
        execute=AsyncMock(),
        _query_suite_modules=AsyncMock(),
    )

    async def fake_remote_probe(worker_id, payload, *, actor_id="", timeout=12):
        assert worker_id == "remote-w2"
        assert payload["test_module"] == "GtsBetocqAqtTests"
        return {
            "host_runtime": {
                "python3_version": "Python 3.12.16",
                "ape_api_key": {"present": True, "filename": "gts-rockchip.json", "status": "valid_json"},
                "disk_free_gb": 120.5,
            },
            "suite_module": {
                "checked": True,
                "exact_matches": ["android-gts-14-R3:GtsBetocqAqtTests"],
                "near_matches": [],
            },
            "devices": {
                "DEV9": {
                    "probe_ok": True,
                    "build_type": "user",
                    "sdk": "37",
                    "wakefulness": "Dozing",
                    "wifi_ssid": "betocq-5g-dfs-ap",
                    "wifi_freq_mhz": 5805,
                    "battery_level": 65,
                    "battery_powered": True,
                    "storage_free_gb": 21.5,
                }
            },
        }

    monkeypatch.setattr("features.cluster.run_host_preflight", fake_remote_probe)
    monkeypatch.setattr(
        "features.assistant.workflow_execution.workflow_preflight_lookups",
        lambda _ws, _owner: {
            "suite_lookup": lambda tt, wid: {"ok": True, "detail": "/suites/gts/tools", "tools_path": "/suites/gts/tools"}
        },
    )
    monkeypatch.setattr(
        "features.cluster.get_worker_snapshot",
        lambda _wid: {"id": "remote-w2", "status": "online", "disk_free_gb": 120.5, "running_jobs": 0},
    )

    from features.assistant.preflight import run_test_preflight_check

    res = await run_test_preflight_check(
        fake_executor,
        {"owner_id": "alice", "workspace_context": {}},
        _dummy_request(),
        {"device_serials": ["DEV9"], "test_type": "gts-interactive", "test_module": "GtsBetocqAqtTests"},
    )
    assert res.success is True
    assert res.data["ready"] is True
    assert res.data["devices"][0]["wakefulness"] == "Dozing"
    assert res.data["devices"][0]["wifi_freq_mhz"] == 5805
    assert any("device_prepare_screen" in w for w in res.data["warnings"])
    assert "5805MHz" in res.formatted_text
    assert "⚠️ Dozing" in res.formatted_text
    # Remote worker probe covered props and module check, so no redundant fallback calls needed!
    assert fake_executor.execute.await_count == 0
    assert fake_executor._query_suite_modules.await_count == 0


def test_extract_live_progress_digest_and_post_run_quick_actions():
    from features.assistant.execution_diagnosis import extract_live_progress_digest
    from features.assistant.run_actions import build_post_run_quick_actions

    digest = extract_live_progress_digest([
        "noise line",
        "[b512] 12-30 16:02:07 INFO [Test] test_classic_bt_performance_12 PASS",
        "plain trailing log",
    ])
    assert "test_classic_bt_performance_12 PASS" in digest

    actions = build_post_run_quick_actions(
        run_id="ats_123", status="completed", report_timestamp="2026.12.30_16.00", failed_count=3
    )
    labels = [a["label"] for a in actions]
    assert "查看自动工坊" in labels
    assert "打开报告分析" in labels
    assert "重跑流水线" in labels
    assert "发起智能收敛" in labels


@pytest.mark.asyncio
async def test_native_runtime_maintains_multiturn_messages_and_prefer_native(monkeypatch):
    from features.assistant import native_runtime

    monkeypatch.setenv("GMS_ASSISTANT_BACKEND", "auto")
    monkeypatch.setenv("GMS_ASSISTANT_PREFER_NATIVE", "1")
    monkeypatch.setattr(native_runtime, "native_available", lambda: True)
    mode, _, fn = recovery.resolve_assistant_backend()
    assert mode == "native_ai"
    assert fn is native_runtime.run_native_turn

    sent_requests = []

    class FakeGateway:
        def complete(self, req):
            sent_requests.append(list(req.messages or []))
            reply = (
                '{"type":"call","tool":"devices_list","params":{}}'
                if len(sent_requests) == 1
                else '{"type":"answer","text":"完成"}'
            )
            return SimpleNamespace(success=True, status="ok", text=reply, error="", stopped=False)

    monkeypatch.setattr(native_runtime, "get_model_gateway", lambda: FakeGateway())
    sid = "native-test-multiturn"
    native_runtime.clear_native_session(sid)
    try:
        r1 = await native_runtime.run_native_turn("查设备", session_id=sid, context='{"protocol":"full"}', resumed=False)
        r2 = await native_runtime.run_native_turn("查设备", session_id=sid, context='{"resumed":true,"new_observations":[1]}', resumed=True)
        # Turn #2 (new user message with resumed=False) must reset cleanly rather than treating full context as delta!
        r3 = await native_runtime.run_native_turn("新问题", session_id=sid, context='{"protocol":"full"}', resumed=False)
        assert r1.ok and r2.ok and r3.ok
        assert len(sent_requests[0]) == 2  # system + user
        assert len(sent_requests[1]) == 4  # system + user1 + assistant1 + delta user2
        assert "增量观测 JSON" in sent_requests[1][-1]["content"]
        assert len(sent_requests[2]) == 2  # fresh turn reset cleanly
        assert "上下文 JSON" in sent_requests[2][-1]["content"]
    finally:
        native_runtime.clear_native_session(sid)


@pytest.mark.asyncio
async def test_native_runtime_parallel_tool_calls_auto_group_into_batch_and_fallback_400(monkeypatch):
    from features.assistant import native_runtime

    seen_tools_flag = []

    class FakeGateway:
        def complete(self, req):
            seen_tools_flag.append(bool(req.tools))
            if len(seen_tools_flag) == 1:
                return SimpleNamespace(
                    success=True,
                    status="completed",
                    text="",
                    tool_calls=(
                        {"id": "t1", "name": "call_tool", "arguments": {"tool": "devices_list", "params": {}}},
                        {"id": "t2", "name": "call_tool", "arguments": {"tool": "test_preflight_check", "params": {"test_type": "gts"}}},
                    ),
                    error="",
                    stopped=False,
                )
            if len(seen_tools_flag) == 2 and req.tools:
                return SimpleNamespace(
                    success=False, status="failed", status_code=400,
                    text="", tool_calls=(), error="tools not supported", stopped=False,
                )
            return SimpleNamespace(
                success=True, status="completed",
                text='{"type":"answer","text":"fallback ok"}',
                tool_calls=(), error="", stopped=False,
            )

    monkeypatch.setattr(native_runtime, "get_model_gateway", lambda: FakeGateway())
    sid = "native-test-tools"
    native_runtime.clear_native_session(sid)
    try:
        r1 = await native_runtime.run_native_turn("查并体检", session_id=sid, context="{}", resumed=False)
        assert r1.ok is True
        dec1 = json.loads(r1.text)
        assert dec1["type"] == "batch"
        assert [c["tool"] for c in dec1["calls"]] == ["devices_list", "test_preflight_check"]

        # Next call simulates 400 when tools= is passed, verifying seamless fallback without tools=.
        r2 = await native_runtime.run_native_turn("重试", session_id=sid, context="{}", resumed=False)
        assert r2.ok is True
        assert json.loads(r2.text)["text"] == "fallback ok"
        assert seen_tools_flag == [True, True, False]

        # release_session_bridge invalidates native cache cleanly.
        session = {"kkagent_bridge": {"native_session_id": sid}}
        recovery.release_session_bridge(session)
        assert "kkagent_bridge" not in session
        assert native_runtime._native_sessions.get(sid) is None
    finally:
        native_runtime.clear_native_session(sid)


@pytest.mark.asyncio
async def test_native_runtime_persists_across_cache_clear_and_preserves_backend_mode(tmp_path, monkeypatch):
    from features.assistant import native_runtime

    monkeypatch.setattr(native_runtime, "default_runtime_db_path", lambda: tmp_path / "rt.sqlite3")
    monkeypatch.setattr(recovery, "_checkpoint_db_path", lambda: tmp_path / "rt.sqlite3")
    monkeypatch.setattr(native_runtime, "native_available", lambda: True)
    monkeypatch.setenv("GMS_ASSISTANT_BACKEND", "native")

    seen = []

    class FakeGateway:
        def complete(self, req):
            seen.append(list(req.messages or []))
            return SimpleNamespace(
                success=True, status="completed",
                text='{"type":"call","tool":"devices_list","params":{}}',
                tool_calls=(), error="", stopped=False,
            )

    monkeypatch.setattr(native_runtime, "get_model_gateway", lambda: FakeGateway())
    sid = "native-restart-persist"
    try:
        r1 = await native_runtime.run_native_turn("查设备", session_id=sid, context="{}", resumed=False)
        assert r1.ok
        # Simulate Controller restart wiping in-memory TTLCache while SqliteStore retains session.
        native_runtime._native_sessions.invalidate(sid)
        assert native_runtime._native_sessions.get(sid) is None
        r2 = await native_runtime.run_native_turn("继续", session_id=sid, context='{"step":2}', resumed=True)
        assert r2.ok
        assert len(seen[1]) == 4  # system + user1 + assistant1 + delta user2 restored from SQLite

        state = recovery.PlanningState(message="查设备")
        session = {"session_id": "s-native-mode", "owner_id": "alice", "steps": [], "messages": [],
                   "agent_backend": {"mode": "native_ai", "state": "thinking"}}
        recovery.pause_for_elevation(session, state, "burn_firmware_async", "异步烧写", {})
        assert session["agent_backend"]["mode"] == "native_ai"
        recovery.fail(session, state, "超时", error_code="timeout")
        assert session["agent_backend"]["mode"] == "native_ai"
    finally:
        native_runtime.clear_native_session(sid)


def test_environment_advisories_and_failed_cases_subset_retry(monkeypatch):
    from features.assistant.preflight import evaluate_environment_advisories
    from features.assistant.run_actions import (
        build_post_run_quick_actions,
        run_automation_retry_failed_cases_tool,
    )

    advisories = evaluate_environment_advisories(
        test_type="gts-interactive",
        test_module="GtsBetocqAqtTests",
        device_checks=[{
            "serial": "RK3588GMS3",
            "build_type": "user",
            "debuggable": "0",
            "wifi_ssid": "betocq-5g-dfs-ap",
            "wifi_freq_mhz": 5805,
        }],
        host_runtime={"python3_version": "Python 3.10.12", "betocq_python_available": False},
    )
    rule_ids = {item["rule_id"] for item in advisories}
    assert {"betocq_dfs_ap_frequency", "betocq_userdebug_build", "betocq_python_runtime"} <= rule_ids

    actions = build_post_run_quick_actions(
        run_id="ats_f1", status="completed", report_timestamp="2026.12.30_16.00",
        failed_count=2, can_retry_failed_cases=True,
    )
    assert any(a.get("action") == "automation_retry_failed_cases" and a["label"] == "仅重测失败用例" for a in actions)

    created_payloads = []

    class FakeATS:
        def get_run(self, run_id):
            return {
                "id": run_id,
                "created_by": "alice",
                "profile_id": "gts-profile",
                "project": "rk3588",
                "branch": "main",
                "worker_id": "w1",
                "devices_json": '["w1:RK3588GMS3"]',
                "test_plan_json": json.dumps({
                    "test_type": "gts-interactive",
                    "test_suite": "/suites/gts/tools",
                    "test_module": "GtsBetocqAqtTests",
                    "flash": {"mode": "ssh"},
                }),
                "test_summary_json": json.dumps({
                    "retry_dir": "2026.12.30_16.00.00_1234",
                    "retry_worker_id": "w1",
                    "outcome": "failed",
                }),
            }

        def create_run(self, req_body, **kwargs):
            created_payloads.append((req_body, kwargs))
            return {"id": "ats_subset_1", "status": "queued"}

    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr("features.assistant.session_registry.start_monitor_task", lambda _sid, coro: coro.close())

    sess = {"session_id": "s-sub", "owner_id": "alice", "workspace_context": {}}
    res = asyncio.run(run_automation_retry_failed_cases_tool(sess, _dummy_request("alice"), {"run_id": "ats_f1"}))
    assert res.success is True
    assert res.data["run_id"] == "ats_subset_1"
    assert res.data["retry_dir"] == "2026.12.30_16.00.00_1234"
    req_body, _ = created_payloads[0]
    assert req_body["test_plan"]["flash"] == {"mode": "skip"}
    assert req_body["test_plan"]["retry_dir"] == "2026.12.30_16.00.00_1234"
    assert "test_module" not in req_body["test_plan"]


@pytest.mark.asyncio
async def test_device_prepare_screen_and_retry_tools_enforce_confirm_and_ownership(monkeypatch):
    prep_spec = registry.get("device_prepare_screen")
    retry_spec = registry.get("automation_run_retry")
    assert prep_spec is not None and prep_spec.requires_confirm is True and prep_spec.is_readonly is False
    assert retry_spec is not None and retry_spec.requires_confirm is True and retry_spec.is_readonly is False

    from features.assistant.run_actions import (
        run_automation_retry_tool,
        run_device_prepare_screen_tool,
    )

    called_actions = []

    async def fake_device_action(body, _request):
        called_actions.append((body.worker_id, body.action, list(body.devices)))
        return {"success": True, "results": [{"device": body.devices[0], "success": True}]}

    monkeypatch.setattr("features.cluster.device_action", fake_device_action)
    fake_ex = SimpleNamespace(
        _load_device_summaries=AsyncMock(return_value=[
            {"device_id": "w1:RK3588GMS3", "serial_no": "RK3588GMS3", "worker_id": "w1"},
        ]),
    )
    prep_res = await run_device_prepare_screen_tool(
        fake_ex, {"owner_id": "alice"}, _dummy_request("alice"), {"device_serials": ["RK3588GMS3"]},
    )
    assert prep_res.success is True
    assert called_actions == [("w1", "wake_screen", ["w1:RK3588GMS3"])]

    class FakeATS:
        def get_run(self, run_id):
            return {"id": run_id, "created_by": "alice", "status": "test_failed"}

        def retry_run(self, run_id, **_kwargs):
            return {"id": "ats_retried_1", "status": "queued"}

    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr("features.assistant.session_registry.start_monitor_task", lambda _sid, coro: coro.close())

    # Bob cannot retry Alice's run!
    denied = await run_automation_retry_tool(
        {"owner_id": "bob", "workspace_context": {}}, _dummy_request("bob"), {"run_id": "ats_old"},
    )
    assert denied.success is False
    assert "权限" in denied.formatted_text or "创建者" in denied.error

    # Alice can retry her own run!
    ok = await run_automation_retry_tool(
        {"session_id": "s1", "owner_id": "alice", "workspace_context": {}},
        _dummy_request("alice"),
        {"run_id": "ats_old"},
    )
    assert ok.success is True
    assert ok.data["run_id"] == "ats_retried_1"


@pytest.mark.asyncio
async def test_automation_retry_tools_enforce_sudo_mode_for_cross_owner_admin(monkeypatch):
    from features.assistant.run_actions import (
        run_automation_retry_failed_cases_tool,
        run_automation_retry_tool,
    )
    from features.auth import CurrentUser

    class FakeATS:
        def get_run(self, run_id):
            return {
                "id": run_id,
                "created_by": "alice",
                "status": "test_failed",
                "worker_id": "w1",
                "devices_json": json.dumps(["DEV1"]),
                "test_plan_json": json.dumps({"test_type": "GTS", "test_suite": "/suites/gts/tools"}),
                "test_summary_json": json.dumps({"retry_dir": "2026.12.31_09.00.00_0001"}),
            }

        def retry_run(self, run_id, **_kwargs):
            return {"id": "ats_admin_retry_1", "status": "queued"}

        def create_run(self, _req_body, **_kwargs):
            return {"id": "ats_admin_subset_1", "status": "queued"}

    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr("features.assistant.session_registry.start_monitor_task", lambda _sid, coro: coro.close())

    admin_user = CurrentUser(id="admin", username="admin", role="admin")
    unprivileged_admin_req = SimpleNamespace(
        state=SimpleNamespace(current_user=admin_user, auth_method="session", is_elevated=False),
        headers={},
        cookies={},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    elevated_admin_req = SimpleNamespace(
        state=SimpleNamespace(current_user=admin_user, auth_method="session", is_elevated=True),
        headers={},
        cookies={},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    monkeypatch.setenv("GMS_ADMIN_SUDO_MODE", "1")

    # Un-elevated admin in Sudo Mode must be rejected with an elevation_required challenge.
    for fn in (run_automation_retry_tool, run_automation_retry_failed_cases_tool):
        denied = await fn(
            {"session_id": "s-admin", "owner_id": "admin", "workspace_context": {}},
            unprivileged_admin_req,
            {"run_id": "ats_alice_1"},
        )
        assert denied.success is False
        assert denied.data.get("status_code") == 403
        assert denied.data.get("elevation_required") is True
        assert denied.data.get("code") == "elevation_required"

    # Elevated admin succeeds on both full retry and failed-case subset retry.
    ok_full = await run_automation_retry_tool(
        {"session_id": "s-admin", "owner_id": "admin", "workspace_context": {}},
        elevated_admin_req,
        {"run_id": "ats_alice_1"},
    )
    assert ok_full.success is True
    assert ok_full.data["run_id"] == "ats_admin_retry_1"

    ok_subset = await run_automation_retry_failed_cases_tool(
        {"session_id": "s-admin", "owner_id": "admin", "workspace_context": {}},
        elevated_admin_req,
        {"run_id": "ats_alice_1"},
    )
    assert ok_subset.success is True
    assert ok_subset.data["run_id"] == "ats_admin_subset_1"


@pytest.mark.asyncio
async def test_confirmed_automation_run_retry_keeps_monitoring_status(monkeypatch):
    from features.assistant import api as assistant_api
    from features.assistant.api import AgentChatRequest

    session = {
        "session_id": "s-retry-confirm",
        "owner_id": "alice",
        "status": "planning",
        "messages": [],
        "steps": [],
        "workspace_context": {},
        "pending_plan": {
            "type": "generic_action",
            "intent": {
                "tool_name": "automation_run_retry",
                "params": {"run_id": "ats_old"},
                "category": "automation",
            },
        },
    }
    assistant_api._agent_sessions[session["session_id"]] = session

    class FakeATS:
        def get_run(self, run_id):
            return {"id": run_id, "created_by": "alice", "status": "test_failed"}

        def retry_run(self, run_id, **_kwargs):
            return {"id": "ats_new_1", "status": "queued"}

    monkeypatch.setattr("features.automation.get_automation_service", lambda: FakeATS())
    monkeypatch.setattr("features.assistant.session_registry.start_monitor_task", lambda _sid, coro: coro.close())
    monkeypatch.setattr("features.assistant.session_log._persist_transcript", lambda _s: None)
    try:
        req = AgentChatRequest(
            session_id="s-retry-confirm",
            message="确认执行",
            execute=True,
        )
        await assistant_api._run_agent_chat(_dummy_request("alice"), req, session, "确认执行")
        assert session["status"] == "monitoring"
        assert session["active_run"]["automation_run_id"] == "ats_new_1"
    finally:
        assistant_api._agent_sessions.pop(session["session_id"], None)


@pytest.mark.asyncio
async def test_preflight_advisory_uses_flagged_device_debuggable_and_prepare_screen_catches_api_error(monkeypatch):
    from features.assistant.preflight import evaluate_environment_advisories
    from features.assistant.run_actions import run_device_prepare_screen_tool
    from foundation.web.error_model import ApiError

    advisories = evaluate_environment_advisories(
        test_type="gts-interactive",
        test_module="GtsBetocqAqtTests",
        device_checks=[
            {"serial": "DEV1", "build_type": "userdebug", "debuggable": "1"},
            {"serial": "DEV2", "build_type": "user", "debuggable": "0"},
        ],
        host_runtime={},
    )
    assert any("DEV2" in a["message"] and "ro.debuggable=0" in a["message"] for a in advisories)

    async def failing_device_action(_body, _request):
        raise ApiError.conflict("worker is not online")

    monkeypatch.setattr("features.cluster.device_action", failing_device_action)
    fake_ex = SimpleNamespace(
        _load_device_summaries=AsyncMock(return_value=[
            {"device_id": "w1:DEV2", "serial_no": "DEV2", "worker_id": "w1"},
        ]),
    )
    res = await run_device_prepare_screen_tool(
        fake_ex, {"owner_id": "alice"}, _dummy_request("alice"), {"device_serials": ["DEV2"]},
    )
    assert res.success is False
    assert "worker is not online" in res.formatted_text


def test_resolve_assistant_backend_prefers_native_by_default_and_honors_opt_out(monkeypatch):
    monkeypatch.delenv("GMS_ASSISTANT_BACKEND", raising=False)
    monkeypatch.delenv("GMS_ASSISTANT_PREFER_NATIVE", raising=False)
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(pa.native_runtime, "native_available", lambda: True)
    monkeypatch.setattr(pa.kkagent_bridge, "availability", lambda: {"available": True})

    mode, detail, fn = recovery.resolve_assistant_backend()
    assert mode == "native_ai"
    assert detail == ""
    assert fn is pa.native_runtime.run_native_turn

    monkeypatch.setenv("GMS_ASSISTANT_PREFER_NATIVE", "0")
    mode_kk, _, fn_kk = recovery.resolve_assistant_backend()
    assert mode_kk == "kkagent"
    assert fn_kk is pa.kkagent_bridge.run_turn


def test_declarative_router_tools_auto_discovered():
    from features.assistant.tools import registry

    slice_tool = registry.get("test_logs_slice")
    assert slice_tool is not None
    assert slice_tool.method == "GET"
    assert slice_tool.api_path == "/api/test/logs/slice"
    assert slice_tool.is_readonly is True
    assert {p["name"] for p in slice_tool.params} >= {"log_id", "offset", "limit", "query", "tail"}

    burn_tool = registry.get("burn_firmware_async")
    assert burn_tool is not None
    assert burn_tool.method == "POST"
    assert burn_tool.api_path == "/api/burn/firmware/async"
    assert burn_tool.is_dangerous is True
    assert burn_tool.requires_confirm is True

    preflight_tool = registry.get("cluster_firmware_preflight")
    assert preflight_tool is not None
    assert preflight_tool.method == "POST"
    assert preflight_tool.api_path == "/api/cluster/firmware/preflight"

    stage_tool = registry.get("cluster_firmware_stage")
    assert stage_tool is not None
    assert stage_tool.method == "POST"
    assert stage_tool.api_path == "/api/cluster/firmware/stage"
    assert "firmware_file" not in {p["name"] for p in stage_tool.params}

    job_slice_tool = registry.get("cluster_job_logs_slice")
    assert job_slice_tool is not None
    assert job_slice_tool.method == "GET"
    assert job_slice_tool.api_path == "/api/cluster/jobs/{job_id}/logs/slice"
    assert {p["name"] for p in job_slice_tool.params} >= {"job_id", "offset", "limit", "query", "tail"}

    ops_events = registry.get("ops_events_list")
    assert ops_events is not None
    assert {p["name"] for p in ops_events.params} >= {"status", "limit"}
    ops_cleanup = registry.get("ops_disk_cleanup")
    assert ops_cleanup is not None
    assert {p["name"] for p in ops_cleanup.params} >= {"dry_run", "include_stage", "stage_max_age_days"}


def test_betocq_preflight_advisories_cover_unverified_user_root_and_scanned_dfs():
    from features.assistant.preflight import evaluate_environment_advisories

    advisories = evaluate_environment_advisories(
        test_type="gts-interactive",
        test_module="GtsBetocqAqtTests",
        device_checks=[
            {
                "serial": "RK3588GMS3",
                "build_type": "user",
                "debuggable": "1",
                "adbd_uid": "2000",
                "adb_root": "0",
                "wifi_ssid": "",
                "wifi_freq_mhz": None,
                "wifi_scanned_aps": [
                    {"ssid": "betocq-5g-dfs-ap", "freq_mhz": 5805},
                    {"ssid": "betocq-5g-ap", "freq_mhz": 5745},
                ],
            },
        ],
        host_runtime={},
    )
    by_id = {a["rule_id"]: a["message"] for a in advisories}
    assert "betocq_userdebug_build" in by_id
    assert "vendor_boot-debug.img" in by_id["betocq_userdebug_build"]
    assert "betocq_dfs_ap_frequency" in by_id
    assert "5805 MHz" in by_id["betocq_dfs_ap_frequency"]


def test_diagnosis_and_live_digest_cover_unrooted_concurrency_and_mobly():
    from features.assistant.execution_diagnosis import (
        classify_execution_diagnostics,
        extract_live_progress_digest,
    )

    findings = classify_execution_diagnostics(
        log_tail=(
            "betocq.constants.UnrootedDeviceError: The test only can run on rooted device.\n"
            "Concurrency mode: 3 is not expected. something is wrong with the firmware"
        ),
    )
    categories = {f["category"] for f in findings}
    assert {"unrooted_device", "wifi_concurrency_firmware"} <= categories

    digest = extract_live_progress_digest([
        "plain line",
        "Mobly: test_bt_2g_wifi_coex 51/100 PASS",
    ])
    assert "test_bt_2g_wifi_coex 51/100 PASS" in digest


@pytest.mark.asyncio
async def test_planning_recovery_infer_auto_falls_back_from_native_to_kkagent(monkeypatch):
    monkeypatch.delenv("GMS_ASSISTANT_BACKEND", raising=False)
    monkeypatch.setenv("GMS_ASSISTANT_PREFER_NATIVE", "1")
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "1")
    monkeypatch.setattr(pa.native_runtime, "native_available", lambda: True)
    monkeypatch.setattr(pa.kkagent_bridge, "availability", lambda: {"available": True})

    async def failing_native(*_args, **_kwargs):
        return AgentTurnResult(ok=False, error="upstream 503", error_code="provider_error")

    async def healthy_kkagent(*_args, **_kwargs):
        return AgentTurnResult(ok=True, text='{"type":"answer","text":"已通过备援引擎完成"}', session_id="kk-fb")

    monkeypatch.setattr(pa.native_runtime, "run_native_turn", failing_native)
    monkeypatch.setattr(pa.kkagent_bridge, "run_turn", healthy_kkagent)

    session = {"session_id": "s-fallback", "owner_id": "alice", "steps": [], "messages": []}
    state = recovery.PlanningState("检查设备状态")
    result, decision = await recovery.infer(session, state, "{}", pa._parse)
    assert result.ok is True
    assert decision == {"type": "answer", "text": "已通过备援引擎完成"}
    assert session["agent_backend"]["mode"] == "kkagent"
    assert session["agent_backend"]["fallback_from"] == "native_ai"


def test_kkagent_handoff_bundle_and_legacy_deprecation_headers(monkeypatch):
    from features.assistant.handoff import build_kkagent_handoff
    from features.assistant.run_actions import build_post_run_quick_actions
    from foundation.web.legacy_deprecation import legacy_hit_snapshot, record_legacy_hit

    monkeypatch.setattr(
        "features.assistant.handoff.diagnose_automation_run_data",
        lambda run_id, **_kw: {
            "found": True,
            "run_id": run_id,
            "cluster_job_id": "job-123",
            "status": "test_failed",
            "worker_id": "ats-worker-controller",
            "error": "UnrootedDeviceError",
            "module_error": "",
            "report_timestamp": "2026.12.31_09.31.33.929_4595",
            "findings": [{"category": "unrooted_device", "summary": "无 root", "action": "刷 vendor_boot-debug.img"}],
            "log_excerpt": ["UnrootedDeviceError token=secret123456"],
        },
    )
    bundle = build_kkagent_handoff(
        {
            "session_id": "sess-1",
            "owner_id": "alice",
            "workspace_context": {"worker_id": "ats-worker-controller"},
            "messages": [{"role": "user", "content": "测试 GtsBetocqAqtTests"}],
        },
        run_id="ats_1",
        owner_id="alice",
    )
    assert bundle["run_id"] == "ats_1"
    assert bundle["cluster_job_id"] == "job-123"
    assert "gms-rt-automation-run --run-id ats_1 --json" in bundle["suggested_commands"]
    assert "vendor_boot-debug.img" in bundle["prompt_text"]

    actions = build_post_run_quick_actions(run_id="ats_1", status="test_failed", failed_count=2)
    assert any(a.get("action") == "assistant_kkagent_handoff" for a in actions)

    before = legacy_hit_snapshot()["total_hits"]
    successor = record_legacy_hit("POST", "/api/burn/firmware/async")
    assert successor == "/api/cluster/firmware/stage"
    assert legacy_hit_snapshot()["total_hits"] == before + 1


