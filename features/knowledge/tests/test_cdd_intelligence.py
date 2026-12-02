"""Local LLM document ingestion and revision-bound recall."""
import json

from features.knowledge.external import cdd_intelligence, web_sources
from features.knowledge.external.web_sources import WebKnowledgeProvider


def test_understanding_batch_contributes_recall_but_never_replaces_original(tmp_path, monkeypatch):
    config = {"retrieval": {"auto_understand_public_cdd": True}}
    ai = {"enabled": True, "primary_provider": "local", "providers": {
        "local": {"enabled": True, "model": "fixture", "base_url": "http://127.0.0.1:3000"},
    }}
    monkeypatch.setattr(web_sources.config_manager, "load_config", lambda: config)
    monkeypatch.setattr(web_sources.config_manager, "get_ai_config", lambda: ai)
    provider = WebKnowledgeProvider(tmp_path / "web.sqlite3")
    url = "https://source.android.com/docs/compatibility/16/android-16-cdd"
    source = provider.save(name="CDD 16", url=url, kind="cdd", android_version=16, license="CC-BY-4.0")
    token = "POL-" + "a" * 24
    with provider._db(write=True) as db:
        db.execute("UPDATE sources SET revision='r1' WHERE id=?", (source,))
        db.execute("INSERT INTO revisions VALUES(?,?,?)", (source, "r1", "2026-01-01"))
        db.execute("INSERT INTO clauses VALUES(?,?,?,?,?,?,?,?,?)",
                   (source, "r1", "Memory", "", "MUST", "", "RAM MUST be 4 GB.", url, token))

    def model(prompt, **_kwargs):
        assert json.loads(prompt)["passages"][0]["id"] == token
        return {"success": True, "content": json.dumps({"items": [{
            "id": token, "terms": ["capacityalias"],
            "facts": [{"kind": "requirement", "statement": "Memory requirement", "quote": "RAM MUST be 4 GB."},
                      {"kind": "requirement", "statement": "Invalid", "quote": "8 GB"}],
        }]})}

    key = cdd_intelligence.enabled_key()
    assert provider.search("capacityalias") == []
    result = cdd_intelligence.sync_batch(provider, model, key)
    assert result["coverage_complete"] and result["enriched"] == 1
    hits, retrieval = provider.search_with_status("capacityalias", public_cdd_only=True)
    assert hits[0].source_path == token and hits[0].snippet == "RAM MUST be 4 GB."
    assert retrieval["document_understanding_hits"] == 1
    with provider._db() as db:
        stored = json.loads(db.execute("SELECT facts_json FROM cdd_insights").fetchone()[0])
    assert len(stored["facts"]) == 1
    assert cdd_intelligence.sync_batch(provider, model, key)["coverage_complete"]
    ai["providers"]["local"]["model"] = "changed"
    assert provider.search("capacityalias") == []
    ai["providers"]["local"]["model"] = "fixture"
    with provider._db(write=True) as db:
        db.execute("UPDATE sources SET revision='r2' WHERE id=?", (source,))
    assert provider.search("capacityalias") == []



def test_long_cdd_understanding_resumes_children_and_finds_tail(tmp_path, monkeypatch):
    from features.knowledge.external import cdd_intelligence

    monkeypatch.setattr(cdd_intelligence, "enabled_key", lambda: "test-model")
    provider = WebKnowledgeProvider(tmp_path / "web.sqlite3")
    url = "https://source.android.com/docs/compatibility/17/android-17-cdd"
    source = provider.save(name="CDD 17", url=url, kind="cdd", android_version=17, license="CC-BY-4.0")
    token = "POL-" + "b" * 24
    original = "ordinary text " * 500 + "Memory MUST support feature X."
    with provider._db(write=True) as db:
        db.execute("UPDATE sources SET revision='r1' WHERE id=?", (source,))
        db.execute("INSERT INTO revisions VALUES(?,?,?)", (source, "r1", "2026-01-01"))
        db.execute("INSERT INTO clauses VALUES(?,?,?,?,?,?,?,?,?)",
                   (source, "r1", "Memory", "C-1-1", "MUST", "", original, url, token))

    calls = []

    def model(prompt, **kwargs):
        rows = json.loads(prompt)["passages"]
        calls.extend(row["id"] for row in rows)
        assert len(rows) <= 4
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [
                {"kind": "requirement", "statement": "feature X", "quote": "Memory MUST support feature X."}
            ] if "Memory MUST support feature X." in row["text"] else [],
             "terms": ["unique-tail-alias"]} for row in rows]})}

    first = cdd_intelligence.sync_batch(provider, model, "test-model", batch_size=2)
    assert not first["coverage_complete"]
    for _ in range(12):
        restarted = WebKnowledgeProvider(provider._path())
        result = cdd_intelligence.sync_batch(restarted, model, "test-model", batch_size=2)
        if result["coverage_complete"]:
            break
    assert result["coverage_complete"]
    assert len(calls) == len(set(calls)) and len(calls) > 4
    with provider._db() as db:
        stored = json.loads(db.execute("SELECT facts_json FROM cdd_insights").fetchone()[0])
    assert stored["facts"]
    for fact in stored["facts"]:
        assert original[fact["start"]:fact["end"]] == fact["quote"]
    assert cdd_intelligence.search(provider, "unique-tail-alias")



