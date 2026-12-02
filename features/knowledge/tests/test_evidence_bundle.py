"""Structure storage, current references and real knowledge routing fixtures."""
from features.knowledge import evidence_bundle, personal_semantic
from features.knowledge.personal_semantic import _redacted_body, _revision, read_personal_reference
from features.knowledge.storage import KnowledgeStore
from features.knowledge.structure_index import current_structure
from features.retrieval import document_structure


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
