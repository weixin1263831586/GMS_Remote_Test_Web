"""Persistent, scope-bound LLM-derived retrieval hints for authorized passages."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta

from foundation.observability.timestamps import utc_iso, utc_now
from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.storage.database import connect_readonly
from foundation.storage.sqlite_store import SqliteStore

from .conflicts import SCAN_LAYOUT, scan_conflicts
from .intelligence import understand_passages
from .passages import split_document
from .service import RetrievalHit


_SCHEMA = """
CREATE TABLE IF NOT EXISTS insights(
 token TEXT PRIMARY KEY, reference TEXT NOT NULL, revision TEXT NOT NULL,
 model_key TEXT NOT NULL, status TEXT NOT NULL, attempted_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflict_snapshot(
 slot INTEGER PRIMARY KEY CHECK(slot=1), fingerprint TEXT NOT NULL, payload TEXT NOT NULL
);
"""


def passage_token(hit):
    return hashlib.sha256(json.dumps([hit.source, hit.reference, hit.revision, hit.text],
                                     ensure_ascii=False).encode()).hexdigest()


def grounded_entities(payload, text):
    """Accept only entity names in a verbatim quote of the supplied excerpt."""
    values = []
    for edge in payload.get("relations", []):
        quote = edge.get("quote")
        if not isinstance(quote, str) or not quote or quote not in text:
            continue
        for key in ("subject", "object"):
            name = edge.get(key)
            if (isinstance(name, str) and 3 <= len(name) <= 80
                    and name.casefold() in quote.casefold()):
                values.append(name)
    return list(dict.fromkeys(values))[:8]


def _input_key(hit):
    """Revision-independent key scoped to the source, reference and exact input."""
    return hashlib.sha256(json.dumps(
        [hit.source, hit.reference, hit.text, hit.metadata],
        ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _children(hit):
    if len(hit.text) <= 2400:
        return [(0, len(hit.text))]
    return [(part.start, part.end) for part in split_document(hit.text)]


class _InsightDbStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"insights", "conflict_snapshot"})
    _FILE_MODE = 0o600
    _TIMEOUT = 5.0

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(_SCHEMA)


class PassageInsightIndex:
    """Each instance is bound by its caller to one authorization scope."""

    def __init__(self, path, model_key):
        self.path = path
        self.model_key = model_key
        self._store: _InsightDbStore | None = None

    def _write_store(self) -> _InsightDbStore:
        if self._store is None:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._store = _InsightDbStore(self.path)
        return self._store

    @contextmanager
    def _db(self, *, write=False):
        if write:
            conn = self._write_store()._connect()
            with closing(conn), conn:
                yield conn
        else:
            with connect_readonly(self.path, timeout=5) as conn:
                yield conn

    def _states(self):
        if not self.path.is_file() or not self.model_key:
            return {}
        try:
            with self._db() as db:
                return {row["token"]: dict(row) for row in db.execute(
                    "SELECT * FROM insights WHERE model_key=?", (self.model_key,))}
        except sqlite3.Error:
            return {}

    def status(self, manifest, *, complete):
        states = self._states()
        processed = sum(states.get(token, {}).get("status") in {"ready", "no_supported_fact"}
                        for token in manifest)
        enriched = sum(states.get(token, {}).get("status") == "ready" for token in manifest)
        errors = sum(states.get(token, {}).get("status") == "error" for token in manifest)
        done = processed == len(manifest)
        return {"status": "disabled" if not self.model_key else "ready" if done and complete
                else "bounded" if done else "partial" if processed else "empty",
                "processed": processed, "total": len(manifest), "enriched": enriched, "errors": errors,
                "coverage_complete": done and complete, "corpus_bounded": not complete}

    def sync(self, manifest, current, model, *, complete, batch_size=4):
        if not self.model_key:
            return self.status(manifest, complete=complete)
        lock = try_acquire_sync_lock(self.path.with_suffix(".lock"))
        if lock is None:
            return {"status": "busy", "coverage_complete": False}
        try:
            states = self._states()
            now = utc_now()
            retry = utc_iso(now - timedelta(minutes=10), timespec='auto', zulu=False)
            stamp = utc_iso(now, timespec='auto', zulu=False)
            reusable = {}
            for row in states.values():
                if row["status"] not in {"ready", "no_supported_fact"}:
                    continue
                try:
                    payload = json.loads(row["payload"])
                    if payload.get("input_key"):
                        reusable[payload["input_key"]] = row
                except (ValueError, TypeError, AttributeError):
                    continue
            work = {}
            requests = []
            budget = max(1, min(batch_size, 4))
            for token, hit in manifest.items():
                state = states.get(token, {})
                if state.get("status") in {"ready", "no_supported_fact"}:
                    continue
                if state.get("status") == "error" and state["attempted_at"] >= retry:
                    continue
                if not current(hit):
                    continue
                input_key = _input_key(hit)
                cached = reusable.get(input_key)
                if cached:
                    work[token] = (hit, cached["status"], json.loads(cached["payload"]), {})
                    continue
                try:
                    payload = json.loads(state.get("payload", "{}"))
                except (ValueError, TypeError):
                    payload = {}
                parts = payload.get("parts", {}) if payload.get("input_key") == input_key else {}
                spans = _children(hit)
                selected = {}
                for start, end in spans:
                    part = f"{start}:{end}"
                    if part in parts:
                        continue
                    identity = token if len(spans) == 1 else f"{token}:{part}"
                    requests.append({"id": identity, "text": hit.text[start:end],
                                     "context": str(hit.metadata.get("title") or "")})
                    selected[identity] = part
                    if len(requests) >= budget:
                        break
                work[token] = (hit, "", {"input_key": input_key, "parts": parts,
                                         "spans": [f"{start}:{end}" for start, end in spans]}, selected)
                if len(requests) >= budget:
                    break
            try:
                result = understand_passages(requests, model) if requests else {}
            except Exception:
                result = {}
            if work or self.path.is_file():
                with self._db(write=True) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM insights WHERE model_key<>?", (self.model_key,))
                    # Keep same-model prior revisions until all current passages have
                    # had a chance to reuse them. Search always resolves live tokens.
                    for token, (hit, cached_state, payload, selected) in work.items():
                        if not current(hit):
                            continue
                        state = cached_state
                        if not state:
                            parts = payload["parts"]
                            failed = False
                            for identity, part in selected.items():
                                value = result.get(identity)
                                if value is None:
                                    failed = True
                                    continue
                                offset = int(part.split(":", 1)[0])
                                for item in [*value.get("facts", []), *value.get("relations", [])]:
                                    if "start" in item:
                                        item["start"] += offset
                                        item["end"] += offset
                                parts[part] = value
                            spans = payload["spans"]
                            payload.update(
                                facts=[fact for part in spans for fact in parts.get(part, {}).get("facts", [])],
                                relations=[edge for part in spans for edge in parts.get(part, {}).get("relations", [])],
                                terms=list(dict.fromkeys(term for part in spans
                                           for term in parts.get(part, {}).get("terms", []))),
                                search_text=" ".join(parts.get(part, {}).get("search_text", "") for part in spans))
                            state = ("error" if failed else "partial" if len(parts) != len(spans)
                                     else "ready" if payload["facts"] or payload["relations"]
                                     else "no_supported_fact")
                        db.execute("INSERT OR REPLACE INTO insights VALUES(?,?,?,?,?,?,?)",
                                   (token, hit.reference, hit.revision, self.model_key, state, stamp,
                                    json.dumps(payload, ensure_ascii=False)))
                    if complete:
                        # Retain old ready inputs only while a matching current
                        # input is pending. Revoked/deleted inputs are discarded.
                        needed = {_input_key(hit) for token, hit in manifest.items()
                                  if current(hit) and token not in work and token not in states}
                        for token in states.keys() - manifest.keys():
                            try:
                                old_key = json.loads(states[token]["payload"]).get("input_key")
                            except (ValueError, TypeError, AttributeError):
                                old_key = None
                            if old_key not in needed:
                                db.execute("DELETE FROM insights WHERE token=?", (token,))
            status = self.status(manifest, complete=complete)
            # Offline scan reuses the exact scope and revision checks of indexing.
            status["conflict_scan"] = self.conflicts(manifest, current, complete=complete, persist=True)
            return {"batch_processed": len(work), **status}
        finally:
            release_sync_lock(lock)

    def conflicts(self, manifest, current, *, complete, persist=False):
        """Scan ready insights against live original passages, within this scope."""
        states = self._states()
        rows = []
        all_current = bool(self.model_key)
        for token, hit in manifest.items():
            if not current(hit) or passage_token(hit) != token:
                all_current = False
                continue
            state = states.get(token, {})
            if state.get("status") not in {"ready", "no_supported_fact"}:
                all_current = False
                continue
            if state["status"] == "ready":
                try:
                    rows.append((hit, json.loads(state["payload"])))
                except (ValueError, TypeError):
                    all_current = False
        input_complete = complete and all_current
        fingerprint = hashlib.sha256(json.dumps(
            [SCAN_LAYOUT, self.model_key, input_complete, sorted(
                (passage_token(hit), _input_key(hit), payload) for hit, payload in rows
            )], ensure_ascii=False, sort_keys=True, default=str,
        ).encode()).hexdigest()
        result = None
        if self.path.is_file():
            try:
                with self._db() as db:
                    cached = db.execute(
                        "SELECT payload FROM conflict_snapshot WHERE slot=1 AND fingerprint=?",
                        (fingerprint,),
                    ).fetchone()
                if cached:
                    result = json.loads(cached["payload"])
            except (sqlite3.Error, ValueError, TypeError):
                pass
        reused = isinstance(result, dict)
        if not reused:
            result = scan_conflicts(rows, complete=input_complete)
        # Never disclose a candidate after a mid-scan authorization change.
        if any(not current(hit) for hit, _ in rows):
            if persist and self.path.is_file():
                with self._db(write=True) as db:
                    db.execute("DELETE FROM conflict_snapshot")
            return scan_conflicts([], complete=False)
        if persist and self.path.is_file() and not reused:
            with self._db(write=True) as db:
                db.execute("INSERT OR REPLACE INTO conflict_snapshot VALUES(1,?,?)",
                           (fingerprint, json.dumps(result, ensure_ascii=False)))
        return {**result, "snapshot_reused": reused}

    def entities(self, hit):
        """Expose only exact entities grounded in the current supplied excerpt."""
        row = self._states().get(passage_token(hit))
        if not row or row["status"] != "ready":
            return []
        try:
            payload = json.loads(row["payload"])
            return grounded_entities(payload, hit.text)
        except (ValueError, TypeError, KeyError, AttributeError):
            return []

    def search(self, terms, resolve, *, limit=8):
        """Return current raw hits, never generated statements as evidence."""
        terms = [term.casefold() for term in terms if term][:20]
        if not terms:
            return []
        limit = max(1, min(int(limit), 100))
        ranked = []
        graph = {}
        for token, row in self._states().items():
            if row["status"] != "ready":
                continue
            try:
                payload = json.loads(row["payload"])
                text = payload["search_text"].casefold()
                entities = {edge[key].casefold() for edge in payload.get("relations", [])
                            for key in ("subject", "object")}
            except (ValueError, KeyError, AttributeError, TypeError):
                continue
            score = sum(term in text for term in terms)
            graph[token] = (row, entities)
            if score:
                ranked.append((-score, token))
        hits = []
        seeds = set()
        seen = set()

        def resolve_current(token):
            row, _ = graph[token]
            hit = resolve(row["reference"], row["revision"])
            return hit if isinstance(hit, RetrievalHit) and passage_token(hit) == token else None

        for _, token in sorted(ranked)[:max(limit * 4, 12)]:
            hit = resolve_current(token)
            if hit is None:
                continue
            hits.append(hit)
            seen.add(token)
            seeds.update(graph[token][1])
            if len(hits) >= limit:
                return hits

        # One-hop shared-entity recall, only from current authorized seed passages.
        # Generated edges rank candidates; only the original passage is returned.
        neighbors = [(-len(entities & seeds), token)
                     for token, (_, entities) in graph.items()
                     if token not in seen and entities & seeds]
        for _, token in sorted(neighbors)[:min(12, max(limit * 4, 4))]:
            hit = resolve_current(token)
            if hit is not None:
                hits.append(hit)
                if len(hits) >= limit:
                    break
        return hits
