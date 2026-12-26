"""Owner-scoped semantic recall of ordinary personal documents."""

from __future__ import annotations

import hashlib
import json
from collections import Counter

from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.retrieval import (
    PASSAGE_LAYOUT,
    VectorIndex,
    fuse_rankings,
    local_embedding,
    local_reranker,
    passage_match,
    split_document,
)
from foundation.security.redaction import redact_sensitive_text

from .pdf_evidence import load_pdf_evidence, pdf_locations
from .policy_imports import policy_import_filter
from .storage import search_terms


MAX_DOCS = 500
MAX_CHUNKS = 12000
MAX_DOC_CHARS = 240000


def _body(doc):
    return str(doc.get("raw_content") or doc.get("content_md") or doc.get("summary") or "")


def _redacted_body(doc):
    return redact_sensitive_text(_body(doc))


def _revision(doc):
    fields = ["redacted-v2", doc.get("title"), doc.get("space_id"), _body(doc)]
    if doc.get("original_sha256"):
        fields.append(doc["original_sha256"])
    if doc.get('attachment_revision'):
        fields.append(['attachments', doc['attachment_revision']])
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _chunk_token(doc_id, revision, start, end):
    return f"{doc_id}:{revision}:{start}:{end}:{PASSAGE_LAYOUT}"


def _embedding_input(title, heading, text):
    return "\n".join((title, heading, text))


class PersonalSemantic:
    """The authenticated owner is supplied by the existing personal knowledge boundary."""

    def __init__(self, store, owner, *, embedder=None):
        if not owner:
            raise ValueError("Personal index requires an owner")
        self.store = store
        self.owner = owner
        self.embedder = embedder if embedder is not None else local_embedding("personal_knowledge")
        self.namespace = hashlib.sha256((str(store.db_path.resolve()) + "\0" + owner).encode()).hexdigest()
        self.index = VectorIndex(store.db_path.with_name(store.db_path.stem + ".personal-vectors.sqlite3"))

    def _manifest(self, exclude, *, space_id="", build_structure=False):
        docs = self.store.list_docs(self.owner, space_id=space_id, limit=MAX_DOCS + 1)
        complete = len(docs) <= MAX_DOCS
        manifest = {}
        for doc in docs[:MAX_DOCS]:
            if exclude(doc):
                continue
            full = _redacted_body(doc)
            if len(_body(doc)) > MAX_DOC_CHARS or len(full) > MAX_DOC_CHARS:
                complete = False
            revision = _revision(doc)
            from .structure_index import current_structure

            structure = current_structure(self.store, self.owner, doc, revision, full, persist=build_structure)
            title = redact_sensitive_text(str(doc.get("title") or ""))
            occurrences = Counter()
            for passage in (span for span in structure if span.kind == "passage"):
                if len(manifest) >= MAX_CHUNKS:
                    return manifest, False
                text = _embedding_input(title, passage.heading, full[passage.start:passage.end])
                fingerprint = hashlib.sha256(text.encode()).hexdigest()
                occurrences[fingerprint] += 1
                token = f"{doc['doc_id']}:{PASSAGE_LAYOUT}:{fingerprint}:{occurrences[fingerprint]}"
                manifest[token] = (doc["doc_id"], revision, passage.start, passage.end, passage.heading)
        return manifest, complete

    def _status(self, manifest, complete):
        return {**self.index.coverage(self.namespace, self.embedder.identity, manifest,
                                      corpus_complete=complete),
                "corpus_bounded": not complete, "scope": "owner_ordinary_documents"}

    def status(self):
        if self.embedder is None:
            return {"status": "disabled", "indexed": 0, "total": 0, "coverage_complete": False}
        return self._status(*self._manifest(policy_import_filter(self.owner)))

    def sync(self, *, batch_size=128):
        if self.embedder is None:
            raise ValueError("Personal embedding is not enabled")
        descriptor = try_acquire_sync_lock(self.index.path.with_suffix("." + self.namespace + ".lock"))
        if descriptor is None:
            return {"status": "busy", "coverage_complete": False}
        try:
            exclude = policy_import_filter(self.owner)
            manifest, _ = self._manifest(exclude, build_structure=True)
            documents = {}
            cache = {}
            for token in self.index.pending_tokens(self.namespace, self.embedder.identity, manifest):
                doc_id, revision, start, end, heading = manifest[token]
                if doc_id not in cache:
                    doc = self.store.get_doc(self.owner, doc_id)
                    cache[doc_id] = None if not doc or exclude(doc) else (
                        _revision(doc), redact_sensitive_text(str(doc.get("title") or "")), _redacted_body(doc)
                    )
                current = cache[doc_id]
                if current is not None and current[0] == revision:
                    _, title, body = current
                    documents[token] = _embedding_input(title, heading, body[start:end])
                if len(documents) >= max(1, min(batch_size, 128)):
                    break
            self.index.upsert(self.namespace, self.embedder.identity, documents, self.embedder)
            current, complete = self._manifest(policy_import_filter(self.owner))
            self.index.prune(self.namespace, self.embedder.identity, current)
            return self._status(current, complete)
        finally:
            release_sync_lock(descriptor)

    def search(self, query, *, space_id="", limit=12):
        if self.embedder is None:
            return [], self.status()
        exclude = policy_import_filter(self.owner)
        manifest, complete = self._manifest(exclude, space_id=space_id)
        status = self._status(manifest, complete)
        if not status["indexed"]:
            return [], status
        ranked = self.index.search(self.namespace, self.embedder.identity, manifest,
                                   self.embedder.encode([redact_sensitive_text(query)])[0],
                                   limit=min(limit * 4, 100))
        results = []
        per_doc = {}
        cache = {}
        # Reload the current owner document and its policy classification after recall.
        exclude = policy_import_filter(self.owner)
        for token, score in ranked:
            doc_id, revision, start, end, heading = manifest[token]
            if score <= 0 or per_doc.get(doc_id, 0) >= 3:
                continue
            if doc_id not in cache:
                cache[doc_id] = self.store.get_doc(self.owner, doc_id)
            doc = cache[doc_id]
            if not doc or exclude(doc) or _revision(doc) != revision or (space_id and doc["space_id"] != space_id):
                continue
            per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
            snippet = _redacted_body(doc)[start:end]
            _, matched, exact = passage_match(snippet, heading, query, search_terms(query))
            results.append({"doc_id": doc_id, "title": doc["title"], "space_id": doc["space_id"],
                            "snippet": snippet, "heading_path": heading,
                            "matched_terms": matched, "exact_match": exact,
                            "tags": doc.get("tags") or [], "updated_at": doc.get("updated_at") or "",
                            "source_revision": revision, "reference": _chunk_token(doc_id, revision, start, end),
                            "start_char": start, "end_char": start + len(snippet),
                            "offset_basis": "redacted_document",
                            "retrieval_channels": ["semantic"]})
            if len(results) >= limit:
                break
        return results, status


