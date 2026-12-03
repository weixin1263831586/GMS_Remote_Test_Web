"""Reparse existing owner-scoped PDF originals; preview unless --apply is given.

Use the controller's trusted OS account. No document bodies are printed.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from features.knowledge.storage import POLICY_IMPORT_SOURCE, POLICY_IMPORT_TAG, file_sha256
from foundation.document_parser import PDF_PARSER_REVISION, parse_pdf


def candidates(db, owner, space):
    # Read-only preview must not initialize or migrate the production database.
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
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


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", required=True, type=Path)
    cli.add_argument("--attachments", required=True, type=Path)
    cli.add_argument("--owner", required=True)
    cli.add_argument("--space", default="")
    cli.add_argument("--apply", action="store_true")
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
                snapshot.write_bytes(original.read_bytes())
                if file_sha256(snapshot) != row["original_sha256"]:
                    raise ValueError("original_changed")
                parsed = parse_pdf(snapshot)
                changed = parsed.markdown != row["content_md"]
                if store:
                    updated = store.replace_import(
                        args.owner, row["doc_id"], source_path=str(snapshot), filename=row["source_file"],
                        text=parsed.markdown, summary=" ".join(parsed.markdown.split())[:220], source="pdf",
                        parsed_structure=parsed.structure, expected_original=row["original_sha256"],
                        expected_text=row["content_md"],
                    )
                    if not updated:
                        raise ValueError("document_missing")
            passed += 1
            print("PDF_ITEM " + json.dumps({"id": row["doc_id"], "status": "parsed",
                  "changed": changed, "pages": parsed.structure["page_count"],
                  "no_text_pages": sum(p["status"] == "no_text" for p in parsed.structure["pages"])}), flush=True)
        except Exception as exc:
            failed += 1
            print("PDF_ITEM " + json.dumps({"id": row["doc_id"], "status": "failed",
                  "error_type": type(exc).__name__}), flush=True)
    print("PDF_BATCH " + json.dumps({"parser": PDF_PARSER_REVISION, "apply": args.apply,
          "count": len(rows), "passed": passed, "failed": failed, "remaining": max(0, len(rows)-args.limit)}))
    return 1 if failed or len(rows) > args.limit else 0


if __name__ == "__main__":
    raise SystemExit(main())
