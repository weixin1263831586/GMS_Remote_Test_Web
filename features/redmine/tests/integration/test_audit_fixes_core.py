"""Redmine attachment, task concurrency, assignee, database, org chart, case extractor and reply drafter contracts."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from features.redmine import org_chart
from features.redmine import users as redmine_users
from features.redmine.cases.case_extractor import RedmineCaseExtractor
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.reply.drafter import (
    DEFAULT_OWNER_REPLY_NAMES,
    ReplyDrafter,
    load_owner_reply_names,
)


class _FakeRepository:
    def __init__(self):
        self.stale_mark_count = 0

    def mark_stale_running_runs(self):
        self.stale_mark_count += 1


class _FakeAgent:
    def _make_client(self):
        raise AssertionError("not used by these tests")


class AttachmentLinkTests(unittest.TestCase):
    def test_attachment_links_use_owner_base_url_and_never_fabricate(self):
        from features.redmine.api import _attachment_links_for_issue

        issue = {
            "issue_id": 123,
            "attachments_json": [{"attachment_id": "9", "filename": "log.zip"}],
        }
        links = _attachment_links_for_issue(issue, base_url="https://owner.example")
        self.assertEqual(
            [item["url"] for item in links],
            ["https://owner.example/attachments/download/9/"],
        )

        # 缺附件元数据的工单不得伪造附件清单。
        empty = _attachment_links_for_issue(
            {"issue_id": 598972, "attachments_json": []},
            base_url="https://owner.example",
        )
        self.assertEqual(empty, [])


class StartRunRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_start_never_reports_ghost_run_id(self):
        from features.redmine.service import RedmineService

        service = RedmineService(repository=_FakeRepository(), agent=_FakeAgent())
        ran: list[str] = []
        release = asyncio.Event()

        async def operation_a():
            ran.append("a")
            await release.wait()

        async def operation_b():
            ran.append("b")

        # 制造 TOCTOU 窗口：占住 SingleFlightTask 内部锁，让两个 _start 都
        # 通过运行中预检查后在 task.start 处挂起。
        async with service.task._lock:
            first = asyncio.create_task(
                service._start(run_id="run-a", message="a", operation=operation_a)
            )
            await asyncio.sleep(0)
            second = asyncio.create_task(
                service._start(run_id="run-b", message="b", operation=operation_b)
            )
            await asyncio.sleep(0)

        results = await asyncio.gather(first, second)
        release.set()
        await service.task.cancel()

        winners = [r for r in results if r.get("success")]
        losers = [r for r in results if not r.get("success")]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["run_id"], "run-a")
        # 落败方必须显式报冲突并指向真正在跑的 run，而不是返回自己从未
        # 启动过的幽灵 run_id。
        self.assertEqual(len(losers), 1)
        self.assertEqual(losers[0]["run_id"], "run-a")
        self.assertNotIn("b", ran)
        self.assertEqual(service.status()["active_run_id"], "run-a")


class AssigneeSnapshotBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_batch_survives_single_issue_failure(self):
        from features.redmine.client import RedmineClient

        client = RedmineClient("https://redmine.example")

        async def fake_fetch(**kwargs):
            return [
                SimpleNamespace(id=1, updated_on="2026-01-01T00:00:00Z"),
                SimpleNamespace(id=2, updated_on="2026-01-01T00:00:00Z"),
            ]

        client.fetch_issues_by_assignee = fake_fetch

        class _Issues:
            def get(self, issue_id, include=None):
                if int(issue_id) == 2:
                    raise PermissionError("403 Forbidden")
                return SimpleNamespace(
                    id=1,
                    subject="ok",
                    status=None,
                    priority=None,
                    assigned_to=None,
                    created_on="",
                    updated_on="",
                    closed_on="",
                    description="",
                    journals=[],
                )

        client._redmine = SimpleNamespace(issue=_Issues())

        snapshots = await client.fetch_open_issue_snapshots_by_assignee(assignee_id=7)

        self.assertEqual([item["issue_id"] for item in snapshots], [1])


class RepositoryConnectionPragmasTest(unittest.TestCase):
    def test_connect_enables_wal_and_busy_timeout(self):
        from features.redmine.repository import RedmineAgentDB

        with tempfile.TemporaryDirectory() as root:
            repo = RedmineAgentDB(Path(root) / "redmine.sqlite3", Path(root) / "docs")
            conn = repo.connect()
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            finally:
                conn.close()
            self.assertEqual(mode, "wal")
            self.assertEqual(busy_timeout, 30000)


ROSTER = {
    "departments": [
        {
            "department_id": "sys2",
            "department": "系统二部",
            "members": [{"id": 8912, "name": "张三"}, {"id": 8913, "name": "李四"}],
        }
    ]
}


class OrgChartAuditFixTests(unittest.TestCase):
    """坏 JSON / 空结构不得清空组织花名册。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        fake_settings = type("S", (), {"project_root": self.root, "data_root": self.root})()
        for target in (org_chart, redmine_users):
            p = patch.object(target, "settings", fake_settings)
            p.start()
            self.addCleanup(p.stop)

    def _write_roster(self) -> Path:
        org_chart.save_org_payload(json.loads(json.dumps(ROSTER)), self.root)
        return org_chart.org_chart_path(self.root)

    def test_corrupt_json_does_not_wipe_roster(self):
        path = self._write_roster()
        corrupt = "{broken"
        path.write_text(corrupt, encoding="utf-8")
        # 读取显式失败，upsert 不得把“空结构 + 新成员”整体覆写回磁盘。
        with self.assertRaises(ValueError):
            org_chart.load_org_payload(self.root)
        with self.assertRaises(ValueError):
            org_chart.upsert_org_member(
                {"id": 1, "name": "王五"},
                {"department_id": "sys2", "department": "系统二部"},
                project_root=self.root,
            )
        self.assertEqual(path.read_text(encoding="utf-8"), corrupt)

    def test_save_refuses_empty_departments_over_nonempty_roster(self):
        path = self._write_roster()
        with self.assertRaises(ValueError):
            org_chart.save_org_payload({"departments": []}, self.root)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["departments"][0]["members"]), 2)

    def test_save_rejects_non_dict_payload(self):
        path = self._write_roster()
        with self.assertRaises(ValueError):
            org_chart.save_org_payload(["not", "a", "dict"], self.root)  # type: ignore[arg-type]
        json.loads(path.read_text(encoding="utf-8"))

    def test_save_allows_empty_and_repair_paths(self):
        # 首次落盘（无现有花名册）允许空 departments。
        org_chart.save_org_payload({"departments": []}, self.root)
        # 现有文件损坏时允许用完整合法 payload 覆写修复。
        path = org_chart.org_chart_path(self.root)
        path.write_text("{broken", encoding="utf-8")
        org_chart.save_org_payload(ROSTER, self.root)
        self.assertEqual(
            org_chart.load_org_payload(self.root)["departments"][0]["members"],
            ROSTER["departments"][0]["members"],
        )

    def test_save_leaves_no_tmp_file(self):
        path = self._write_roster()
        self.assertFalse(path.with_name(path.name + ".tmp").exists())


