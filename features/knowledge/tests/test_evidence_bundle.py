"""Structure storage, current references and real knowledge routing fixtures."""
import pytest

from features.knowledge import evidence_bundle, personal_semantic
from features.knowledge.personal_semantic import _redacted_body, _revision, read_personal_reference
from features.knowledge.storage import KnowledgeStore
from features.knowledge.structure_index import current_structure
from foundation.retrieval import document_structure


def make_store(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda _: None)
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda _: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda _: lambda _doc: False)
    monkeypatch.setattr(evidence_bundle, "policy_import_filter", lambda _: lambda _doc: False)
    return store


def test_structure_preserves_code_table_and_step_blocks():
    text = "# Guide\n## Setup\n1. Prepare\n2. Verify\n\n```bash\nadb shell getprop\n# not a heading\n```\n\n| key | value |\n| --- | --- |\n| a | b |\n"
    rows = document_structure(text)
    assert {row.kind for row in rows} == {"section", "steps", "command", "table"}
    command = next(row for row in rows if row.kind == "command")
    assert "# not a heading" in text[command.start:command.end]
    table = next(row for row in rows if row.kind == "table")
    assert text[table.start:table.end].startswith("| key | value |")


def test_structure_persists_and_is_invalidated_on_edit(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="Guide",
                           content_md="# Setup\ngetprop ro.build.version.security_patch\n")
    spans = current_structure(store, owner, doc, _revision(doc), _redacted_body(doc))
    assert spans
    with store._connect() as conn:
        assert conn.execute("SELECT count(*) FROM knowledge_structure").fetchone()[0] == 1
    store.update_doc(owner, doc["doc_id"], {"content_md": "# Updated\nnew", "raw_content": ""})
    with store._connect() as conn:
        assert conn.execute("SELECT count(*) FROM knowledge_structure").fetchone()[0] == 0


def test_exact_command_bundle_has_current_literal_reference(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="Guide",
                           content_md="# 安全补丁等级\n- 安全补丁等级查询：`getprop | grep ro.build.version.security_patch`。\n")
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "安全补丁等级查询", mode="lookup", exclude_document=lambda _: False)
    assert result["topic_matched"] and result["direct_reference"]
    assert result["retrieval"]["status"] == "not_required"
    ref = result["direct_reference"]
    original = next(row for row in result["items"] if row["reference"] == ref)
    read = read_personal_reference(store, owner, "read:" + ref, exclude_document=lambda _: False)
    assert original["snippet"] in read["items"][0]["snippet"]
    assert read["items"][0]["doc_id"] == doc["doc_id"]
    assert read_personal_reference(store, "u2", "read:" + ref,
                                   exclude_document=lambda _: False)["status"] == "not_found"


def test_sts_command_lookup_keeps_current_passages_from_both_guides(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    sources = {}
    for title, content, command in [
        ("Security Patch Guide", "# 安全补丁\n## STS测试命令\n使用 userdebug。\n\n```shell\n"
         "run sts-engbuild\n```\n", "run sts-engbuild"),
        ("GMS Developer Guide", "# 认证测试\n## STS\n使用 userdebug 固件。\n\n"
         "| 范围 | 命令 |\n| --- | --- |\n| 全量 | `run sts-dynamic-full` |\n", "run sts-dynamic-full"),
    ]:
        doc = store.create_doc(owner, space_id=store.default_space_id(owner), title=title, content_md=content)
        sources[doc["doc_id"]] = command
    store.create_doc("u2", space_id=store.default_space_id("u2"), title="Private",
                     content_md="# STS测试命令\n`run sts-private`\n")

    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "STS测试命令", mode="lookup", exclude_document=lambda _: False)

    assert result["topic_matched"]
    assert {row["doc_id"] for row in result["items"]} == sources.keys()
    assert {row["doc_id"] for row in result["items"][:2]} == sources.keys()
    for row in result["items"][:2]:
        read = read_personal_reference(store, owner, "read:" + row["reference"], exclude_document=lambda _: False)
        original = read["items"][0]
        assert original["doc_id"] == row["doc_id"]
        assert original["source_revision"] == row["source_revision"]
        assert sources[row["doc_id"]] in row["snippet"] in original["snippet"]


@pytest.mark.parametrize("conflict", [False, True])
def test_download_lookup_retains_labelled_link_after_the_preview_cut(tmp_path, monkeypatch, conflict):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    link = "- 最新 mainline 包及 SDK 补丁下载地址：<https://example.invalid/mainline/patches>"
    body = "# 软件包与资源获取\n## 谷歌包获取\n" + "集成 mainline 包需要相应的补丁。" * 40 + "\n"
    body += "- 最新 mainline 包下载地址：<https://example.invalid/mainline/package>\n" + link + "\n"
    if conflict:
        body += link.replace("/patches>", "/alternate>") + "\n"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="Guide", content_md=body)
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "Mainline包补丁下载地址", mode="lookup", exclude_document=lambda _: False)
    assert result["topic_matched"]
    assert result["items"][0]["snippet"].index(link) > 600
    ref = result["direct_reference"]
    if conflict:
        assert not ref
        return
    selected = next(row for row in result["items"] if row["reference"] == ref)
    assert selected["snippet"] == link
    read = read_personal_reference(store, owner, "read:" + ref, exclude_document=lambda _: False)
    assert read["items"][0]["doc_id"] == doc["doc_id"]
    assert link in read["items"][0]["snippet"]


