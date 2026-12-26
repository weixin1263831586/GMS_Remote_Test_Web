"""Owner-scoped document understanding, model changes and derived recall."""
import json

from features.knowledge import intelligent
from features.knowledge.external import web_sources
from features.knowledge.storage import KnowledgeStore
from foundation.retrieval import PassageInsightIndex, RetrievalHit, passage_token


def test_personal_document_understanding_is_owner_revision_and_model_bound(tmp_path, monkeypatch):
    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "files")
    monkeypatch.setattr(web_sources, "index_path", lambda: tmp_path / "external.sqlite3")
    config = {"retrieval": {"allow_local_personal_llm_understanding": True}}
    ai = {"enabled": True, "primary_provider": "local", "providers": {
        "local": {"enabled": True, "model": "fixture", "base_url": "http://127.0.0.1:3000"},
    }}
    monkeypatch.setattr(intelligent.config_manager, "load_config", lambda: config)
    monkeypatch.setattr(web_sources.config_manager, "get_ai_config", lambda: ai)
    doc = store.create_doc("owner-a", space_id=store.default_space_id("owner-a"),
                           title="Policy", content_md="Handheld devices MUST support feature X.")
    store.create_doc("owner-b", space_id=store.default_space_id("owner-b"),
                     title="Other", content_md="Handheld devices MUST support feature Y.")
    source = intelligent.personal_source(store, "owner-a")
    manifest, complete = source.manifest()
    assert complete and len(manifest) == 1
    index = intelligent.personal_insight_index(store, "owner-a")

    def model(prompt, **kwargs):
        rows = json.loads(prompt)["passages"]
        assert len(rows) == 1 and "feature Y" not in prompt
        return {"success": True, "content": json.dumps({"items": [{
            "id": rows[0]["id"], "terms": ["uniquefeaturealias"],
            "facts": [{"kind": "requirement", "statement": "Feature X", "quote": "MUST support feature X."}],
        }]})}

    result = index.sync(manifest, source.current, model, complete=complete)
    assert result["coverage_complete"] and result["enriched"] == 1
    hits = index.search(["uniquefeaturealias"], source.resolve)
    assert len(hits) == 1 and hits[0].metadata["doc_id"] == doc["doc_id"]
    other = intelligent.personal_source(store, "owner-b")
    assert not intelligent.personal_insight_index(store, "owner-b").search(["uniquefeaturealias"], other.resolve)
    ai["providers"]["local"]["model"] = "new"
    assert not intelligent.personal_insight_index(store, "owner-a").search(["uniquefeaturealias"], source.resolve)
    ai["providers"]["local"]["model"] = "fixture"
    store.update_doc("owner-a", doc["doc_id"], {"raw_content": "updated", "content_md": "updated"})
    assert not index.search(["uniquefeaturealias"], source.resolve)


def test_missing_llm_output_is_retryable_not_complete(tmp_path):
    hit = RetrievalHit("test", "doc:0", "r1", "Original text")
    token = passage_token(hit)
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    result = index.sync({token: hit}, lambda _: True,
                        lambda *_args, **_kwargs: {"success": True, "content": '{"items":[]}'},
                        complete=True)
    assert result["errors"] == 1
    assert result["processed"] == 0
    assert not result["coverage_complete"]
    assert not index.search(["Original"], lambda *_: hit)


def test_revoked_passage_is_not_persisted(tmp_path):
    hit = RetrievalHit("test", "doc:0", "r1", "Original text")
    token = passage_token(hit)
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    authorized = True

    def model(prompt, **kwargs):
        nonlocal authorized
        authorized = False
        return {"success": True, "content": json.dumps({"items": [{
            "id": token, "terms": ["alias"],
            "facts": [{"kind": "definition", "statement": "Original", "quote": "Original text"}],
        }]})}

    result = index.sync({token: hit}, lambda _: authorized, model, complete=True)
    assert result["processed"] == 0
    assert not result["coverage_complete"]
    assert not index.search(["alias"], lambda *_: hit)