class CaseExtractorAuditFixTests(unittest.TestCase):
    """提取器只提取不编造：签名命中不得触发罐头 verification/根因/方案。"""

    def test_signature_hits_never_get_canned_conclusions(self):
        issues = [
            {
                "issue_id": 1,
                "subject": "vbmeta signed with VBMeta test key",
                "description": "",
                "status_name": "New",
            },
            {
                "issue_id": 2,
                "subject": "VtsHalPowerTargetTest hasFixedPerformance fail",
                "description": "Power/PowerAidl#hasFixedPerformance Actual: false",
                "status_name": "New",
            },
        ]
        for issue in issues:
            fact = RedmineCaseExtractor.extract(issue)
            self.assertTrue(fact["error_signature"])
            self.assertEqual(fact["verification"], "")
            self.assertEqual(fact["root_cause"], "")
            self.assertEqual(fact["solution"], "")
            self.assertNotIn("验证方式", fact["reply_template"])


class ReplyDrafterAuditFixTests(unittest.TestCase):
    """owner 回复锚点名单可配置，默认行为保持。"""

    def setUp(self):
        self.db = RedmineKnowledgeDB(Path(tempfile.mktemp(suffix=".sqlite3")))

    def test_default_names_still_extract_hcq_block(self):
        drafter = ReplyDrafter(self.db, owner_reply_names=DEFAULT_OWNER_REPLY_NAMES)
        excerpt = "### 黄超群\n用 production key 重签名\n### 客户\n收到"
        self.assertIn("production key", drafter._extract_owner_reply(excerpt))

    def test_injected_names_replace_default_anchor(self):
        drafter = ReplyDrafter(self.db, owner_reply_names=["李 四"])
        excerpt = "### 李四(FAE)\n步骤A\n### 黄超群\n旧专家回复"
        self.assertIn("步骤A", drafter._extract_owner_reply(excerpt))
        # 仅名单内姓名作为锚点。
        self.assertNotIn("旧专家回复", drafter._extract_owner_reply(excerpt))

    def test_empty_names_extract_nothing(self):
        drafter = ReplyDrafter(self.db, owner_reply_names=[])
        self.assertEqual(drafter._extract_owner_reply("### 黄超群\n任何内容"), "")

    def test_load_owner_reply_names_reads_redmine_agent_config(self):
        stub = type(
            "M",
            (),
            {
                "load_config": lambda self: {
                    "redmine_agent": {"owner_reply_names": ["张三", " 王五 "]}
                }
            },
        )()
        with patch("features.redmine.config.config_manager", stub):
            self.assertEqual(load_owner_reply_names(), ("张三", "王五"))

    def test_load_owner_reply_names_falls_back_to_default(self):
        cases = [
            {"redmine_agent": {"owner_reply_names": []}},
            {"redmine_agent": {"owner_reply_names": "张三"}},  # 单字符串也接受
            {"redmine_agent": {}},
            {},
        ]
        stub = type("M", (), {"load_config": lambda self, c=None: {}})()
        with patch("features.redmine.config.config_manager", stub):
            self.assertEqual(load_owner_reply_names(), DEFAULT_OWNER_REPLY_NAMES)
        for cfg in cases:
            stub = type("M", (), {"load_config": lambda self, c=cfg: c})()
            with patch("features.redmine.config.config_manager", stub):
                names = load_owner_reply_names()
                if cfg.get("redmine_agent", {}).get("owner_reply_names") == "张三":
                    self.assertEqual(names, ("张三",))
                else:
                    self.assertEqual(names, DEFAULT_OWNER_REPLY_NAMES)


if __name__ == "__main__":
    unittest.main()
