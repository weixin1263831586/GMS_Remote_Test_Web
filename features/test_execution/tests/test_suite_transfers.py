"""Ordering invariants of the shared suite-transfer publication.

The API layer only picks a response envelope; the stage, the task row and the
backup swap order live in ``suite_transfers``. These tests pin that order
because a Controller exit at any step must leave a reconcilable record.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from features.test_execution import suite_remote_publish, suite_transfers
from foundation.command_result import CommandResult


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


if __name__ == "__main__":
    unittest.main()
