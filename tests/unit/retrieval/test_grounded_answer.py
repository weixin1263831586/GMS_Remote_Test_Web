"""Literal citation and command validation for single-pass knowledge answers."""
import json

import pytest

from foundation.retrieval import collect_answer_evidence, parse_grounded_answer


def test_answer_rejects_fabricated_reference_and_command():
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v",
        "snippet": "Query with getprop ro.build.version.security_patch.",
    }])
    raw = json.dumps({"claims": [
        {"statement": "使用 `getprop ro.build.version.security_patch`",
         "citations": [{"id": "E1", "quote": "getprop ro.build.version.security_patch"}]},
        {"statement": "使用 `fastboot flashing lock`",
         "citations": [{"id": "E1", "quote": "getprop ro.build.version.security_patch"}]},
        {"statement": "另一条结论",
         "citations": [{"id": "E9", "quote": "invented"}]},
    ]})
    claims, _ = parse_grounded_answer(raw, evidence)
    assert len(claims) == 1
    assert "getprop" in claims[0][0]


@pytest.mark.parametrize(("statement", "accepted"), [
    ("使用 `run sts-engbuild`", True),
    ("使用 `run sts-engbuild -m Example`", False),
    ("使用 run sts-dynamic-full 完成测试", False),
])
def test_answer_requires_literal_sts_plan_and_quoted_command_arguments(statement, accepted):
    command = "run sts-engbuild"
    original = f"按需使用 `{command}`。"
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v", "snippet": original,
    }])
    raw = json.dumps({"claims": [{"statement": statement,
                                 "citations": [{"id": "E1", "quote": original}]}]})
    claims, _ = parse_grounded_answer(raw, evidence)
    assert bool(claims) is accepted


@pytest.mark.parametrize(("link", "accepted"), [
    ("https://example.invalid/releases/patches", True),
    ("https://example.invalid/releases/patches-old", False),
    ("https://example.invalid/releases", False),
])
def test_answer_requires_the_exact_download_url_in_the_cited_quote(link, accepted):
    original = "补丁下载地址：<https://example.invalid/releases/patches>"
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v", "snippet": original,
    }])
    raw = json.dumps({"claims": [{"statement": f"使用[补丁发布页]({link})。",
                                 "citations": [{"id": "E1", "quote": original}]}]})
    claims, _ = parse_grounded_answer(raw, evidence)
    assert bool(claims) is accepted


def test_evidence_deduplicates_without_truncating_passages():
    first = {"doc_id": "d", "reference": "r", "source_revision": "v", "snippet": "12345"}
    second = {**first, "reference": "r2", "snippet": "abcdef"}
    result = collect_answer_evidence([first, first, second], max_chars=8)
    assert len(result) == 1 and result[0].text == "12345"


def test_pipeline_gaps_and_personal_data_are_not_reported_to_the_reader():
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v",
        "snippet": "FTP 密码不随文档分发，请向平台负责人索取。",
    }])
    raw = ('{"claims":[{"statement":"请向平台负责人索取密码。",'
           '"citations":[{"id":"E1","quote":"FTP 密码不随文档分发，请向平台负责人索取。"}]}],'
           '"unresolved":["FTP 账户密码未随上下文提供，需查阅授权原文",'
           '"未提供本次 BTS 报告与最终固件的配对，无法判定注册范围",'
           '"附录 A 的逐步操作原文未在证据中给出"]}')
    claims, gaps = parse_grounded_answer(raw, evidence)
    assert len(claims) == 1
    # Every reported gap names pipeline internals or data the reader never gave.
    assert gaps == []


def test_one_concise_document_gap_is_still_reported():
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v",
        "snippet": "补丁清单由发布说明页维护。",
    }])
    raw = ('{"claims":[{"statement":"补丁清单见发布说明页。",'
           '"citations":[{"id":"E1","quote":"补丁清单由发布说明页维护。"}]}],'
           '"unresolved":["文档未列出具体补丁文件名"]}')
    _, gaps = parse_grounded_answer(raw, evidence)
    assert gaps == ["文档未列出具体补丁文件名"]


def test_long_gap_is_shortened_at_a_clause_boundary():
    evidence = collect_answer_evidence([{
        "doc_id": "d", "reference": "r", "source_revision": "v", "snippet": "原文片段",
    }])
    raw = ('{"claims":[{"statement":"结论。","citations":[{"id":"E1","quote":"原文片段"}]}],'
           '"unresolved":["文档只给出发布说明页面地址，未列出具体补丁文件名或补丁文件直链，'
           '因此无法给出可直接使用的下载链接；文档中的 Release Tracker 与附录 A 的 Google Drive '
           '目录之间也没有说明是否包含同一批补丁，仍需另行核对发布说明与附录 A 的对应关系"]}')
    _, gaps = parse_grounded_answer(raw, evidence)
    assert len(gaps) == 1 and gaps[0].endswith("…") and len(gaps[0]) <= 121


@pytest.mark.parametrize(("statement", "accepted"), [
    ("Android17 或以上首发且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 132776705。", True),
    ("Android 17 或以上首发且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 `0x7ea0301`，日期为 2026 年 3 月 1 日。", True),
    ("Android 17 或以上首发且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 132383489。", False),
    ("Android 17 或以上首发且支持 Vulkan、板级 API = 202604 的设备，最低值 132776705。", False),
    ("运行 Android 17 且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 132776705。", False),
    ("Android 17 首发且支持 Vulkan 的设备，最低值 132776705。", False),
    ("Android 17 首发、板级 API ≥ 202604 的设备，最低值 132776705。", False),
    ("Android 18 首发且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 132776705。", False),
    ("Android 17 首发且支持 Vulkan、板级 API ≥ 202604 的设备，最高值 132776705。", False),
    ("Android 17 首发且支持 Vulkan、板级 API ≥ 202604 的设备，最低值 132776705，日期为 2026-03-02。", False),
])
def test_policy_quote_guards_limit_date_and_applicability(statement, accepted):
    original = "The feature version must be 132776705 (0x7ea0301) or higher. The date is March 1, 2026."
    condition = ("Devices launching with Android 17 or higher with chipsets that set ro.board.first_api_level "
                 "or ro.board.api_level to 202604 or higher and support Vulkan.")
    evidence = collect_answer_evidence([{"doc_id": "", "reference": "r", "source_revision": "v",
                                        "source_url": "https://source.android.com/docs/example",
                                        "snippet": original, "condition": condition}])
    claims, _ = parse_grounded_answer(json.dumps({"claims": [{"statement": statement,
                                                               "citations": [{"id": "E1", "quote": original}]}]}), evidence)
    assert bool(claims) is accepted



def test_settings_command_must_be_literal_even_when_values_match():
    evidence = collect_answer_evidence([{"doc_id": "d", "reference": "r", "source_revision": "v",
                                        "snippet": "settings put system user_rotation 1"}])
    result = {"claims": [{"statement": "使用 \x60settings put global user_rotation 1\x60",
                          "citations": [{"id": "E1", "quote": evidence[0].text}]}]}
    assert not parse_grounded_answer(json.dumps(result), evidence)[0]
