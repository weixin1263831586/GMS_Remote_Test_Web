from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from foundation.database import sqlite_transaction
from foundation.timestamps import as_utc, instant_order_key, try_parse_utc

from ..users import (
    NON_ACTIONABLE_STATUS_NAMES,
    RESOLVED_STATUS_NAMES,
    _looks_like_report_attachment,
    _looks_like_rk_actor,
    _name_matches_keys,
    _now,
    _sorted_slice,
    _time_key,
    name_keys,
    norm_name,
)


def _dedupe_display_names(names: list[str]) -> list[str]:
    """Keep one display name per person, drop emails."""
    fallback = [n for n in names if n]
    persons = [n for n in fallback if "@" not in n]
    if not persons:
        return fallback
    seen: set[str] = set()
    result: list[str] = []
    # 按带空格优先排序：含空格的写法排在前面，作为该人的规范显示名。
    for name in sorted(persons, key=lambda s: (" " not in s, s)):
        compact = name.replace(" ", "")  # 去空格归一键
        if compact in seen:
            continue
        seen.add(compact)
        result.append(name)
    return result or fallback


class RepositoryQueryMixin:
    def upsert_issue(self, issue: dict[str, Any]) -> None:
        with sqlite_transaction(self.connect()) as conn:
            self._upsert_issue(conn, issue)

    def merge_issue_snapshots(self, issues: list[dict[str, Any]], *, resolved: bool = False) -> bool:
        snapshots = [issue for issue in issues if isinstance(issue, dict) and issue.get("issue_id")]
        if not snapshots:
            return False
        with sqlite_transaction(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for issue in snapshots:
                row = conn.execute(
                    "SELECT * FROM redmine_agent_issues WHERE issue_id=?", (int(issue["issue_id"]),),
                ).fetchone()
                payload = self._decode_row(row) if row else {}
                payload.update({key: value for key, value in issue.items() if value is not None})
                if resolved:
                    payload["is_resolved"] = 1
                self._upsert_issue(conn, payload)
        return True

    def _upsert_issue(self, conn, issue: dict[str, Any]) -> None:
        payload = dict(issue)
        payload["last_scanned_at"] = payload.get("last_scanned_at") or _now()
        json_fields = {"journals_json", "attachments_json", "failures_json", "references_json", "ai_json"}
        for key in json_fields:
            payload[key] = self._json_value(payload.get(key, [] if key != "ai_json" else {}))
        columns = [
            "issue_id", "run_id", "subject", "status_name", "priority_name", "project_name",
            "tracker_name", "author_name", "assigned_to_name", "created_on", "updated_on",
            "description", "journals_json", "attachments_json", "failures_json",
            "references_json", "ai_json", "summary", "reply_draft", "doc_path",
            "doc_content", "analysis_status", "error", "last_scanned_at",
            "error_info", "error_analysis", "solution", "patch_direction",
            "category", "is_resolved", "scan_count",
            "soc_platform", "android_version", "fixed_version", "component",
            "start_date", "due_date", "closed_on", "done_ratio",
        ]
        values = [payload.get(col) for col in columns]
        updates = ", ".join(f"{col}=excluded.{col}" for col in columns if col != "issue_id")
        conn.execute(
            f"""
            INSERT INTO redmine_agent_issues ({", ".join(columns)})
            VALUES ({", ".join("?" for _ in columns)})
            ON CONFLICT(issue_id) DO UPDATE SET {updates}
            """,
            values,
        )
        self._replace_fts(conn, payload)

    def update_issue_subjects(self, subjects: dict[int, str]) -> int:
        """Subject-only refresh of the local Redmine mirror.

        返回标题真正发生变化的条数；未镜像的单号跳过（镜像由同步任务负责）。
        subject 参与 FTS 索引，变化时同步重建该行索引。
        """
        changed = 0
        with sqlite_transaction(self.connect()) as conn:
            for issue_id, subject in subjects.items():
                subject = str(subject or "").strip()
                if not subject:
                    continue
                row = conn.execute(
                    "SELECT * FROM redmine_agent_issues WHERE issue_id=?",
                    (int(issue_id),),
                ).fetchone()
                if row is None:
                    continue
                payload = self._decode_row(row)
                if str(payload.get("subject") or "").strip() == subject:
                    continue
                payload["subject"] = subject
                conn.execute(
                    "UPDATE redmine_agent_issues SET subject=? WHERE issue_id=?",
                    (subject, int(issue_id)),
                )
                self._replace_fts(conn, payload)
                changed += 1
        return changed

    def get_issue(self, issue_id: int) -> dict[str, Any] | None:
        with sqlite_transaction(self.connect()) as conn:
            row = conn.execute("SELECT * FROM redmine_agent_issues WHERE issue_id=?", (issue_id,)).fetchone()
        return self._decode_row(row) if row else None

    def get_issues_by_ids(self, issue_ids: list[int]) -> list[dict[str, Any]]:
        """Batch fetch full decoded issues by id (single query; order unspecified).

        Replaces N× ``get_issue`` round-trips for callers that already hold a list
        of ids (e.g. the weekly report's representative-issue gather).
        """
        ids = [int(i) for i in issue_ids if i]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM redmine_agent_issues WHERE issue_id IN ({placeholders})",
                ids,
            ).fetchall()
        return [self._decode_row(row) for row in rows]

    def list_resolved_in_range(
        self,
        owner_names: list[str] | None,
        start_iso: str,
        end_iso: str,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Full decoded issues closed in ``[start_iso, end_iso)`` (instant comparison).

        ``owner_names`` is matched loosely against ``assigned_to_name`` via
        ``name_keys`` (handles spacing/aliasing variants); ``None``/empty means
        no owner filter. Calendar query boundaries use Controller local
        time; stored timestamps compare by instant. Used by the weekly
        report's "resolved this period" list and the AI representative-issue gather.
        """
        owner_keys: set = set()
        for n in owner_names or []:
            owner_keys.update(name_keys(n))
        base = (
            "FROM redmine_agent_issues "
            "WHERE is_resolved = 1 AND closed_on IS NOT NULL AND closed_on != '' "
            "AND instant_key(closed_on) >= calendar_boundary_key(?) AND instant_key(closed_on) < calendar_boundary_key(?)"
        )
        params: list[Any] = [start_iso, end_iso]
        if owner_keys:
            like_clauses = " OR ".join(["assigned_to_name LIKE ?"] * len(owner_keys))
            base += f" AND ({like_clauses})"
            params += [f"%{k}%" for k in owner_keys]
        sql = f"SELECT * {base} ORDER BY instant_key(closed_on) DESC, issue_id DESC LIMIT ?"
        params.append(limit)
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_row(row) for row in rows]

    def list_all_issues(
        self,
        limit: int = 20,
        offset: int = 0,
        status: str = "",
        priority: str = "",
        category: str = "",
        search: str = "",
        sort: str = "updated_on",
        order: str = "desc",
        assignee_names: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Paginated listing with optional filters.

        ``assignee_names`` restricts to issues assigned to one of the given names
        (substring match) — pass the logged-in user's names so the personal list
        excludes other department members' stubs written by the dashboard stats.
        """
        where, params = self._build_issue_where(status, priority, category, search, assignee_names=assignee_names)
        allowed_sorts = {"updated_on", "created_on", "priority_name", "issue_id", "subject", "analysis_status"}
        sort_col = sort if sort in allowed_sorts else "updated_on"
        if sort_col in {"updated_on", "created_on"}:
            sort_col = f"instant_key({sort_col})"
        order_dir = "DESC" if order.lower() == "desc" else "ASC"
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM redmine_agent_issues {where} ORDER BY {sort_col} {order_dir} LIMIT ? OFFSET ?",
                [*params, max(1, min(limit, 100)), max(0, offset)],
            ).fetchall()
        return [self._decode_row(row) for row in rows]

    def count_issues(
        self,
        status: str = "",
        priority: str = "",
        category: str = "",
        search: str = "",
        assignee_names: list[str] | None = None,
    ) -> int:
        where, params = self._build_issue_where(status, priority, category, search, assignee_names=assignee_names)
        with sqlite_transaction(self.connect()) as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM redmine_agent_issues {where}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def list_open_issue_ids_by_assignee(
        self,
        assignee_names: list[str],
    ) -> list[int]:
        """Return every locally open issue id matching one assignee.

        This unpaginated id-only query is used after a complete Redmine sync to
        find rows that disappeared from the assignee result because they were
        reassigned.  Keeping it separate from ``list_all_issues`` avoids that
        UI method's intentional 100-row page cap.
        """
        where, params = self._build_issue_where(
            "", "", "", "", assignee_names=assignee_names,
        )
        conjunction = " AND " if where else " WHERE "
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(
                f"SELECT issue_id FROM redmine_agent_issues {where}"
                f"{conjunction}is_resolved = 0 ORDER BY issue_id",
                params,
            ).fetchall()
        return [int(row["issue_id"]) for row in rows]

    def get_issue_statistics(self) -> dict[str, Any]:
        with sqlite_transaction(self.connect()) as conn:
            # Single query for total, unresolved, and all group-by counts
            total = conn.execute("SELECT COUNT(*) AS c FROM redmine_agent_issues").fetchone()["c"]
            unresolved = conn.execute(
                "SELECT COUNT(*) AS c FROM redmine_agent_issues WHERE is_resolved = 0"
            ).fetchone()["c"]
            by_status = conn.execute(
                "SELECT status_name, COUNT(*) AS c FROM redmine_agent_issues GROUP BY status_name"
            ).fetchall()
            by_priority = conn.execute(
                "SELECT priority_name, COUNT(*) AS c FROM redmine_agent_issues GROUP BY priority_name"
            ).fetchall()
            by_analysis = conn.execute(
                "SELECT analysis_status, COUNT(*) AS c FROM redmine_agent_issues GROUP BY analysis_status"
            ).fetchall()
            by_category = conn.execute(
                "SELECT category, COUNT(*) AS c FROM redmine_agent_issues WHERE category != '' GROUP BY category"
            ).fetchall()
        return {
            "total": total,
            "unresolved": unresolved,
            "by_status": {r["status_name"] or "unknown": r["c"] for r in by_status},
            "by_priority": {r["priority_name"] or "unknown": r["c"] for r in by_priority},
            "by_analysis_status": {r["analysis_status"] or "unknown": r["c"] for r in by_analysis},
            "by_category": {r["category"] or "unknown": r["c"] for r in by_category},
        }

    def get_workload_statistics(
        self,
        owner_names: list[str] | None = None,
        stale_days: int = 1,
        list_limit: int = 30,
        display_names: list[str] | None = None,
        window_days: int = 0,
        organization_user_map: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Return Redmine workload metrics for the statistics dashboard.

        The database stores Redmine snapshots, so journal-based metrics are as
        fresh as the latest sync/analyze pass that populated journals_json.

        Args:
            window_days: If > 0, only count issues with activity within this many
                         days. Prevents ancient issues from inflating stale counts.
        """
        owner_keys = set()
        for name in owner_names or []:
            owner_keys.update(name_keys(name))
        now = as_utc(datetime.now(), naive_timezone=None)
        stale_after = now - timedelta(days=max(1, int(stale_days or 1)))
        list_limit = max(1, min(int(list_limit or 30), 100))
        window_cutoff = now - timedelta(days=int(window_days)) if int(window_days or 0) > 0 else None

        with sqlite_transaction(self.connect()) as conn:
            # Assignee names are indexed and far smaller than decoded snapshots.
            # Preserve Python alias matching before fetching heavy journal JSON.
            matching = None
            if owner_keys:
                names = conn.execute("SELECT DISTINCT assigned_to_name FROM redmine_agent_issues").fetchall()
                matching = [row[0] for row in names if _name_matches_keys(row[0], owner_keys)]
            # 轻列扫描：JSON 快照列（journals/attachments/failures）对绝大多数
            # 行（已解决且有 closed_on、非本人工单）从不参与计算，却是最贵的
            # decode 负担；它们稍后只对需要的行按 issue_id 批量补拉。
            statement = """
                SELECT issue_id, subject, status_name, priority_name, assigned_to_name,
                       author_name, created_on, updated_on, closed_on, description, category,
                       is_resolved, last_scanned_at
                FROM redmine_agent_issues
                {where}
                ORDER BY COALESCE(instant_key(updated_on), instant_key(created_on)) DESC, issue_id DESC
                """
            if matching is None:
                rows = conn.execute(statement.format(where="")).fetchall()
            else:
                rows = []
                for offset in range(0, len(matching), 500):
                    batch = matching[offset:offset + 500]
                    where = "WHERE assigned_to_name IN (" + ",".join("?" for _ in batch) + ")"
                    rows.extend(conn.execute(statement.format(where=where), batch).fetchall())

        issues = [self._decode_row(row) for row in rows]
        if not owner_keys:
            if owner_names is None:
                owner_keys = {
                    key
                    for item in issues
                    for key in name_keys(item.get("assigned_to_name"))
                }
            else:
                # 调用方指定了负责人但一个名字都没有：不能把全库当成该人的工单。
                issues = []

        owned_issues = [
            issue for issue in issues
            if self._is_assigned_to_owner(issue, owner_keys)
        ]
        self._attach_workload_json_columns(owned_issues)
        open_issues: list[dict[str, Any]] = []
        waiting_my_reply: list[dict[str, Any]] = []
        stale_my_reply: list[dict[str, Any]] = []
        waiting_customer_reply: list[dict[str, Any]] = []
        stale_customer_reply: list[dict[str, Any]] = []
        stale_rk_colleague_reply: list[dict[str, Any]] = []
        missing_test_report: list[dict[str, Any]] = []
        resolved_counts: dict[str, dict[str, int]] = {
            "day": {}, "week": {}, "month": {}, "year": {},
        }

        for issue in owned_issues:
            if self._is_issue_resolved(issue):
                resolved_at = issue.get("closed_on") or self._resolved_at_from_journals(issue)
                for gran, bucket in resolved_counts.items():
                    key = _time_key(resolved_at, gran)
                    if key:
                        bucket[key] = bucket.get(key, 0) + 1
                continue

            open_issues.append(issue)
            if not self._is_issue_waiting_action(issue):
                continue

            reply_info = self._reply_wait_info(
                issue, owner_keys, organization_user_map
            )
            if reply_info.get("waiting"):
                summary = self._issue_summary(issue, reply_info=reply_info)
                waiting_my_reply.append(summary)
                last_dt = try_parse_utc(reply_info.get("last_external_reply_at"))
                if last_dt and last_dt <= stale_after:
                    in_window = True
                    if window_cutoff:
                        issue_updated = try_parse_utc(issue.get("updated_on"))
                        if not issue_updated or issue_updated < window_cutoff:
                            in_window = False
                    if in_window:
                        stale_my_reply.append(summary)
            elif reply_info.get("waiting_customer"):
                summary = self._issue_summary(issue, reply_info=reply_info)
                waiting_customer_reply.append(summary)
                last_dt = try_parse_utc(reply_info.get("last_owner_reply_at"))
                if last_dt and last_dt <= stale_after:
                    in_window = True
                    if window_cutoff:
                        issue_updated = try_parse_utc(issue.get("updated_on"))
                        if not issue_updated or issue_updated < window_cutoff:
                            in_window = False
                    if in_window:
                        stale_customer_reply.append(summary)
                        if summary.get("last_reply_side") == "rk_colleague":
                            stale_rk_colleague_reply.append(summary)

            if self._is_missing_test_report(issue):
                missing_test_report.append(self._issue_summary(issue))

        waiting_my_reply.sort(key=lambda item: instant_order_key(item.get("last_external_reply_at") or item.get("updated_on")), reverse=True)
        stale_my_reply.sort(key=lambda item: instant_order_key(item.get("last_external_reply_at") or item.get("updated_on")))
        waiting_customer_reply.sort(key=lambda item: instant_order_key(item.get("last_owner_reply_at") or item.get("updated_on")), reverse=True)
        stale_customer_reply.sort(key=lambda item: instant_order_key(item.get("last_owner_reply_at") or item.get("updated_on")))
        stale_rk_colleague_reply.sort(key=lambda item: instant_order_key(item.get("last_external_reply_at") or item.get("updated_on")))
        missing_test_report.sort(key=lambda item: instant_order_key(item.get("updated_on")), reverse=True)

        return {
            "total_owned": len(owned_issues),
            "open_count": len(open_issues),
            "closed_count": len(owned_issues) - len(open_issues),
            "waiting_my_reply": len(waiting_my_reply),
            "no_reply_3_days": len(stale_my_reply),
            "rk_no_reply_3_days": len(stale_my_reply),
            "waiting_customer_reply": len(waiting_customer_reply),
            "customer_no_reply_3_days": len(stale_customer_reply),
            "rk_colleague_no_reply_3_days": len(stale_rk_colleague_reply),
            "missing_test_report": len(missing_test_report),
            "resolved_daily": _sorted_slice(resolved_counts["day"], "date", 90),
            "resolved_weekly": _sorted_slice(resolved_counts["week"], "week", 52),
            "resolved_monthly": _sorted_slice(resolved_counts["month"], "month", 24),
            "resolved_yearly": _sorted_slice(resolved_counts["year"], "year", 10),
            "lists": {
                "waiting_my_reply": waiting_my_reply[:list_limit],
                "no_reply_3_days": stale_my_reply[:list_limit],
                "customer_no_reply_3_days": stale_customer_reply[:list_limit],
                "waiting_customer_reply": waiting_customer_reply[:list_limit],
                "rk_colleague_no_reply_3_days": stale_rk_colleague_reply[:list_limit],
                "missing_test_report": missing_test_report[:list_limit],
                "open_issues": [self._issue_summary(item) for item in open_issues[:list_limit]],
            },
            "meta": {
                "owner_names": _dedupe_display_names(list(display_names or owner_names or [])),
                "stale_days": stale_days,
                "list_limit": list_limit,
                "generated_at": _now(),
            },
        }

    # JSON 快照列按需补拉：每请求全表 decode journals_json 是统计页的主要
    # CPU 负担，而多数行（已解决且有 closed_on）从不读它。
    _WORKLOAD_JSON_CHUNK = 500

    def _attach_workload_json_columns(self, issues: list[dict[str, Any]]) -> None:
        """Decode journals/attachments/failures only for issues that use them.

        未解决工单参与等待归因（journals）与缺报告判定（attachments/
        failures）；已解决且带 closed_on 的工单只贡献计数，跳过 decode。
        其余消费者都以 ``issue.get(...) or []`` 读这些键，缺席即空表。
        """
        pending = [
            issue for issue in issues
            if (not self._is_issue_resolved(issue))
            or not str(issue.get("closed_on") or "").strip()
        ]
        if not pending:
            return
        columns = ("journals_json", "attachments_json", "failures_json")
        wanted_ids = [int(issue["issue_id"]) for issue in pending]
        decoded: dict[int, dict[str, Any]] = {}
        with sqlite_transaction(self.connect()) as conn:
            for offset in range(0, len(wanted_ids), self._WORKLOAD_JSON_CHUNK):
                batch = wanted_ids[offset:offset + self._WORKLOAD_JSON_CHUNK]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT issue_id, journals_json, attachments_json, failures_json
                    FROM redmine_agent_issues WHERE issue_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for row in rows:
                    decoded[int(row["issue_id"])] = dict(row)
        for issue in issues:
            for column in columns:
                issue.setdefault(column, [])
        for issue in pending:
            row = decoded.get(int(issue["issue_id"]))
            if row is None:
                continue
            for column in columns:
                issue[column] = self._decode_json_snapshot(row.get(column))

    @staticmethod
    def _decode_json_snapshot(raw: Any) -> list:
        """Decode one *_json snapshot column; invalid/empty values yield []."""
        try:
            parsed = json.loads(raw or "[]")
        except Exception:
            return []
        return parsed if isinstance(parsed, list) else []

    def list_assignee_names(self) -> list[str]:
        with sqlite_transaction(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT assigned_to_name, COUNT(*) AS c
                FROM redmine_agent_issues
                WHERE assigned_to_name IS NOT NULL AND assigned_to_name != ''
                GROUP BY assigned_to_name
                ORDER BY c DESC, assigned_to_name
                """
            ).fetchall()
        return [str(row["assigned_to_name"] or "") for row in rows if row["assigned_to_name"]]

    def resolve_assignee_names(self, query_names: list[str]) -> dict[str, list[str]]:
        assignees = self.list_assignee_names()
        assignee_keys = {
            name: name_keys(name)
            for name in assignees
        }
        resolved: dict[str, list[str]] = {}
        for raw_name in query_names:
            name = str(raw_name or "").strip()
            if not name:
                continue
            query_keys = name_keys(name)
            compact_query = norm_name(name).replace(" ", "")
            matches = []
            for assignee, keys in assignee_keys.items():
                compact_assignee = norm_name(assignee).replace(" ", "")
                if query_keys.intersection(keys) or (compact_query and compact_query in compact_assignee):
                    matches.append(assignee)
            resolved[name] = list(dict.fromkeys(matches)) or [name]
        return resolved

    @staticmethod
    def _is_issue_resolved(issue: dict[str, Any]) -> bool:
        return bool(issue.get("is_resolved")) or str(issue.get("status_name") or "") in RESOLVED_STATUS_NAMES

    @staticmethod
    def _is_issue_waiting_action(issue: dict[str, Any]) -> bool:
        return str(issue.get("status_name") or "").strip() not in NON_ACTIONABLE_STATUS_NAMES

    @staticmethod
    def _is_assigned_to_owner(issue: dict[str, Any], owner_keys: set) -> bool:
        if not owner_keys:
            return True
        return _name_matches_keys(issue.get("assigned_to_name"), owner_keys)

    @staticmethod
    def _last_activity_journal(issue: dict[str, Any]) -> dict[str, Any]:
        journals = issue.get("journals_json") or []
        activity_journals = [
            j for j in journals
            if str(j.get("notes") or "").strip() or (j.get("details") or [])
        ]
        if not activity_journals:
            return {}
        return max(activity_journals, key=lambda item: instant_order_key(item.get("created_on")))

    # 助理/客服的程序性催办模板（如「客户，您好！请更新目前最新状况，
    # 若问题已解决或无需继续跟进，请将状态改为Closed，谢谢！」）：这类
    # 回复只是状态流转（Confirmed→Feedback 等），不构成「需要 owner 回复」
    # 的实质请求，归因时应跳过并回溯上一条实质回复。
    _ASSISTANT_TEMPLATE_MARKERS = (
        "请更新目前最新状况",
        "请更新下目前最新状况",
        "请将状态改为closed",
        "若问题已解决或无需继续跟进",
    )
    # 程序性 detail 变更白名单：纯状态流转类字段，不含实质内容。
    _PROCEDURAL_DETAIL_ATTRS = {"status", "done_ratio", "assigned_to", "priority", "due_date"}

    @classmethod
    def _is_procedural_journal(cls, journal: dict[str, Any], owner_keys: set) -> bool:
        """归因时跳过的「程序性」日志。

        - 纯字段变更（无备注）：owner 本人改状态是实质动作（表示已接手
          处理，锚定 test_owner_field_activity_is_not_counted_as_waiting_owner_reply）；
          其他人（典型：部门助理）的纯状态流转不构成对 owner 的请求。
        - 备注命中助理催办模板且变更仅状态类字段：只是 Confirmed→Feedback
          式流转，不构成「需要 owner 回复」的实质请求。
        """
        notes = str(journal.get("notes") or "").strip()
        if not notes:
            if not journal.get("details"):
                return True
            return not _name_matches_keys(journal.get("user") or "", owner_keys)
        normalized = "".join(notes.split()).lower()
        if not any(marker in normalized for marker in cls._ASSISTANT_TEMPLATE_MARKERS):
            return False
        details = [
            d for d in (journal.get("details") or [])
            if isinstance(d, dict)
        ]
        if not details:
            return True
        return all(
            str(d.get("name") or "").strip().lower() in cls._PROCEDURAL_DETAIL_ATTRS
            for d in details
        )

    @classmethod
    def _last_substantive_reply_journal(
        cls, issue: dict[str, Any], owner_keys: set,
    ) -> dict[str, Any]:
        """最新一条「实质」日志：跳过程序性日志（助理模板/他人纯状态变更）。"""
        journals = sorted(
            (j for j in issue.get("journals_json") or []),
            key=lambda item: instant_order_key(item.get("created_on")),
        )
        for journal in reversed(journals):
            if not cls._is_procedural_journal(journal, owner_keys):
                return journal
        return {}

    @classmethod
    def _reply_wait_info(
        cls,
        issue: dict[str, Any],
        owner_keys: set,
        organization_user_map: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """按「最新一响」日志的作者身份归因工单等待方向。

        - 最新日志是 owner：等待客户（owner 已回复）。
        - 最新日志是公司员工（日志邮箱 @rock-chips.com，或命中
          ``organization_user_map`` 注册成员，典型：部门助理的状态流转/
          催办）：同样等待客户——RK 侧已接手，不计 owner 待回复。
        - 最新日志是无法识别身份的程序性日志（纯状态流转/催办模板）：
          球也不在 owner；仅当回溯到的上一条实质日志是 owner 时保留在
          客户桶，避免把「owner 已回复、他人随后仅流转状态」的工单从
          客户桶挤掉。
        - 其余（客户实质回复）：等待 owner。
        """
        last_raw = cls._last_activity_journal(issue)
        if not last_raw:
            return {"waiting": False, "reason": "no_journal"}
        last_user = last_raw.get("user") or ""
        if _name_matches_keys(last_user, owner_keys):
            return cls._customer_waiting_payload(
                issue, last_raw, last_user, reason="last_reply_is_owner",
            )
        if _looks_like_rk_actor(last_raw, organization_user_map):
            payload = cls._customer_waiting_payload(
                issue, last_raw, last_user, reason="last_reply_is_rk_colleague",
            )
            payload["last_reply_side"] = "rk_colleague"
            # last_external_reply_* 供 UI 展示「最后回复: <RK 同事>」。
            payload["last_external_reply_at"] = payload["last_owner_reply_at"]
            payload["last_external_reply_by"] = last_user
            payload["last_external_reply"] = str(
                last_raw.get("notes") or "")[:260]
            return payload
        if cls._is_procedural_journal(last_raw, owner_keys):
            fallback = cls._last_substantive_reply_journal(issue, owner_keys)
            if fallback and _name_matches_keys(
                    fallback.get("user") or "", owner_keys):
                return cls._customer_waiting_payload(
                    issue, fallback, fallback.get("user") or "",
                    reason="procedural_then_owner_substantive",
                )
            return {"waiting": False, "reason": "last_journal_is_procedural"}
        return {
            "waiting": True,
            "last_reply_side": "customer",
            "last_external_reply_at": last_raw.get("created_on") or issue.get("updated_on") or "",
            "last_external_reply_by": last_user,
            "last_external_reply": str(last_raw.get("notes") or "")[:260],
        }

    @staticmethod
    def _customer_waiting_payload(
        issue: dict[str, Any],
        journal: dict[str, Any],
        actor: str,
        *,
        reason: str,
    ) -> dict[str, Any]:
        """owner / RK 同事已回复：等待客户侧的统一返回结构。"""
        return {
            "waiting": False,
            "reason": reason,
            "waiting_customer": True,
            "last_owner_reply_at": journal.get("created_on") or issue.get("updated_on") or "",
            "last_owner_reply_by": actor,
            "last_owner_reply": str(journal.get("notes") or "")[:260],
        }

    @staticmethod
    def _is_missing_test_report(issue: dict[str, Any]) -> bool:
        attachments = issue.get("attachments_json") or []
        if any(_looks_like_report_attachment(att) for att in attachments if isinstance(att, dict)):
            return False
        failures = issue.get("failures_json") or []
        if failures:
            return False
        description = str(issue.get("description") or "").lower()
        if any(token in description for token in ("test_result", "测试报告", "测试结果", "tradefed")):
            return False
        return True

    @staticmethod
    def _resolved_at_from_journals(issue: dict[str, Any]) -> str:
        journals = issue.get("journals_json") or []
        for journal in reversed(journals):
            for detail in journal.get("details") or []:
                if str(detail.get("name") or "").lower() == "status":
                    new_value = str(detail.get("new_value") or "")
                    if new_value in RESOLVED_STATUS_NAMES:
                        return journal.get("created_on") or ""
        return ""

    @staticmethod
    def _issue_summary(issue: dict[str, Any], reply_info: dict[str, Any] | None = None) -> dict[str, Any]:
        reply_info = reply_info or {}
        return {
            "issue_id": issue.get("issue_id"),
            "subject": issue.get("subject") or "",
            "status_name": issue.get("status_name") or "",
            "priority_name": issue.get("priority_name") or "",
            "assigned_to_name": issue.get("assigned_to_name") or "",
            "author_name": issue.get("author_name") or "",
            "updated_on": issue.get("updated_on") or "",
            "created_on": issue.get("created_on") or "",
            "closed_on": issue.get("closed_on") or "",
            "last_scanned_at": issue.get("last_scanned_at") or "",
            "last_external_reply_at": reply_info.get("last_external_reply_at") or "",
            "last_external_reply_by": reply_info.get("last_external_reply_by") or "",
            "last_external_reply": reply_info.get("last_external_reply") or "",
            "last_reply_side": reply_info.get("last_reply_side") or "",
            "last_owner_reply_at": reply_info.get("last_owner_reply_at") or "",
            "last_owner_reply_by": reply_info.get("last_owner_reply_by") or "",
            "last_owner_reply": reply_info.get("last_owner_reply") or "",
            "attachment_count": len(issue.get("attachments_json") or []),
        }