def test_grounded_relations_expand_only_current_authorized_passages(tmp_path):
    a = RetrievalHit("test", "a:0", "r1", "Mainline uses APEX.")
    b = RetrievalHit("test", "b:0", "r1", "APEX contains modules.")
    c = RetrievalHit("test", "c:0", "r1", "APEX supports updates.")
    hits = {passage_token(hit): hit for hit in (a, b, c)}
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    allowed = {a.reference, b.reference, c.reference}
    entities = {"a:0": ("Mainline", "APEX"), "b:0": ("APEX", "modules"),
                "c:0": ("APEX", "updates")}

    def model(prompt, **kwargs):
        items = []
        for row in json.loads(prompt)["passages"]:
            subject, obj = entities[hits[row["id"]].reference]
            items.append({"id": row["id"], "terms": [],
                          "facts": [{"kind": "relation", "statement": row["text"], "quote": row["text"]}],
                          "relations": [{"subject": subject, "predicate": "related", "object": obj,
                                         "quote": row["text"]},
                                        {"subject": subject, "predicate": "fake", "object": "Invented",
                                         "quote": row["text"]}]})
        return {"success": True, "content": json.dumps({"items": items})}

    def current(hit):
        return hit.reference in allowed

    def resolve(reference, revision):
        return next((hit for hit in hits.values()
                     if hit.reference == reference and hit.revision == revision and current(hit)), None)

    assert index.sync(hits, current, model, complete=True)["coverage_complete"]
    allowed.remove(c.reference)
    assert [hit.reference for hit in index.search(["Mainline"], resolve)] == ["a:0", "b:0"]
    assert not index.search(["Invented"], resolve)
    allowed.remove(a.reference)
    assert not index.search(["Mainline"], resolve)


def test_empty_manifest_prunes_persisted_knowledge_without_model_call(tmp_path):
    hit = RetrievalHit("test", "doc:0", "r1", "Original text")
    token = passage_token(hit)
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")

    def model(*args, **kwargs):
        return {"success": True, "content": json.dumps({"items": [{"id": token,
            "facts": [{"kind": "definition", "statement": "Original", "quote": "Original text"}]}]})}

    assert index.sync({token: hit}, lambda _: True, model, complete=True)["coverage_complete"]

    def unexpected(*args, **kwargs):
        raise AssertionError("No pending model work")

    assert index.sync({}, lambda _: False, unexpected, complete=True)["coverage_complete"]
    assert not index._states()
    assert not index.search(["Original"], lambda *_: hit)


def test_personal_rag_read_page_zero_expands_the_matching_passage(tmp_path, monkeypatch):
    from features.knowledge import personal_semantic

    store = KnowledgeStore(tmp_path / "kb.sqlite3", tmp_path / "files")
    monkeypatch.setattr(web_sources, "index_path", lambda: tmp_path / "external.sqlite3")
    monkeypatch.setattr(personal_semantic, "local_embedding", lambda source: None)
    monkeypatch.setattr(personal_semantic, "local_reranker", lambda source: None)
    store.create_doc(
        "owner-a", space_id=store.default_space_id("owner-a"), title="Guide",
        content_md="# Intro\n" + "unrelated " * 400 + "\n# Lock\nVBA command",
    )
    source = intelligent.personal_source(store, "owner-a")
    hit = source.search("VBA", 4).hits[0]
    expanded = source.read(hit, 0).hits[0]
    assert expanded.metadata["start"] == hit.metadata["start"]
    assert expanded.text.startswith("# Lock")



def test_shared_understanding_reuses_exact_input_after_revision_change(tmp_path):
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    old = RetrievalHit("test", "doc:0", "r1", "Original text", metadata={"title": "Guide"})
    new = RetrievalHit("test", "doc:0", "r2", "Original text", metadata={"title": "Guide"})
    calls = []

    def model(prompt, **kwargs):
        rows = json.loads(prompt)["passages"]
        calls.extend(rows)
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [{"kind": "definition", "statement": "Original",
                                         "quote": "Original text"}]} for row in rows]})}

    assert index.sync({passage_token(old): old}, lambda _: True, model, complete=True)["coverage_complete"]
    assert index.sync({passage_token(new): new}, lambda hit: hit == new, model, complete=True)["coverage_complete"]
    assert len(calls) == 1
    assert index.search(["Original"], lambda ref, rev: new if rev == "r2" else None) == [new]
    assert len(index._states()) == 1


