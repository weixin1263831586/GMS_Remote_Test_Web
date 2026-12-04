"""Private document chunk retrieval and fail-closed policy isolation."""

from features.knowledge import personal_semantic
from features.knowledge.personal_semantic import PersonalSemantic, retrieve_personal_contexts
from features.knowledge.storage import POLICY_IMPORT_SOURCE, KnowledgeStore


class Encoder:
    identity = "local-fixture"

    def encode(self, texts):
        return [[1.0, 0.0] if "thermal" in text or "散热" in text else [0.0, 1.0] for text in texts]


def test_chunk_search_owner_and_revision_isolation(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: Encoder())
    monkeypatch.setattr(personal_semantic, "policy_import_filter",
                        lambda owner: lambda doc: doc.get("source") == POLICY_IMPORT_SOURCE)
    space = store.default_space_id("u1")
    other = store.default_space_id("u2")
    doc = store.create_doc("u1", space_id=space, title="Long", content_md="x" * 2000 + " thermal mitigation")
    store.create_doc("u1", space_id=space, title="Restricted", content_md="thermal",
                     source=POLICY_IMPORT_SOURCE)
    store.create_doc("u2", space_id=other, title="Other", content_md="thermal")
    provider = PersonalSemantic(store, "u1")
    status = provider.sync(batch_size=128)
    assert status["coverage_complete"] and status["total"] == 2
    contexts, status = retrieve_personal_contexts(store, "u1", "散热", limit=5,
                                                   exclude_document=personal_semantic.policy_import_filter("u1"))
    assert status["coverage_complete"]
    assert [item["doc_id"] for item in contexts] == [doc["doc_id"]]
    assert "thermal mitigation" in contexts[0]["snippet"] and contexts[0]["start_char"] >= 1000
    assert PersonalSemantic(store, "u2").search("散热")[0] == []
    store.update_doc("u1", doc["doc_id"], {"raw_content": "new", "content_md": "new"})
    assert provider.search("散热")[0] == []


def test_registered_policy_exclusion_rechecked(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: Encoder())
    excluded = set()
    monkeypatch.setattr(personal_semantic, "policy_import_filter",
                        lambda owner: lambda doc: doc["doc_id"] in excluded)
    doc = store.create_doc("u1", space_id=store.default_space_id("u1"),
                           title="Normal", content_md="thermal")
    provider = PersonalSemantic(store, "u1")
    assert provider.sync()["indexed"] == 1
    excluded.add(doc["doc_id"])
    assert provider.search("散热")[0] == []
    assert provider.sync()["indexed"] == 0


