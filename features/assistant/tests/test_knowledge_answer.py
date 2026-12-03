"""A planner answer stays published when the read: passage expands past the matched range."""
import pytest

from features.assistant.knowledge_answer import planner_evidence, verified_planner_answer
from features.assistant.response import ToolResult


REVISION = "a" * 64
PASSAGE = ("## 谷歌包获取\n\n- 最新 mainline 包下载地址：<https://releasetracker.partner.android.com/>\n"
           "- 最新 mainline 包及 SDK 补丁下载地址：<https://docs.partner.android.com/mainline/release/release-notes>\n")
EXPANDED = PASSAGE + "\n**获取方式分三种情况：**\n1. 没有 MADA/EDLA 资质的客户不能自己下载。\n"
QUOTE = "- 最新 mainline 包及 SDK 补丁下载地址：<https://docs.partner.android.com/mainline/release/release-notes>"
SEARCH_REFERENCE = f"doc_1:{REVISION}:12371:13545:sections-v1"
READ_REFERENCE = f"doc_1:{REVISION}:12371:13920:sections-v1"


def knowledge_item(reference, snippet, revision=REVISION, doc_id="doc_1"):
    return {"doc_id": doc_id, "title": "Guide", "heading_path": "谷歌包获取", "space_id": "gms",
            "reference": reference, "source_revision": revision, "snippet": snippet}


def read_outcome(reference, snippet, revision=REVISION, doc_id="doc_1"):
    return ToolResult(success=True, tool_name="knowledge_search",
                      data={"items": [knowledge_item(reference, snippet, revision, doc_id)], "count": 1})


def decision(evidence_id):
    return {"claims": [{"statement": "Mainline 包及 SDK 补丁的下载地址："
                                    "https://docs.partner.android.com/mainline/release/release-notes",
                        "citations": [{"id": evidence_id, "quote": QUOTE}]}],
            "unresolved": []}


def planner_evidence_for(rows):
    evidence, rows_by_reference = planner_evidence([{"knowledge_rows": rows}])
    return evidence, rows_by_reference


@pytest.mark.asyncio
async def test_expanded_read_passage_publishes_grounded_knowledge_answer():
    evidence, rows = planner_evidence_for([knowledge_item(SEARCH_REFERENCE, PASSAGE)])
    calls = []

    async def execute(session, request, tool, params):
        calls.append((tool, params))
        return read_outcome(READ_REFERENCE, EXPANDED)

    body, metadata = await verified_planner_answer({}, None, decision("E1"), evidence, rows, execute=execute)

    assert "https://docs.partner.android.com/mainline/release/release-notes" in body
    # The published source keeps the searched reference, not the expanded read range.
    assert metadata["knowledge_sources"][0]["reference"] == SEARCH_REFERENCE
    assert calls == [("knowledge_search", {"q": "read:" + SEARCH_REFERENCE, "limit": 1, "space_id": "gms"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    read_outcome(f"doc_1:{'b' * 64}:12371:13920:sections-v1", EXPANDED, revision="b" * 64),
    read_outcome(READ_REFERENCE, EXPANDED.replace("release-notes>", "release>")),
    read_outcome(f"doc_2:{REVISION}:12371:13920:sections-v1", EXPANDED, doc_id="doc_2"),
])
async def test_changed_revision_document_or_text_is_not_published(outcome):
    evidence, rows = planner_evidence_for([knowledge_item(SEARCH_REFERENCE, PASSAGE)])

    async def execute(session, request, tool, params):
        return outcome

    body, metadata = await verified_planner_answer({}, None, decision("E1"), evidence, rows, execute=execute)

    assert (body, metadata) == ("", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("reference, published", [
    ("POL-" + "a" * 24, True),
    ("POL-" + "b" * 24, False),
])
async def test_public_policy_row_still_requires_identical_reference(reference, published):
    url = "https://source.android.com/docs/compatibility/cts/android-software-package-manager"
    original = "Device implementation MUST support installing packages."
    row = {"doc_id": "", "reference": "POL-" + "a" * 24, "source_revision": "rev", "snippet": original,
           "title": "CDD", "heading_path": "Package Manager", "source_url": url, "cdd_only": True}
    evidence, rows = planner_evidence_for([row])
    result = {"claims": [{"statement": "设备必须支持安装软件包。",
                          "citations": [{"id": "E1", "quote": original}]}], "unresolved": []}

    async def execute(session, request, tool, params):
        return ToolResult(success=True, tool_name="android_internals_search", data={"results": [
            {"source_path": reference, "source_revision": "rev", "original": original, "title": "CDD",
             "chapter": "Package Manager", "extra": {"source_url": url, "status": "indexed"}}]})

    body, _ = await verified_planner_answer({}, None, result, evidence, rows, execute=execute)

    assert bool(body) is published
