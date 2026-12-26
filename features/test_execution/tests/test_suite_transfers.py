"""Ordering invariants of the shared suite-transfer publication.

The API layer only picks a response envelope; the stage, the task row and the
backup swap order live in ``suite_transfers``. These tests pin that order
because a Controller exit at any step must leave a reconcilable record.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from features.test_execution import suite_remote_publish, suite_transfers
from foundation.proc.command_result import CommandResult
from foundation.web.error_model import ApiError


class _Store:
    """Minimal fenced task store recording every write in order.

    ``holds`` models a store whose creation was accepted by the registry; the
    acceptance and rejection paths themselves are exercised against the real
    ``SuiteTaskStore`` and registry in ``test_suite_task_authority.py``.
    """

    def __init__(self, events):
        self.events = events
        self.rows = {}
        self.generation = 1

    def create(self, fields):
        self.events.append(("create", fields.get("kind")))
        row = dict(fields, execution_generation=self.generation, status="queued")
        self.rows[fields["task_id"]] = row
        return self.generation

    def holds(self, task_id, generation):
        row = self.rows.get(task_id)
        return row is not None and int(row.get("execution_generation") or 0) == int(generation)

    def update(self, task_id, expected_generation=None, **fields):
        self.events.append(("update", fields.get("status")))
        row = self.rows.get(task_id)
        if row is None or int(row.get("execution_generation") or 0) != int(expected_generation or 0):
            return None
        row.update(fields)
        return dict(row)

    def reject_created(self, task_id, *, error=""):
        """Close a creation the shared registry refused, as the real store does."""
        self.events.append(("reject", error))
        row = self.rows.get(task_id)
        if row is None:
            return False
        row.update(status="error", error=error, retryable=False)
        return True


class SuiteTransferPublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.store = _Store(self.events)
        self._runtime = suite_transfers.runtime.get_runtime()
        self._saved_store = self._runtime.suite_task_store
        self._runtime.suite_task_store = self.store
        self.addCleanup(setattr, self._runtime, "suite_task_store", self._saved_store)

    async def _publish(self, *, prepare_code=0, run_code=0, publish_result=True):
        def fake_exec(_ssh, command, _timeout):
            self.events.append(("exec", command))
            if "--fail" in command:  # the staged transfer command
                return CommandResult(stdout="", stderr="", code=run_code)
            return CommandResult(stdout="", stderr="", code=prepare_code)

        async def fake_publish(ssh, suite_root, stage_parent, name, *, commit):
            self.events.append(("swap", name))
            if not publish_result:
                return False
            commit()
            self.events.append(("backup-removed", name))
            return True

        with (
            patch.object(suite_remote_publish, "ssh_exec", side_effect=fake_exec),
            patch.object(suite_remote_publish, "publish_remote_extract", side_effect=fake_publish),
            patch.object(suite_remote_publish, "remove_remote_stage",
                         side_effect=lambda *_a: self.events.append(("stage-removed",))),
        ):
            return await suite_transfers.publish_remote_stage(
                object(),
                identity=SimpleNamespace(owner_id="owner-1", actor_id="actor-1"),
                suite_root="/srv/suites",
                stage_parent="/srv/suites/.gms-stage-1",
                stage_path="cts-v1",
                prepare_command="mkdir -p /srv/suites/.gms-stage-1/cts-v1",
                command="curl --fail -o /srv/suites/.gms-stage-1/cts-v1 http://example/cts.zip 2>&1",
                timeout=600,
                task_fields={"kind": "download", "transport": "ssh"},
                completion_message="Download complete: cts-v1",
                failure_error="套件压缩包下载失败（Worker 远端错误）",
                log_label="suite archive download",
            )

    async def test_task_is_recorded_before_the_stage_exists(self):
        self.assertTrue(await self._publish())

        kinds = [event[0] for event in self.events]
        self.assertEqual(kinds[0], "create")
        self.assertLess(kinds.index("create"), kinds.index("exec"))

    async def test_commit_precedes_backup_removal(self):
        self.assertTrue(await self._publish())

        statuses = [event for event in self.events if event[0] == "update"]
        self.assertIn(("update", "completed"), statuses)
        committed = self.events.index(("update", "completed"))
        self.assertLess(committed, self.events.index(("backup-removed", "cts-v1")))
        self.assertEqual(self.store.rows[next(iter(self.store.rows))]["status"], "completed")

    async def test_prepare_failure_discards_the_stage_and_closes_the_row(self):
        self.assertFalse(await self._publish(prepare_code=1))

        self.assertIn(("stage-removed",), self.events)
        self.assertIn(("update", "error"), self.events)
        row = self.store.rows[next(iter(self.store.rows))]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"], "套件压缩包下载失败（Worker 远端错误）")
        self.assertFalse(row["retryable"])
        # 远端工具从未执行，且绝不进入交换。
        self.assertFalse(any(event[0] == "swap" for event in self.events))

    async def test_transfer_failure_discards_the_stage_and_keeps_the_row_retry_free(self):
        self.assertFalse(await self._publish(run_code=22))

        self.assertIn(("stage-removed",), self.events)
        row = self.store.rows[next(iter(self.store.rows))]
        self.assertEqual(row["status"], "error")
        self.assertFalse(row["retryable"])

    async def test_rejected_publish_closes_the_row_without_marking_completion(self):
        self.assertFalse(await self._publish(publish_result=False))

        statuses = [event[1] for event in self.events if event[0] == "update"]
        self.assertNotIn("completed", statuses)
        self.assertEqual(self.store.rows[next(iter(self.store.rows))]["status"], "error")


class StartLocalExtractTests(unittest.IsolatedAsyncioTestCase):
    """Admission of ``POST /api/test/suites/extract-start``.

    The transfer service decides whether the work may run and owns the row and
    the schedule; the route only renders the envelope. These tests hold the
    service to that contract, including the rejections that must happen before
    any row or task exists.
    """

    def setUp(self):
        self.events = []
        self.store = _Store(self.events)
        self._runtime = suite_transfers.runtime.get_runtime()
        self._saved_store = self._runtime.suite_task_store
        self._runtime.suite_task_store = self.store
        self.addCleanup(setattr, self._runtime, "suite_task_store", self._saved_store)

        from pathlib import Path
        from tempfile import TemporaryDirectory

        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "suites"
        self.root.mkdir()
        self.config = {"suites_path": str(self.root)}

    def _identity(self):
        return SimpleNamespace(owner_id="owner-1", actor_id="actor-1")

    def _valid_archive(self, name="cts.zip"):
        import zipfile

        archive = self.root / name
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("payload.txt", "content")
        return archive

    def _start(self, **overrides):
        fields = {
            "config": self.config,
            "archive_path": str(self._valid_archive()),
            "extract_dir": str(self.root),
            "target_dir_name": "cts",
        }
        fields.update(overrides)
        return suite_transfers.start_local_extract(self._identity(), **fields)

    async def test_valid_archive_is_recorded_and_scheduled_once(self):
        scheduled = []

        def fake_schedule(coroutine):
            coroutine.close()
            scheduled.append(coroutine)

        with (
            patch.object(suite_transfers.suite_tasks, "schedule_suite_task",
                         side_effect=fake_schedule),
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
        ):
            started = suite_transfers.start_local_extract(
                self._identity(),
                config=self.config,
                archive_path=str(self._valid_archive()),
                extract_dir=str(self.root),
                target_dir_name="cts",
            )

        self.assertEqual(len(scheduled), 1)
        self.assertEqual([event for event in self.events if event[0] == "create"], [("create", "extract")])
        row = self.store.rows[started["task_id"]]
        # The caller's identity and the exact generation own the work, and the
        # resolved (not the raw) paths are recorded.
        self.assertEqual(row["owner_id"], "owner-1")
        self.assertEqual(row["actor_id"], "actor-1")
        self.assertEqual(row["execution_generation"], 1)
        self.assertEqual(row["archive_path"], str(self.root / "cts.zip"))
        self.assertEqual(row["extract_dir"], str(self.root))
        self.assertEqual(row["target_dir_name"], "cts")
        self.assertEqual(started["target_dir_name"], "cts")

    async def test_path_outside_the_suites_root_is_rejected_before_any_row(self):
        escaping = self.root.parent / "escape.zip"
        escaping.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        with (
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            self.assertRaises(ApiError) as caught,
        ):
            suite_transfers.start_local_extract(
                self._identity(),
                config=self.config,
                archive_path=str(escaping),
                extract_dir=str(self.root),
                target_dir_name="cts",
            )
        self.assertEqual(caught.exception.code, "MALFORMED_REQUEST")
        self.assertIn("archive_path must stay inside suites_path", caught.exception.message)
        self.assertEqual(self.events, [])

    async def test_extract_dir_outside_the_suites_root_is_rejected(self):
        with (
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            self.assertRaises(ApiError) as caught,
        ):
            self._start(extract_dir=str(self.root.parent / "elsewhere"))
        self.assertEqual(caught.exception.code, "MALFORMED_REQUEST")
        self.assertIn("extract_dir must stay inside suites_path", caught.exception.message)
        self.assertEqual(self.events, [])

    async def test_remote_deployment_is_refused(self):
        with (
            patch.object(suite_transfers, "is_config_host_local", return_value=False),
            self.assertRaises(ApiError) as caught,
        ):
            self._start()
        self.assertEqual(caught.exception.code, "MALFORMED_REQUEST")
        self.assertIn("local host mode", caught.exception.message)
        self.assertEqual(self.events, [])

    async def test_empty_archive_path_is_rejected(self):
        with self.assertRaises(ApiError) as caught:
            self._start(archive_path="")
        self.assertEqual(caught.exception.code, "MALFORMED_REQUEST")
        self.assertEqual(self.events, [])

    async def test_missing_archive_is_not_found(self):
        with (
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            self.assertRaises(ApiError) as caught,
        ):
            self._start(archive_path=str(self.root / "absent.zip"))
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertEqual(self.events, [])

    async def test_incomplete_archive_is_rejected(self):
        truncated = self.root / "truncated.zip"
        truncated.write_bytes(b"PK\x03\x04" + b"\x00" * 8)
        with (
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            self.assertRaises(ApiError) as caught,
        ):
            self._start(archive_path=str(truncated))
        self.assertEqual(caught.exception.code, "MALFORMED_REQUEST")
        self.assertIn("Incomplete or unsupported archive", caught.exception.message)
        self.assertEqual(self.events, [])

    async def test_registry_rejection_starts_no_task(self):
        """A row the shared registry cannot address must not be scheduled."""
        scheduled = []

        with (
            patch.object(suite_transfers.suite_tasks, "schedule_suite_task",
                         side_effect=scheduled.append),
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            patch.object(suite_transfers, "bound_task_registry", return_value=None),
            self.assertRaises(ApiError) as caught,
        ):
            self._start()

        self.assertEqual(caught.exception.code, "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(scheduled, [])
        self.assertEqual(self.events, [])

    async def test_unaccepted_creation_is_rejected_and_not_scheduled(self):
        """``holds`` refusing the new generation closes the row, not the task."""
        scheduled = []

        with (
            patch.object(suite_transfers.suite_tasks, "schedule_suite_task",
                         side_effect=scheduled.append),
            patch.object(suite_transfers, "is_config_host_local", return_value=True),
            patch.object(self.store, "holds", return_value=False),
            self.assertRaises(ApiError) as caught,
        ):
            self._start()

        self.assertEqual(caught.exception.code, "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(scheduled, [])
        # The refused creation is committed as terminal rather than left queued
        # for a later recovery pass to execute.
        self.assertEqual(self.store.rows[next(iter(self.store.rows))]["status"], "error")


if __name__ == "__main__":
    unittest.main()
