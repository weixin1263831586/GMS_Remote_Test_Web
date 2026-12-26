"""CRUD layer for the internal Redmine knowledge base.

Composes with :class:`KnowledgeSchemaMixin`. All JSON columns are stored with
``ensure_ascii=False`` and decoded back to Python objects on read.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from typing import Any

from foundation.observability.timestamps import utc_iso

from ..utils import build_search_fts_query
from .schema import KnowledgeSchemaMixin


logger = logging.getLogger(__name__)


class RedmineKnowledgeDB(KnowledgeSchemaMixin):
    """SQLite repository for the Redmine knowledge base."""

    # case_facts

    def upsert_case_fact(self, payload: dict[str, Any], *, merge_missing: bool = False) -> None:
        """Insert or update one case fact.

        ``merge_missing=True``（non-destructive merge）：已有记录中的非空
        字段优先——本次 payload 中为空的字段保留原值，而不是被整行
        INSERT OR REPLACE 清空。用于晨报 AI 结果落库：AI 结论覆盖结论性
        字段（根因/方案/验证），但不降级已有 Redmine 事实与历史方案。
        """
        issue_id = int(payload.get("issue_id") or 0)
        if not issue_id:
            raise ValueError("case_fact requires issue_id")
        now = utc_iso()
        # Hold the write lock across the read, merge and write.
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM redmine_case_facts WHERE issue_id=?", (issue_id,)
            ).fetchone()
            existing = self._decode_row(row) if row else {}
            if merge_missing and existing:
                payload = self._merge_case_fact_payload(payload, existing)
            created_at = existing.get("created_at") or now
            fields = {
                "issue_id": issue_id,
                "subject": payload.get("subject") or "",
                "status_name": payload.get("status_name") or "",
                "assigned_to_name": payload.get("assigned_to_name") or "",
                "project_name": payload.get("project_name") or "",
                "category": payload.get("category") or "",
                "chip_platform": payload.get("chip_platform") or "",
                "android_version": payload.get("android_version") or "",
                "certification_type": payload.get("certification_type") or "",
                "module": payload.get("module") or "",
                "product_form": payload.get("product_form") or "",
                "region": payload.get("region") or "",
                "error_signature": payload.get("error_signature") or "",
                "problem_summary": payload.get("problem_summary") or "",
                "symptoms_json": self._json_value(payload.get("symptoms") or payload.get("symptoms_json") or []),
                "root_cause": payload.get("root_cause") or "",
                "solution": payload.get("solution") or "",
                "verification": payload.get("verification") or "",
                "reply_template": payload.get("reply_template") or "",
                "keywords_json": self._json_value(payload.get("keywords") or payload.get("keywords_json") or []),
                "evidence_json": self._json_value(payload.get("evidence") or payload.get("evidence_json") or {}),
                "doc_excerpt": payload.get("doc_excerpt") or "",
                "confidence": float(payload.get("confidence") or 0),
                "source_quality": payload.get("source_quality") or "",
                "created_at": created_at,
                "updated_at": now,
            }
            columns = ", ".join(fields.keys())
            placeholders = ", ".join("?" for _ in fields)
            conn.execute(
                f"INSERT OR REPLACE INTO redmine_case_facts ({columns}) VALUES ({placeholders})",
                tuple(fields.values()),
            )
            self._replace_fts(conn, fields)

    # merge 时允许"保留已有非空值"的列（Redmine 事实 + 结论性文本）。
    _MERGE_TEXT_COLUMNS = (
        "subject", "status_name", "assigned_to_name", "project_name",
        "category", "chip_platform", "android_version", "certification_type",
        "module", "product_form", "region", "error_signature",
        "problem_summary", "root_cause", "solution", "verification",
        "reply_template", "doc_excerpt",
    )

    @classmethod
    def _merge_case_fact_payload(
        cls, payload: dict[str, Any], existing: dict[str, Any]
    ) -> dict[str, Any]:
        """本次为空的文本字段保留已有值；已有症状/关键词/证据一并保留。

        existing 来自 ``_decode_row``：JSON 列已解码，键名带 ``_json``
        后缀（``keywords_json`` / ``evidence_json`` / ``symptoms_json``），
        不是 ``keywords`` / ``evidence``（回归：旧写法读不到已有集合，
        导致 merge 后三列被清空）。
        """
        merged = dict(payload)
        for key in cls._MERGE_TEXT_COLUMNS:
            if not str(merged.get(key) or "").strip():
                merged[key] = existing.get(key) or ""
        # error_signature 是领域事实，provenance 占位符（历史版本写入的
        # "daily-brief:<date>"）不得覆盖已有真实签名。
        incoming_signature = str(merged.get("error_signature") or "").strip()
        existing_signature = str(existing.get("error_signature") or "").strip()
        if (
            incoming_signature.startswith("daily-brief:")
            and existing_signature
            and not existing_signature.startswith("daily-brief:")
        ):
            merged["error_signature"] = existing_signature
        # 集合字段 union/dedupe：新 evidence/keywords 非空
        # 时不再整体覆盖已有集合——dict 做 key 级合并（list 值保序去重
        # 合并），list 做保序去重；只有 payload 为空才整体保留已有值。
        for payload_key, existing_key in (
            ("keywords", "keywords_json"),
            ("evidence", "evidence_json"),
            ("symptoms", "symptoms_json"),
        ):
            incoming = merged.get(payload_key)
            existing_value = existing.get(existing_key)
            if not incoming and existing_value:
                merged[payload_key] = existing_value
            elif incoming and existing_value:
                merged[payload_key] = cls._union_collections(
                    incoming, existing_value
                )
        # 质量分与结论绑定：根因（或方案）被新 AI 结论替换时，置信度必须
        # 跟着替换值走，不能继承旧结论的高置信度（回归：verified 根因被
        # AI 猜测覆盖后 confidence 仍是 1.0）。
        try:
            old_conf = float(existing.get("confidence") or 0)
        except (TypeError, ValueError):
            old_conf = 0.0
        try:
            new_conf = float(merged.get("confidence") or 0)
        except (TypeError, ValueError):
            new_conf = 0.0
        if cls._conclusion_replaced(payload, existing):
            merged["confidence"] = new_conf
        else:
            merged["confidence"] = max(old_conf, new_conf)
        # 质量标签仲裁：save-case 恒带 "daily_brief_ai"，
        # 不能覆盖批量导入得到的更高分级（"high" 等）——否则一次晨报保存
        # 就把已有质量分级降级。仅当新来源质量更高时才更新。
        merged["source_quality"] = cls._better_source_quality(
            str(payload.get("source_quality") or ""),
            str(existing.get("source_quality") or ""),
        )
        return merged

    # 质量分级从高到低；跨级保存只升不降。
    _SOURCE_QUALITY_RANK = ("high", "medium", "daily_brief_ai", "low", "")

    @classmethod
    def _better_source_quality(cls, incoming: str, existing: str) -> str:
        incoming_rank = (
            cls._SOURCE_QUALITY_RANK.index(incoming)
            if incoming in cls._SOURCE_QUALITY_RANK else len(cls._SOURCE_QUALITY_RANK)
        )
        existing_rank = (
            cls._SOURCE_QUALITY_RANK.index(existing)
            if existing in cls._SOURCE_QUALITY_RANK else len(cls._SOURCE_QUALITY_RANK)
        )
        # 未知标签按中性处理：incoming 非空即采纳（保持向后兼容），
        # 已有已知分级不被未知标签覆盖。
        if incoming and existing_rank < len(cls._SOURCE_QUALITY_RANK) and incoming_rank == len(cls._SOURCE_QUALITY_RANK):
            return existing
        return incoming if incoming_rank <= existing_rank or not existing else existing

    @staticmethod
    def _conclusion_replaced(
        payload: dict[str, Any], existing: dict[str, Any]
    ) -> bool:
        """新 payload 是否携带非空结论字段并替换了已有结论。"""
        for key in ("root_cause", "solution"):
            incoming = str(payload.get(key) or "").strip()
            if incoming and incoming != str(existing.get(key) or "").strip():
                return True
        return False

    @staticmethod
    def _dedupe_list(items: list) -> list:
        """保序去重；dict/list 成员按稳定 JSON 形态判重。"""
        seen: set[str] = set()
        result = []
        for item in items:
            marker = (
                json.dumps(item, ensure_ascii=False, sort_keys=True)
                if isinstance(item, (dict, list))
                else str(item)
            )
            if marker in seen:
                continue
            seen.add(marker)
            result.append(item)
        return result

    @classmethod
    def _union_collections(cls, incoming: Any, existing_value: Any) -> Any:
        """集合字段合并：union/dedupe 而非整体覆盖。

        - dict：key 级合并；同 key 且双方都是 list 时保序去重合并
          （多轮晨报的 ``daily_brief_evidence`` 逐轮累积，旧证据不丢），
          其余同 key 值由新值更新；
        - list：existing 在前、incoming 在后保序去重；
        - 形状不兼容时保留 incoming（调用方语义：新值可用）。
        """
        if isinstance(incoming, dict) and isinstance(existing_value, dict):
            merged_dict = dict(existing_value)
            for key, value in incoming.items():
                old_value = merged_dict.get(key)
                if isinstance(old_value, list) and isinstance(value, list):
                    merged_dict[key] = cls._dedupe_list(old_value + value)
                else:
                    merged_dict[key] = value
            return merged_dict
        if isinstance(incoming, list) and isinstance(existing_value, list):
            return cls._dedupe_list(existing_value + incoming)
        return incoming

    def _replace_fts(self, conn: sqlite3.Connection, fields: dict[str, Any]) -> None:
        try:
            conn.execute("DELETE FROM redmine_case_facts_fts WHERE issue_id=?", (fields["issue_id"],))
            conn.execute(
                """
                INSERT INTO redmine_case_facts_fts
                (issue_id, subject, problem_summary, error_signature, root_cause, solution, keywords)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fields["issue_id"],
                    fields["subject"],
                    fields["problem_summary"],
                    fields["error_signature"],
                    fields["root_cause"],
                    fields["solution"],
                    " ".join(self._decode_list(fields["keywords_json"])),
                ),
            )
        except sqlite3.OperationalError as exc:
            if str(exc).lower() == "no such table: redmine_case_facts_fts":
                return  # FTS5 is optional; search falls back to LIKE.
            raise  # Roll back the caller's case and index transaction.

    @staticmethod
    def _decode_list(value: Any) -> list:
        if isinstance(value, list):
            return value
        try:
            data = json.loads(value) if value else []
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def get_case_fact(self, issue_id: int) -> dict[str, Any] | None:
        with closing(self.connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_case_facts WHERE issue_id=?", (int(issue_id),)
            ).fetchone()
        return self._decode_row(row) if row else None

    def get_case_facts_for_issue_ids(self, issue_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Batch fetch case facts keyed by issue_id (single query).

        Replaces N per-row ``get_case_fact`` calls on list endpoints (N+1 → 1).
        """
        ids = [int(i) for i in (issue_ids or []) if i]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(
                f"SELECT * FROM redmine_case_facts WHERE issue_id IN ({placeholders})",
                ids,
            ).fetchall()
        return {
            int((decoded := self._decode_row(row))["issue_id"]): decoded
            for row in rows
        }

    def list_case_facts(self, limit: int = 50, offset: int = 0, module: str = "", search: str = "") -> list[dict[str, Any]]:
        clauses, params = self._build_facts_where(module, search)
        sql = f"SELECT * FROM redmine_case_facts {clauses} ORDER BY issue_id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(limit, 500)), max(0, offset)])
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_row(row) for row in rows]

    def count_case_facts(self, module: str = "", search: str = "") -> int:
        clauses, params = self._build_facts_where(module, search)
        with closing(self.connect()) as conn, conn:
            row = conn.execute(f"SELECT COUNT(*) AS c FROM redmine_case_facts {clauses}", params).fetchone()
        return int(row["c"] if row else 0)

    def _build_facts_where(self, module: str, search: str) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if module:
            clauses.append("module=?")
            params.append(module)
        if search:
            like = f"%{search[:80]}%"
            clauses.append("(subject LIKE ? OR error_signature LIKE ? OR problem_summary LIKE ? OR keywords_json LIKE ?)")
            params.extend([like, like, like, like])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def search_case_facts(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        with closing(self.connect()) as conn, conn:
            try:
                rows = conn.execute(
                    """
                    SELECT f.*, bm25(redmine_case_facts_fts) AS rank
                    FROM redmine_case_facts_fts t
                    JOIN redmine_case_facts f ON f.issue_id = t.issue_id
                    WHERE redmine_case_facts_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (build_search_fts_query(query), limit),
                ).fetchall()
            except Exception:
                like = f"%{query[:80]}%"
                rows = conn.execute(
                    """
                    SELECT * FROM redmine_case_facts
                    WHERE subject LIKE ? OR error_signature LIKE ? OR problem_summary LIKE ?
                       OR root_cause LIKE ? OR solution LIKE ?
                    ORDER BY issue_id DESC LIMIT ?
                    """,
                    (like, like, like, like, like, limit),
                ).fetchall()
        return [self._decode_row(row) for row in rows]

    # mature_cases

    def upsert_mature_case(self, payload: dict[str, Any]) -> int:
        case_id = payload.get("case_id")
        now = utc_iso()
        fields = {
            "title": payload.get("title") or "",
            "status": payload.get("status") or "draft",
            "canonical_error_signature": payload.get("canonical_error_signature") or "",
            "chip_platform": payload.get("chip_platform") or "",
            "android_version": payload.get("android_version") or "",
            "certification_type": payload.get("certification_type") or "",
            "module": payload.get("module") or "",
            "product_form": payload.get("product_form") or "",
            "region": payload.get("region") or "",
            "problem_summary": payload.get("problem_summary") or "",
            "scope_json": self._json_value(payload.get("scope") or payload.get("scope_json") or {}),
            "symptoms_json": self._json_value(payload.get("symptoms") or payload.get("symptoms_json") or []),
            "root_cause": payload.get("root_cause") or "",
            "solution_json": self._json_value(payload.get("solution") if isinstance(payload.get("solution"), dict) else (payload.get("solution_json") or {})),
            "notes_json": self._json_value(payload.get("notes") or payload.get("notes_json") or []),
            "rules_json": self._json_value(payload.get("rules") or payload.get("rules_json") or []),
            "reply_template": payload.get("reply_template") or "",
            "source_issue_ids_json": self._json_value(payload.get("source_issue_ids") or payload.get("source_issue_ids_json") or []),
            "evidence_json": self._json_value(payload.get("evidence") or payload.get("evidence_json") or {}),
            "keywords_json": self._json_value(payload.get("keywords") or payload.get("keywords_json") or []),
            "confidence": float(payload.get("confidence") or 0),
            "updated_at": now,
        }
        with closing(self.connect()) as conn, conn:
            if case_id:
                existing = conn.execute(
                    "SELECT created_at FROM redmine_mature_cases WHERE case_id=?", (int(case_id),)
                ).fetchone()
                fields["created_at"] = (existing["created_at"] if existing else now)
                columns = ", ".join(f"{k}=?" for k in fields)
                conn.execute(
                    f"UPDATE redmine_mature_cases SET {columns} WHERE case_id=?",
                    (*fields.values(), int(case_id)),
                )
            else:
                fields["created_at"] = now
                columns = ", ".join(fields.keys())
                placeholders = ", ".join("?" for _ in fields)
                cur = conn.execute(
                    f"INSERT INTO redmine_mature_cases ({columns}) VALUES ({placeholders})",
                    tuple(fields.values()),
                )
                case_id = cur.lastrowid
        return int(case_id or 0)

    def get_mature_case(self, case_id: int) -> dict[str, Any] | None:
        with closing(self.connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_mature_cases WHERE case_id=?", (int(case_id),)
            ).fetchone()
        return self._decode_row(row, default_obj=True) if row else None

    def list_mature_cases(self, limit: int = 50, offset: int = 0, status: str = "", search: str = "") -> list[dict[str, Any]]:
        clauses, params = self._build_cases_where(status, search)
        sql = f"SELECT * FROM redmine_mature_cases {clauses} ORDER BY case_id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(limit, 500)), max(0, offset)])
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_row(row, default_obj=True) for row in rows]

    def count_mature_cases(self, status: str = "", search: str = "") -> int:
        clauses, params = self._build_cases_where(status, search)
        with closing(self.connect()) as conn, conn:
            row = conn.execute(f"SELECT COUNT(*) AS c FROM redmine_mature_cases {clauses}", params).fetchone()
        return int(row["c"] if row else 0)

    def _build_cases_where(self, status: str, search: str) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if search:
            like = f"%{search[:80]}%"
            clauses.append("(title LIKE ? OR problem_summary LIKE ? OR canonical_error_signature LIKE ? OR keywords_json LIKE ?)")
            params.extend([like, like, like, like])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def approve_mature_case(self, case_id: int, approved_by: str) -> bool:
        with closing(self.connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE redmine_mature_cases
                SET status='approved', approved_by=?, approved_at=?, updated_at=?
                WHERE case_id=?
                """,
                (approved_by, utc_iso(), utc_iso(), int(case_id)),
            )
            return cur.rowcount > 0

    # case_issue_links

    def link_case_issue(self, case_id: int, issue_id: int, score: float = 0, reason: str = "", evidence: dict | None = None) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO redmine_case_issue_links (case_id, issue_id, score, reason, evidence_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id, issue_id) DO UPDATE SET
                    score=excluded.score, reason=excluded.reason, evidence_json=excluded.evidence_json
                """,
                (int(case_id), int(issue_id), float(score or 0), reason, self._json_value(evidence or {}), utc_iso()),
            )

    def list_links_for_case(self, case_id: int) -> list[dict[str, Any]]:
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_case_issue_links WHERE case_id=? ORDER BY score DESC",
                (int(case_id),),
            ).fetchall()
        return [self._decode_row(row, default_obj=True) for row in rows]

    def list_links_for_issue(self, issue_id: int) -> list[dict[str, Any]]:
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_case_issue_links WHERE issue_id=? ORDER BY score DESC",
                (int(issue_id),),
            ).fetchall()
        return [self._decode_row(row, default_obj=True) for row in rows]

    # reference_outputs

    def insert_reference_output(self, issue_id: int, source: str, payload: dict[str, Any]) -> int:
        now = utc_iso()
        with closing(self.connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO redmine_reference_outputs
                (issue_id, source, title, markdown, structured_json, raw_output, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(issue_id),
                    source,
                    payload.get("title") or "",
                    payload.get("markdown") or "",
                    self._json_value(payload.get("structured_json") or payload.get("structured") or {}),
                    payload.get("raw_output") or "",
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_reference_outputs(self, issue_id: int) -> list[dict[str, Any]]:
        with closing(self.connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM redmine_reference_outputs WHERE issue_id=? ORDER BY id DESC",
                (int(issue_id),),
            ).fetchall()
        return [self._decode_row(row, default_obj=True) for row in rows]

    # case_evaluations

    def insert_case_evaluation(self, issue_id: int, payload: dict[str, Any]) -> int:
        with closing(self.connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO redmine_case_evaluations
                (issue_id, internal_case_json, reference_case_json, score,
                 missing_fields_json, mismatch_fields_json, suggestions_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(issue_id),
                    self._json_value(payload.get("internal_case") or payload.get("internal_case_json") or {}),
                    self._json_value(payload.get("reference_case") or payload.get("reference_case_json") or {}),
                    float(payload.get("score") or 0),
                    self._json_value(payload.get("missing_fields") or payload.get("missing_fields_json") or []),
                    self._json_value(payload.get("mismatch_fields") or payload.get("mismatch_fields_json") or []),
                    self._json_value(payload.get("suggestions") or payload.get("suggestions_json") or []),
                    utc_iso(),
                ),
            )
            return int(cur.lastrowid or 0)

    def get_latest_case_evaluation(self, issue_id: int) -> dict[str, Any] | None:
        with closing(self.connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM redmine_case_evaluations WHERE issue_id=? ORDER BY id DESC LIMIT 1",
                (int(issue_id),),
            ).fetchone()
        return self._decode_row(row, default_obj=True) if row else None

    # internal_issue_links

    def insert_internal_issue_link(self, payload: dict[str, Any]) -> int:
        with closing(self.connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO redmine_internal_issue_links
                (source_issue_id, case_id, internal_issue_id, created_by, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.get("source_issue_id"),
                    payload.get("case_id"),
                    int(payload.get("internal_issue_id") or 0),
                    payload.get("created_by") or "",
                    self._json_value(payload.get("payload") or payload.get("payload_json") or {}),
                    utc_iso(),
                ),
            )
            return int(cur.lastrowid or 0)
