from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from features.test_execution.suite_tasks import SuiteTaskStore


def _creator_process_is_gone():
    """Evidence that the crashed Controller no longer exists.

    Startup recovery may take over a row only once its recorded creator is
    proven gone; a store-level test keeps this process alive, so it injects
    that evidence instead of pretending a live Controller lost its lease.
    """
    from unittest.mock import patch

    return patch(
        "features.test_execution.suite_tasks.process_identity_matches",
        return_value=False,
    )


class SuiteTaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "suite_tasks.sqlite3"
        self.store = SuiteTaskStore(self.path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def task(self, *, task_id: str = "task-1", owner: str = "owner-1") -> dict:
        return {
            "task_id": task_id,
            "owner_id": owner,
            "actor_id": "actor-1",
            "kind": "download",
            "status": "queued",
            "archive_path": "/srv/suites/cts.zip",
            "created_at": time.time(),
            "updated_at": time.time(),
        }

    def test_existing_database_gains_generation_without_reopening_tasks(self) -> None:
        import json
        import sqlite3

        self.temp.cleanup()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.execute(
            """CREATE TABLE suite_tasks (
                task_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                payload_json TEXT NOT NULL
            )"""
        )
        payload = {
            "task_id": "task-1", "owner_id": "owner-1", "actor_id": "actor-1",
            "kind": "download", "status": "downloading",
        }
        connection.execute(
            """INSERT INTO suite_tasks
               (task_id, owner_id, kind, status, created_at, updated_at, payload_json)
               VALUES ('task-1', 'owner-1', 'download', 'downloading', 1, 1, ?)""",
            (json.dumps(payload),),
        )
        connection.commit()
        connection.close()

        store = SuiteTaskStore(self.path)
        current = store.get("task-1", "owner-1")
        self.assertEqual(current["status"], "downloading")
        self.assertEqual(current["execution_generation"], 1)
        stale = store.update("task-1", expected_generation=0, status="completed", progress=100)
        self.assertEqual(stale["status"], "downloading")
        self.assertEqual(store.get("task-1", "owner-1")["status"], "downloading")

    def test_tasks_survive_restart_and_are_owner_scoped(self) -> None:
        self.store.create(self.task())
        restarted = SuiteTaskStore(self.path)
        self.assertEqual(restarted.get("task-1", "owner-1")["status"], "queued")
        self.assertIsNone(restarted.get("task-1", "owner-2"))
        self.assertEqual(restarted.list_active()[0]["task_id"], "task-1")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_recovers_after_runtime_data_directory_deletion(self) -> None:
        shutil.rmtree(self.temp.name)

        self.assertEqual(self.store.list_active(), [])
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_updates_and_expiry_are_durable(self) -> None:
        self.store.create(self.task())
        self.store.update("task-1", expected_generation=1, status="completed", progress=100)
        completed = self.store.get("task-1", "owner-1")
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(
            self.store.delete_finished_before(completed["updated_at"] + 1),
            1,
        )
        self.assertIsNone(self.store.get("task-1", "owner-1"))

    def test_stale_generation_cannot_complete_or_project_and_unread_archive_fails(self) -> None:
        import zipfile
        from unittest.mock import patch

        from features.test_execution.suite_tasks import commit_downloaded_archive
        from foundation.task_runtime import mirror as task_mirror
        from foundation.task_runtime.registry import TaskRegistry

        registry = TaskRegistry(Path(self.temp.name) / "registry.sqlite3")
        with patch.object(task_mirror, "_registry", registry):
            self.store.create(self.task())
            with _creator_process_is_gone():
                reclaimed = self.store.reclaim("task-1")
            self.assertEqual(reclaimed["execution_generation"], 2)
            stale = self.store.update(
                "task-1", expected_generation=1, status="completed", progress=100,
            )
            self.assertEqual(stale["status"], "queued")
            self.assertEqual(stale["execution_generation"], 2)
            task_mirror.flush_task_outbox(self.path)
            record, = registry.list_tasks(owner_id="owner-1", kind="suite_transfer")
            self.assertEqual(record.status, "queued")

            # The fence is issued by the bound registry, so the same registry
            # has to stay bound while the attempt commits.
            unread = Path(self.temp.name) / "cts.zip"
            unread.write_bytes(b"not-a-zip")
            self.assertFalse(commit_downloaded_archive(
                "task-1", str(unread), generation=2, filename="cts.zip", store=self.store,
            ))
            self.assertEqual(self.store.get("task-1", "owner-1")["status"], "error")

            self.store.create(self.task(task_id="task-2"))
            archive = Path(self.temp.name) / "suite.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("suite/plan.xml", "<suite/>")
            with _creator_process_is_gone():
                reclaimed = self.store.reclaim("task-2")
            self.assertFalse(commit_downloaded_archive(
                "task-2", str(archive), generation=1, filename="suite.zip", store=self.store,
            ))
            self.assertEqual(self.store.get("task-2", "owner-1")["status"], "queued")
            self.assertTrue(commit_downloaded_archive(
                "task-2", str(archive), generation=reclaimed["execution_generation"],
                filename="suite.zip", store=self.store,
            ))
            completed = self.store.get("task-2", "owner-1")
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["execution_generation"], 2)

    def test_late_transfer_callback_cannot_change_a_terminal_row(self) -> None:
        self.store.create(self.task())
        self.store.update("task-1", expected_generation=1, status="downloading", progress=30.1)
        self.store.update("task-1", expected_generation=1, status="completed", progress=100)
        updated = self.store.update("task-1", expected_generation=1, status="recovering", progress=0)
        self.assertEqual((updated["status"], updated["progress"]), ("completed", 100))

    def test_transfer_outbox_replays_after_registry_unavailable(self) -> None:
        from unittest.mock import patch

        from foundation.task_runtime import mirror as task_mirror
        from foundation.task_runtime.registry import TaskRegistry

        task = {**self.task(), "actor_id": "agent-1"}
        with patch.object(task_mirror, "_registry", None):
            self.store.create(task)
            self.assertIsNone(self.store.update("task-1", expected_generation=1, status="completed"))
        registry = TaskRegistry(Path(self.temp.name) / "registry.sqlite3")
        with patch.object(task_mirror, "_registry", registry):
            self.assertEqual(task_mirror.flush_task_outbox(self.path), 1)
            record, = registry.list_tasks(owner_id="owner-1", kind="suite_transfer")
            self.assertEqual(record.actor_id, "agent-1")
            self.assertEqual(record.status, "queued")
            completed = self.store.update("task-1", expected_generation=1, status="completed")
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(task_mirror.flush_task_outbox(self.path), 0)

    def test_progress_receipts_survive_restart_without_a_state_change(self) -> None:
        from unittest.mock import patch

        from foundation.task_runtime import mirror as task_mirror

        self.store.create({**self.task(), "actor_id": "actor-1", "progress": 0})
        registry = task_mirror.bound_task_registry()
        with patch("features.test_execution.suite_tasks.flush_task_outbox"):
            self.store.update("task-1", expected_generation=1, status="downloading", progress=10.1)
            self.store.update("task-1", expected_generation=1, progress=42.4)
            self.store.update("task-1", expected_generation=1, progress=42.3, speed_bps=100)
        restarted = SuiteTaskStore(self.path)
        with patch.object(task_mirror, "_registry", registry):
            self.assertEqual(task_mirror.flush_task_outbox(restarted.db_path), 2)
            record, = registry.list_tasks(owner_id="owner-1", kind="suite_transfer")
            self.assertEqual((record.actor_id, record.status, record.progress),
                             ("actor-1", "downloading", 42))
            restarted.update("task-1", expected_generation=1, status="completed", progress=100)
            self.assertEqual(registry.get(record.task_id, owner_id="owner-1").progress, 100)
            self.assertEqual(task_mirror.flush_task_outbox(restarted.db_path), 0)

    def test_transfer_identity_cannot_change(self) -> None:
        self.store.create(self.task())
        with self.assertRaisesRegex(ValueError, "identity is immutable"):
            self.store.update("task-1", expected_generation=1, owner_id="owner-2", status="downloading")
        self.assertEqual(self.store.get("task-1", "owner-1")["status"], "queued")

    def test_rejected_archive_commit_restores_the_previous_file(self) -> None:
        import zipfile

        from features.test_execution.suite_tasks import publish_downloaded_archive

        archive = Path(self.temp.name) / "cts.zip"
        archive.write_bytes(b"previous-archive")
        part = Path(str(archive) + ".part")
        with zipfile.ZipFile(part, "w") as handle:
            handle.writestr("suite/plan.xml", "<suite/>")
        self.store.create(self.task(task_id="task-archive"))
        self.store.update(
            "task-archive", expected_generation=1, status="downloading", progress=10,
        )
        with _creator_process_is_gone():
            self.store.reclaim("task-archive")

        self.assertFalse(publish_downloaded_archive(
            "task-archive", str(archive), generation=1, filename="cts.zip", store=self.store,
        ))
        self.assertEqual(archive.read_bytes(), b"previous-archive")
        restored = self.store.get("task-archive", "owner-1")
        self.assertEqual(restored["status"], "downloading")
        self.assertEqual(restored["execution_generation"], 2)
        self.assertFalse(Path(str(part) + ".previous").exists())
        self.assertFalse(Path(str(part) + ".publishing").exists())
        self.assertTrue(part.is_file())

        self.assertTrue(publish_downloaded_archive(
            "task-archive",
            str(archive),
            generation=2,
            filename="cts.zip",
            store=self.store,
        ))
        completed = self.store.get("task-archive", "owner-1")
        self.assertEqual(completed["status"], "completed")
        self.assertNotEqual(archive.read_bytes(), b"previous-archive")
        self.assertTrue(zipfile.is_zipfile(archive))
        self.assertFalse(part.exists())
        self.assertFalse(Path(str(part) + ".previous").exists())

    def test_recovery_restores_an_uncommitted_archive_swap(self) -> None:
        import zipfile
        from unittest.mock import patch

        from features.test_execution import runtime
        from features.test_execution.transfers_api import recover_suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        archive = root / "cts.zip"
        archive.write_bytes(b"partial-swap")
        previous = Path(str(archive) + ".part.previous")
        with zipfile.ZipFile(previous, "w") as handle:
            handle.writestr("plan.xml", "<suite/>")
        self.store.create({
            **self.task(),
            "status": "downloading",
            "url": "https://example.com/cts.zip",
            "archive_path": str(archive),
        })

        def _close(coroutine):
            coroutine.close()
            return None

        with (
            patch.object(runtime, "suite_task_store", self.store),
            patch.object(runtime, "config_manager") as config,
            patch("features.test_execution.transfers_api.get_default_suites_path", return_value=str(root)),
            patch("features.test_execution.transfers_api._validate_suite_download_url", return_value="https://example.com/cts.zip"),
            patch("features.test_execution.transfers_api._schedule_suite_task", side_effect=_close),
        ):
            config.load_config.return_value = {}
            with _creator_process_is_gone():
                recover_suite_tasks()

        self.assertTrue(zipfile.is_zipfile(archive))
        self.assertEqual(Path(str(archive) + ".part").read_bytes(), b"partial-swap")
        self.assertFalse(previous.exists())
        self.assertNotEqual(self.store.get("task-1", "owner-1")["status"], "completed")

    def test_recovery_drops_the_backup_after_a_readable_archive_swap(self) -> None:
        import zipfile
        from unittest.mock import patch

        from features.test_execution import runtime
        from features.test_execution.transfers_api import recover_suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        archive = root / "cts.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("plan.xml", "<suite/>")
        previous = Path(str(archive) + ".part.previous")
        previous.write_bytes(b"previous-archive")
        self.store.create({
            **self.task(),
            "status": "downloading",
            "url": "https://example.com/cts.zip",
            "archive_path": str(archive),
        })

        with (
            patch.object(runtime, "suite_task_store", self.store),
            patch.object(runtime, "config_manager") as config,
            patch("features.test_execution.transfers_api.get_default_suites_path", return_value=str(root)),
            patch("features.test_execution.transfers_api._validate_suite_download_url", return_value="https://example.com/cts.zip"),
            patch("features.test_execution.transfers_api._schedule_suite_task"),
        ):
            config.load_config.return_value = {}
            with _creator_process_is_gone():
                recover_suite_tasks()

        self.assertTrue(zipfile.is_zipfile(archive))
        self.assertFalse(previous.exists())
        self.assertEqual(self.store.get("task-1", "owner-1")["status"], "completed")

    def test_recovery_restores_a_suite_tree_hidden_by_an_interrupted_swap(self) -> None:
        from unittest.mock import patch

        from features.test_execution import runtime
        from features.test_execution.transfers_api import recover_suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        stage = root / ".suite-stage-crash"
        staged = stage / "suite"
        staged.mkdir(parents=True)
        (staged / "payload.txt").write_bytes(b"new-uncommitted")
        backup = stage / "suite.previous"
        backup.mkdir()
        (backup / "payload.txt").write_bytes(b"previous-suite")
        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "extracting",
            "extract_dir": str(root),
            "target_dir_name": "suite",
            "stage_dir": str(stage),
        })

        with (
            patch.object(runtime, "suite_task_store", self.store),
            patch.object(runtime, "config_manager") as config,
            patch("features.test_execution.transfers_api.get_default_suites_path", return_value=str(root)),
        ):
            config.load_config.return_value = {}
            with _creator_process_is_gone():
                recover_suite_tasks()

        visible = root / "suite" / "payload.txt"
        self.assertEqual(visible.read_bytes(), b"previous-suite")
        self.assertFalse(stage.exists())
        self.assertEqual(self.store.get("extract-1", "owner-1")["status"], "interrupted")

    def test_extract_records_its_stage_directory_before_writing(self) -> None:
        import asyncio
        from unittest.mock import patch

        from features.test_execution import suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        seen: dict[str, object] = {}

        def extract(*_args):
            task = self.store.get("extract-1", "owner-1")
            stage_dir = str(task.get("stage_dir") or "")
            seen["stage_dir"] = stage_dir
            seen["ready"] = stage_dir.startswith(str(root) + os.sep) and os.path.isdir(stage_dir)
            raise RuntimeError("stop before publication")

        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "queued",
            "extract_dir": str(root),
            "target_dir_name": "suite",
        })
        with (
            patch.object(suite_tasks.runtime, "suite_task_store", self.store),
            patch.object(suite_tasks, "_extract_archive_with_progress", side_effect=extract),
        ):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(root / "suite.zip"), str(root), "suite", generation=1,
            ))

        self.assertTrue(seen["ready"])
        self.assertTrue(os.path.basename(str(seen["stage_dir"])).startswith(".suite-stage-"))
        self.assertFalse(os.path.exists(str(seen["stage_dir"])))
        self.assertEqual(self.store.get("extract-1", "owner-1")["status"], "error")

    def test_extract_without_a_target_directory_does_not_write_through(self) -> None:
        import asyncio
        import zipfile
        from unittest.mock import patch

        from features.test_execution import suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        (root / "keep.txt").write_bytes(b"keep")
        archive = root / "suite.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("payload.txt", "staged")
        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "queued",
            "extract_dir": str(root),
            "target_dir_name": "",
        })

        with patch.object(suite_tasks.runtime, "suite_task_store", self.store):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(archive), str(root), "", generation=1,
            ))

        self.assertFalse((root / "payload.txt").exists())
        self.assertEqual((root / "suite" / "payload.txt").read_bytes(), b"staged")
        self.assertEqual((root / "keep.txt").read_bytes(), b"keep")
        self.assertEqual(list(root.glob(".suite-stage-*")), [])
        finished = self.store.get("extract-1", "owner-1")
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["target_dir_name"], "suite")
        self.assertTrue(str(finished["extracted_path"]).endswith(f"{os.sep}suite"))

    def test_missing_extract_directory_does_not_keep_partial_members(self) -> None:
        import asyncio
        from unittest.mock import patch

        from features.test_execution import suite_tasks

        parent = Path(self.temp.name) / "parent"
        parent.mkdir()
        root = parent / "suites"
        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "queued",
            "extract_dir": str(root),
            "target_dir_name": "suite",
        })

        def extract(_archive, dest, name, *_rest):
            leaked = Path(dest) / name
            leaked.mkdir(parents=True, exist_ok=True)
            (leaked / "partial.txt").write_bytes(b"partial")
            raise RuntimeError("stop before publication")

        with (
            patch.object(suite_tasks.runtime, "suite_task_store", self.store),
            patch.object(suite_tasks, "_extract_archive_with_progress", side_effect=extract),
        ):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(parent / "suite.zip"), str(root), "suite", generation=1,
            ))

        self.assertFalse((root / "suite" / "partial.txt").exists())
        self.assertEqual(list(root.glob(".suite-stage-*")), [])
        self.assertEqual(self.store.get("extract-1", "owner-1")["status"], "error")

    def test_rejected_extract_commit_restores_the_previous_tree(self) -> None:
        import asyncio
        import zipfile
        from unittest.mock import patch

        from features.test_execution import suite_tasks

        root = Path(self.temp.name) / "suites"
        visible = root / "suite"
        visible.mkdir(parents=True)
        (visible / "payload.txt").write_bytes(b"old")
        archive = Path(self.temp.name) / "suite.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("payload.txt", "new")
        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "queued",
        })
        self.store.update("extract-1", expected_generation=1, status="extracting", progress=0)
        with _creator_process_is_gone():
            self.store.reclaim("extract-1")

        with patch.object(suite_tasks.runtime, "suite_task_store", self.store):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(archive), str(root), "suite", generation=1,
            ))
        self.assertEqual((visible / "payload.txt").read_bytes(), b"old")
        current = self.store.get("extract-1", "owner-1")
        self.assertEqual(current["status"], "extracting")
        self.assertEqual(current["execution_generation"], 2)
        self.assertEqual(list(root.glob(".suite-stage-*")), [])

        original_update = self.store.update

        def reclaim_before_terminal_write(task_id, *, expected_generation, **updates):
            if updates.get("status") == "completed":
                with _creator_process_is_gone():
                    replacement = self.store.reclaim(task_id)
                self.assertEqual(replacement["execution_generation"], 3)
            return original_update(task_id, expected_generation=expected_generation, **updates)

        with patch.object(suite_tasks.runtime, "suite_task_store", self.store), patch.object(
            self.store, "update", reclaim_before_terminal_write,
        ):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(archive), str(root), "suite", generation=2,
            ))
        self.assertEqual((visible / "payload.txt").read_bytes(), b"old")
        current = self.store.get("extract-1", "owner-1")
        self.assertEqual(current["status"], "extracting")
        self.assertEqual(current["execution_generation"], 3)
        self.assertEqual(list(root.glob(".suite-stage-*")), [])

        with patch.object(suite_tasks.runtime, "suite_task_store", self.store):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(archive), str(root), "suite", generation=3,
            ))
        self.assertEqual((visible / "payload.txt").read_bytes(), b"new")
        completed = self.store.get("extract-1", "owner-1")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["execution_generation"], 3)
        self.assertEqual(list(root.glob(".suite-stage-*")), [])

    def test_busy_commit_preserves_the_previous_tree_until_restart_reconciliation(self) -> None:
        """A SQLite busy/full commit must not cost the extract its previous tree.

        When the completion write and the ledger read both fail, the swap
        outcome is unproven and the stage backup holds the only copy of the
        previous tree. The stage and the active row must survive for restart
        reconciliation; deleting the stage and closing the row would leave an
        uncommitted tree visible forever with the previous tree destroyed.
        """
        import asyncio
        import sqlite3
        import zipfile
        from unittest.mock import patch

        from features.test_execution import runtime, suite_tasks
        from features.test_execution.transfers_api import recover_suite_tasks

        root = Path(self.temp.name) / "suites"
        root.mkdir()
        visible = root / "suite"
        visible.mkdir()
        (visible / "payload.txt").write_bytes(b"old")
        archive = Path(self.temp.name) / "suite.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("payload.txt", "new")
        self.store.create({
            **self.task(task_id="extract-1"),
            "kind": "extract",
            "status": "queued",
            "extract_dir": str(root),
            "target_dir_name": "suite",
        })

        real_update = self.store.update

        def busy_completed_write(task_id, *, expected_generation, **updates):
            if updates.get("status") == "completed":
                raise sqlite3.OperationalError("database is locked")
            return real_update(task_id, expected_generation=expected_generation, **updates)

        busy = sqlite3.OperationalError("database is locked")
        with (
            patch.object(suite_tasks.runtime, "suite_task_store", self.store),
            patch.object(self.store, "update", busy_completed_write),
            patch.object(suite_tasks, "_suite_archive_snapshot", side_effect=busy),
        ):
            asyncio.run(suite_tasks.run_suite_extract_task(
                "extract-1", str(archive), str(root), "suite", generation=1,
            ))

        unsettled = self.store.get("extract-1", "owner-1")
        self.assertEqual(unsettled["status"], "extracting")
        stage_dir = Path(str(unsettled.get("stage_dir") or ""))
        backup = stage_dir / "suite.previous"
        self.assertTrue(backup.is_dir())
        self.assertEqual((backup / "payload.txt").read_bytes(), b"old")

        with (
            patch.object(runtime, "suite_task_store", self.store),
            patch.object(runtime, "config_manager") as config,
            patch("features.test_execution.transfers_api.get_default_suites_path", return_value=str(root)),
        ):
            config.load_config.return_value = {}
            with _creator_process_is_gone():
                recover_suite_tasks()

        self.assertEqual((visible / "payload.txt").read_bytes(), b"old")
        self.assertFalse(backup.exists())
        self.assertEqual(list(root.glob(".suite-stage-*")), [])
        for residue in root.rglob("*"):
            self.assertFalse(
                residue.name.endswith((".previous", ".publishing")), str(residue),
            )
        self.assertEqual(self.store.get("extract-1", "owner-1")["status"], "interrupted")

    def test_active_archive_lookup_does_not_disclose_owner_in_api_layer(self) -> None:
        self.store.create(self.task())
        found = self.store.find_active_download("/srv/suites/cts.zip")
        self.assertEqual(found["owner_id"], "owner-1")
        self.assertIsNone(
            self.store.find_active_download("/srv/suites/another.zip")
        )


class SuiteExtractionShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_drains_extraction_before_releasing_ownership(self) -> None:
        import asyncio
        from threading import Event
        from unittest.mock import patch

        from features.test_execution import suite_tasks

        entered, release = Event(), Event()
        updates = []
        published = []

        def extract(*_args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test extraction was not released")
            return {"extracted_count": 1}

        def update(_task_id, **fields):
            updates.append(fields)
            return dict(fields)

        def publish_suite(*_args, **kwargs):
            published.append(kwargs)
            return True

        with tempfile.TemporaryDirectory() as extract_dir, patch.object(
            suite_tasks, "_extract_archive_with_progress", side_effect=extract,
        ), patch.object(
            suite_tasks, "update_suite_task", side_effect=update,
        ), patch.object(
            suite_tasks, "publish_extracted_suite", side_effect=publish_suite,
        ):
            task = asyncio.create_task(
                suite_tasks.run_suite_extract_task(
                    "task-1", os.path.join(extract_dir, "suite.zip"), extract_dir, "suite", generation=1,
                )
            )
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertEqual([entry["status"] for entry in updates], ["extracting"])
                self.assertEqual(published, [])
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            self.assertEqual(len(published), 1)
            self.assertEqual(published[0]["generation"], 1)


if __name__ == "__main__":
    unittest.main()
