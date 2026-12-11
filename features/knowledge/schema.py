"""SQLite schema for the personal knowledge store."""

from __future__ import annotations

import sqlite3


KNOWLEDGE_REQUIRED_TABLES = frozenset({
    "knowledge_spaces", "knowledge_nodes", "knowledge_docs", "knowledge_tags",
    "knowledge_doc_tags", "knowledge_attachments", "knowledge_links",
    "knowledge_fts", "knowledge_doc_versions", "knowledge_structure", "knowledge_document_artifacts",
    "knowledge_import_receipts",
})


def initialize_knowledge_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS knowledge_spaces (
            space_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            icon TEXT DEFAULT '',
            sort_order INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS knowledge_nodes (
            node_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            space_id TEXT NOT NULL,
            parent_id TEXT DEFAULT '',
            type TEXT NOT NULL CHECK(type IN ('folder','doc')),
            title TEXT NOT NULL,
            sort_order INTEGER DEFAULT 0,
            archived INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS knowledge_docs (
            doc_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            space_id TEXT NOT NULL,
            node_id TEXT NOT NULL UNIQUE,
            content_md TEXT DEFAULT '',
            raw_content TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            source TEXT DEFAULT 'manual',
            source_file TEXT DEFAULT '',
            original_attachment_id TEXT NOT NULL DEFAULT '',
            original_sha256 TEXT NOT NULL DEFAULT '',
            attachment_revision TEXT NOT NULL DEFAULT '',
            favorite INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS knowledge_tags (
            tag_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            UNIQUE(user_id, name)
        );
        CREATE TABLE IF NOT EXISTS knowledge_doc_tags (
            doc_id TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            PRIMARY KEY(doc_id, tag_id)
        );
        CREATE TABLE IF NOT EXISTS knowledge_attachments (
            attachment_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            original_name TEXT NOT NULL,
            path TEXT NOT NULL,
            mime TEXT DEFAULT '',
            size INTEGER DEFAULT 0,
            extracted_text TEXT DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            inline_image INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS knowledge_links (
            link_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            title TEXT DEFAULT '',
            url TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS knowledge_structure (
            user_id TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            revision TEXT NOT NULL,
            layout TEXT NOT NULL,
            spans TEXT NOT NULL,
            PRIMARY KEY(user_id, doc_id)
        );
        CREATE TABLE IF NOT EXISTS knowledge_document_artifacts (
            user_id TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            original_sha256 TEXT NOT NULL,
            markdown_sha256 TEXT NOT NULL,
            parser_revision TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(user_id, doc_id, original_sha256, markdown_sha256)
        );
        CREATE TABLE IF NOT EXISTS knowledge_import_receipts (
            task_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            document_owner_id TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            original_sha256 TEXT NOT NULL,
            markdown_sha256 TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            import_status TEXT NOT NULL,
            policy_import INTEGER NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS knowledge_document_artifacts_delete
            AFTER DELETE ON knowledge_docs
            BEGIN
                DELETE FROM knowledge_document_artifacts WHERE user_id=old.user_id AND doc_id=old.doc_id;
            END;
        CREATE TRIGGER IF NOT EXISTS knowledge_structure_delete
            AFTER DELETE ON knowledge_docs
            BEGIN
                DELETE FROM knowledge_structure WHERE user_id=old.user_id AND doc_id=old.doc_id;
            END;
        CREATE TRIGGER IF NOT EXISTS knowledge_structure_update
            AFTER UPDATE OF raw_content, content_md, summary, space_id ON knowledge_docs
            WHEN old.raw_content IS NOT new.raw_content OR old.content_md IS NOT new.content_md
              OR old.summary IS NOT new.summary OR old.space_id IS NOT new.space_id
            BEGIN
                DELETE FROM knowledge_structure WHERE user_id=old.user_id AND doc_id=old.doc_id;
            END;
        CREATE TRIGGER IF NOT EXISTS knowledge_structure_title_update
            AFTER UPDATE OF title ON knowledge_nodes WHEN old.title IS NOT new.title
            BEGIN
                DELETE FROM knowledge_structure WHERE user_id=old.user_id AND doc_id IN (
                    SELECT doc_id FROM knowledge_docs WHERE node_id=old.node_id
                );
            END;
        CREATE INDEX IF NOT EXISTS idx_knowledge_spaces_user
            ON knowledge_spaces(user_id, sort_order);
        CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_tree
            ON knowledge_nodes(user_id, space_id, parent_id, sort_order);
        CREATE INDEX IF NOT EXISTS idx_knowledge_docs_user
            ON knowledge_docs(user_id, updated_at);
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            doc_id UNINDEXED,
            user_id UNINDEXED,
            space_id UNINDEXED,
            title,
            content_md,
            raw_content,
            summary,
            tags,
            attachments,
            links
        );
        """
    )
    # executescript commits before running its statements. Take the write
    # lock here so each process checks the columns after prior migrations.
    conn.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in conn.execute('PRAGMA table_info(knowledge_docs)')}
    for name in ('original_attachment_id', 'original_sha256', 'attachment_revision'):
        if name not in columns:
            conn.execute(f"ALTER TABLE knowledge_docs ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_docs_import_hash ON knowledge_docs(user_id, space_id, original_sha256)")
    attachment_columns = {row[1] for row in conn.execute('PRAGMA table_info(knowledge_attachments)')}
    for name, definition in (('sha256', "TEXT NOT NULL DEFAULT ''"), ('active', 'INTEGER NOT NULL DEFAULT 1'),
                             ('inline_image', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in attachment_columns:
            conn.execute(f"ALTER TABLE knowledge_attachments ADD COLUMN {name} {definition}")
    conn.commit()
