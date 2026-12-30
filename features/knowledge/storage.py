from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundation.ai import model_catalog_fingerprint
from foundation.config import settings
from foundation.observability.timestamps import register_sqlite_time_functions, utc_iso
from foundation.retrieval import PASSAGE_SIZE, passage_match, split_document
from foundation.security.redaction import redact_sensitive_text
from foundation.storage.database import sqlite_transaction
from foundation.storage.files import sha256_file
from foundation.storage.sqlite_store import SqliteStore

from .schema import KNOWLEDGE_REQUIRED_TABLES, initialize_knowledge_schema
from .versions import KnowledgeVersionMixin


@dataclass(frozen=True)
class ImportReceiptRecorder:
    """Explicit transaction hook for recording cross-DB import receipts."""

    stage: Callable[..., None]
    mark_committed: Callable[[], None]


logger = logging.getLogger(__name__)
DB_PATH: Path = settings.data_root / 'knowledge/knowledge.sqlite3'
ATTACHMENT_DIR: Path = settings.data_root / 'knowledge/attachments'
POLICY_IMPORT_SOURCE = 'authorized_policy_import'
POLICY_IMPORT_TAG = 'external-policy-ai-approved'


class ImportedDocumentReadOnlyError(ValueError):
    """Imported content is immutable outside the original-file version path."""


def is_imported_document(doc: dict[str, Any]) -> bool:
    return bool(
        doc.get('source_file')
        or doc.get('original_attachment_id')
        or doc.get('source') == POLICY_IMPORT_SOURCE
        or POLICY_IMPORT_TAG in (doc.get('tags') or [])
    )


def file_sha256(path: Path) -> str:
    return sha256_file(path)


PUBLIC_KNOWLEDGE_OWNER = 'public knowledge'
PUBLIC_KNOWLEDGE_SPACE = 'public_knowledge'


def _id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex[:12]}'


_MAX_STORAGE_FILENAME_BYTES = 120
_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_WHITESPACE_RE = re.compile(r'\s+')


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ''
    encoded = text.encode('utf-8')
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode('utf-8', errors='ignore').rstrip(' ._')


def _sanitize_storage_filename(filename: str, *, fallback: str = 'document') -> str:
    raw = str(filename or '').replace('\\', '/').split('/')[-1]
    cleaned = _UNSAFE_FILENAME_RE.sub('_', raw)
    cleaned = _WHITESPACE_RE.sub('_', cleaned).strip(' ._')
    if not cleaned or cleaned in {'.', '..'}:
        return fallback
    path = Path(cleaned)
    suffix = path.suffix if len(path.suffix.encode('utf-8')) <= 24 else ''
    stem = cleaned[: -len(suffix)] if suffix else cleaned
    stem = stem.strip(' ._')
    if not stem:
        return f'{fallback}{suffix}'
    max_stem_bytes = max(16, _MAX_STORAGE_FILENAME_BYTES - len(suffix.encode('utf-8')))
    stem = _truncate_utf8(stem, max_stem_bytes) or fallback
    return f'{stem}{suffix}'


