"""Owner-scoped adapter for bounded, section-aware knowledge evidence."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from foundation.retrieval import (
    StructuralSpan,
    is_sts_command_lookup,
    labelled_command_spans,
    passage_match,
    sts_plan_commands,
)

from .pdf_evidence import load_pdf_evidence, pdf_locations
from .personal_semantic import (
    _chunk_token,
    _redacted_body,
    _revision,
    retrieve_personal_contexts,
)
from .policy_imports import policy_import_filter
from .storage import search_terms
from .structure_index import current_structure


_DOWNLOAD_QUESTION = re.compile(r"(.+?)下载\s*(?:地址|链接|入口)[？?。]?$")
_DOWNLOAD_LINE = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?P<label>[^\n：:]{1,120}?)下载\s*(?:地址|链接|入口)[：:]"
    r"[ \t]*(?:<(?P<angle>https?://[^<>\s]+)>|(?P<bare>https?://[^<>\s]+))[ \t]*(?=\r?$)",
    re.IGNORECASE | re.MULTILINE,
)
_TOPIC_TERMS = re.compile(r"[a-z0-9][a-z0-9_.+-]*|[\u3400-\u9fff]")


def _labelled_download(question, anchor, hits):
    """Resolve a unique explicit download label among the retrieved passages."""
    query = _DOWNLOAD_QUESTION.fullmatch(question)
    if not query:
        return None
    terms = _TOPIC_TERMS.findall(query[1].casefold())
    if not terms:
        return None
    urls = set()
    span = None
    for hit in [anchor, *hits]:
        for match in _DOWNLOAD_LINE.finditer(hit["snippet"]):
            label = iter(_TOPIC_TERMS.findall(match["label"].casefold()))
            if not all(term in label for term in terms):
                continue
            url = match["angle"] or match["bare"]
            try:
                parsed = urlsplit(url)
                if not parsed.hostname or parsed.username is not None or "***REDACTED***" in url:
                    continue
            except ValueError:
                continue
            if len(match[0]) > 2000:
                continue
            urls.add(url)
            if span is None and (hit["doc_id"], hit["source_revision"]) == (
                anchor["doc_id"], anchor["source_revision"],
            ):
                offset = hit["start_char"]
                span = StructuralSpan(offset + match.start(), offset + match.end(), hit["heading_path"], "link")
    return span if len(urls) == 1 else None


def retrieve_personal_bundle(store, owner, question, *, mode, space_id="", exclude_document):
    """Find a strong topic anchor, then collect distinct current document sections.

    Offsets refer to the redacted revision. Samples never establish corpus coverage.
    """
    if mode not in {"lookup", "overview"}:
        raise ValueError("Invalid knowledge bundle mode")
    question = str(question or "").strip()[:300]
    topic = re.sub(
        r"(?:问题(?:怎么|如何)解决|(?:怎么|如何)解决|处理流程|操作步骤|使用方法|查询|机制|原理|介绍|说明|是什么)[？?。]?$",
        "", question,
    ).strip()
    query = topic if len(topic) >= 2 else question
    # Normalize informational modifiers and common domain synonyms, not
    # document names or answer strings. Preserve the original user question.
    query = re.sub(r"(?:命令|方法|怎么做|如何操作)[？?。]?$", "", query).strip() or query
    words = re.findall(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_-]{1,15}(?![A-Za-z0-9_])", query)
    variants = list(dict.fromkeys([query, query.replace("设备", "机器"),
                                  query.replace("机器", "设备"), *(words if len(words) >= 2 else [])]))
    hits, status = retrieve_personal_contexts(
        store, owner, query, space_id=space_id, limit=24 if mode == "overview" else 12,
        exclude_document=exclude_document, prefer_lexical=mode == "lookup",
        per_document=8 if mode == "overview" else 4,
    )
    for variant in variants[1:]:
        extra, _ = retrieve_personal_contexts(
            store, owner, variant, space_id=space_id, limit=8,
            exclude_document=exclude_document, prefer_lexical=True, per_document=6,
        )
        hits.extend(extra)
    hits = list({hit["reference"]: hit for hit in hits}.values())
    sts_sources = {}
    if mode == "lookup" and is_sts_command_lookup(question):
        for hit in hits:
            if sts_plan_commands(hit["snippet"]):
                sts_sources.setdefault(hit["doc_id"], hit)
    terms = search_terms(query)
    # Reuse the existing offline understanding index for aliases and related
    # passages. No second model is invoked at query time.
    hints = []
    try:
        from .intelligent import personal_insight_index, personal_source

        index = personal_insight_index(store, owner)
        if index.model_key:
            source = personal_source(store, owner, space_id=space_id)
            for hit in index.search(terms, source.resolve, limit=6):
                doc = store.get_doc(owner, hit.metadata.get("doc_id", ""))
                start = hit.metadata.get("start")
                if (not doc or exclude_document(doc) or policy_import_filter(owner)(doc)
                        or (space_id and doc["space_id"] != space_id)
                        or _revision(doc) != hit.revision or type(start) is not int
                        or not source.current(hit)):
                    continue
                body = _redacted_body(doc)
                structure = current_structure(store, owner, doc, hit.revision, body)
                for span in structure:
                    if span.kind != "passage" or not (span.start <= start < span.end):
                        continue
                    hints.append({
                        "doc_id": doc["doc_id"], "title": hit.metadata.get("title", ""),
                        "space_id": doc["space_id"], "heading_path": span.heading,
                        "snippet": body[span.start:span.end],
                        "reference": _chunk_token(doc["doc_id"], hit.revision, span.start, span.end),
                        "source_revision": hit.revision, "start_char": span.start, "end_char": span.end,
                        "offset_basis": "redacted_document", "retrieval_channels": ["understanding"],
                    })
                    break
        status = {**status, "understanding_candidates": len(hints)}
    except Exception as exc:
        status = {**status, "understanding_status": "error", "understanding_detail": type(exc).__name__}
    def anchor_score(hit):
        # A full meaningful topic in a heading or body beats incidental
        # overlapping Chinese bigrams. Technical acronyms must match as words.
        snippet = hit.get("snippet", "")
        heading = hit.get("heading_path", "")
        exact = any(passage_match(snippet, heading, variant, search_terms(variant))[2]
                    or passage_match(heading, "", variant, search_terms(variant))[2]
                    for variant in variants if len(words) < 2 or variant not in words)
        acronyms = re.findall(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_-]{1,15}(?![A-Za-z0-9_])", query)
        acronym_hits = sum(passage_match(snippet + "\n" + heading, "", word, [word])[2]
                           for word in acronyms)
        if exact:
            return 3
        if len(acronyms) >= 2 and acronym_hits:
            return 2 if acronym_hits == len(acronyms) else 1
        return 1 if len(set(hit.get("matched_terms") or []) & set(terms)) >= 3 else 0

    anchored = sorted((hit for hit in hits if anchor_score(hit)), key=anchor_score, reverse=True)
    if len(re.findall(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_-]{1,15}(?![A-Za-z0-9_])", query)) >= 2:
        # For combined terms, require all terms across the same document.
        words = re.findall(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_-]{1,15}(?![A-Za-z0-9_])", query)
        grouped = {}
        for hit in anchored:
            grouped.setdefault(hit["doc_id"], []).append(hit)
        qualified = {doc_id for doc_id, rows in grouped.items() if all(
            any(passage_match(row.get("snippet", "") + "\n" + row.get("heading_path", ""),
                              "", word, [word])[2] for row in rows) for word in words
        )}
        anchored = [hit for hit in anchored if hit["doc_id"] in qualified]
    anchor = anchored[0] if anchored else None
    if mode == "overview" and anchored:
        # Rank documents by topic breadth, not only the first equal-scoring
        # chunk in an updated-at ordered document list.
        groups = {}
        for hit in anchored:
            groups.setdefault(hit["doc_id"], []).append(hit)
        def document_rank(rows):
            _, _, title_exact = passage_match(rows[0]["title"], "", query, terms)
            distinct = len({row.get("heading_path") for row in rows})
            return (title_exact, distinct, sum(bool(row.get("exact_match")) for row in rows))
        anchor = max(groups.values(), key=document_rank)[0]
    if not anchor and hints and len(words) < 2:
        anchor = hints[0]
    if not anchor and sts_sources:
        anchor = next(iter(sts_sources.values()))
    if not anchor:
        return {"items": [], "count": 0, "topic_matched": False, "retrieval": status}
    doc = store.get_doc(owner, anchor["doc_id"])
    if (not doc or exclude_document(doc) or policy_import_filter(owner)(doc)
            or (space_id and doc["space_id"] != space_id)
            or _revision(doc) != anchor["source_revision"]):
        return {"items": [], "count": 0, "topic_matched": False, "retrieval": status}
    body = _redacted_body(doc)
    revision = _revision(doc)
    structure = current_structure(store, owner, doc, revision, body)
    passages = [span for span in structure if span.kind == "passage"]
    selected = [anchor]
    seen = {(anchor["start_char"], anchor["end_char"])}

    def add(passage):
        key = (passage.start, passage.end)
        if key in seen or len(selected) >= (18 if mode == "overview" else 12):
            return
        if mode == "lookup" and any(
            row.get("block_kind") == "labelled_command"
            and passage.start < row["end_char"] and passage.end > row["start_char"]
            for row in selected
        ):
            return
        seen.add(key)
        selected.append({
            "doc_id": doc["doc_id"], "title": anchor["title"], "space_id": doc["space_id"],
            "heading_path": passage.heading, "snippet": body[passage.start:passage.end],
            "reference": _chunk_token(doc["doc_id"], revision, passage.start, passage.end),
            "source_revision": revision, "start_char": passage.start, "end_char": passage.end,
            "offset_basis": "redacted_document",
            "block_kind": getattr(passage, "kind", "passage"),
        })

    direct_reference = ""
    if mode == "lookup":
        # Exact labelled read-only command lookups can return the literal
        # original without a model call. Do not infer missing commands.
        label = re.escape(question.rstrip("？?。"))
        direct = list(re.finditer(
            r"(?m)^[ \t]*(?:[-*+][ \t]+)?" + label
            + r"[ \t]*[：:][ \t]*\x60(?:adb shell )?getprop(?:[ \t][^\x60\r\n]+)?\x60[。.]?[ \t]*$",
            body,
        ))
        if len(direct) == 1 and not any(
            hit["doc_id"] != doc["doc_id"] and hit.get("exact_match") for hit in hits
        ):
            match = direct[0]
            heading = next((p.heading for p in passages if p.start <= match.start() < p.end),
                           anchor.get("heading_path") or "")
            add(StructuralSpan(match.start(), match.end(), heading, "command"))
            direct_reference = _chunk_token(doc["doc_id"], revision, match.start(), match.end())
        elif link := _labelled_download(question, anchor, hits):
            add(link)
            direct_reference = _chunk_token(doc["doc_id"], revision, link.start, link.end)
        # Headerless command notebooks often contain multiple unrelated topics
        # inside a single fence. Prefer the exact labelled note over the broad
        # overlapping retrieval windows; it retains original offsets and lines.
        if not direct_reference and question.rstrip("？?。").endswith("命令"):
            focused = labelled_command_spans(body, question)
            if len(focused) == 1:
                span = focused[0]
                heading = next((p.heading for p in passages if p.start <= span.start < p.end), "")
                span = StructuralSpan(span.start, span.end, heading, span.kind)
                add(span)
                ref = _chunk_token(doc["doc_id"], revision, span.start, span.end)
                focus_row = next((row for row in selected if row["reference"] == ref), None)
                if focus_row:
                    selected.remove(focus_row)
                    selected.insert(0, {**focus_row, "block_kind": "labelled_command"})
                    # Do not send larger copies of the exact same note first.
                    selected[:] = [row for row in selected if row["reference"] == ref or
                                   row["end_char"] <= span.start or row["start_char"] >= span.end]
                    # Literal source is useful even when model generation fails.
                    # Direct answers are reserved for an unambiguous current note.
                    conflicting = any(hit["doc_id"] != doc["doc_id"] and hit.get("exact_match") for hit in hits)
                    if not conflicting and "***REDACTED***" not in focus_row["snippet"]:
                        direct_reference = ref
        # Keep complete commands and tables with their headings if they fit
        # the reference reader's budget. Never return a truncated atomic block.
        atomic = [span for span in structure if span.kind in {"command", "table", "code"}
                  and span.end - span.start <= 2000
                  and span.heading == anchor.get("heading_path")
                  and span.start < anchor["end_char"] and span.end > anchor["start_char"]]
        for span in atomic:
            add(span)
    if mode == "overview":
        # Document-wide overview only when title or an explicit term anchors
        # the topic. Otherwise prefer the relevant heading branch.
        _, _, title_exact = passage_match(anchor["title"], "", query, terms)
        acronym = re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,15}", query)
        related = [p for p in passages if passage_match(
            body[p.start:p.end], p.heading, query, terms)[0] > 0]
        if title_exact or (acronym and len({p.heading for p in related}) >= 3):
            major = set()
            for passage in passages:
                components = passage.heading.split(" / ")
                if len(components) < 2:
                    continue
                section = components[1]
                if section in major or section.startswith(("附录", "参考资料")):
                    continue
                major.add(section)
                add(passage)
        else:
            # Related heading branches retain their child sections even when
            # subsequent passages do not repeat the query term.
            roots = {p.heading for p in related if p.heading and any(
                passage_match(p.heading, "", term, [term])[2]
                for term in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,15}", query)
            )}
            for passage in passages:
                if passage.heading == anchor.get("heading_path") or any(
                    passage.heading == root or passage.heading.startswith(root + " / ") for root in roots
                ):
                    add(passage)
    # Retain ranked original hits, including other relevant sections.
    for hit in hits:
        if hit["doc_id"] != doc["doc_id"]:
            continue
        for passage in passages:
            if (passage.start, passage.end) == (hit["start_char"], hit["end_char"]):
                add(passage)
                break
    if mode == "overview":
        selected.sort(key=lambda row: row["start_char"])
        # Cross-document hints retain their own current revision and source.
        seen_refs = {row["reference"] for row in selected}
        for hit in [*anchored, *hints]:
            if len(selected) >= 18:
                break
            if hit["doc_id"] == doc["doc_id"] or hit["reference"] in seen_refs:
                continue
            selected.append(hit)
            seen_refs.add(hit["reference"])
    elif sts_sources:
        # Keep source diversity ahead of overlapping windows from the primary document.
        command_hits = list(sts_sources.values())[:4]
        command_refs = {hit["reference"] for hit in command_hits}
        selected = [*command_hits, *(hit for hit in selected if hit["reference"] not in command_refs)][:12]
    artifact = load_pdf_evidence(store, owner, doc, body)
    for row in selected:
        if row["doc_id"] == doc["doc_id"] and row["source_revision"] == revision:
            locations = pdf_locations(artifact, body, row["start_char"], row["end_char"])
            if locations:
                row["pdf_locations"] = locations
    return {"items": selected, "count": len(selected), "topic_matched": True,
            "direct_reference": direct_reference,
            "retrieval": status, "coverage_complete": False,
            "scope": "bounded_document_evidence"}