def test_cdd_relation_expansion_respects_version_and_returns_raw_clause(tmp_path, monkeypatch):
    monkeypatch.setattr(cdd_intelligence, "enabled_key", lambda: "test-model")
    provider = WebKnowledgeProvider(tmp_path / "web.sqlite3")
    for version in (16, 17):
        url = f"https://source.android.com/docs/compatibility/{version}/android-{version}-cdd"
        source = provider.save(name=f"CDD {version}", url=url, kind="cdd",
                               android_version=version, license="CC-BY-4.0")
        with provider._db(write=True) as db:
            db.execute("UPDATE sources SET revision='r1' WHERE id=?", (source,))
            db.execute("INSERT INTO revisions VALUES(?,?,?)", (source, "r1", "2026-01-01"))
            for index, text in enumerate(("Mainline uses APEX.", "APEX contains modules.")):
                db.execute("INSERT INTO clauses VALUES(?,?,?,?,?,?,?,?,?)",
                           (source, "r1", "Policy", "", "", "", text, url, f"{version}-{index}"))

    def model(prompt, **kwargs):
        items = []
        for row in json.loads(prompt)["passages"]:
            words = row["text"].rstrip(".").split()
            items.append({"id": row["id"], "facts": [{"kind": "relation",
                          "statement": row["text"], "quote": row["text"]}],
                          "relations": [{"subject": words[0], "predicate": words[1],
                                         "object": words[2], "quote": row["text"]}]})
        return {"success": True, "content": json.dumps({"items": items})}

    assert cdd_intelligence.sync_batch(provider, model, "test-model")["coverage_complete"]
    results = cdd_intelligence.search(provider, "Mainline", version=17)
    assert [row["token"] for row in results] == ["17-0", "17-1"]
    assert results[1]["original"] == "APEX contains modules."



def test_cdd_reuses_only_identical_retained_clause_after_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(cdd_intelligence, "enabled_key", lambda: "test-model")
    provider = WebKnowledgeProvider(tmp_path / "web.sqlite3")
    url = "https://source.android.com/docs/compatibility/17/android-17-cdd"
    source = provider.save(name="CDD 17", url=url, kind="cdd", android_version=17, license="CC-BY-4.0")

    def refresh(revision, changed):
        with provider._db(write=True) as db:
            db.execute("UPDATE sources SET revision=? WHERE id=?", (revision, source))
            db.execute("INSERT INTO revisions VALUES(?,?,?)", (source, revision, "2026-01-01"))
            for index, text in enumerate(("Memory MUST be supported.", changed)):
                db.execute("INSERT INTO clauses VALUES(?,?,?,?,?,?,?,?,?)",
                           (source, revision, "Policy", f"C-1-{index}", "MUST", "", text,
                            url, f"{revision}-{index}"))

    calls = []

    def model(prompt, **kwargs):
        rows = json.loads(prompt)["passages"]
        calls.extend(row["id"] for row in rows)
        return {"success": True, "content": json.dumps({"items": [
            {"id": row["id"], "facts": [{"kind": "requirement", "statement": row["text"],
                                         "quote": row["text"]}]} for row in rows]})}

    refresh("r1", "Feature A MUST work.")
    assert cdd_intelligence.sync_batch(provider, model, "test-model")["coverage_complete"]
    refresh("r2", "Feature B MUST work.")
    result = cdd_intelligence.sync_batch(provider, model, "test-model")
    assert result["coverage_complete"] and result["reused"] == 1
    assert calls == ["r1-0", "r1-1", "r2-1"]
    assert [row["token"] for row in cdd_intelligence.search(provider, "Memory")] == ["r2-0"]
    with provider._db() as db:
        assert {row[0] for row in db.execute("SELECT revision FROM cdd_insights")} == {"r2"}
