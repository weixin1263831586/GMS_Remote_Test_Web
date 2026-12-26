"""Revision-bound derived offsets stored in the existing knowledge database."""
from __future__ import annotations

import json
from contextlib import closing
from dataclasses import asdict

from foundation.retrieval import PASSAGE_LAYOUT, STRUCTURE_LAYOUT, StructuralSpan, document_structure, split_document


MAX_STRUCTURE_CHARS = 240000


def current_structure(store, owner, doc, revision, body, *, persist=True):
    """Only called after the provider checks owner and policy authorization.

    Persist coordinates, never a second copy of the document body. A changed
    revision or layout rebuilds just this document.
    """
    doc_id = doc["doc_id"]
    layout = STRUCTURE_LAYOUT + ':' + PASSAGE_LAYOUT
    with closing(store._connect()) as conn, conn:
        row = conn.execute(
            "SELECT spans FROM knowledge_structure WHERE user_id=? AND doc_id=? AND revision=? AND layout=?",
            (owner, doc_id, revision, layout),
        ).fetchone()
    if row:
        try:
            spans = [StructuralSpan(**item) for item in json.loads(row[0])]
            if all(0 <= item.start < item.end <= len(body) for item in spans):
                return spans
        except (ValueError, TypeError):
            pass
    bounded = body[:MAX_STRUCTURE_CHARS]
    spans = document_structure(bounded)
    spans.extend(StructuralSpan(p.start, p.end, p.heading, "passage") for p in split_document(bounded))
    if not persist:
        return spans
    encoded = json.dumps([asdict(item) for item in spans], ensure_ascii=False)
    with closing(store._connect()) as conn, conn:
        conn.execute(
            """INSERT INTO knowledge_structure(user_id, doc_id, revision, layout, spans)
               SELECT ?, ?, ?, ?, ? WHERE EXISTS (
                   SELECT 1 FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
                   WHERE d.user_id=? AND d.doc_id=? AND n.archived=0
                     AND d.raw_content IS ? AND d.content_md IS ? AND d.summary IS ?
                     AND d.space_id IS ? AND n.title IS ?
               )
               ON CONFLICT(user_id, doc_id) DO UPDATE SET
                   revision=excluded.revision, layout=excluded.layout, spans=excluded.spans""",
            (owner, doc_id, revision, layout, encoded,
             owner, doc_id, doc.get("raw_content"), doc.get("content_md"),
             doc.get("summary"), doc.get("space_id"), doc.get("title")),
        )
    return spans
