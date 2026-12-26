"""Disk hygiene tests (phase 3): boundary and mtime-based sweeps."""

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from features.ops import disk_hygiene


class DiskHygieneTests(unittest.TestCase):
    def _with_fake_data_root(self):
        tmp = TemporaryDirectory()
        data_root = Path(tmp.name) / "data"
        data_root.mkdir()
        patcher = mock.patch.object(
            disk_hygiene, "settings", mock.MagicMock(data_root=data_root)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(tmp.cleanup)
        return data_root

    def _stage_file(self, data_root: Path, run_id: str, name: str, age_days: float) -> Path:
        directory = data_root / "automation" / "artifact-stage" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        target.write_bytes(b"firmware" * 1024)
        stamp = time.time() - age_days * 86400
        os.utime(target, (stamp, stamp))
        return target

    def _register_active_runs(self, run_ids: set[str]):
        """注册非终态 run 提供者（组合根语义）；未注册时 stage 清理 fail-closed。"""
        from foundation.ports import automation as automation_port

        patcher = mock.patch.object(
            automation_port, "_active_run_ids_provider", lambda: run_ids
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_auto_pass_removes_part_and_upload_temp_but_keeps_stage(self):
        data_root = self._with_fake_data_root()
        old_img = self._stage_file(data_root, "run-1", "update.img", age_days=30)
        old_part = self._stage_file(data_root, "run-1", ".update.img.abc.part", age_days=5)
        # foundation.transfer.uploads resolves its own settings reference (fresh import
        # inside the function), so it does not follow the patched data_root;
        # point GMS_UPLOAD_DIR at the sandbox instead.
        upload_root = data_root / "uploads" / "gms_uploads" / "client"
        upload_root.mkdir(parents=True, exist_ok=True)
        stale = upload_root / "session-old"
        stale.mkdir()
        stale_chunk = stale / "chunk.bin"
        stale_chunk.write_bytes(b"x")
        stale_stamp = time.time() - 30 * 86400
        os.utime(stale, (stale_stamp, stale_stamp))
        os.utime(stale_chunk, (stale_stamp, stale_stamp))

        with mock.patch.dict("os.environ", {"GMS_UPLOAD_DIR": str(data_root / "uploads")}):
            result = disk_hygiene.run_cleanup(dry_run=False, include_stage=False)

        self.assertTrue(old_img.exists(), "staged firmware must survive the auto pass")
        self.assertFalse(old_part.exists())
        self.assertFalse(stale.exists())
        self.assertGreaterEqual(result["removed_files"], 2)
        self.assertFalse(result["dry_run"])
        self.assertFalse(result["include_stage"])

    def test_admin_pass_with_stage_flag_removes_stale_firmware(self):
        data_root = self._with_fake_data_root()
        old_img = self._stage_file(data_root, "run-2", "update.img", age_days=30)
        fresh_img = self._stage_file(data_root, "run-2", "fresh.img", age_days=1)
        self._register_active_runs(set())

        result = disk_hygiene.run_cleanup(
            dry_run=False, include_stage=True, stage_max_age_days=7
        )
        self.assertGreaterEqual(result["removed_files"], 1)

        self.assertFalse(old_img.exists())
        self.assertTrue(fresh_img.exists())

    def test_active_upload_session_is_never_removed(self):
        # 父目录 mtime 不随深层写入更新，旧 owner 目录下的
        # 活跃会话曾连同目录一起被删；现在以子树最新 mtime 判定。
        data_root = self._with_fake_data_root()
        upload_root = data_root / "uploads" / "gms_uploads" / "owner-old"
        active = upload_root / "session-active"
        active.mkdir(parents=True)
        fresh_chunk = active / "chunk.bin"
        fresh_chunk.write_bytes(b"x")
        stale = upload_root / "session-stale"
        stale.mkdir()
        stale_chunk = stale / "chunk.bin"
        stale_chunk.write_bytes(b"x")
        old = time.time() - 30 * 86400
        os.utime(upload_root, (old, old))
        os.utime(stale, (old, old))
        os.utime(stale_chunk, (old, old))
        # 活跃会话目录本身保持旧 mtime，只有深层 chunk 是新的。
        os.utime(active, (old, old))

        with mock.patch.dict("os.environ", {"GMS_UPLOAD_DIR": str(data_root / "uploads")}):
            disk_hygiene.run_cleanup(dry_run=False, include_stage=False)

        self.assertTrue(active.exists(), "active session must survive")
        self.assertTrue(fresh_chunk.exists())
        self.assertFalse(stale.exists())

    def test_cleanup_never_traverses_symlinked_upload_owner(self):
        data_root = self._with_fake_data_root()
        external_owner = data_root / "outside-uploads"
        external_session = external_owner / "old-session"
        external_session.mkdir(parents=True)
        payload = external_session / "keep.bin"
        payload.write_bytes(b"important")
        old = time.time() - 30 * 86400
        os.utime(payload, (old, old))
        os.utime(external_session, (old, old))
        os.utime(external_owner, (old, old))
        upload_root = data_root / "uploads" / "gms_uploads"
        upload_root.mkdir(parents=True)
        (upload_root / "linked-owner").symlink_to(
            external_owner, target_is_directory=True
        )

        with mock.patch.dict("os.environ", {"GMS_UPLOAD_DIR": str(data_root / "uploads")}):
            disk_hygiene.run_cleanup(dry_run=False, include_stage=False)

        self.assertEqual(payload.read_bytes(), b"important")
        self.assertTrue(external_session.exists())

    def test_stage_cleanup_never_deletes_through_symlinked_run(self):
        data_root = self._with_fake_data_root()
        outside = data_root / "outside-stage"
        outside.mkdir()
        payload = outside / "critical.img"
        payload.write_bytes(b"do-not-delete")
        old = time.time() - 30 * 86400
        os.utime(payload, (old, old))
        stage_root = data_root / "automation" / "artifact-stage"
        stage_root.mkdir(parents=True)
        (stage_root / "linked-run").symlink_to(outside, target_is_directory=True)
        self._register_active_runs(set())

        preview = disk_hygiene.preview_cleanup(stage_max_age_days=7)
        disk_hygiene.run_cleanup(dry_run=False, include_stage=True)

        self.assertEqual(preview["candidate_count"], 0)
        self.assertEqual(payload.read_bytes(), b"do-not-delete")

    def test_admin_stage_pass_skips_runs_that_are_not_terminal(self):
        # 暂存固件清理必须核对运行状态，非终态 run 引用的
        # 镜像 fail-closed 跳过。
        data_root = self._with_fake_data_root()
        protected = self._stage_file(data_root, "run-active", "update.img", age_days=30)
        free = self._stage_file(data_root, "run-done", "update.img", age_days=30)

        with mock.patch.object(
            disk_hygiene, "_protected_stage_run_ids",
            return_value={"run-active"},
        ):
            disk_hygiene.run_cleanup(
                dry_run=False, include_stage=True, stage_max_age_days=7
            )

        self.assertTrue(protected.exists(), "referenced image must survive")
        self.assertFalse(free.exists())

    def test_stage_lookup_failure_fails_closed(self):
        # 引用查询异常时不得清理任何 stage 文件（fail closed）。
        data_root = self._with_fake_data_root()
        img = self._stage_file(data_root, "run-x", "update.img", age_days=30)

        with mock.patch.object(
            disk_hygiene.settings, "data_root", data_root
        ), mock.patch.object(
            disk_hygiene, "_protected_stage_run_ids",
            return_value=None,
        ):
            preview = disk_hygiene.preview_cleanup(stage_max_age_days=7)
            result = disk_hygiene.run_cleanup(
                dry_run=False, include_stage=True, stage_max_age_days=7
            )

        self.assertTrue(img.exists())
        self.assertEqual(result["removed_files"], 0)
        self.assertTrue(
            all(item["deletable"] is False for item in preview["candidates"])
        )

    def test_preview_matches_execution_candidates(self):
        # 预览与实际删除共用候选清单，deletable 标记一致。
        data_root = self._with_fake_data_root()
        keep = self._stage_file(data_root, "run-keep", "a.img", age_days=30)
        drop = self._stage_file(data_root, "run-drop", "b.img", age_days=30)

        with mock.patch.object(
            disk_hygiene, "_protected_stage_run_ids", return_value={"run-keep"}
        ):
            preview = disk_hygiene.preview_cleanup(stage_max_age_days=7)
            flags = {
                Path(item["path"]).parent.name: item["deletable"]
                for item in preview["candidates"]
            }
            self.assertEqual(flags, {"run-keep": False, "run-drop": True})
            self.assertEqual(preview["protected_count"], 1)
            self.assertEqual(preview["deletable_count"], 1)

            result = disk_hygiene.run_cleanup(
                dry_run=False, include_stage=True, stage_max_age_days=7
            )
        self.assertTrue(keep.exists())
        self.assertFalse(drop.exists())
        self.assertEqual(result["removed_files"], 1)

    def test_dry_run_reports_candidates_without_deleting(self):
        data_root = self._with_fake_data_root()
        old_img = self._stage_file(data_root, "run-3", "update.img", age_days=30)
        self._register_active_runs(set())

        preview = disk_hygiene.run_cleanup(dry_run=True)

        self.assertTrue(old_img.exists())
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["freed_bytes"], 0)
        self.assertEqual(preview["candidate_count"], 1)
        self.assertIn("update.img", preview["candidates"][0]["path"])

    def test_preview_lists_largest_dirs(self):
        data_root = self._with_fake_data_root()
        self._stage_file(data_root, "run-4", "update.img", age_days=0)
        self._register_active_runs(set())
        overview = disk_hygiene.preview_cleanup()
        names = [item["path"] for item in overview["largest_dirs"]]
        self.assertIn("automation", names)

    def test_cleanup_books_firmware_staging_reclaim(self):
        """烧写残留的固件暂存不在 upload_temp_root 内，须经 port 记账回收。"""
        from foundation.ports import ops as ops_port

        self.addCleanup(ops_port.configure_upload_staging_janitor, None)
        ops_port.configure_upload_staging_janitor(
            lambda *, dry_run=False: {"removed_sessions": 2, "freed_bytes": 3 * 1024 ** 3}
        )
        self._with_fake_data_root()
        result = disk_hygiene.run_cleanup(dry_run=False, include_stage=False)
        self.assertEqual(result["removed_files"], 2)
        self.assertGreaterEqual(result["freed_bytes"], 3 * 1024 ** 3)

    def test_preview_reports_firmware_staging_without_deleting(self):
        from foundation.ports import ops as ops_port

        self.addCleanup(ops_port.configure_upload_staging_janitor, None)
        calls: list[bool] = []

        def janitor(*, dry_run=False):
            calls.append(dry_run)
            return {"removed_sessions": 1, "freed_bytes": 5 * 1024 ** 3}

        ops_port.configure_upload_staging_janitor(janitor)
        self._with_fake_data_root()
        preview = disk_hygiene.preview_cleanup()
        self.assertEqual(calls, [True])
        self.assertEqual(preview["uploading_staging_sessions"], 1)
        self.assertEqual(preview["uploading_staging_gb"], 5.0)

    def test_cleanup_without_staging_janitor_still_sweeps(self):
        """port 未配置时 fail open：不猜别的 feature 的布局，也不报错。"""
        from foundation.ports import ops as ops_port

        self.addCleanup(ops_port.configure_upload_staging_janitor, None)
        ops_port.configure_upload_staging_janitor(None)
        self._with_fake_data_root()
        result = disk_hygiene.run_cleanup(dry_run=False, include_stage=False)
        self.assertEqual(result["removed_files"], 0)
        self.assertEqual(result["freed_bytes"], 0)

    def test_runtime_scratch_sweep_removes_only_stale_dirs(self):
        """data/tmp 下的 workspace 目录按顶层 mtime 回收，活跃目录保留。"""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / "report_agent_stale"
            stale.mkdir()
            (stale / "payload.bin").write_bytes(b"x" * 2048)
            fresh = root / "suite-downloads"
            fresh.mkdir()
            (fresh / "archive.zip").write_bytes(b"y" * 16)
            stamp = time.time() - 3 * 86400
            for item in (stale, stale / "payload.bin"):
                os.utime(item, (stamp, stamp))

            freed, removed = disk_hygiene._rmtree_stale_scratch_dirs(
                root, max_age_seconds=86400
            )

            self.assertEqual(removed, 1)
            self.assertEqual(freed, 2048)
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())

    def test_runtime_scratch_sweep_keeps_dir_with_fresh_nested_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "report_agent_running"
            nested = workspace / "layer_0"
            nested.mkdir(parents=True)
            (nested / "out.xml").write_bytes(b"z" * 8)
            stamp = time.time() - 5 * 86400
            for item in (workspace, nested):
                os.utime(item, (stamp, stamp))

            freed, removed = disk_hygiene._rmtree_stale_scratch_dirs(
                root, max_age_seconds=86400
            )

            self.assertEqual((freed, removed), (0, 0))
            self.assertTrue(nested.exists())


if __name__ == "__main__":
    unittest.main()
