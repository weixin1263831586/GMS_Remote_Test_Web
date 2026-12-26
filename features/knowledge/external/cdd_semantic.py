"""Local semantic recall of current, enabled web document revisions."""

from __future__ import annotations

import hashlib
from collections import Counter

from foundation.retrieval import (
    PASSAGE_LAYOUT,
    PASSAGE_SIZE,
    VectorIndex,
    local_embedding,
    semantic_coverage,
    split_document,
)


MAX_CORPUS = 30000
MAX_BATCH = 128


class WebSemantic:
    def __init__(self, provider, *, embedder=None, kind="cdd", public_only=False):
        self.provider = provider
        self.kind = kind
        self.public_only = public_only
        scope = "cdd" if kind == "cdd" else "web_documents"
        self.embedder = embedder if embedder is not None else local_embedding(scope)
        path = provider._path()
        self.index = VectorIndex(path.parent / "cdd_vectors.sqlite3")
        self.namespace = hashlib.sha256(str(path.resolve()).encode()).hexdigest()

    def _sources(self, source_id=None, version=None, *, fresh_only=False):
        return [row for row in self.provider.list_sources()
                if row["enabled"] and row["kind"] == self.kind and row["revision"]
                and (not self.public_only or row["url"].startswith("https://source.android.com/docs/"))
                and (not fresh_only or not row["error"])
                and (source_id is None or row["id"] == source_id)
                and (version is None or row["android_version"] in (None, version))]

    def _rows(self, source, tokens):
        if not tokens:
            return []
        placeholders = ",".join("?" for _ in tokens)
        with self.provider._db() as db:
            return [dict(row) for row in db.execute(
                """SELECT c.token,c.section,c.requirement_id,c.condition,c.original
                   FROM clauses c JOIN sources s ON c.source_id=s.id AND c.revision=s.revision
                   WHERE s.id=? AND s.enabled=1 AND s.kind=? AND s.revision=?
                   AND c.token IN (""" + placeholders + ") ORDER BY c.token",
                (source["id"], self.kind, source["revision"], *tokens)
            )]

    def _scope(self, source):
        return self.namespace + ":" + source["id"]

    def _manifest(self, source):
        with self.provider._db() as db:
            rows = db.execute("""SELECT c.token,c.section,c.requirement_id,c.condition,c.original
                FROM clauses c JOIN sources s
                ON c.source_id=s.id AND c.revision=s.revision
                WHERE s.id=? AND s.enabled=1 AND s.kind=? AND s.revision=?
                ORDER BY c.token LIMIT ?""", (source["id"], self.kind, source["revision"], MAX_CORPUS + 1)).fetchall()
        if len(rows) > MAX_CORPUS:
            raise ValueError("Web document corpus exceeds semantic index limit")
        tokens = {}
        occurrences = Counter()
        for row in rows:
            parent = row["token"]
            text = row["original"]
            spans = [(0, len(text))] if len(text) <= PASSAGE_SIZE else [
                (part.start, part.end) for part in split_document(text)]
            for start, end in spans:
                # Reuse an unchanged embedding input across source revisions.
                # The current manifest, not the cache key, owns citation identity.
                content = self._embedding_text(row, start, end)
                digest = hashlib.sha256((PASSAGE_LAYOUT + "\\0" + content).encode()).hexdigest()
                ordinal = occurrences[digest]
                occurrences[digest] += 1
                key = f"content:{digest}:{ordinal}"
                tokens[key] = (parent, start, end)
                if len(tokens) > MAX_CORPUS:
                    raise ValueError("Web passage corpus exceeds semantic index limit")
        return tokens

    @staticmethod
    def _embedding_text(row, start, end):
        return "\n".join([row["section"], row["requirement_id"],
                          row["condition"], row["original"][start:end]])

    def status(self, source_id=None):
        if self.embedder is None:
            return {"status": "disabled", "coverage_complete": False, "indexed": 0, "total": 0}
        total = indexed = 0
        for source in self._sources(source_id):
            tokens = self._manifest(source)
            total += len(tokens)
            indexed += len(self.index.indexed(self._scope(source), self.embedder.identity, tokens))
        return semantic_coverage(total, indexed)

    def sync(self, source_id, *, batch_size=MAX_BATCH):
        if self.embedder is None:
            raise ValueError("Local embedding model not configured")
        sources = self._sources(source_id)
        if len(sources) != 1:
            raise ValueError("Enabled web source required")
        source = sources[0]
        with self.index.sync_lock(self._scope(source)) as acquired:
            if not acquired:
                return {"status": "busy", "coverage_complete": False}
            current = self._sources(source_id)
            if not current:
                return {"status": "unavailable", "coverage_complete": False}
            return self._sync_current(current[0], batch_size=batch_size)

    def _sync_current(self, source, *, batch_size):
        source_id = source["id"]
        tokens = self._manifest(source)
        scope, model = self._scope(source), self.embedder.identity
        missing = self.index.pending_tokens(scope, model, tokens)[:max(1, min(batch_size, MAX_BATCH))]
        batch = {}
        parents = list(dict.fromkeys(tokens[token][0] for token in missing))
        rows = {row["token"]: row for row in self._rows(source, parents)}
        for token in missing:
            parent, start, end = tokens[token]
            row = rows.get(parent)
            if row is not None:
                batch[token] = self._embedding_text(row, start, end)
        self.index.upsert(scope, model, batch, self.embedder)
        # Never purge a newer revision's derived data after a concurrent source update.
        current = self._sources(source_id)
        if current and current[0]["revision"] == source["revision"]:
            self.index.prune(scope, model, tokens)
        return self.status(source_id)

    def search(self, query, *, version=None, limit=20, fresh_only=False):
        if self.embedder is None:
            return [], {"status": "disabled", "coverage_complete": False, "indexed": 0, "total": 0}
        sources = self._sources(version=version, fresh_only=fresh_only)
        manifest = [(source, self._manifest(source)) for source in sources]
        total = sum(len(tokens) for _, tokens in manifest)
        if total > MAX_CORPUS:
            raise ValueError("Combined web document corpus exceeds semantic search limit")
        indexed = sum(len(self.index.indexed(self._scope(source), self.embedder.identity, tokens))
                      for source, tokens in manifest)
        status = semantic_coverage(total, indexed)
        if not indexed:
            return [], status
        query_vector = self.embedder.encode([query])[0]
        candidates = []
        for source, tokens in manifest:
            candidates.extend((token, score, tokens[token]) for token, score in
                              self.index.search(self._scope(source), self.embedder.identity, tokens,
                                                query_vector, limit=min(100, max(limit * 4, limit))))
        ranked = []
        seen = set()
        for _token, score, (parent, start, end) in sorted(candidates, key=lambda row: (-row[1], row[0])):
            if parent in seen:
                continue
            seen.add(parent)
            ranked.append((parent, score, start, end))
            if len(ranked) >= limit:
                break
        hits = []
        # Recheck source enablement and current revision after vector search.
        with self.provider._db() as db:
            for token, score, start, end in ranked:
                row = db.execute("""SELECT c.*,s.name,s.android_version,s.license,s.kind,s.synced_at,s.error
                    FROM clauses c JOIN sources s ON c.source_id=s.id AND c.revision=s.revision
                    WHERE c.token=? AND s.enabled=1 AND s.kind=?
                    AND (? IS NULL OR s.android_version IS NULL OR s.android_version=?)
                    AND (?=0 OR s.error='')""",
                                 (token, self.kind, version, version, int(fresh_only))).fetchone()
                if row:
                    hits.append(({**dict(row), "match_start": start, "match_end": end}, score))
        current = [(source, self._manifest(source)) for source in self._sources(version=version, fresh_only=fresh_only)]
        if ([(source["id"], source["revision"], tokens) for source, tokens in current] !=
                [(source["id"], source["revision"], tokens) for source, tokens in manifest]):
            # A revision changed during recall. Retry against a fresh authorized manifest.
            return [], {**status, "status": "stale", "coverage_complete": False}
        if len(hits) != len(ranked):
            status = {**status, "status": "stale", "coverage_complete": False}
        return hits, status