def retrieve_personal_contexts(store, owner, query, *, space_id="", limit=8, exclude_document,
                               prefer_lexical=False, per_document=3):
    limit = max(1, min(int(limit), 50))
    budget = min(limit * 3, 50)
    per_document = max(1, min(int(per_document), 12))
    lexical = store.retrieve_contexts(owner, query, space_id=space_id, limit=budget,
                                      exclude_document=exclude_document, per_document=per_document)
    try:
        if prefer_lexical and any(hit.get("exact_match") and hit.get("matched_terms") for hit in lexical):
            dense, status = [], {"status": "not_required", "coverage_complete": False}
        else:
            dense, status = PersonalSemantic(store, owner).search(query, space_id=space_id, limit=budget)
    except Exception as exc:
        dense = []
        status = {"status": "error", "coverage_complete": False, "detail": type(exc).__name__}
    status = {**status, "lexical_scope": "bounded_document_candidates"}
    # Recheck owner, policy, revision and exact text before ranking or reranking.
    exclude = policy_import_filter(owner)
    cache = {}
    pool = {}
    rankings = []
    exact_keys = set()
    for channel, hits in (("lexical", lexical), ("semantic", dense)):
        ranking = []
        for hit in hits:
            doc_id = hit["doc_id"]
            if doc_id not in cache:
                cache[doc_id] = store.get_doc(owner, doc_id)
            doc = cache[doc_id]
            if (not doc or exclude(doc) or exclude_document(doc)
                    or (space_id and doc["space_id"] != space_id)):
                continue
            revision = _revision(doc)
            if hit.get("source_revision") and hit["source_revision"] != revision:
                continue
            body = _redacted_body(doc)
            start, end = hit["start_char"], hit["end_char"]
            if not 0 <= start < end <= len(body) or body[start:end] != hit["snippet"]:
                continue
            key = _chunk_token(doc_id, revision, start, end)
            ranking.append(key)
            if hit.get("exact_match"):
                exact_keys.add(key)
            if key not in pool:
                pool[key] = {**hit, "source_revision": revision, "reference": key,
                             "retrieval_channels": []}
            if channel not in pool[key]["retrieval_channels"]:
                pool[key]["retrieval_channels"].append(channel)
        rankings.append(ranking)
    ordered = fuse_rankings(rankings, limit=budget, exact_keys=exact_keys)
    status["reranker"] = "disabled"
    if ordered and status.get("status") != "not_required":
        try:
            reranker = local_reranker("personal_knowledge")
            if reranker is not None:
                documents = {key: redact_sensitive_text(str(pool[key]["title"])) + "\n"
                             + pool[key].get("heading_path", "") + "\n" + pool[key]["snippet"]
                             for key in ordered}
                reranked = reranker.rank(redact_sensitive_text(query), documents, limit=budget)
                if len(reranked) != len(ordered) or set(reranked) != set(ordered):
                    raise ValueError("Incomplete reranker result")
                ordered = reranked
                status["reranker"] = "ready"
        except Exception as exc:
            status["reranker"] = "error"
            status["reranker_detail"] = type(exc).__name__
    result = []
    per_doc = {}
    pdf_cache = {}
    fresh_exclude = policy_import_filter(owner)
    for key in ordered:
        hit = pool[key]
        doc_id = hit["doc_id"]
        if per_doc.get(doc_id, 0) >= per_document:
            continue
        # A second fresh check closes the index/reranker latency window.
        doc = store.get_doc(owner, doc_id)
        if (not doc or fresh_exclude(doc) or exclude_document(doc)
                or _revision(doc) != hit["source_revision"]
                or (space_id and doc["space_id"] != space_id)):
            continue
        if _redacted_body(doc)[hit["start_char"]:hit["end_char"]] != hit["snippet"]:
            continue
        if doc_id not in pdf_cache:
            pdf_cache[doc_id] = load_pdf_evidence(store, owner, doc, _redacted_body(doc))
        locations = pdf_locations(pdf_cache[doc_id], _redacted_body(doc), hit["start_char"], hit["end_char"])
        result.append({**hit, "pdf_locations": locations} if locations else hit)
        per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
        if len(result) >= limit:
            break
    return result, status