def test_overview_samples_distinct_major_sections(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="VBA Guide",
                           content_md="# VBA Guide\n## Definition\nVBA feature\n## Build\nVBA setup\n"
                                      "## Runtime\nVBA runtime\n## Verify\nCheck result\n")
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "VBA机制", mode="overview", exclude_document=lambda _: False)
    assert result["topic_matched"]
    assert {row["heading_path"] for row in result["items"]} >= {
        "VBA Guide / Definition", "VBA Guide / Build", "VBA Guide / Runtime", "VBA Guide / Verify",
    }
    assert all(row["doc_id"] == doc["doc_id"] for row in result["items"])
    assert not result["coverage_complete"]



def test_device_lock_synonym_recalls_rockchip_machine_heading(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="Guide",
                           content_md="# 认证测试\n## 机器锁定与解锁\n机器锁定方法：\n\n```shell\nfastboot oem at-lock-vboot\n```\n")
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "设备锁定命令", mode="lookup", exclude_document=lambda _: False)
    assert result["topic_matched"]
    assert any(row["doc_id"] == doc["doc_id"] and "fastboot oem at-lock-vboot" in row["snippet"]
               for row in result["items"])



def test_combined_acronyms_recall_both_heading_branches(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    store.create_doc(owner, space_id=store.default_space_id(owner), title="Guide",
                     content_md="# Guide\n## GRF\nGRF Vendor\n### Build\nCompile vendor\n"
                                "## SSI\nSSI System\n### Build\nCompile system\n")
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "GRF SSI固件", mode="overview", exclude_document=lambda _: False)
    assert result["topic_matched"]
    headings = {row["heading_path"] for row in result["items"]}
    assert "Guide / GRF" in headings and "Guide / SSI" in headings



def test_headerless_shell_note_returns_exact_current_command_block(tmp_path, monkeypatch):
    store = make_store(tmp_path, monkeypatch)
    owner = "u1"
    commands = ("屏幕旋转命令：\n"
                "settings get system user_rotation\n"
                "settings put system accelerometer_rotation 0\n"
                "settings put system user_rotation 1\n")
    # Long unrelated lines before the note; no Markdown heading.
    body = "\x60\x60\x60shell\n测试屏幕帧率：\n" + "logcat -d # padding\n" * 45
    body += "\n" + commands + "\n其他命令：\ngetprop ro.build.version.release\n\x60\x60\x60\n"
    doc = store.create_doc(owner, space_id=store.default_space_id(owner), title="Android系统", content_md=body)
    result = evidence_bundle.retrieve_personal_bundle(
        store, owner, "屏幕旋转命令", mode="lookup", exclude_document=lambda _: False)
    assert result["topic_matched"] and result["direct_reference"]
    first = result["items"][0]
    assert first["reference"] == result["direct_reference"]
    assert first["snippet"] == commands
    assert first["doc_id"] == doc["doc_id"]
    assert all(row is first or row["end_char"] <= first["start_char"] or row["start_char"] >= first["end_char"]
               for row in result["items"])
    read = read_personal_reference(store, owner, "read:" + first["reference"], exclude_document=lambda _: False)
    assert commands in read["items"][0]["snippet"]
    assert read["items"][0]["source_revision"] == first["source_revision"]
    store.update_doc(owner, doc["doc_id"], {"content_md": "updated", "raw_content": "updated"})
    assert read_personal_reference(store, owner, "read:" + first["reference"],
                                   exclude_document=lambda _: False)["status"] == "stale"


def test_pdf_recovered_code_comments_and_technical_values_keep_exact_index_offsets():
    from foundation.retrieval import split_document

    fence = "\x60" * 3
    code = ("device:/ $ getprop | grep api_level\n"
            "[ro.board.first_api_level]: [34]  # Vendor API Level\n"
            "[ro.llndk.api_level]: [202404]\n"
            "## This is a code annotation, not a heading\n"
            "[ro.product.first_api_level]: [35]\n")
    text = "# Device configuration\n## GRF validation\n\n" + fence + "shell\n" + code + fence + "\n\n## Next section\n"
    spans = document_structure(text)
    command, = [span for span in spans if span.kind == "command"]
    assert text[command.start:command.end] == fence + "shell\n" + code + fence + "\n"
    assert command.heading == "Device configuration / GRF validation"
    assert not any("code annotation" in span.heading for span in spans)
    passages = split_document(text)
    assert any(code in text[p.start:p.end] and p.heading == command.heading for p in passages)