def _unique_destination(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    path = Path(filename)
    suffix = path.suffix if len(path.suffix.encode('utf-8')) <= 24 else ''
    stem = filename[: -len(suffix)] if suffix else filename
    index = 2
    while True:
        tag = f'-{index}'
        max_stem_bytes = max(8, _MAX_STORAGE_FILENAME_BYTES - len(suffix.encode('utf-8')) - len(tag))
        trimmed = _truncate_utf8(stem, max_stem_bytes) or 'file'
        candidate = directory / f'{trimmed}{tag}{suffix}'
        if not candidate.exists():
            return candidate
        index += 1


def _user_default_space_id(user_id: str, base_id: str) -> str:
    # This digest is a stable namespace suffix, not a security primitive.
    digest = hashlib.sha1(user_id.encode('utf-8', errors='ignore'), usedforsecurity=False).hexdigest()[:10]
    return f'{base_id}_{digest}'


def _terms(query: str) -> list[str]:
    text = (query or '').strip().lower()
    if not text:
        return []
    candidates: list[str] = []
    candidates.extend(t for t in re.split(r'\s+', text) if t)
    candidates.extend(re.findall(r'[a-z0-9][a-z0-9_.:+-]*', text))
    candidates.extend(re.findall(r'[\u4e00-\u9fff]{2,}', text))
    for cjk in re.findall(r'[\u4e00-\u9fff]{3,}', text):
        candidates.extend(cjk[i : i + 2] for i in range(len(cjk) - 1))
    out: list[str] = []
    seen: set[str] = set()
    for term in candidates:
        term = term.strip().strip('"')
        if term and term not in seen:
            seen.add(term)
            out.append(term)
    return out[:24]


def _fts_query(query: str) -> str:
    parts = []
    for term in _terms(query)[:12]:
        escaped = term.replace('"', '""')
        parts.append(f'"{escaped}"' if len(term) >= 2 else f'"{escaped}"*')
    return ' OR '.join(parts)


def search_terms(query: str) -> list[str]:
    """Public tokenizer for ranking/snippet extraction."""
    return _terms(query)


def _csv(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        raw = value
    else:
        raw = re.split(r'[,，;；\n]+', str(value))
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = str(item or '').strip()
        if tag and tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


class KnowledgeStore(KnowledgeVersionMixin, SqliteStore):
    _REQUIRED_TABLES = KNOWLEDGE_REQUIRED_TABLES
    _BEGIN_IMMEDIATE_SCHEMA = False

    def __init__(self, db_path: Path = DB_PATH, attachment_dir: Path = ATTACHMENT_DIR) -> None:
        self.attachment_dir = Path(attachment_dir)
        self.attachment_dir.mkdir(parents=True, exist_ok=True)
        # 已完成公共空间初始化或旧空分类清理的账号集合。
        self._ensured_users: set[str] = set()
        super().__init__(db_path)

    def _open_connection(self) -> sqlite3.Connection:
        self.attachment_dir.mkdir(parents=True, exist_ok=True)
        conn = super()._open_connection()
        register_sqlite_time_functions(conn)
        return conn

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        initialize_knowledge_schema(conn)
        self._apply_version_schema(conn)
        self._ensured_users.clear()

    _initialize_schema = SqliteStore._init_schema

    def init_db(self) -> None:
        with sqlite_transaction(self._open_connection()) as conn:
            initialize_knowledge_schema(conn)

    def document_owners(self) -> set[str]:
        with closing(self._connect()) as conn:
            return {row[0] for row in conn.execute('SELECT DISTINCT user_id FROM knowledge_docs')}

    def ensure_default_spaces(self, user_id: str) -> None:
        """Initialize only the public corpus and retire empty legacy presets."""
        if user_id in self._ensured_users:
            # Detect deletion of the runtime database before trusting the cache.
            with sqlite_transaction(self._connect()):
                pass
            if user_id in self._ensured_users:
                return
        with sqlite_transaction(self._connect()) as conn:
            if user_id == PUBLIC_KNOWLEDGE_OWNER:
                now = utc_iso()
                conn.execute(
                    """INSERT OR IGNORE INTO knowledge_spaces
                       (space_id, user_id, name, icon, sort_order, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 0, ?, ?)""",
                    (PUBLIC_KNOWLEDGE_SPACE, user_id, '公共知识库', 'book-open', now, now),
                )
            conn.commit()
        self._ensured_users.add(user_id)

    def default_space_id(self, user_id: str, base_id: str = 'gms', *, create: bool = True) -> str:
        """Resolve an existing private space; create one only for an actual implicit write."""
        self.ensure_default_spaces(user_id)
        hashed_id = _user_default_space_id(user_id, base_id)
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT space_id FROM knowledge_spaces
                   WHERE user_id=? AND space_id IN (?, ?)
                   ORDER BY CASE WHEN space_id=? THEN 0 ELSE 1 END LIMIT 1""",
                (user_id, base_id, hashed_id, base_id),
            ).fetchone()
            if row:
                return row['space_id']
            row = conn.execute(
                """SELECT space_id FROM knowledge_spaces WHERE user_id=?
                   ORDER BY sort_order, instant_key(updated_at) DESC LIMIT 1""",
                (user_id,),
            ).fetchone()
            if row:
                return row['space_id']
            if not create:
                return ''
            # Compatibility for report/diagnosis saves and authorized imports:
            # a private destination is created lazily, never a shared corpus.
            space_id = _user_default_space_id(user_id, 'personal')
            now = utc_iso()
            conn.execute(
                """INSERT OR IGNORE INTO knowledge_spaces
                   (space_id, user_id, name, icon, sort_order, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1000, ?, ?)""",
                (space_id, user_id, '个人知识库', 'book-open', now, now),
            )
            conn.commit()
            return space_id

    def list_spaces(self, user_id: str) -> list[dict[str, Any]]:
        self.ensure_default_spaces(user_id)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT s.*,
                          (SELECT COUNT(*) FROM knowledge_docs d WHERE d.user_id=s.user_id AND d.space_id=s.space_id) AS doc_count
                   FROM knowledge_spaces s
                   WHERE s.user_id = ?
                   ORDER BY s.sort_order, instant_key(s.updated_at) DESC""",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_space(self, user_id: str, name: str, icon: str = '') -> dict[str, Any]:
        now = utc_iso()
        record = {
            'space_id': _id('sp'),
            'user_id': user_id,
            'name': (name or '新知识库').strip()[:80],
            'icon': (icon or 'book-open').strip()[:40],
            'sort_order': 1000,
            'created_at': now,
            'updated_at': now,
        }
        with sqlite_transaction(self._connect()) as conn:
            conn.execute(
                """INSERT INTO knowledge_spaces
                   (space_id, user_id, name, icon, sort_order, created_at, updated_at)
                   VALUES (:space_id, :user_id, :name, :icon, :sort_order, :created_at, :updated_at)""",
                record,
            )
            conn.commit()
        record.pop('user_id', None)
        return record

    def list_tree(self, user_id: str, space_id: str) -> list[dict[str, Any]]:
        self.ensure_default_spaces(user_id)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(
                """SELECT n.*,
                          d.doc_id,
                          d.summary,
                          d.favorite,
                          d.source,
                          d.source_file,
                          COALESCE((SELECT COUNT(*) FROM knowledge_nodes c WHERE c.parent_id=n.node_id AND c.archived=0), 0) AS child_count
                   FROM knowledge_nodes n
                   LEFT JOIN knowledge_docs d ON d.node_id = n.node_id
                   WHERE n.user_id = ? AND n.space_id = ? AND n.archived = 0
                   ORDER BY n.parent_id, n.sort_order, instant_key(n.created_at) DESC, n.node_id""",
                (user_id, space_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_folder(self, user_id: str, space_id: str, title: str, parent_id: str = '') -> dict[str, Any]:
        with sqlite_transaction(self._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._insert_node(conn, user_id, space_id, 'folder', title, parent_id)

    def create_doc(
        self,
        user_id: str,
        *,
        space_id: str,
        title: str,
        content_md: str,
        parent_id: str = '',
        tags: Any = None,
        summary: str = '',
        raw_content: str = '',
        source: str = 'manual',
        source_file: str = '',
        links: list[dict[str, Any]] | None = None,
        original_path: str = '',
        parsed_structure: dict | None = None,
        receipt_recorder: ImportReceiptRecorder | None = None,
    ) -> dict[str, Any]:
        now = utc_iso()
        record = {
            'doc_id': _id('doc'),
            'user_id': user_id,
            'space_id': space_id,
            'content_md': content_md or '',
            'raw_content': raw_content or content_md or '',
            'summary': summary or '',
            'source': source or 'manual',
            'source_file': source_file or '',
            'favorite': 0,
            'created_at': now,
            'updated_at': now,
        }
        tag_names = _csv(tags)
        if user_id == PUBLIC_KNOWLEDGE_OWNER and (
            space_id != PUBLIC_KNOWLEDGE_SPACE or source == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tag_names
        ):
            raise ValueError('公共知识库不能存储受限授权规范')
        # The importer passes the transaction hook it is running under. Storage
        # never reads an ambient upload context: a maintenance reparse commits
        # documents without one, and that must stay visibly deliberate here.
        recorder = receipt_recorder
        digest = file_sha256(Path(original_path)) if original_path else ''
        with self._original_transaction() as (conn, created_files):
            conn.execute('BEGIN IMMEDIATE')
            if digest:
                # Serialize lookup and insertion: concurrent uploads cannot both create a document.
                restricted = source == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tag_names
                duplicate = self._find_duplicate_import(conn, user_id, space_id, digest, restricted)
                if duplicate:
                    doc_id, historical = duplicate
                    existing = self.get_doc(user_id, doc_id)
                    if existing:
                        import_status = 'existing_version' if historical else 'duplicate'
                        if recorder is not None:
                            recorder.stage(
                                conn, user_id, doc_id, import_status=import_status, policy_import=restricted
                            )
                        conn.commit()
                        if recorder is not None:
                            recorder.mark_committed()
                        return {**existing, 'import_status': import_status}
            node = self._insert_node(conn, user_id, space_id, 'doc', title, parent_id, now=now)
            record['node_id'] = node['node_id']
            conn.execute(
                """INSERT INTO knowledge_docs
                   (doc_id, user_id, space_id, node_id, content_md, raw_content, summary, source,
                    source_file, favorite, created_at, updated_at)
                   VALUES (:doc_id, :user_id, :space_id, :node_id, :content_md, :raw_content,
                    :summary, :source, :source_file, :favorite, :created_at, :updated_at)""",
                record,
            )
            self._replace_tags(conn, user_id, record['doc_id'], tag_names)
            self._replace_links(conn, user_id, record['doc_id'], links or [])
            if original_path:
                attachment_id, saved_digest = self._insert_original(
                    conn, user_id, record['doc_id'], original_path, source_file, created_files
                )
                if saved_digest != digest:
                    raise ValueError('导入文件在保存过程中发生变化')
                conn.execute(
                    'UPDATE knowledge_docs SET original_attachment_id=?, original_sha256=? WHERE doc_id=?',
                    (attachment_id, digest, record['doc_id']),
                )
            self._save_document_artifact(conn, user_id, record['doc_id'], digest, content_md, parsed_structure)
            self._replace_fts(conn, record['doc_id'])
            self._save_version(conn, user_id, record['doc_id'], title=title)
            if original_path and recorder is not None:
                recorder.stage(
                    conn,
                    user_id,
                    record['doc_id'],
                    import_status='created',
                    policy_import=source == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tag_names,
                )
            conn.commit()
        if original_path and recorder is not None:
            recorder.mark_committed()
        doc = self.get_doc(user_id, record['doc_id']) or {}
        return {**doc, 'import_status': 'created'} if original_path else doc

    def _find_duplicate_import(self, conn, user_id, space_id, digest, restricted):
        """Match immutable originals, including prior versions, within one ownership/policy scope."""
        row = conn.execute(
            """
            SELECT d.doc_id, CASE WHEN d.original_sha256=? THEN 0 ELSE 1 END AS historical
            FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
            WHERE d.user_id=? AND d.space_id=? AND n.archived=0
              AND (d.source=? OR EXISTS (
                  SELECT 1 FROM knowledge_doc_tags dt JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                  WHERE dt.doc_id=d.doc_id AND t.name=?
              ))=?
              AND (d.original_sha256=? OR EXISTS (
                  SELECT 1 FROM knowledge_doc_versions v
                  WHERE v.user_id=d.user_id AND v.doc_id=d.doc_id AND v.original_sha256=?
              ))
            ORDER BY historical, instant_key(d.created_at), d.doc_id LIMIT 1
        """,
            (digest, user_id, space_id, POLICY_IMPORT_SOURCE, POLICY_IMPORT_TAG, int(restricted), digest, digest),
        ).fetchone()
        return (row['doc_id'], bool(row['historical'])) if row else None

    def _insert_node(
        self,
        conn: sqlite3.Connection,
        user_id: str,
        space_id: str,
        node_type: str,
        title: str,
        parent_id: str = '',
        *,
        now: str | None = None,
    ) -> dict[str, Any]:
        now = now or utc_iso()
        parent_id = parent_id or ''
        if (user_id == PUBLIC_KNOWLEDGE_OWNER) != (space_id == PUBLIC_KNOWLEDGE_SPACE):
            raise ValueError('无效的公共知识库归属')
        if not conn.execute(
            'SELECT 1 FROM knowledge_spaces WHERE user_id=? AND space_id=?', (user_id, space_id)
        ).fetchone():
            raise ValueError('知识库不存在')
        self._validate_node_parent(conn, user_id, space_id, parent_id)
        sort_order = conn.execute(
            """
            SELECT COALESCE(MIN(sort_order), 1010)-10 FROM knowledge_nodes
            WHERE user_id=? AND space_id=? AND parent_id=? AND archived=0
        """,
            (user_id, space_id, parent_id),
        ).fetchone()[0]
        record = {
            'node_id': _id('node'),
            'user_id': user_id,
            'space_id': space_id,
            'parent_id': parent_id or '',
            'type': node_type,
            'title': (title or ('新文档' if node_type == 'doc' else '新目录')).strip()[:200],
            'sort_order': sort_order,
            'archived': 0,
            'created_at': now,
            'updated_at': now,
        }
        conn.execute(
            """INSERT INTO knowledge_nodes
               (node_id, user_id, space_id, parent_id, type, title, sort_order, archived, created_at, updated_at)
               VALUES (:node_id, :user_id, :space_id, :parent_id, :type, :title,
                :sort_order, :archived, :created_at, :updated_at)""",
            record,
        )
        record.pop('user_id', None)
        return record

    def has_node(self, user_id: str, node_id: str) -> bool:
        with sqlite_transaction(self._connect()) as conn:
            return (
                conn.execute(
                    'SELECT 1 FROM knowledge_nodes WHERE user_id=? AND node_id=? AND archived=0', (user_id, node_id)
                ).fetchone()
                is not None
            )

    def get_doc(self, user_id: str, doc_id: str) -> dict[str, Any] | None:
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT d.*, n.title, n.parent_id, n.type, n.archived
                   FROM knowledge_docs d
                   JOIN knowledge_nodes n ON n.node_id = d.node_id
                   WHERE d.user_id = ? AND d.doc_id = ? AND n.archived = 0""",
                (user_id, doc_id),
            ).fetchone()
            if not row:
                return None
            doc = dict(row)
            doc['tags'] = self._doc_tags(conn, doc_id)
            doc['links'] = self._doc_links(conn, doc_id)
            doc['attachments'] = self._doc_attachments(conn, doc_id)
            doc['read_only'] = is_imported_document(doc)
            return doc

    def update_doc(self, user_id: str, doc_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        now = utc_iso()
        allowed_doc = {'content_md', 'raw_content', 'summary', 'favorite'}
        with self._original_transaction() as (conn, created_files):
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute(
                'SELECT d.*, n.title FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id WHERE d.user_id=? AND d.doc_id=? AND n.archived=0',
                (user_id, doc_id),
            ).fetchone()
            if not current:
                return None
            current_tags = self._doc_tags(conn, doc_id)
            read_only = is_imported_document({**dict(current), 'tags': current_tags})
            if any(key in updates and updates[key] != current[key] for key in ('source', 'source_file')):
                raise ImportedDocumentReadOnlyError('文档来源不可修改')
            if (
                read_only
                and {'content_md', 'raw_content', 'summary', '_inline_images', '_restore_attachment_ids'}
                & updates.keys()
            ):
                raise ImportedDocumentReadOnlyError('导入文档正文只读，请上传新版本')
            if 'tags' in updates and (POLICY_IMPORT_TAG in current_tags or current['source'] == POLICY_IMPORT_SOURCE):
                updates = {
                    **updates,
                    'tags': [tag for tag in _csv(updates['tags']) if tag != POLICY_IMPORT_TAG] + [POLICY_IMPORT_TAG],
                }
            elif 'tags' in updates and POLICY_IMPORT_TAG in _csv(updates['tags']):
                raise ImportedDocumentReadOnlyError('授权规范必须通过授权导入入口')
            if 'title' in updates:
                conn.execute(
                    'UPDATE knowledge_nodes SET title=?, updated_at=? WHERE node_id=? AND user_id=?',
                    (str(updates['title'] or '无标题')[:200], now, current['node_id'], user_id),
                )
            fields = [f for f in allowed_doc if f in updates]
            if fields:
                sets = ', '.join(f'{f}=?' for f in fields) + ', updated_at=?'
                values = [updates[f] for f in fields] + [now, doc_id, user_id]
                conn.execute(
                    f'UPDATE knowledge_docs SET {sets} WHERE doc_id=? AND user_id=?',
                    values,
                )
            if 'tags' in updates:
                self._replace_tags(conn, user_id, doc_id, _csv(updates.get('tags')))
            if 'links' in updates:
                self._replace_links(conn, user_id, doc_id, list(updates.get('links') or []))
            conn.execute(
                'UPDATE knowledge_nodes SET updated_at=? WHERE node_id=? AND user_id=?',
                (now, current['node_id'], user_id),
            )
            conn.execute('UPDATE knowledge_docs SET updated_at=? WHERE user_id=? AND doc_id=?', (now, user_id, doc_id))
            if not read_only:
                if '_restore_attachment_ids' in updates:
                    conn.execute(
                        'UPDATE knowledge_attachments SET active=0 WHERE user_id=? AND doc_id=?', (user_id, doc_id)
                    )
                    conn.executemany(
                        'UPDATE knowledge_attachments SET active=1 WHERE user_id=? AND doc_id=? AND attachment_id=?',
                        [(user_id, doc_id, aid) for aid in updates['_restore_attachment_ids']],
                    )
                if '_inline_images' in updates:
                    self._insert_inline_images(conn, user_id, doc_id, updates['_inline_images'], created_files)
                if 'content_md' in updates and '_restore_attachment_ids' not in updates:
                    content = str(updates['content_md'] or '')
                    rows = conn.execute(
                        'SELECT attachment_id, original_name FROM knowledge_attachments WHERE user_id=? AND doc_id=? AND inline_image=1',
                        (user_id, doc_id),
                    ).fetchall()
                    conn.executemany(
                        'UPDATE knowledge_attachments SET active=? WHERE attachment_id=?',
                        [(int(row['original_name'] in content), row['attachment_id']) for row in rows],
                    )
                self._update_attachment_revision(conn, user_id, doc_id)
            self._replace_fts(conn, doc_id)
            if not read_only or ('title' in updates and str(updates['title'] or '无标题')[:200] != current['title']):
                self._save_version(conn, user_id, doc_id)
            conn.commit()
        return self.get_doc(user_id, doc_id)

    def _update_attachment_revision(self, conn, user_id, doc_id):
        rows = conn.execute(
            """SELECT attachment_id, sha256 FROM knowledge_attachments
                               WHERE user_id=? AND doc_id=? AND active=1 ORDER BY attachment_id""",
            (user_id, doc_id),
        ).fetchall()
        digest = hashlib.sha256(json.dumps([list(row) for row in rows]).encode()).hexdigest() if rows else ''
        conn.execute(
            'UPDATE knowledge_docs SET attachment_revision=? WHERE user_id=? AND doc_id=?', (digest, user_id, doc_id)
        )

    def doc_attachment_root(self, doc_id: str) -> Path:
        return (self.attachment_dir / doc_id).resolve()

    def is_doc_attachment_path(self, doc_id: str, path: Path) -> bool:
        return Path(path).resolve().is_relative_to(self.doc_attachment_root(doc_id))

    @staticmethod
    def _next_version_no(conn: sqlite3.Connection, user_id: str, doc_id: str) -> int:
        row = conn.execute(
            'SELECT COALESCE(MAX(version_no), 0) + 1 FROM knowledge_doc_versions WHERE user_id=? AND doc_id=?',
            (user_id, doc_id),
        ).fetchone()
        return int(row[0]) if row else 1

    def _prune_empty_parents(self, path: Path) -> None:
        base = self.attachment_dir.resolve()
        current = path.parent.resolve()
        while current != base and current.is_relative_to(base):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def _insert_inline_images(self, conn, user_id, doc_id, images, created_files):
        """Write immutable, owner-scoped images inside the document transaction."""
        directory = self.attachment_dir / doc_id / 'assets'
        directory.mkdir(parents=True, exist_ok=True)
        for name, mime, payload in images:
            digest = hashlib.sha256(payload).hexdigest()
            existing = conn.execute(
                """SELECT sha256, inline_image FROM knowledge_attachments
                                       WHERE user_id=? AND doc_id=? AND original_name=?""",
                (user_id, doc_id, name),
            ).fetchone()
            if existing:
                if not existing['inline_image'] or existing['sha256'] != digest:
                    raise ValueError('图片附件标识冲突')
                continue
            attachment_id = _id('att')
            disk_name = _sanitize_storage_filename(name, fallback='image')
            destination = _unique_destination(directory, disk_name)
            created_files.append(destination)
            destination.write_bytes(payload)
            conn.execute(
                """INSERT INTO knowledge_attachments
                            (attachment_id,user_id,doc_id,original_name,path,mime,size,sha256,inline_image,created_at)
                            VALUES (?,?,?,?,?,?,?,?,1,?)""",
                (attachment_id, user_id, doc_id, name, str(destination), mime, len(payload), digest, utc_iso()),
            )

    @contextmanager
    def _original_transaction(self):
        """Roll back copied originals if the database transaction fails."""
        created_files = []
        with closing(self._connect()) as conn:
            try:
                with conn:
                    yield conn, created_files
            except Exception:
                for path in created_files:
                    path.unlink(missing_ok=True)
                    self._prune_empty_parents(path)
                raise

    def _insert_original(self, conn, user_id, doc_id, source_path, filename, created_files):
        attachment_id = _id('att')
        safe_name = os.path.basename(filename) or 'document'
        version_no = self._next_version_no(conn, user_id, doc_id)
        directory = self.attachment_dir / doc_id / f'v{version_no}'
        directory.mkdir(parents=True, exist_ok=True)
        disk_name = _sanitize_storage_filename(safe_name, fallback='document')
        destination = _unique_destination(directory, disk_name)
        try:
            shutil.copyfile(source_path, destination)
            digest = file_sha256(destination)
            created_files.append(destination)
            conn.execute(
                """INSERT INTO knowledge_attachments
                         (attachment_id,user_id,doc_id,original_name,path,mime,size,extracted_text,created_at)
                         VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    attachment_id,
                    user_id,
                    doc_id,
                    safe_name,
                    str(destination),
                    '',
                    destination.stat().st_size,
                    '',
                    utc_iso(),
                ),
            )
        except Exception:
            destination.unlink(missing_ok=True)
            self._prune_empty_parents(destination)
            raise
        return attachment_id, digest

    def replace_import(
        self,
        user_id,
        doc_id,
        *,
        source_path,
        filename,
        text,
        summary,
        source,
        parsed_structure=None,
        expected_original=None,
        expected_text=None,
        receipt_recorder: ImportReceiptRecorder | None = None,
    ):
        """Replace parsed content, original binding, FTS and version snapshot together."""
        recorder = receipt_recorder
        digest = file_sha256(Path(source_path))
        with self._original_transaction() as (conn, created_files):
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute(
                'SELECT * FROM knowledge_docs WHERE user_id=? AND doc_id=?', (user_id, doc_id)
            ).fetchone()
            if not current:
                return None
            if (expected_original is not None and current['original_sha256'] != expected_original) or (
                expected_text is not None and current['content_md'] != expected_text
            ):
                raise ValueError('原始文档已变化，请重新解析')
            tags = self._doc_tags(conn, doc_id)
            if not is_imported_document({**dict(current), 'tags': tags}):
                raise ImportedDocumentReadOnlyError('仅导入文档支持上传新版本')
            if (
                current['source'] == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tags
            ) and source != POLICY_IMPORT_SOURCE:
                raise ImportedDocumentReadOnlyError('授权规范须重新授权导入')
            reusable_attachment = None
            if current['original_sha256'] == digest:
                existing = conn.execute(
                    'SELECT path FROM knowledge_attachments WHERE user_id=? AND doc_id=? AND attachment_id=?',
                    (user_id, doc_id, current['original_attachment_id']),
                ).fetchone()
                if existing:
                    path = Path(existing['path']).resolve()
                    if self.is_doc_attachment_path(doc_id, path) and path.is_file() and file_sha256(path) == digest:
                        if current['content_md'] == text:
                            self._save_document_artifact(conn, user_id, doc_id, digest, text, parsed_structure)
                            if recorder is not None:
                                recorder.stage(
                                    conn,
                                    user_id,
                                    doc_id,
                                    import_status='updated',
                                    policy_import=source == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tags,
                                )
                            conn.commit()
                            if recorder is not None:
                                recorder.mark_committed()
                            return self.get_doc(user_id, doc_id)
                        # Same immutable source, better parser output: retain original
                        # binding and publish a new searchable document revision.
                        reusable_attachment = current['original_attachment_id']
                        filename = current['source_file']
            conn.execute(
                "UPDATE knowledge_attachments SET extracted_text='' WHERE user_id=? AND doc_id=?", (user_id, doc_id)
            )
            if reusable_attachment:
                attachment_id, saved_digest = reusable_attachment, digest
            else:
                attachment_id, saved_digest = self._insert_original(
                    conn, user_id, doc_id, source_path, filename, created_files
                )
            if saved_digest != digest:
                raise ValueError('导入文件在保存过程中发生变化')
            self._save_document_artifact(conn, user_id, doc_id, saved_digest, text, parsed_structure)
            now = utc_iso()
            conn.execute(
                """UPDATE knowledge_docs SET content_md=?,raw_content=?,summary=?,source=?,source_file=?,
                         original_attachment_id=?,original_sha256=?,updated_at=? WHERE user_id=? AND doc_id=?""",
                (text, text, summary, source, filename, attachment_id, saved_digest, now, user_id, doc_id),
            )
            conn.execute(
                'UPDATE knowledge_nodes SET updated_at=? WHERE node_id=? AND user_id=?',
                (now, current['node_id'], user_id),
            )
            self._replace_fts(conn, doc_id)
            self._save_version(conn, user_id, doc_id)
            if recorder is not None:
                recorder.stage(
                    conn,
                    user_id,
                    doc_id,
                    import_status='updated',
                    policy_import=source == POLICY_IMPORT_SOURCE or POLICY_IMPORT_TAG in tags,
                )
            conn.commit()
        if recorder is not None:
            recorder.mark_committed()
        return self.get_doc(user_id, doc_id)

    @staticmethod
    def _save_document_artifact(conn, user_id, doc_id, original_sha256, markdown, structure):
        if not structure or not original_sha256:
            return
        digest = hashlib.sha256(markdown.encode('utf-8')).hexdigest()
        conn.execute(
            """INSERT INTO knowledge_document_artifacts
                     (user_id,doc_id,original_sha256,markdown_sha256,parser_revision,payload)
                     VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,doc_id,original_sha256,markdown_sha256)
                     DO UPDATE SET parser_revision=excluded.parser_revision,payload=excluded.payload""",
            (
                user_id,
                doc_id,
                original_sha256,
                digest,
                structure['parser_revision'],
                json.dumps(structure, ensure_ascii=False),
            ),
        )

    def get_document_artifact(self, user_id, doc_id, *, version_id=None, expected_markdown=None):
        """Read owner-scoped, exact-version provenance; never infer stale coordinates."""
        doc = self.get_version(user_id, doc_id, version_id) if version_id else self.get_doc(user_id, doc_id)
        if (
            not doc
            or not doc['original_sha256']
            or (expected_markdown is not None and doc['content_md'] != expected_markdown)
        ):
            return None
        digest = hashlib.sha256(doc['content_md'].encode('utf-8')).hexdigest()
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT payload FROM knowledge_document_artifacts
                WHERE user_id=? AND doc_id=? AND original_sha256=? AND markdown_sha256=?""",
                (user_id, doc_id, doc['original_sha256'], digest),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def get_attachment(self, user_id, doc_id, attachment_id):
        with sqlite_transaction(self._connect()) as conn:
            row = conn.execute(
                """SELECT a.* FROM knowledge_attachments a JOIN knowledge_docs d ON d.doc_id=a.doc_id
                                  JOIN knowledge_nodes n ON n.node_id=d.node_id
                                  WHERE a.user_id=? AND d.user_id=? AND a.doc_id=? AND a.attachment_id=? AND n.archived=0""",
                (user_id, user_id, doc_id, attachment_id),
            ).fetchone()
            return dict(row) if row else None

    def original_verified(self, user_id: str, doc_id: str, expected_sha256: str) -> bool:
        """True when this document's original file is inside its directory and matches the digest."""
        digest = str(expected_sha256 or "")
        if not user_id or not doc_id or not digest:
            return False
        doc = self.get_doc(user_id, doc_id)
        if not doc or doc.get("original_sha256") != digest or not doc.get("original_attachment_id"):
            return False
        attachment = self.get_attachment(user_id, doc_id, doc["original_attachment_id"])
        if not attachment or not attachment.get("path"):
            return False
        try:
            original = Path(attachment["path"]).resolve()
            if not self.is_doc_attachment_path(doc_id, original) or not original.is_file():
                return False
            return file_sha256(original) == digest
        except OSError:
            return False

    @staticmethod
    def _validate_node_parent(conn, user_id, space_id, parent_id):
        if (
            parent_id
            and not conn.execute(
                """
            SELECT 1 FROM knowledge_nodes WHERE user_id=? AND space_id=? AND node_id=?
            AND type='folder' AND archived=0
        """,
                (user_id, space_id, parent_id),
            ).fetchone()
        ):
            raise ValueError('目标目录不存在或不属于当前知识库')

    def move_node(
        self,
        user_id: str,
        node_id: str,
        parent_id: str = '',
        sort_order: int | None = None,
        *,
        relative_to: str = '',
        position: str = '',
    ) -> bool:
        parent_id = parent_id or ''
        with sqlite_transaction(self._connect()) as conn:
            # 防环检查和父节点更新必须串行化；否则两个并发移动都可能在
            # 对方提交前通过检查，最终形成 A -> B -> A。
            conn.execute('BEGIN IMMEDIATE')
            node = conn.execute(
                'SELECT * FROM knowledge_nodes WHERE user_id=? AND node_id=? AND archived=0', (user_id, node_id)
            ).fetchone()
            if not node:
                return False
            if relative_to:
                if position not in {'before', 'after'} or relative_to == node_id:
                    raise ValueError('无效的排序位置')
                siblings = [
                    row[0]
                    for row in conn.execute(
                        """
                    SELECT node_id FROM knowledge_nodes WHERE user_id=? AND space_id=? AND parent_id=? AND archived=0
                    ORDER BY sort_order, instant_key(created_at) DESC, node_id
                """,
                        (user_id, node['space_id'], node['parent_id']),
                    )
                ]
                if relative_to not in siblings or parent_id != node['parent_id']:
                    raise ValueError('只能在同一目录内调整顺序')
                siblings.remove(node_id)
                siblings.insert(siblings.index(relative_to) + int(position == 'after'), node_id)
                conn.executemany(
                    'UPDATE knowledge_nodes SET sort_order=? WHERE user_id=? AND node_id=?',
                    [(index * 10, user_id, sibling) for index, sibling in enumerate(siblings)],
                )
                conn.commit()
                return True
            if parent_id:
                # 新父节点不得是自身或自身子树，否则会形成 parent 环，
                # delete_node 的递归 CTE 将无限递归。
                subtree = conn.execute(
                    """WITH RECURSIVE descendants(node_id) AS (
                           SELECT node_id FROM knowledge_nodes
                           WHERE user_id=? AND node_id=?
                           UNION
                           SELECT child.node_id FROM knowledge_nodes child
                           JOIN descendants parent ON child.parent_id=parent.node_id
                           WHERE child.user_id=?
                       )
                       SELECT node_id FROM descendants""",
                    (user_id, node_id, user_id),
                ).fetchall()
                if any(row['node_id'] == parent_id for row in subtree):
                    raise ValueError('不能把节点移动到它自身或其子节点下')
            self._validate_node_parent(conn, user_id, node['space_id'], parent_id)
            if sort_order is None and parent_id != node['parent_id']:
                sort_order = conn.execute(
                    """
                    SELECT COALESCE(MIN(sort_order), 1010)-10 FROM knowledge_nodes
                    WHERE user_id=? AND space_id=? AND parent_id=? AND archived=0
                """,
                    (user_id, node['space_id'], parent_id),
                ).fetchone()[0]
            cur = conn.execute(
                """UPDATE knowledge_nodes
                   SET parent_id=?, sort_order=COALESCE(?, sort_order), updated_at=?
                   WHERE user_id=? AND node_id=?""",
                (parent_id, sort_order, utc_iso(), user_id, node_id),
            )
            conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _delete_documents(conn, user_id: str, doc_ids: list[str]) -> None:
        """Shared transactional cleanup for document, directory and space deletion."""
        for doc_id in doc_ids:
            conn.execute('DELETE FROM knowledge_doc_tags WHERE doc_id=?', (doc_id,))
            for table in (
                'knowledge_fts',
                'knowledge_attachments',
                'knowledge_links',
                'knowledge_doc_versions',
                'knowledge_docs',
            ):
                conn.execute(f'DELETE FROM {table} WHERE user_id=? AND doc_id=?', (user_id, doc_id))

    def delete_space(self, user_id: str, space_id: str) -> bool:
        """Delete an owned space's contents; retain the fixed shared corpus entry."""
        shared = space_id == PUBLIC_KNOWLEDGE_SPACE
        if shared != (user_id == PUBLIC_KNOWLEDGE_OWNER):
            return False
        with sqlite_transaction(self._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute(
                'SELECT 1 FROM knowledge_spaces WHERE user_id=? AND space_id=?', (user_id, space_id)
            ).fetchone():
                return False
            doc_ids = [
                row[0]
                for row in conn.execute(
                    'SELECT doc_id FROM knowledge_docs WHERE user_id=? AND space_id=?', (user_id, space_id)
                )
            ]
            self._delete_documents(conn, user_id, doc_ids)
            conn.execute('DELETE FROM knowledge_nodes WHERE user_id=? AND space_id=?', (user_id, space_id))
            if shared:
                conn.execute(
                    'UPDATE knowledge_spaces SET updated_at=? WHERE user_id=? AND space_id=?',
                    (utc_iso(), user_id, space_id),
                )
            else:
                conn.execute('DELETE FROM knowledge_spaces WHERE user_id=? AND space_id=?', (user_id, space_id))
            conn.commit()
        for doc_id in doc_ids:
            self._delete_doc_files(user_id, doc_id)
        return True

    def delete_node(self, user_id: str, node_id: str) -> bool:
        with sqlite_transaction(self._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute(
                """WITH RECURSIVE descendants(node_id, space_id) AS (
                       SELECT node_id, space_id FROM knowledge_nodes
                       WHERE user_id=? AND node_id=?
                       UNION
                       SELECT child.node_id, child.space_id
                       FROM knowledge_nodes child
                       JOIN descendants parent ON child.parent_id=parent.node_id
                           AND child.space_id=parent.space_id
                       WHERE child.user_id=?
                   )
                   SELECT node_id FROM descendants""",
                (user_id, node_id, user_id),
            ).fetchall()
            ids = [r['node_id'] for r in rows]
            if not ids:
                return False
            doc_ids = []
            for nid in ids:
                doc_ids.extend(
                    row[0]
                    for row in conn.execute(
                        'SELECT doc_id FROM knowledge_docs WHERE user_id=? AND node_id=?', (user_id, nid)
                    )
                )
            self._delete_documents(conn, user_id, doc_ids)
            conn.executemany(
                'DELETE FROM knowledge_nodes WHERE user_id=? AND node_id=?', [(user_id, nid) for nid in ids]
            )
            conn.commit()
        for doc_id in doc_ids:
            self._delete_doc_files(user_id, doc_id)
        return True

    def list_doc_ids(self, user_id: str, *, space_id: str = '', tag: str = '', limit: int = 12) -> list[str]:
        """Bounded owner-scoped inventory without loading document bodies."""
        sql = """SELECT d.doc_id FROM knowledge_docs d
                 JOIN knowledge_nodes n ON n.node_id=d.node_id
                 WHERE d.user_id=? AND n.archived=0"""
        params: list[Any] = [user_id]
        if space_id:
            sql += ' AND d.space_id=?'
            params.append(space_id)
        if tag:
            sql += """ AND EXISTS (
                SELECT 1 FROM knowledge_doc_tags dt JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                WHERE dt.doc_id=d.doc_id AND t.name=?
            )"""
            params.append(tag)
        sql += ' ORDER BY instant_key(d.updated_at) DESC, d.doc_id LIMIT ?'
        params.append(max(1, min(limit, 32)))
        with sqlite_transaction(self._connect()) as conn:
            return [row[0] for row in conn.execute(sql, params)]

    def list_docs(
        self,
        user_id: str,
        *,
        space_id: str = '',
        parent_id: str | None = None,
        tag: str = '',
        favorite: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = """SELECT d.*, n.title, n.parent_id FROM knowledge_docs d
                 JOIN knowledge_nodes n ON n.node_id=d.node_id
                 WHERE d.user_id=? AND n.archived=0"""
        params: list[Any] = [user_id]
        if space_id:
            sql += ' AND d.space_id=?'
            params.append(space_id)
        if parent_id is not None:
            sql += ' AND n.parent_id=?'
            params.append(parent_id)
        if favorite:
            sql += ' AND d.favorite=1'
        if tag:
            sql += """ AND EXISTS (
                SELECT 1 FROM knowledge_doc_tags dt JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                WHERE dt.doc_id=d.doc_id AND t.name=?
            )"""
            params.append(tag)
        sql += ' ORDER BY instant_key(d.updated_at) DESC LIMIT ?'
        params.append(limit)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            docs = [dict(r) for r in rows]
            tags_by_doc = self._tags_for_docs(conn, [doc['doc_id'] for doc in docs])
            for doc in docs:
                doc['tags'] = tags_by_doc.get(doc['doc_id'], [])
            return docs

    def search(
        self, user_id: str, query: str, *, space_id: str = '', tag: str = '', limit: int = 50
    ) -> list[dict[str, Any]]:
        fts = _fts_query(query)
        if not fts:
            return self.list_docs(user_id, space_id=space_id, tag=tag, limit=limit)
        sql = """SELECT d.*, n.title, n.parent_id, bm25(knowledge_fts) AS rank
                 FROM knowledge_fts f
                 JOIN knowledge_docs d ON d.doc_id=f.doc_id
                 JOIN knowledge_nodes n ON n.node_id=d.node_id
                 WHERE knowledge_fts MATCH ? AND d.user_id=? AND n.archived=0"""
        params: list[Any] = [fts, user_id]
        if space_id:
            sql += ' AND d.space_id=?'
            params.append(space_id)
        if tag:
            sql += """ AND EXISTS (
                SELECT 1 FROM knowledge_doc_tags dt JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                WHERE dt.doc_id=d.doc_id AND t.name=?
            )"""
            params.append(tag)
        sql += ' ORDER BY rank, instant_key(d.updated_at) DESC LIMIT ?'
        params.append(limit)
        with sqlite_transaction(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            docs = [dict(r) for r in rows]
            tags_by_doc = self._tags_for_docs(conn, [doc['doc_id'] for doc in docs])
            for doc in docs:
                doc['tags'] = tags_by_doc.get(doc['doc_id'], [])
            return docs

    def _substring_candidates(self, user_id, terms, *, space_id, limit):
        """Supplement FTS for contiguous Chinese and technical identifiers."""
        terms = sorted(
            {
                term
                for term in terms
                if len(term) >= 2 and (re.search(r'[\u4e00-\u9fff]', term) or re.fullmatch(r'[a-z0-9_.:+-]+', term))
            },
            key=lambda term: (-len(term), term),
        )[:4]
        if not terms:
            return []
        sql = """SELECT d.doc_id FROM knowledge_docs d
                 JOIN knowledge_nodes n ON n.node_id=d.node_id
                 WHERE d.user_id=? AND n.archived=0"""
        params = [user_id]
        if space_id:
            sql += ' AND d.space_id=?'
            params.append(space_id)
        field = "lower(n.title || ' ' || coalesce(d.raw_content,'') || ' ' || coalesce(d.content_md,''))"
        sql += ' AND (' + ' OR '.join(f'instr({field}, ?) > 0' for _ in terms) + ')'
        sql += ' ORDER BY instant_key(d.updated_at) DESC, d.doc_id LIMIT ?'
        with sqlite_transaction(self._connect()) as conn:
            ids = [row[0] for row in conn.execute(sql, [*params, *terms, limit])]
        return [doc for key in ids if (doc := self.get_doc(user_id, key))]

    def retrieve_contexts(
        self,
        user_id: str,
        query: str,
        *,
        space_id: str = '',
        limit: int = 6,
        window: int = PASSAGE_SIZE,
        exclude_document=None,
        per_document: int = 3,
    ) -> list[dict[str, Any]]:
        """Rank actual redacted passages, retaining multiple sections per document."""
        terms = search_terms(query)
        if not terms or limit < 1:
            return []
        candidate_limit = max(12, min(limit * 4, 50))
        docs = self.search(user_id, query, space_id=space_id, limit=candidate_limit)
        extra = self._substring_candidates(user_id, terms, space_id=space_id, limit=candidate_limit)
        unique = {}
        for doc in [*docs, *extra]:
            unique.setdefault(doc['doc_id'], doc)
        docs = list(unique.values())
        ranked = []
        for doc_rank, doc in enumerate(docs):
            if exclude_document is not None and exclude_document(doc):
                continue
            if space_id and doc['space_id'] != space_id:
                continue
            full = redact_sensitive_text(
                str(doc.get('raw_content') or doc.get('content_md') or doc.get('summary') or '')
            )
            title = redact_sensitive_text(str(doc.get('title') or ''))
            title_score, _, title_exact = passage_match(title, '', query, terms)
            candidates = []
            for passage in split_document(full, size=window, overlap=min(200, window // 5)):
                snippet = full[passage.start : passage.end]
                score, matched, exact = passage_match(snippet, passage.heading, query, terms)
                if score > 0:
                    candidates.append((score, passage, matched, exact))
                elif not candidates and passage.start == 0 and title_score:
                    candidates.append((0.01, passage, [], False))
            candidates.sort(key=lambda row: (-row[0], row[1].start))
            for score, passage, matched, exact in candidates[: max(1, min(per_document, 12))]:
                ranked.append(
                    (
                        -(score + min(title_score, 2)),
                        doc_rank,
                        passage.start,
                        {
                            'doc_id': doc['doc_id'],
                            'title': title,
                            'space_id': doc['space_id'],
                            'snippet': full[passage.start : passage.end],
                            'heading_path': passage.heading,
                            'matched_terms': matched,
                            'exact_match': exact or title_exact,
                            'start_char': passage.start,
                            'end_char': passage.end,
                            'offset_basis': 'redacted_document',
                            'updated_at': doc.get('updated_at') or '',
                        },
                    )
                )
        ranked.sort(key=lambda row: row[:3])
        return [row[3] for row in ranked[:limit]]

    def list_tags(self, user_id: str, *, space_id: str = '') -> list[dict[str, Any]]:
        with sqlite_transaction(self._connect()) as conn:
            if space_id:
                rows = conn.execute(
                    """SELECT t.name AS tag, COUNT(dt.doc_id) AS count
                       FROM knowledge_tags t
                       JOIN knowledge_doc_tags dt ON dt.tag_id=t.tag_id
                       JOIN knowledge_docs d ON d.doc_id=dt.doc_id AND d.user_id=t.user_id
                       WHERE t.user_id=? AND d.space_id=?
                       GROUP BY t.name
                       ORDER BY count DESC, t.name""",
                    (user_id, space_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT t.name AS tag, COUNT(dt.doc_id) AS count
                       FROM knowledge_tags t
                       JOIN knowledge_doc_tags dt ON dt.tag_id=t.tag_id
                       WHERE t.user_id=?
                       GROUP BY t.name
                       ORDER BY count DESC, t.name""",
                    (user_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def registered_import_grants(self, owner_id: str) -> set[str]:
        if not owner_id:
            return set()
        with sqlite_transaction(self._connect()) as conn:
            return {
                row['doc_id']
                for row in conn.execute(
                    'SELECT doc_id FROM knowledge_owner_import_grants WHERE owner_id=?',
                    (owner_id,),
                )
            }

    def approve_import_grant(
        self,
        owner_id: str,
        doc_id: str,
        content_hash: str,
        *,
        model_catalog_hash: str | None = None,
    ) -> None:
        fingerprint = model_catalog_fingerprint()
        if model_catalog_hash is not None and fingerprint != model_catalog_hash:
            raise ValueError('The model catalog changed during import')
        if not owner_id or not doc_id or not fingerprint:
            raise ValueError('Owner, document and configured model catalog required')
        with sqlite_transaction(self._connect()) as conn:
            conn.execute(
                'INSERT OR REPLACE INTO knowledge_owner_import_grants VALUES (?,?,?,?,?)',
                (owner_id, doc_id, content_hash, fingerprint, utc_iso(timespec='auto', zulu=False)),
            )

    def approved_import_grants(
        self,
        owner_id: str,
        *,
        model_catalog_hash: str | None = None,
    ) -> dict[str, str]:
        if not owner_id:
            return {}
        try:
            fingerprint = model_catalog_fingerprint()
            if model_catalog_hash is not None and fingerprint != model_catalog_hash:
                return {}
            if not fingerprint:
                return {}
            with sqlite_transaction(self._connect()) as conn:
                return {
                    row['doc_id']: row['content_hash']
                    for row in conn.execute(
                        'SELECT doc_id, content_hash FROM knowledge_owner_import_grants '
                        'WHERE owner_id=? AND model_catalog_hash=?',
                        (owner_id, fingerprint),
                    )
                }
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return {}

    def add_attachment(
        self,
        user_id: str,
        doc_id: str,
        *,
        source_path: str,
        original_name: str,
        mime: str = '',
        extracted_text: str = '',
    ) -> dict[str, Any]:
        doc = self.get_doc(user_id, doc_id)
        if not doc:
            raise ValueError('文档不存在')
        if doc['read_only']:
            raise ImportedDocumentReadOnlyError('导入文档不能追加附件，请上传新版本')
        att_id = _id('att')
        safe_name = os.path.basename(original_name) or 'attachment'
        record = {
            'attachment_id': att_id,
            'user_id': user_id,
            'doc_id': doc_id,
            'original_name': safe_name,
            'path': '',
            'mime': mime,
            'size': 0,
            'sha256': '',
            'extracted_text': extracted_text,
            'created_at': utc_iso(),
        }
        with self._original_transaction() as (conn, created_files):
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute(
                """SELECT d.*, n.archived FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
                                      WHERE d.user_id=? AND d.doc_id=? AND n.archived=0""",
                (user_id, doc_id),
            ).fetchone()
            if not current:
                raise ValueError('文档不存在')
            if is_imported_document({**dict(current), 'tags': self._doc_tags(conn, doc_id)}):
                raise ImportedDocumentReadOnlyError('导入文档不能追加附件，请上传新版本')
            version_no = self._next_version_no(conn, user_id, doc_id)
            dest_dir = self.attachment_dir / doc_id / f'v{version_no}'
            dest_dir.mkdir(parents=True, exist_ok=True)
            disk_name = _sanitize_storage_filename(safe_name, fallback='attachment')
            dest = _unique_destination(dest_dir, disk_name)
            record['path'] = str(dest)
            created_files.append(dest)
            shutil.copyfile(source_path, dest)
            record['size'] = dest.stat().st_size
            record['sha256'] = file_sha256(dest)
            conn.execute(
                """INSERT INTO knowledge_attachments
                   (attachment_id, user_id, doc_id, original_name, path, mime, size, extracted_text, created_at, sha256)
                   VALUES (:attachment_id, :user_id, :doc_id, :original_name, :path, :mime, :size, :extracted_text, :created_at, :sha256)""",
                record,
            )
            conn.execute(
                'UPDATE knowledge_docs SET updated_at=? WHERE user_id=? AND doc_id=?', (utc_iso(), user_id, doc_id)
            )
            self._update_attachment_revision(conn, user_id, doc_id)
            self._replace_fts(conn, doc_id)
            self._save_version(conn, user_id, doc_id)
            conn.commit()
        record.pop('user_id', None)
        record.pop('path', None)
        return record

    def _replace_tags(self, conn: sqlite3.Connection, user_id: str, doc_id: str, tags: list[str]) -> None:
        conn.execute('DELETE FROM knowledge_doc_tags WHERE doc_id=?', (doc_id,))
        for name in tags:
            tag_id = _id('tag')
            conn.execute(
                'INSERT OR IGNORE INTO knowledge_tags (tag_id, user_id, name) VALUES (?, ?, ?)',
                (tag_id, user_id, name),
            )
            row = conn.execute(
                'SELECT tag_id FROM knowledge_tags WHERE user_id=? AND name=?',
                (user_id, name),
            ).fetchone()
            if row:
                conn.execute(
                    'INSERT OR IGNORE INTO knowledge_doc_tags (doc_id, tag_id) VALUES (?, ?)',
                    (doc_id, row['tag_id']),
                )

    def _replace_links(self, conn: sqlite3.Connection, user_id: str, doc_id: str, links: list[dict[str, Any]]) -> None:
        conn.execute('DELETE FROM knowledge_links WHERE doc_id=?', (doc_id,))
        for link in links:
            target_type = str(link.get('target_type') or '').strip()
            target_id = str(link.get('target_id') or '').strip()
            if not target_type or not target_id:
                continue
            conn.execute(
                """INSERT INTO knowledge_links
                   (link_id, user_id, doc_id, target_type, target_id, title, url, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    _id('lnk'),
                    user_id,
                    doc_id,
                    target_type[:60],
                    target_id[:200],
                    str(link.get('title') or '')[:200],
                    str(link.get('url') or '')[:500],
                    utc_iso(),
                ),
            )

    def _replace_fts(self, conn: sqlite3.Connection, doc_id: str) -> None:
        row = conn.execute(
            """SELECT d.doc_id, d.user_id, d.space_id, n.title, d.content_md, d.raw_content, d.summary
               FROM knowledge_docs d JOIN knowledge_nodes n ON n.node_id=d.node_id
               WHERE d.doc_id=?""",
            (doc_id,),
        ).fetchone()
        if not row:
            return
        tags = ' '.join(self._doc_tags(conn, doc_id))
        attachments = ' '.join(
            r['extracted_text'] or r['original_name'] or ''
            for r in conn.execute(
                """SELECT original_name, extracted_text FROM knowledge_attachments WHERE doc_id=? AND active=1
                   AND attachment_id NOT IN (SELECT original_attachment_id FROM knowledge_doc_versions
                       WHERE doc_id=knowledge_attachments.doc_id AND original_attachment_id != '')
                   AND attachment_id NOT IN (SELECT original_attachment_id FROM knowledge_docs
                       WHERE doc_id=knowledge_attachments.doc_id AND original_attachment_id != '')""",
                (doc_id,),
            ).fetchall()
        )
        links = ' '.join(
            f'{r["target_type"]} {r["target_id"]} {r["title"] or ""}'
            for r in conn.execute(
                'SELECT target_type, target_id, title FROM knowledge_links WHERE doc_id=?',
                (doc_id,),
            ).fetchall()
        )
        conn.execute('DELETE FROM knowledge_fts WHERE doc_id=?', (doc_id,))
        conn.execute(
            """INSERT INTO knowledge_fts
               (doc_id, user_id, space_id, title, content_md, raw_content, summary, tags, attachments, links)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row['doc_id'],
                row['user_id'],
                row['space_id'],
                row['title'] or '',
                row['content_md'] or '',
                row['raw_content'] or '',
                row['summary'] or '',
                tags,
                attachments,
                links,
            ),
        )

    def _tags_for_docs(self, conn: sqlite3.Connection, doc_ids: list[str]) -> dict[str, list[str]]:
        """单次查询批量取回多文档的标签，避免 list/search 中的 N+1 查询。"""
        if not doc_ids:
            return {}
        placeholders = ','.join('?' for _ in doc_ids)
        rows = conn.execute(
            f"""SELECT dt.doc_id AS doc_id, t.name AS name
                FROM knowledge_doc_tags dt
                JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                WHERE dt.doc_id IN ({placeholders})""",
            doc_ids,
        ).fetchall()
        result: dict[str, list[str]] = {doc_id: [] for doc_id in doc_ids}
        for r in rows:
            result[r['doc_id']].append(r['name'])
        for names in result.values():
            names.sort()
        return result

    def _doc_tags(self, conn: sqlite3.Connection, doc_id: str) -> list[str]:
        return [
            r['name']
            for r in conn.execute(
                """SELECT t.name FROM knowledge_doc_tags dt
                   JOIN knowledge_tags t ON t.tag_id=dt.tag_id
                   WHERE dt.doc_id=? ORDER BY t.name""",
                (doc_id,),
            ).fetchall()
        ]

    def _doc_links(self, conn: sqlite3.Connection, doc_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in conn.execute(
                'SELECT link_id, target_type, target_id, title, url FROM knowledge_links WHERE doc_id=? ORDER BY instant_key(created_at)',
                (doc_id,),
            ).fetchall()
        ]

    def _doc_attachments(self, conn: sqlite3.Connection, doc_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in conn.execute(
                'SELECT attachment_id, original_name, mime, size, created_at, sha256 FROM knowledge_attachments WHERE doc_id=? AND active=1 ORDER BY instant_key(created_at), attachment_id',
                (doc_id,),
            ).fetchall()
        ]

    def _delete_doc_files(self, user_id: str, doc_id: str) -> None:
        del user_id
        target = self.attachment_dir / doc_id
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
