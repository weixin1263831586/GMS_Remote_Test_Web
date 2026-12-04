from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from features.knowledge.service import KnowledgeService
from features.knowledge.storage import (
    PUBLIC_KNOWLEDGE_OWNER,
    PUBLIC_KNOWLEDGE_SPACE,
    KnowledgeStore,
    _user_default_space_id,
)


class KnowledgeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = KnowledgeStore(db_path=root / "knowledge.sqlite3", attachment_dir=root / "attachments")
        self.service = KnowledgeService(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_pdf_original_can_be_reparsed_without_duplicate_attachment(self):
        source = Path(self.tmp.name) / "sample.pdf"
        source.write_bytes(b"original PDF")
        space_id = self.store.create_space("u1", "PDF")["space_id"]
        original = self.store.create_doc(
            "u1", space_id=space_id, title="sample", content_md="rk�",
            raw_content="rk�", source="pdf", source_file=source.name,
            original_path=str(source),
        )
        updated = self.store.replace_import(
            "u1", original["doc_id"], source_path=str(source), filename=source.name,
            text="rk3588", summary="rk3588", source="pdf",
            parsed_structure={"parser_revision": "test", "pages": [{"page": 1}]},
        )
        self.assertEqual(updated["content_md"], "rk3588")
        self.assertEqual(updated["original_sha256"], original["original_sha256"])
        self.assertEqual(updated["original_attachment_id"], original["original_attachment_id"])
        self.assertEqual(self.store.get_doc("u1", original["doc_id"])["content_md"], "rk3588")
        self.assertEqual(self.store.get_document_artifact("u1", original["doc_id"])["parser_revision"], "test")
        self.assertIsNone(self.store.get_document_artifact("u2", original["doc_id"]))

    def test_independent_connections_can_apply_the_same_legacy_schema_upgrade(self):
        root = Path(self.tmp.name)
        db = root / "legacy.sqlite3"
        with sqlite3.connect(db) as conn:
            conn.executescript("""
                CREATE TABLE knowledge_docs (
                    doc_id TEXT PRIMARY KEY, node_id TEXT, user_id TEXT, space_id TEXT,
                    raw_content TEXT, content_md TEXT, summary TEXT, updated_at TEXT
                );
                CREATE TABLE knowledge_attachments (attachment_id TEXT PRIMARY KEY);
                CREATE TABLE knowledge_doc_versions (user_id TEXT, doc_id TEXT, version_no INTEGER);
            """)

        barrier = threading.Barrier(4)

        def open_store(_):
            barrier.wait(timeout=5)
            KnowledgeStore(db, root / "legacy-attachments")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(open_store, range(4)))

        with sqlite3.connect(db) as conn:
            for table, column in (
                ("knowledge_docs", "original_sha256"),
                ("knowledge_attachments", "inline_image"),
                ("knowledge_doc_versions", "attachments_json"),
            ):
                self.assertIn(column, {row[1] for row in conn.execute(f"PRAGMA table_info({table})")})

    def test_user_created_space_and_tree_doc_flow(self):
        self.assertEqual(self.store.list_spaces("u1"), [])
        space_id = self.store.create_space("u1", "CTS测试")["space_id"]

        folder = self.store.create_folder("u1", space_id, "CTS问题")
        doc = self.service.create_doc_from_text(
            "u1",
            space_id=space_id,
            parent_id=folder["node_id"],
            title="CTS Fail",
            content="RK3588 CTS Camera fail root cause",
            tags=["CTS", "RK3588"],
            links=[{"target_type": "redmine_issue", "target_id": "123", "title": "#123"}],
        )

        self.assertEqual(doc["title"], "CTS Fail")
        self.assertEqual(doc["tags"], ["CTS", "RK3588"])
        self.assertEqual(doc["links"][0]["target_type"], "redmine_issue")
        tree = self.store.list_tree("u1", space_id)
        self.assertTrue(any(n["node_id"] == folder["node_id"] for n in tree))
        self.assertTrue(any(n.get("doc_id") == doc["doc_id"] for n in tree))

    def test_document_creation_rolls_back_node_and_index_on_version_failure(self):
        self.store.list_spaces("u1")
        with (
            patch.object(self.store, "_save_version", side_effect=sqlite3.OperationalError("version write failed")),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.service.create_doc_from_text(
                "u1", space_id="gms", title="Failed document", content="rollback marker", tags=["rollback"]
            )
        self.assertEqual(self.store.list_tree("u1", "gms"), [])
        with sqlite3.connect(self.store.db_path) as conn:
            for table in ("knowledge_nodes", "knowledge_docs", "knowledge_doc_versions",
                          "knowledge_doc_tags", "knowledge_tags", "knowledge_fts"):
                with self.subTest(table=table):
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_recovers_schema_without_private_presets_after_runtime_data_deletion(self):
        self.store.list_spaces("u1")
        self.store.list_spaces(PUBLIC_KNOWLEDGE_OWNER)
        shutil.rmtree(self.tmp.name)
        self.assertEqual(self.store.list_spaces("u1"), [])
        self.assertEqual([s["space_id"] for s in self.store.list_spaces(PUBLIC_KNOWLEDGE_OWNER)],
                         [PUBLIC_KNOWLEDGE_SPACE])
        self.assertTrue(self.store.db_path.exists())
        self.assertTrue(self.store.attachment_dir.exists())

    def test_no_private_presets_and_lazy_write_destination_is_owner_scoped(self):
        for owner in ("u1", "u2"):
            self.assertEqual(self.store.list_spaces(owner), [])
            self.assertEqual(self.store.default_space_id(owner, create=False), "")
        first = self.store.default_space_id("u1")
        second = self.store.default_space_id("u2")
        self.assertNotEqual(first, second)
        for owner, space in (("u1", first), ("u2", second)):
            self.assertEqual(self.store.default_space_id(owner, "issues"), space)
            self.assertEqual([(s["space_id"], s["name"]) for s in self.store.list_spaces(owner)],
                             [(space, "个人知识库")])

    def test_empty_legacy_presets_removed_but_documents_folders_and_custom_spaces_preserved(self):
        with sqlite3.connect(self.store.db_path) as conn:
            conn.executemany(
                "INSERT INTO knowledge_spaces (space_id,user_id,name,icon) VALUES (?,?,?,?)",
                [("gms", "u1", "GMS测试", "book-open"),
                 ("devices", "u1", "设备接入", "plug"),
                 ("issues", "u1", "问题沉淀", "ticket"),
                 (_user_default_space_id("u2", "gms"), "u2", "GMS测试", "book-open")],
            )
        self.store.create_folder("u1", "devices", "Keep folder")
        doc = self.store.create_doc("u1", space_id="issues", title="Keep doc", content_md="Keep body")
        custom = self.store.create_space("u1", "GMS测试")
        self.assertEqual({s["space_id"] for s in self.store.list_spaces("u1")},
                         {"devices", "issues", custom["space_id"]})
        self.assertEqual(self.store.list_spaces("u2"), [])
        self.assertEqual(self.store.get_doc("u1", doc["doc_id"])["content_md"], "Keep body")
        self.assertEqual(self.store.list_spaces("u1")[0]["user_id"], "u1")

    def test_api_space_alias_resolves_to_each_users_owned_default(self):
        from features.knowledge.api import _space_id

        with patch("features.knowledge.api._service", self.service):
            first = _space_id("u1", "issues")
            second = _space_id("u2", "issues")

        self.assertNotEqual(first, second)
        self.assertIn(first, {item["space_id"] for item in self.store.list_spaces("u1")})
        self.assertIn(second, {item["space_id"] for item in self.store.list_spaces("u2")})

    def test_search_indexes_content_tags_and_links(self):
        doc = self.service.create_doc_from_text(
            "u1",
            space_id="issues",
            title="Gerrit fix",
            content="Fix VTS module timeout",
            tags="VTS,Timeout",
            links=[{"target_type": "gerrit_change", "target_id": "456"}],
        )

        self.assertEqual(self.store.search("u1", "VTS")[0]["doc_id"], doc["doc_id"])
        self.assertEqual(self.store.search("u1", "456")[0]["doc_id"], doc["doc_id"])

    def test_offset_and_utc_timestamps_sort_by_instant(self):
        older = self.service.create_doc_from_text("u1", space_id="gms", title="Older", content="old")
        newer = self.service.create_doc_from_text("u1", space_id="gms", title="Newer", content="new")
        offset_stamp = "2026-11-30T16:00:00+08:00"
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("UPDATE knowledge_docs SET updated_at=? WHERE doc_id=?", (offset_stamp, older["doc_id"]))
            conn.execute("UPDATE knowledge_docs SET updated_at=? WHERE doc_id=?", ("2026-11-30T09:00:00Z", newer["doc_id"]))
        docs = self.store.list_docs("u1", space_id="gms")
        self.assertEqual([doc["doc_id"] for doc in docs], [newer["doc_id"], older["doc_id"]])
        self.assertEqual(docs[1]["updated_at"], offset_stamp)
        with sqlite3.connect(self.store.db_path) as conn:
            self.assertEqual(conn.execute("SELECT updated_at FROM knowledge_docs WHERE doc_id=?", (older["doc_id"],)).fetchone()[0], offset_stamp)

    def test_update_and_delete_doc(self):
        doc = self.service.create_doc_from_text("u1", space_id="gms", title="Old", content="old body")

        updated = self.store.update_doc("u1", doc["doc_id"], {"title": "New", "content_md": "new body", "tags": "A,B"})
        self.assertEqual(updated["title"], "New")
        self.assertEqual(updated["tags"], ["A", "B"])
        self.assertTrue(self.store.delete_node("u1", updated["node_id"]))
        self.assertIsNone(self.store.get_doc("u1", doc["doc_id"]))

    def test_version_history_and_restore_are_user_isolated(self):
        doc = self.service.create_doc_from_text(
            "u1", space_id="gms", title="Version 1", content="first", tags=["old"]
        )
        self.store.update_doc(
            "u1", doc["doc_id"], {"title": "Version 2", "content_md": "second", "tags": ["new"]}
        )

        versions = self.store.list_versions("u1", doc["doc_id"])
        self.assertEqual([item["version_no"] for item in versions], [2, 1])
        restored = self.store.restore_version("u1", doc["doc_id"], versions[-1]["version_id"])
        self.assertEqual(restored["title"], "Version 1")
        self.assertEqual(restored["content_md"], "first")
        self.assertEqual(restored["tags"], ["old"])
        self.assertEqual(self.store.list_versions("u2", doc["doc_id"]), [])
        self.assertIsNone(self.store.restore_version("u2", doc["doc_id"], versions[-1]["version_id"]))

    def test_delete_folder_removes_all_nested_descendants(self):
        root = self.store.create_folder("u1", "gms", "Root")
        child = self.store.create_folder(
            "u1", "gms", "Child", parent_id=root["node_id"]
        )
        doc = self.service.create_doc_from_text(
            "u1",
            space_id="gms",
            parent_id=child["node_id"],
            title="Nested",
            content="nested content",
        )

        self.assertTrue(self.store.delete_node("u1", root["node_id"]))

        self.assertIsNone(self.store.get_doc("u1", doc["doc_id"]))
        self.assertFalse(
            any(
                item["node_id"] in {root["node_id"], child["node_id"]}
                for item in self.store.list_tree("u1", "gms")
            )
        )

    def test_ask_retrieves_gts_guide_context_for_ai(self):
        self.service.create_doc_from_text(
            "u1",
            space_id="gms",
            title="Android_GMS_Developer_Guide_CN",
            content=(
                "# Android GMS Developer Guide\n\n"
                "GTS 测试用于验证 Google Mobile Services 集成。"
                "执行前需要准备 gts-tradefed、测试账号、网络环境和目标设备。"
                "常用入口是进入 android-gts/tools 后运行 ./gts-tradefed。"
            ),
            tags=["GTS", "GMS"],
        )

        class Analyzer:
            config = {"enabled": True, "providers": {"local": {
                "enabled": True, "base_url": "http://127.0.0.1:3000", "model": "fixture",
            }}}

            @staticmethod
            def configured_rag_provider(_config):
                return "local"

            def generate_local_rag(self, user_prompt, *, provider_name, **_kwargs):
                self.provider_name = provider_name
                prompt = json.loads(user_prompt)
                reply = {
                    "plan": {"searches": [{"source": "personal_documents", "query": "gts-tradefed"}]},
                    "inspect": {"reads": []},
                    "draft": {"claims": [{"statement": "GTS 测试使用 gts-tradefed",
                                          "citations": [{"id": "E1", "quote": "gts-tradefed"}]}]},
                    "review": {"verdicts": [{"id": "C1", "supported": True}]},
                }
                return {"success": True, "content": json.dumps(reply[prompt["stage"]])}

        analyzer = Analyzer()
        with (
            patch("features.knowledge.service._ask_analyzer_factory", return_value=analyzer),
            patch("foundation.config.config_manager.get_ai_config", return_value=analyzer.config),
        ):
            result = self.service.ask("u1", "GTS测试", space_id="gms")

        self.assertEqual(result["mode"], "ai")
        self.assertEqual(analyzer.provider_name, "local")
        self.assertIn("gts-tradefed", result["answer"])
        self.assertIn("GTS 测试", result["contexts"][0]["snippet"])
        self.assertEqual(result["contexts"][0]["title"], "Android_GMS_Developer_Guide_CN")

    def test_manual_sibling_sort_survives_document_update(self):
        folder = self.store.create_folder("u1", "gms", "folder")
        parent = folder["node_id"]
        a = self.service.create_doc_from_text("u1", space_id="gms", parent_id=parent, title="A", content="a")
        b = self.service.create_doc_from_text("u1", space_id="gms", parent_id=parent, title="B", content="b")
        self.assertTrue(self.store.move_node("u1", a["node_id"], parent_id=parent,
                                             relative_to=b["node_id"], position="before"))
        self.store.update_doc("u1", b["doc_id"], {"content_md": "updated"})
        siblings = [n["node_id"] for n in self.store.list_tree("u1", "gms") if n["parent_id"] == parent]
        self.assertEqual(siblings, [a["node_id"], b["node_id"]])
        with self.assertRaises(ValueError):
            self.store.move_node("u1", a["node_id"], parent_id=parent,
                                 relative_to=folder["node_id"], position="before")
        self.assertFalse(self.store.move_node("other", a["node_id"], parent_id=parent,
                                              relative_to=b["node_id"], position="after"))

    def test_move_node_rejects_cycles(self):
        root = self.store.create_folder("u1", "gms", "root")
        child = self.store.create_folder("u1", "gms", "child", parent_id=root["node_id"])
        leaf = self.store.create_folder("u1", "gms", "leaf", parent_id=child["node_id"])

        with self.assertRaises(ValueError):
            self.store.move_node("u1", root["node_id"], parent_id=root["node_id"])
        with self.assertRaises(ValueError):
            self.store.move_node("u1", root["node_id"], parent_id=child["node_id"])
        with self.assertRaises(ValueError):
            self.store.move_node("u1", root["node_id"], parent_id=leaf["node_id"])

        # 合法移动（移到根、移到其他叶子）不受影响，且环拒绝后不落库。
        self.assertTrue(self.store.move_node("u1", leaf["node_id"], parent_id=""))
        other = self.store.create_folder("u1", "gms", "other")
        self.assertTrue(self.store.move_node("u1", child["node_id"], parent_id=other["node_id"]))
        with self.assertRaises(ValueError):
            self.store.move_node("u1", other["node_id"], parent_id=child["node_id"])
        # 环拒绝后 delete 仍可在有限时间内完成（回归：历史环会卡死递归 CTE）。
        self.assertTrue(self.store.delete_node("u1", root["node_id"]))

    def test_concurrent_moves_cannot_create_cycle(self):
        first = self.store.create_folder("u1", "gms", "first")
        second = self.store.create_folder("u1", "gms", "second")
        select_barrier = threading.Barrier(2)
        start_barrier = threading.Barrier(2)

        class CoordinatedCursor(sqlite3.Cursor):
            def execute(self, sql, parameters=()):
                self._coordinate_cycle_read = (
                    "WITH RECURSIVE descendants" in sql
                    and not self.connection.in_transaction
                )
                return super().execute(sql, parameters)

            def fetchall(self):
                rows = super().fetchall()
                if getattr(self, "_coordinate_cycle_read", False):
                    select_barrier.wait(timeout=2)
                return rows

        class CoordinatedConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                return self.cursor(factory=CoordinatedCursor).execute(sql, parameters)

        def open_connection():
            conn = sqlite3.connect(
                self.store.db_path,
                timeout=5,
                factory=CoordinatedConnection,
            )
            conn.row_factory = sqlite3.Row
            return conn

        successes = []
        errors = []

        def move(node_id, parent_id):
            start_barrier.wait(timeout=2)
            try:
                successes.append(
                    self.store.move_node("u1", node_id, parent_id=parent_id)
                )
            except Exception as exc:
                errors.append(exc)

        with patch.object(self.store, "_open_connection", side_effect=open_connection):
            threads = [
                threading.Thread(
                    target=move,
                    args=(first["node_id"], second["node_id"]),
                    daemon=True,
                ),
                threading.Thread(
                    target=move,
                    args=(second["node_id"], first["node_id"]),
                    daemon=True,
                ),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=7)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(successes, [True])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)


if __name__ == "__main__":
    unittest.main()