def test_one_edited_section_reembeds_only_changed_text_and_revises_evidence(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    doc = store.create_doc("u1", space_id=store.default_space_id("u1"), title="Guide",
                           content_md="# Setup\nambient setup\n\n# Limits\nthermal constraints")
    batches = []

    class RecordingEncoder(Encoder):
        def encode(self, texts):
            batches.append(texts)
            return super().encode(texts)

    provider = PersonalSemantic(store, "u1", embedder=RecordingEncoder())
    assert provider.sync()["indexed"] == 2
    old_hit = provider.search("thermal")[0][0]
    batches.clear()
    changed = "# Setup\nexpanded ambient setup instructions\n\n# Limits\nthermal constraints"
    store.update_doc("u1", doc["doc_id"], {"raw_content": changed, "content_md": changed})
    assert provider.status()["indexed"] == 1
    assert provider.sync()["coverage_complete"]
    assert batches == [["Guide\nSetup\n# Setup\nexpanded ambient setup instructions\n\n"]]
    new_hit = provider.search("thermal")[0][0]
    assert new_hit["reference"] != old_hit["reference"]
    assert new_hit["start_char"] > old_hit["start_char"]
    assert personal_semantic.read_personal_reference(
        store, "u1", "read:" + old_hit["reference"], exclude_document=lambda doc: False,
    )["status"] == "stale"


def test_personal_embedding_redacts_before_splitting(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    secret = "SECRETEXAMPLE" + "x" * 350
    body = "a " * 495 + "password=" + secret + "\nthermal"
    doc = store.create_doc("u1", space_id=store.default_space_id("u1"),
                           title="Example", content_md=body)

    class RecordingEncoder(Encoder):
        def encode(self, texts):
            assert all("SECRETEXAMPLE" not in text and "x" * 50 not in text for text in texts)
            return super().encode(texts)

    index = PersonalSemantic(store, "u1", embedder=RecordingEncoder())
    assert index.sync()["coverage_complete"]
    hits, _ = index.search("散热")
    assert hits and hits[0]["doc_id"] == doc["doc_id"]
    assert hits[0]["offset_basis"] == "redacted_document"
    assert secret not in hits[0]["snippet"]


def test_assistant_search_returns_owner_body_match_without_embedding(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from features.auth import CurrentUser
    from features.knowledge import api

    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    def exclude(_owner):
        return lambda doc: doc.get("source") == POLICY_IMPORT_SOURCE


    monkeypatch.setattr(personal_semantic, "local_embedding", lambda _source: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", exclude)
    monkeypatch.setattr(api, "policy_import_filter", exclude)
    monkeypatch.setattr(api, "_service", SimpleNamespace(store=store))
    owner_space = store.default_space_id("u1")
    other_space = store.default_space_id("u2")
    document = store.create_doc(
        "u1", space_id=owner_space, title="Internal product guide",
        content_md="intro " * 300 + "\nVBA regional configuration evidence",
    )
    store.create_doc("u1", space_id=owner_space, title="Restricted",
                     content_md="VBA restricted fixture", source=POLICY_IMPORT_SOURCE)
    store.create_doc("u2", space_id=other_space, title="Other owner",
                     content_md="VBA other owner fixture")
    request = SimpleNamespace(
        state=SimpleNamespace(current_user=CurrentUser("u1", "owner", "user", "Owner"), auth_method="session"),
        headers={}, cookies={},
    )
    response = asyncio.run(api.search_docs(
        request, q="VBA", space_id="", tag="", limit=5, model_context=True,
    ))
    payload = json.loads(response.body)["data"]
    assert [item["doc_id"] for item in payload["items"]] == [document["doc_id"]]
    assert "VBA regional configuration evidence" in payload["items"][0]["snippet"]
    assert payload["items"][0]["reference"]
    assert payload["items"][0]["source_revision"]


def test_multiple_sections_and_cjk_fallback_with_exact_offsets(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: None)
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda source: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    doc = store.create_doc("u1", space_id=store.default_space_id("u1"), title="Platform",
                           content_md="# Configuration\nVBA 区域配置说明\n\n"
                                      "# Limits\nVBA 不支持自动恢复\n\n"
                                      "# Other\nunrelated")
    hits, status = retrieve_personal_contexts(store, "u1", "VBA", limit=5,
                                              exclude_document=lambda doc: False)
    assert [hit["heading_path"] for hit in hits] == ["Configuration", "Limits"]
    assert status["status"] == "disabled"
    for hit in hits:
        assert hit["doc_id"] == doc["doc_id"]
        body = personal_semantic._redacted_body(doc)
        assert hit["snippet"] == body[hit["start_char"]:hit["end_char"]]
    chinese, _ = retrieve_personal_contexts(store, "u1", "区域配置", limit=5,
                                            exclude_document=lambda doc: False)
    assert chinese and "区域配置" in chinese[0]["snippet"]


def test_reranker_failure_keeps_lexical_results(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)

    class BrokenReranker:
        def rank(self, *args, **kwargs):
            raise RuntimeError("fixture")

    monkeypatch.setattr(personal_semantic, "local_reranker", lambda source: BrokenReranker())
    doc = store.create_doc("u1", space_id=store.default_space_id("u1"), title="Guide",
                           content_md="VBA configuration evidence")
    hits, status = retrieve_personal_contexts(store, "u1", "VBA",
                                              exclude_document=lambda doc: False)
    assert hits[0]["doc_id"] == doc["doc_id"]
    assert status["reranker"] == "error"


def test_layout_change_excludes_legacy_vectors_and_rebuilds_incrementally(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    doc = store.create_doc(
        "u1", space_id=store.default_space_id("u1"), title="Thermal guide",
        content_md="# Configuration\nthermal setup\n\n# Limits\nthermal constraints",
    )
    provider = PersonalSemantic(store, "u1", embedder=Encoder())
    legacy = f"{doc['doc_id']}:{personal_semantic._revision(doc)}:0"
    provider.index.upsert(provider.namespace, provider.embedder.identity,
                          {legacy: "thermal"}, provider.embedder)
    assert provider.status()["indexed"] == 0
    assert provider.search("thermal")[0] == []
    status = provider.sync(batch_size=1)
    assert status["indexed"] == 1 and status["total"] == 2
    assert not status["coverage_complete"]
    assert provider.sync(batch_size=1)["coverage_complete"]
    assert not provider.index.indexed(provider.namespace, provider.embedder.identity, [legacy])


def test_hybrid_ranking_fuses_matching_passages_not_whole_documents(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: Encoder())
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda source: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    doc = store.create_doc(
        "u1", space_id=store.default_space_id("u1"), title="Guide",
        content_md="# Setup\nthermal configuration\n\n# Limits\nthermal constraints",
    )
    provider = PersonalSemantic(store, "u1")
    assert provider.sync()["coverage_complete"]
    hits, _ = retrieve_personal_contexts(store, "u1", "thermal", limit=5,
                                         exclude_document=lambda doc: False)
    assert {hit["heading_path"] for hit in hits} == {"Setup", "Limits"}
    assert len({hit["reference"] for hit in hits}) == 2
    assert all(hit["doc_id"] == doc["doc_id"] for hit in hits)
    assert all(set(hit["retrieval_channels"]) == {"lexical", "semantic"} for hit in hits)


def test_reference_navigation_reads_current_owner_document_without_embedding(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "attachments")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: None)
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda source: None)
    monkeypatch.setattr(personal_semantic, "policy_import_filter", lambda owner: lambda doc: False)
    doc = store.create_doc(
        "u1", space_id=store.default_space_id("u1"), title="Guide",
        content_md="# Intro\n" + "unrelated " * 300 + "\n# Lock\nVBA lock command\n"
                   "# Verification\nVerify result\n",
    )
    hits, _ = retrieve_personal_contexts(store, "u1", "VBA", exclude_document=lambda doc: False)
    reference = hits[0]["reference"]
    read = personal_semantic.read_personal_reference
    result = read(store, "u1", "read:" + reference, exclude_document=lambda doc: False)
    assert result["items"][0]["snippet"].startswith("# Lock")
    assert "Verify result" in result["items"][0]["snippet"]
    outline = read(store, "u1", "outline:" + reference, exclude_document=lambda doc: False)
    assert [item["heading_path"] for item in outline["items"]] == ["Intro", "Lock", "Verification"]
    assert all("snippet" not in item for item in outline["items"])
    assert read(store, "u2", "read:" + reference, exclude_document=lambda doc: False)["status"] == "not_found"
    assert read(store, "u1", "read:" + reference, exclude_document=lambda doc: True)["status"] == "not_found"
    store.update_doc("u1", doc["doc_id"], {"raw_content": "changed", "content_md": "changed"})
    assert read(store, "u1", "read:" + reference, exclude_document=lambda doc: False)["status"] == "stale"
