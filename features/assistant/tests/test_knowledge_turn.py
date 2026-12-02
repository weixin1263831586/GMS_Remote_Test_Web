"""Fast Q&A is read-only and uses at most one generation for the current route."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from features.assistant import knowledge_turn
from features.assistant.kkagent_bridge import BridgeTurnResult
from features.assistant.response import ToolResult


ITEM = {"doc_id": "doc", "title": "Guide", "heading_path": "Security patch",
        "reference": "ref", "source_revision": "rev",
        "snippet": "安全补丁等级查询：`getprop ro.build.version.security_patch`。"}


def session():
    return {"session_id": "fast-test", "status": "thinking", "messages": [], "steps": []}


def req(text, **kwargs):
    return SimpleNamespace(message=text, **kwargs)


def outcome(items, **extra):
    return ToolResult(success=True, tool_name="knowledge_search",
                      data={"items": items, **extra})


@pytest.fixture(autouse=True)
def no_persistence(monkeypatch):
    monkeypatch.setattr(knowledge_turn, "_append_step",
                        lambda current, title, status, detail, **kw: current["steps"].append(
                            {"title": title, "status": status, "data": kw.get("data")}))
    monkeypatch.setattr(knowledge_turn, "_append_message",
                        lambda current, role, content, **kw: current["messages"].append(
                            {"role": role, "content": content, "data": kw.get("data")}))


@pytest.mark.parametrize(("question", "mode"), [
    ("VBA机制", "overview"), ("ADV问题怎么解决", "overview"),
    ("设备锁定命令", "lookup"), ("安全补丁FTP服务器", "lookup"),
    ("GRF SSI固件", "overview"), ("Mainline包补丁地址", "lookup"),
    ("安全补丁等级查询", "lookup"), ("查询在线设备列表", None),
    ("开始烧写固件", None), ("Redmine工单分析", None), ("执行锁定命令", None),
])
def test_route(question, mode):
    assert knowledge_turn.knowledge_route(question) == mode


@pytest.mark.asyncio
async def test_literal_command_does_not_call_model():
    execute = AsyncMock(side_effect=[
        outcome([ITEM], topic_matched=True, direct_reference="ref"), outcome([ITEM]),
    ])
    infer = AsyncMock()
    current = session()
    assert await knowledge_turn.run_knowledge_turn(
        current, object(), req("安全补丁等级查询"), execute=execute, infer=infer)
    infer.assert_not_awaited()
    assert execute.await_count == 2
    assert current["steps"][-1]["data"]["model_calls"] == 0
    assert current["messages"][-1]["data"]["knowledge_sources"][0]["reference"] == "ref"


@pytest.mark.asyncio
async def test_overview_one_model_call_and_revalidates_source():
    execute = AsyncMock(side_effect=[outcome([ITEM], topic_matched=True), outcome([ITEM])])
    infer = AsyncMock(return_value=BridgeTurnResult(ok=True, text=json.dumps({
        "claims": [{"statement": "使用原文查询命令", "citations": [
            {"id": "E1", "quote": "getprop ro.build.version.security_patch"}]}],
    })))
    current = session()
    assert await knowledge_turn.run_knowledge_turn(
        current, object(), req("VBA机制"), execute=execute, infer=infer)
    infer.assert_awaited_once()
    assert current["steps"][-1]["data"]["model_calls"] == 1
    assert "使用原文查询命令" in current["messages"][-1]["content"]
    assert "coverage_complete" not in current["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_stale_evidence_and_execution_do_not_use_fast_answer():
    execute = AsyncMock(side_effect=[outcome([ITEM], topic_matched=True, direct_reference="ref"),
                                    outcome([])])
    infer = AsyncMock()
    current = session()
    assert await knowledge_turn.run_knowledge_turn(
        current, object(), req("安全补丁等级查询"), execute=execute, infer=infer)
    assert "getprop" not in current["messages"][-1]["content"]
    execute.reset_mock()
    assert not await knowledge_turn.run_knowledge_turn(
        current, object(), req("设备锁定命令", execute=True), execute=execute, infer=infer)
    execute.assert_not_awaited()



@pytest.mark.asyncio
async def test_informational_miss_defers_to_read_only_retrieval():
    execute = AsyncMock(return_value=outcome([], topic_matched=False))
    infer = AsyncMock()
    current = session()
    assert not await knowledge_turn.run_knowledge_turn(
        current, object(), req("设备锁定命令"), execute=execute, infer=infer)
    infer.assert_not_awaited()
    assert current["steps"][-1]["status"] == "warning"
    assert not current["messages"]


def test_lock_direction_rejects_opposite_command_but_keeps_platform_variant():
    direction = knowledge_turn.command_direction("设备锁定命令")
    assert direction == "lock"
    assert knowledge_turn.relevant_command_claim("fastboot oem at-lock-vboot", direction)
    assert knowledge_turn.relevant_command_claim("fastboot oem board:lock", direction)
    assert not knowledge_turn.relevant_command_claim("fastboot oem at-unlock-vboot", direction)
    assert not knowledge_turn.relevant_command_claim("fastboot flashing unlock", direction)
    assert knowledge_turn.command_direction("锁定和解锁命令") == ""
    assert knowledge_turn.knowledge_route("Android 17 CDD Vulkan 要求是什么") is None