def test_shared_understanding_checkpoints_long_passage(tmp_path):
    hit = RetrievalHit("test", "doc:0", "r1", "ordinary text " * 250 + "Unique tail.")
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    calls = []

    def model(prompt, **kwargs):
        rows = json.loads(prompt)["passages"]
        calls.extend(row["id"] for row in rows)
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [{"kind": "definition", "statement": "Tail",
                                         "quote": "Unique tail."}] if "Unique tail." in row["text"] else []}
            for row in rows]})}

    manifest = {passage_token(hit): hit}
    assert not index.sync(manifest, lambda _: True, model, complete=True, batch_size=1)["coverage_complete"]
    for _ in range(10):
        index = PassageInsightIndex(index.path, "model-a")
        if index.sync(manifest, lambda _: True, model, complete=True, batch_size=1)["coverage_complete"]:
            break
    assert index.status(manifest, complete=True)["coverage_complete"]
    assert len(calls) == len(set(calls)) and len(calls) > 1
    assert index.search(["Tail"], lambda *_: hit) == [hit]


def test_offline_conflict_scan_requires_live_original_quotes(tmp_path):
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    hits = [
        RetrievalHit("test", "a:0", "r1", "Devices MUST support feature X."),
        RetrievalHit("test", "b:0", "r1", "Devices MUST NOT support feature X."),
        RetrievalHit("test", "c:0", "r1", "Devices MUST NOT support feature X.",
                     metadata={"android_version": "17"}),
    ]
    manifest = {passage_token(hit): hit for hit in hits}
    allowed = {hit.reference for hit in hits}

    def current(hit):
        return hit.reference in allowed

    def model(prompt, **kwargs):
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [{"kind": "requirement", "statement": row["text"],
                                        "quote": row["text"]}]}
            for row in json.loads(prompt)["passages"]
        ]})}

    scan = index.sync(manifest, current, model, complete=True)["conflict_scan"]
    assert scan["input_complete"] and not scan["coverage_complete"]
    assert {row["kind"] for row in scan["candidates"]} == {"possible_conflict", "scope_difference"}
    assert all(not row["independently_verified"] for row in scan["candidates"])
    allowed.remove("a:0")
    scan = index.conflicts(manifest, current, complete=True)
    assert not scan["input_complete"] and not scan["candidates"]


def test_conflict_snapshot_reused_and_invalidated_after_revocation(tmp_path):
    index = PassageInsightIndex(tmp_path / "insights.sqlite3", "model-a")
    hits = [RetrievalHit("test", "a:0", "r1", "Devices MUST have 4 GB RAM."),
            RetrievalHit("test", "b:0", "r1", "Devices MUST have 8 GB RAM."),
            RetrievalHit("test", "c:0", "r1", "Devices MUST have 4 GiB RAM.")]
    manifest = {passage_token(hit): hit for hit in hits}
    allowed = {hit.reference for hit in hits}

    def current(hit):
        return hit.reference in allowed

    def model(prompt, **kwargs):
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [{"kind": "requirement", "statement": row["text"],
                                        "quote": row["text"]}]}
            for row in json.loads(prompt)["passages"]
        ]})}

    first = index.sync(manifest, current, model, complete=True)["conflict_scan"]
    assert not first["snapshot_reused"]
    assert {row["kind"] for row in first["candidates"]} == {"numeric_difference", "unit_difference"}
    second = index.sync(manifest, current, model, complete=True)["conflict_scan"]
    assert second["snapshot_reused"]
    allowed.remove("a:0")
    allowed.remove("b:0")
    remaining = {token: hit for token, hit in manifest.items() if current(hit)}
    third = index.sync(remaining, current, model, complete=True)["conflict_scan"]
    assert not third["snapshot_reused"] and not third["candidates"]
    with index._db() as db:
        saved = db.execute("SELECT payload FROM conflict_snapshot").fetchone()["payload"]
    assert "4 GB RAM" not in saved and "8 GB RAM" not in saved
