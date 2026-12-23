"""Unit tests for modular domain protocol packs and self-healing tool errors."""

from __future__ import annotations

import json

from features.assistant import project_agent
from features.assistant.protocol_packs import (
    CORE_PROTOCOL,
    DOMAIN_PACKS,
    FULL_PROTOCOL,
    build_turn_protocol,
    detect_protocol_domains,
    select_contract_tool_names,
)


def test_full_protocol_keeps_backwards_compatible_clauses():
    assert project_agent._PROTOCOL == FULL_PROTOCOL
    assert "sdk_sources" in project_agent._PROTOCOL
    assert "query 使用该完整 POL- 引用" in project_agent._PROTOCOL
    assert "不能仅凭 isLowRamDevice()" in project_agent._PROTOCOL


def test_build_turn_protocol_shrinks_prompt_for_single_domain():
    session = {"messages": [{"role": "user", "content": "帮我看看现在有哪些设备在线"}]}
    protocol, domains = build_turn_protocol(session, [])
    assert domains == ["workflow"]
    assert len(protocol) < len(FULL_PROTOCOL) * 0.55
    assert "POL-" not in protocol
    assert "redmine_issue_analyze" not in protocol
    assert CORE_PROTOCOL in protocol


def test_build_turn_protocol_activates_domain_from_observations():
    session = {"messages": [{"role": "user", "content": "帮我查一下状态"}]}
    obs = [{"tool": "redmine_issue_analysis_status", "result": "{}"}]
    domains = detect_protocol_domains(session, obs)
    assert "redmine" in domains
    assert "knowledge" not in domains
    contracts = select_contract_tool_names(domains)
    assert "redmine_issue_analyze" in contracts
    assert "android_internals_search" not in contracts


def test_context_embeds_active_domains_and_scoped_contracts():
    session = {
        "session_id": "s-proto-1",
        "messages": [{"role": "user", "content": "查询最新 CTS 测试报告"}],
    }
    encoded = project_agent._context(session, [])
    payload = json.loads(encoded)
    assert "reports" in payload["active_domains"]
    contract_names = [item["name"] for item in payload["tool_contracts"]]
    assert "reports_list" in contract_names
    assert "android_internals_search" not in contract_names
    assert len(payload["protocol"]) < len(FULL_PROTOCOL)


def test_all_domain_packs_non_empty():
    for name, text in DOMAIN_PACKS.items():
        assert text.strip(), name