def read_personal_reference(store, owner, query, *, space_id="", exclude_document):
    """Resolve revision-bound document navigation without embedding or model calls."""
    mode, _, locator = query.partition(":")
    reference, _, offset_text = locator.partition("|")
    try:
        doc_id, revision, first, last, layout = reference.rsplit(":", 4)
        start, end = int(first), int(last)
        offset = int(offset_text or "0")
        if (mode not in {"read", "outline"} or layout != PASSAGE_LAYOUT
                or offset < 0 or (mode == "read" and offset_text)):
            raise ValueError
    except (ValueError, TypeError):
        return {"items": [], "count": 0, "status": "invalid_reference"}
    doc = store.get_doc(owner, doc_id)
    if (not doc or exclude_document(doc) or policy_import_filter(owner)(doc)
            or (space_id and doc["space_id"] != space_id)):
        return {"items": [], "count": 0, "status": "not_found"}
    if _revision(doc) != revision:
        return {"items": [], "count": 0, "status": "stale"}
    body = _redacted_body(doc)
    if not 0 <= start < end <= len(body) or end - start > 2000:
        return {"items": [], "count": 0, "status": "invalid_reference"}

    artifact = load_pdf_evidence(store, owner, doc, body)

    def row(first, last, heading, *, include_text):
        token = _chunk_token(doc_id, revision, first, last)
        result = {
            "doc_id": doc_id, "title": redact_sensitive_text(str(doc["title"])),
            "heading_path": heading, "reference": token, "source_revision": revision,
            "start_char": first, "end_char": last, "offset_basis": "redacted_document",
            "read_query": "read:" + token,
        }
        locations = pdf_locations(artifact, body, first, last)
        if locations:
            result["pdf_locations"] = locations
        if include_text:
            result["snippet"] = body[first:last]
        return result

    passages = split_document(body)
    if mode == "outline":
        sections = []
        for passage in passages:
            if not sections or sections[-1]["heading_path"] != passage.heading:
                sections.append(row(passage.start, passage.end, passage.heading, include_text=False))
        items = sections[offset:offset + 10]
        next_offset = offset + len(items)
        return {
            "items": items, "count": len(items), "status": "matched" if items else "no_match",
            "scope": "document_outline", "total_sections": len(sections),
            "next_outline_query": ("outline:" + reference + "|" + str(next_offset)
                                   if next_offset < len(sections) else ""),
        }

    heading = next((p.heading for p in passages if p.start <= start < p.end), "")
    # Include the entire matched range and continue from its exact end.
    # Limit the returned text so one model observation can retain its citation.
    stop = min(len(body), max(end, start + 1600), start + 2000)
    if stop < len(body):
        boundary = body.rfind("\n", end, stop)
        if boundary >= end:
            stop = boundary + 1
    item = row(start, stop, heading, include_text=True)
    if stop < len(body):
        next_end = min(len(body), stop + 1200)
        item["next_read_query"] = "read:" + _chunk_token(doc_id, revision, stop, next_end)
    return {"items": [item], "count": 1, "status": "matched", "scope": "document_passage"}
