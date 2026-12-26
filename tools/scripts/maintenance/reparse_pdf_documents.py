"""Reparse existing owner-scoped PDF originals; preview unless --apply is given.

Use the controller's trusted OS account. No document bodies are printed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from features.knowledge.parsers import parse_file
from features.knowledge.storage import POLICY_IMPORT_SOURCE, POLICY_IMPORT_TAG, file_sha256
from foundation.documents.parser import MAX_PDF_BYTES, PDF_PARSER_REVISION, has_broken_text
from foundation.storage.database import connect_readonly


def candidates(db, owner, space):
    # Read-only preview must not initialize or migrate the production database.
    with connect_readonly(db) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT d.doc_id,d.user_id,d.space_id,d.source_file,d.original_sha256,
                   d.content_md,a.path
            FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
            LEFT JOIN knowledge_attachments a ON a.attachment_id=d.original_attachment_id
                AND a.user_id=d.user_id AND a.doc_id=d.doc_id
            WHERE d.user_id=? AND (?='' OR d.space_id=?) AND n.archived=0
              AND lower(d.source_file) LIKE '%.pdf' AND d.source<>?
              AND NOT EXISTS (SELECT 1 FROM knowledge_doc_tags dt JOIN knowledge_tags t
                 ON t.tag_id=dt.tag_id WHERE dt.doc_id=d.doc_id AND t.name=?)
            ORDER BY d.doc_id
        """, (owner, space, space, POLICY_IMPORT_SOURCE, POLICY_IMPORT_TAG))]


def verify_reparse(snapshot, row, parsed, scratch):
    """Exercise real storage, version binding and FTS in a disposable store."""
    from features.knowledge.pdf_evidence import pdf_assets, read_pdf_asset
    from features.knowledge.storage import KnowledgeStore

    store = KnowledgeStore(Path(scratch) / "test.sqlite3", Path(scratch) / "test-attachments")
    owner = "pdf-audit"
    space = store.create_space(owner, "PDF audit")["space_id"]
    old = store.create_doc(owner, space_id=space, title="PDF audit", content_md=row["content_md"],
                           raw_content=row["content_md"], source="pdf", source_file=row["source_file"],
                           original_path=str(snapshot))
    updated = store.replace_import(owner, old["doc_id"], source_path=str(snapshot),
                                   filename=row["source_file"], text=parsed["text"], summary="PDF audit",
                                   source="pdf", parsed_structure=parsed["structure"],
                                   expected_original=old["original_sha256"], expected_text=old["content_md"])
    assert updated["content_md"] == parsed["text"]
    assert updated["original_attachment_id"] == old["original_attachment_id"]
    artifact = store.get_document_artifact(owner, old["doc_id"])
    assert artifact and artifact["parser_revision"] == PDF_PARSER_REVISION
    assert store.get_document_artifact("other", old["doc_id"]) is None
    assert not has_broken_text(updated["content_md"])
    for asset in pdf_assets(artifact):
        assert read_pdf_asset(artifact, asset["path"])
    # Prefer a meaningful identifier, otherwise use a plain English word.
    terms = re.findall(r"[A-Za-z][A-Za-z0-9_]{5,}", parsed["text"])
    terms = [term for term in terms if not re.fullmatch(r"[a-f0-9]{64}", term)]
    if terms:
        assert any(doc["doc_id"] == old["doc_id"] for doc in store.search(owner, terms[0]))
    return {"index_verified": bool(terms), "assets": len(pdf_assets(artifact))}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", required=True, type=Path)
    cli.add_argument("--attachments", required=True, type=Path)
    cli.add_argument("--owner", required=True)
    cli.add_argument("--space", default="")
    cli.add_argument("--apply", action="store_true")
    cli.add_argument("--verify-index", action="store_true", help="Validate reparse against disposable storage")
    cli.add_argument("--limit", type=int, default=500, choices=range(1, 501), metavar="1..500")
    cli.add_argument("--after", default="", help="Resume after a document ID")
    args = cli.parse_args()
    rows = [row for row in candidates(args.db, args.owner, args.space) if row["doc_id"] > args.after]
    if not rows:
        print("PDF_BATCH " + json.dumps({"status": "no_documents", "count": 0}))
        return 2
    store = None
    if args.apply:
        from features.knowledge.storage import KnowledgeStore
        store = KnowledgeStore(db_path=args.db, attachment_dir=args.attachments)
    passed = failed = 0
    for row in rows[:args.limit]:
        try:
            original = Path(row["path"] or "").resolve()
            root = (args.attachments / args.owner / row["doc_id"]).resolve()
            if (not original.is_relative_to(root) or not original.is_file()
                    or not row["original_sha256"] or file_sha256(original) != row["original_sha256"]):
                raise ValueError("original_unverified")
            # Work on a verified immutable snapshot, not a live mutable path.
            with TemporaryDirectory(prefix="pdf-reparse-") as scratch:
                snapshot = Path(scratch) / "original.pdf"
                if original.stat().st_size > MAX_PDF_BYTES:
                    raise ValueError("original_too_large")
                shutil.copyfile(original, snapshot)
                if file_sha256(snapshot) != row["original_sha256"]:
                    raise ValueError("original_changed")
                # A typed DocumentParseError carries its own category; the
                # generic handler reports its class name.
                parsed = parse_file(str(snapshot))
                changed = parsed["text"] != row["content_md"]
                verification = verify_reparse(snapshot, row, parsed, scratch) if args.verify_index else {}
                if store:
                    updated = store.replace_import(
                        args.owner, row["doc_id"], source_path=str(snapshot), filename=row["source_file"],
                        text=parsed["text"], summary=" ".join(parsed["text"].split())[:220], source="pdf",
                        parsed_structure=parsed["structure"], expected_original=row["original_sha256"],
                        expected_text=row["content_md"],
                    )
                    if not updated:
                        raise ValueError("document_missing")
            passed += 1
            print("PDF_ITEM " + json.dumps({"id": row["doc_id"], "status": "parsed",
                  "changed": changed, "pages": parsed["structure"]["page_count"],
                  "no_text_pages": sum(p["status"] == "no_text" for p in parsed["structure"]["pages"]),
                  "image_only_pages": sum(p["status"] == "image_only" for p in parsed["structure"]["pages"]),
                  "ocr_pages": sum(p["selected"] == "ocr" for p in parsed["structure"]["pages"]),
                  **verification}), flush=True)
        except Exception as exc:
            failed += 1
            print("PDF_ITEM " + json.dumps({"id": row["doc_id"], "status": "failed",
                  "error_type": type(exc).__name__}), flush=True)
    print("PDF_BATCH " + json.dumps({"parser": PDF_PARSER_REVISION, "apply": args.apply,
          "count": len(rows), "passed": passed, "failed": failed, "remaining": max(0, len(rows)-args.limit)}))
    return 1 if failed or len(rows) > args.limit else 0


if __name__ == "__main__":
    raise SystemExit(main())
