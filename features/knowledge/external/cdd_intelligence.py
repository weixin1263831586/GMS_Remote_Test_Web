"""Incremental local LLM understanding of current public CDD passages."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta

from foundation.ai import model_catalog_fingerprint
from foundation.config import config_manager
from foundation.observability.timestamps import utc_now
from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.retrieval import split_document, understand_passages
from foundation.security.redaction import redact_sensitive_text

from .base import search_terms


def enabled_key():
    config = (config_manager.load_config() or {}).get("retrieval")
    if not isinstance(config, dict) or config.get("auto_understand_public_cdd") is not True:
        return ""
    catalog = model_catalog_fingerprint()
    preferred = config.get("llm_provider", "")
    if not catalog or not isinstance(preferred, str):
        return ""
    return hashlib.sha256(json.dumps(["cdd-understanding-v3", catalog, preferred]).encode()).hexdigest()


def _reuse_retained_insights(db, key):
    """Rebind identical retained clauses before dropping obsolete revision rows."""
    rows = db.execute("""SELECT DISTINCT n.token,n.source_id,n.revision,i.status,
                           i.attempted_at,i.facts_json
        FROM cdd_insights i
        JOIN sources s ON s.id=i.source_id AND s.enabled=1 AND s.kind='cdd' AND s.error=''
        JOIN clauses o ON o.source_id=i.source_id AND o.revision=i.revision AND o.token=i.token
        JOIN clauses n ON n.source_id=s.id AND n.revision=s.revision
            AND n.section=o.section AND n.requirement_id=o.requirement_id
            AND n.level=o.level AND n.condition=o.condition AND n.original=o.original
        WHERE i.model_key=? AND i.status IN ('ready','no_supported_fact')
        AND i.revision<>s.revision
        AND NOT EXISTS (SELECT 1 FROM cdd_insights current WHERE current.token=n.token)
        ORDER BY n.token,i.attempted_at DESC""", (key,)).fetchall()
    reused = 0
    for row in rows:
        inserted = db.execute("""INSERT OR IGNORE INTO cdd_insights
            (token,source_id,revision,model_key,status,attempted_at,facts_json)
            VALUES(?,?,?,?,?,?,?)""",
            (row["token"], row["source_id"], row["revision"], key,
             row["status"], row["attempted_at"], row["facts_json"]))
        if not inserted.rowcount:
            continue
        if row["status"] == "ready":
            payload = json.loads(row["facts_json"])
            db.execute("INSERT INTO cdd_insight_fts(rowid,search_text) VALUES(?,?)",
                       (inserted.lastrowid, payload["search_text"]))
        reused += 1
    return reused


def sync_batch(provider, model, key, *, batch_size=4):
    """Persist bounded passage results; a restart resumes the current model/source revision."""
    if not key or key != enabled_key():
        return {"status": "disabled", "operation": "document_understanding"}
    lock = try_acquire_sync_lock(provider._path().parent / "sync-locks" / "cdd-understanding.lock")
    if lock is None:
        return {"status": "busy", "operation": "document_understanding"}
    try:
        now = utc_now()
        retry_before = (now - timedelta(minutes=10)).isoformat()
        with provider._db(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            reused = _reuse_retained_insights(db, key)
            # Derived hints never outlive the source revision or model identity.
            stale = """SELECT i.id FROM cdd_insights i LEFT JOIN sources s ON s.id=i.source_id
                       WHERE i.model_key<>? OR s.id IS NULL OR s.revision<>i.revision OR s.enabled=0"""
            db.execute(f"DELETE FROM cdd_insight_fts WHERE rowid IN ({stale})", (key,))
            db.execute(f"DELETE FROM cdd_insights WHERE id IN ({stale})", (key,))
            rows = db.execute(
                """SELECT c.token,c.source_id,c.revision,c.original,c.condition,c.section,
                          i.facts_json AS checkpoint
                   FROM clauses c JOIN sources s ON s.id=c.source_id AND s.revision=c.revision
                   LEFT JOIN cdd_insights i ON i.token=c.token AND i.model_key=?
                   WHERE s.enabled=1 AND s.kind='cdd' AND s.error=''
                     AND (i.id IS NULL OR i.status='partial' OR (i.status='error' AND i.attempted_at<?))
                   ORDER BY COALESCE(i.attempted_at,''),c.rowid LIMIT ?""",
                (key, retry_before, max(1, min(batch_size, 4))),
            ).fetchall()
        if not rows:
            return {"operation": "document_understanding", "reused": reused, **status(provider)}
        # Checkpoints are tied to the parent token, revision and model key.
        # Each invocation processes at most four child passages across all parents.
        passages = []
        work = {}
        budget = max(1, min(batch_size, 4))
        for row in rows:
            original = redact_sensitive_text(row["original"])
            context = redact_sensitive_text(row["section"] + "\n" + row["condition"])
            children = split_document(original)
            if not children:
                continue
            try:
                previous = json.loads(row["checkpoint"] or "{}").get("parts", {})
            except (ValueError, AttributeError):
                previous = {}
            if not isinstance(previous, dict):
                previous = {}
            part_keys = [str(child.start) + ":" + str(child.end) for child in children]
            previous = {part: value for part, value in previous.items() if part in part_keys}
            selected = {}
            for child, part in zip(children, part_keys):
                if part in previous:
                    continue
                identity = row["token"] if len(children) == 1 else row["token"] + ":" + part
                passages.append({"id": identity, "text": original[child.start:child.end], "context": context})
                selected[identity] = part
                if len(passages) >= budget:
                    break
            work[row["token"]] = (previous, part_keys, selected)
            if len(passages) >= budget:
                break
        try:
            derived = understand_passages(passages, model) if passages else {}
        except Exception:
            derived = {}
        if key != enabled_key():
            return {"status": "stale", "operation": "document_understanding"}
        written = 0
        with provider._db(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            for row in rows:
                if row["token"] not in work:
                    continue
                current = db.execute(
                    """SELECT 1 FROM clauses c JOIN sources s ON s.id=c.source_id AND s.revision=c.revision
                       WHERE c.token=? AND c.source_id=? AND c.revision=?
                       AND s.enabled=1 AND s.kind='cdd' AND s.error=''""",
                    (row["token"], row["source_id"], row["revision"]),
                ).fetchone()
                if not current:
                    continue
                parts, part_keys, selected = work[row["token"]]
                failed = False
                for identity, part in selected.items():
                    value = derived.get(identity)
                    if value is None:
                        failed = True
                        continue
                    # Offsets are relative to the redacted parent, never the raw HTML.
                    offset = int(part.split(":", 1)[0])
                    for item in [*value.get("facts", []), *value.get("relations", [])]:
                        if "start" in item:
                            item["start"] += offset
                            item["end"] += offset
                    parts[part] = value
                facts = [fact for part in part_keys for fact in parts.get(part, {}).get("facts", [])]
                relations = [edge for part in part_keys for edge in parts.get(part, {}).get("relations", [])]
                terms = list(dict.fromkeys(term for part in part_keys
                                           for term in parts.get(part, {}).get("terms", [])))
                insight = {"parts": parts, "facts": facts, "relations": relations, "terms": terms,
                           "search_text": " ".join(parts.get(part, {}).get("search_text", "")
                                                   for part in part_keys)}
                state = ("error" if failed else "partial" if len(parts) != len(part_keys)
                         else "ready" if facts else "no_supported_fact")
                db.execute("""INSERT INTO cdd_insights(token,source_id,revision,model_key,status,attempted_at,facts_json)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(token) DO UPDATE SET
                    source_id=excluded.source_id,revision=excluded.revision,model_key=excluded.model_key,
                    status=excluded.status,attempted_at=excluded.attempted_at,facts_json=excluded.facts_json""",
                    (row["token"], row["source_id"], row["revision"], key, state, now.isoformat(),
                     json.dumps(insight or {}, ensure_ascii=False)))
                identity = db.execute("SELECT id FROM cdd_insights WHERE token=?", (row["token"],)).fetchone()[0]
                db.execute("DELETE FROM cdd_insight_fts WHERE rowid=?", (identity,))
                if state == "ready" and insight["facts"]:
                    db.execute("INSERT INTO cdd_insight_fts(rowid,search_text) VALUES(?,?)",
                               (identity, insight["search_text"]))
                written += 1
        return {"operation": "document_understanding", "batch_processed": written, "reused": reused, **status(provider)}
    finally:
        release_sync_lock(lock)


def status(provider, source_id=None):
    key = enabled_key()
    if not key:
        return {"status": "disabled", "processed": 0, "total": 0, "coverage_complete": False}
    if not provider._path().is_file():
        return {"status": "empty", "processed": 0, "total": 0, "coverage_complete": False}
    try:
        with provider._db() as db:
            row = db.execute("""SELECT count(*) AS total,
                count(CASE WHEN i.status IN ('ready','no_supported_fact') THEN 1 END) AS processed,
                count(CASE WHEN i.status='ready' THEN 1 END) AS enriched,
                count(CASE WHEN i.status='error' THEN 1 END) AS errors,
                count(CASE WHEN length(c.section)+length(c.condition)+1>800 THEN 1 END) AS bounded
                FROM clauses c JOIN sources s ON s.id=c.source_id AND s.revision=c.revision
                LEFT JOIN cdd_insights i ON i.token=c.token AND i.model_key=?
                WHERE s.enabled=1 AND s.kind='cdd' AND s.error=''
                AND (? IS NULL OR s.id=?)""", (key, source_id, source_id)).fetchone()
        result = dict(row)
    except (sqlite3.Error, OSError):
        return {"status": "unavailable", "processed": 0, "total": 0, "coverage_complete": False}
    processed_all = bool(result["total"] and result["processed"] == result["total"])
    complete = processed_all and result["bounded"] == 0
    return {**result, "status": "ready" if complete else "bounded" if processed_all else "partial" if result["processed"] else "empty",
            "coverage_complete": complete, "scope": "current_retained_public_cdd_processing"}


def entities(provider, token, revision, text):
    key = enabled_key()
    if not key or not provider._path().is_file():
        return []
    try:
        with provider._db() as db:
            row = db.execute("""SELECT i.facts_json FROM cdd_insights i
                JOIN sources s ON s.id=i.source_id AND s.revision=i.revision
                WHERE i.token=? AND i.revision=? AND i.model_key=? AND i.status='ready'
                AND s.enabled=1 AND s.kind='cdd' AND s.error=''""",
                (token, revision, key)).fetchone()
        if not row:
            return []
        payload = json.loads(row[0])
        names = []
        for edge in payload.get("relations", []):
            quote = edge.get("quote")
            if not quote or quote not in text:
                continue
            for field in ("subject", "object"):
                name = edge.get(field)
                if isinstance(name, str) and 3 <= len(name) <= 80 and name.casefold() in quote.casefold():
                    names.append(name)
        return list(dict.fromkeys(names))[:8]
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        return []


def search(provider, query, *, version=None, limit=10):
    """Use model-generated synonyms for recall, then return only current raw clauses."""
    key = enabled_key()
    if not key or not provider._path().is_file():
        return []
    terms = search_terms(query)[:20]
    match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
    if not match:
        return []
    try:
        with provider._db() as db:
            rows = db.execute("""SELECT c.*,s.name,s.android_version,s.kind,s.license,s.error,s.synced_at,
                      bm25(cdd_insight_fts) AS rank, i.facts_json AS insight_payload
                FROM cdd_insight_fts JOIN cdd_insights i ON i.id=cdd_insight_fts.rowid
                JOIN clauses c ON c.token=i.token AND c.source_id=i.source_id AND c.revision=i.revision
                JOIN sources s ON s.id=c.source_id AND s.revision=c.revision
                WHERE cdd_insight_fts MATCH ? AND i.model_key=? AND i.status='ready'
                AND s.enabled=1 AND s.kind='cdd' AND s.error=''
                AND (? IS NULL OR s.android_version=?)
                ORDER BY rank,c.token LIMIT ?""", (match, key, version, version, max(1, min(limit, 20)))).fetchall()
            selected = [dict(row) for row in rows]
            # Expand a bounded set of exact, quote-grounded entity names from
            # current seed clauses. Keep each seed's Android version isolated.
            seen = {row["token"] for row in selected}
            for seed in list(selected)[:4]:
                if len(selected) >= limit:
                    break
                payload = json.loads(seed["insight_payload"])
                entities = list(dict.fromkeys(
                    edge[name] for edge in payload.get("relations", [])
                    for name in ("subject", "object")))[:8]
                if not entities:
                    continue
                expression = " OR ".join('"' + value.replace('"', '""') + '"' for value in entities)
                neighbors = db.execute("""SELECT c.*,s.name,s.android_version,s.kind,s.license,s.error,s.synced_at,
                            i.facts_json AS insight_payload
                    FROM cdd_insight_fts JOIN cdd_insights i ON i.id=cdd_insight_fts.rowid
                    JOIN clauses c ON c.token=i.token AND c.source_id=i.source_id AND c.revision=i.revision
                    JOIN sources s ON s.id=c.source_id AND s.revision=c.revision
                    WHERE cdd_insight_fts MATCH ? AND i.model_key=? AND i.status='ready'
                    AND s.enabled=1 AND s.kind='cdd' AND s.error=''
                    AND s.android_version=? ORDER BY bm25(cdd_insight_fts),c.token LIMIT 24""",
                    (expression, key, seed["android_version"])).fetchall()
                names = {value.casefold() for value in entities}
                for neighbor in neighbors:
                    if neighbor["token"] in seen:
                        continue
                    linked = {edge[name].casefold()
                              for edge in json.loads(neighbor["insight_payload"]).get("relations", [])
                              for name in ("subject", "object")}
                    if not names.intersection(linked):
                        continue
                    seen.add(neighbor["token"])
                    selected.append(dict(neighbor))
                    if len(selected) >= limit:
                        break
        for row in selected:
            payload = json.loads(row.pop("insight_payload"))
            if redact_sensitive_text(row["original"]) != row["original"]:
                continue
            best = None
            for part, value in payload.get("parts", {}).items():
                score = sum(term.casefold() in value.get("search_text", "").casefold()
                            for term in terms)
                if score and (best is None or score > best[0]):
                    start, end = map(int, part.split(":"))
                    if 0 <= start < end <= len(row["original"]):
                        best = (score, start, end)
            if best:
                row["match_start"], row["match_end"] = best[1:]
        return selected
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return []
