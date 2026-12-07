from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from foundation.database import sqlite_transaction
from foundation.timestamps import utc_iso


def _id() -> str:
    return f"ver_{uuid.uuid4().hex[:12]}"


class KnowledgeVersionMixin:
    """Version snapshots for KnowledgeStore, kept separate from its core CRUD."""

    def init_version_db(self) -> None:
        with sqlite_transaction(self._open_connection()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS knowledge_doc_versions (
                    version_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    version_no INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    content_md TEXT DEFAULT '',
                    raw_content TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    source_file TEXT NOT NULL DEFAULT '',
                    original_attachment_id TEXT NOT NULL DEFAULT '',
                    original_sha256 TEXT NOT NULL DEFAULT '',
                    attachment_revision TEXT NOT NULL DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    links_json TEXT DEFAULT '[]',
                    attachments_json TEXT,
                    created_at TEXT DEFAULT '',
                    UNIQUE(user_id, doc_id, version_no)
                );
                CREATE INDEX IF NOT EXISTS idx_knowledge_versions_doc
                    ON knowledge_doc_versions(user_id, doc_id, version_no DESC);
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute('PRAGMA table_info(knowledge_doc_versions)')}
            for name in ('source_file', 'original_attachment_id', 'original_sha256', 'attachment_revision'):
                if name not in columns:
                    conn.execute(f"ALTER TABLE knowledge_doc_versions ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            if 'attachments_json' not in columns:
                conn.execute('ALTER TABLE knowledge_doc_versions ADD COLUMN attachments_json TEXT')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_knowledge_versions_import_hash ON knowledge_doc_versions(user_id, doc_id, original_sha256)')

    def list_versions(self, user_id: str, doc_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with sqlite_transaction(self._connect()) as conn:
            owned = conn.execute(
                "SELECT 1 FROM knowledge_docs WHERE user_id=? AND doc_id=?", (user_id, doc_id)
            ).fetchone()
            if not owned:
                return []
            rows = conn.execute(
                """SELECT version_id, doc_id, version_no, title, summary, created_at,
                          source_file, original_attachment_id, original_sha256
                   FROM knowledge_doc_versions WHERE user_id=? AND doc_id=?
                   ORDER BY version_no DESC LIMIT ?""",
                (user_id, doc_id, max(1, min(int(limit), 500))),
            ).fetchall()
        return [dict(row) for row in rows]

    def find_version(self, user_id, doc_id, space_id, revision, revision_of):
        """Resolve a historical citation only when its complete content hash matches."""
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT v.* FROM knowledge_doc_versions v JOIN knowledge_docs d ON d.doc_id=v.doc_id
                   JOIN knowledge_nodes n ON n.node_id=d.node_id
                   WHERE v.user_id=? AND v.doc_id=? AND d.user_id=v.user_id AND n.archived=0
                   ORDER BY version_no DESC""", (user_id, doc_id),
            )
            for row in rows:
                version = self._version_document(row)
                if revision_of({**version, "space_id": space_id}) == revision:
                    version.pop("user_id", None)
                    return version
        return None

    def original_digest(self, user_id: str, doc_id: str, attachment_id: str) -> str:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT original_sha256 FROM knowledge_doc_versions
                   WHERE user_id=? AND doc_id=? AND original_attachment_id=?
                   ORDER BY version_no DESC LIMIT 1""", (user_id, doc_id, attachment_id),
            ).fetchone()
            return str(row[0] or "") if row else ""

    def get_version(self, user_id: str, doc_id: str, version_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            version = conn.execute(
                """SELECT v.* FROM knowledge_doc_versions v JOIN knowledge_docs d ON d.doc_id=v.doc_id
                   JOIN knowledge_nodes n ON n.node_id=d.node_id
                   WHERE v.user_id=? AND v.doc_id=? AND v.version_id=? AND d.user_id=v.user_id AND n.archived=0""",
                (user_id, doc_id, version_id),
            ).fetchone()
        return self._version_document(version) if version else None

    @staticmethod
    def _version_document(row):
        version = dict(row)
        version['attachments'] = json.loads(version['attachments_json']) if version['attachments_json'] is not None else []
        return version

    def restore_version(self, user_id: str, doc_id: str, version_id: str) -> dict[str, Any] | None:
        version = self.get_version(user_id, doc_id, version_id)
        if not version:
            return None
        return self.update_doc(user_id, doc_id, {
            "title": version["title"], "content_md": version["content_md"],
            "raw_content": version["raw_content"], "summary": version["summary"],
            "tags": json.loads(version["tags_json"] or "[]"),
            "links": json.loads(version["links_json"] or "[]"),
            '_restore_attachment_ids': [a['attachment_id'] for a in version['attachments']],
        })

    def _save_version(
        self, conn: sqlite3.Connection, user_id: str, doc_id: str, *,
        current: sqlite3.Row | None = None, title: str = "",
    ) -> None:
        current = current or conn.execute(
            """SELECT d.*, n.title FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
               WHERE d.user_id=? AND d.doc_id=?""", (user_id, doc_id),
        ).fetchone()
        if not current:
            return
        version_no = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 FROM knowledge_doc_versions WHERE user_id=? AND doc_id=?",
            (user_id, doc_id),
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO knowledge_doc_versions
               (version_id,user_id,doc_id,version_no,title,content_md,raw_content,
                summary,tags_json,links_json,created_at,source_file,original_attachment_id,original_sha256,attachments_json,attachment_revision)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_id(), user_id, doc_id, version_no, str(title or current["title"] or "无标题"),
             current["content_md"] or "", current["raw_content"] or "", current["summary"] or "",
             json.dumps(self._doc_tags(conn, doc_id), ensure_ascii=False),
             json.dumps(self._doc_links(conn, doc_id), ensure_ascii=False), utc_iso(),
             current["source_file"] or "", current["original_attachment_id"] or "", current["original_sha256"] or "",
             json.dumps([a for a in self._doc_attachments(conn, doc_id)
                         if not current['original_attachment_id'] or a['attachment_id'] == current['original_attachment_id']], ensure_ascii=False),
             current['attachment_revision'] or ''),
        )
