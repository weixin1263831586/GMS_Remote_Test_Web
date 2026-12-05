"""The durable task registry is the single record behind the task contracts."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from foundation.task_lifecycle import TaskKindContract, TaskPhase, register_task_kind
from foundation.task_registry import TaskRecord, TaskRegistry, TaskRegistryError


register_task_kind(TaskKindContract(
    kind="registry_probe",
    transitions={"queued": {"running", "cancelled"}, "running": {"done", "failed", "cancelled"}},
    phases={
        "queued": TaskPhase.QUEUED, "running": TaskPhase.RUNNING,
        "done": TaskPhase.SUCCEEDED, "failed": TaskPhase.FAILED, "cancelled": TaskPhase.CANCELLED,
    },
    terminal=frozenset({"done", "failed", "cancelled"}),
    global_targets=frozenset({"failed", "cancelled"}),
    cancellable=frozenset({"queued", "running"}),
    progress_field="percent",
    idempotent_updates=True,
    owner_required=True,
))


class TaskRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / "tasks.db")

    def tearDown(self):
        self.temp.cleanup()

    def _register(self, key="request-1", owner="owner-a"):
        record, created = self.registry.register(
            "registry_probe", owner_id=owner, actor_id=owner, key=key,
        )
        self.assertTrue(created)
        return record

    def test_same_request_returns_the_same_task(self):
        first = self._register()
        again, created = self.registry.register(
            "registry_probe", owner_id="owner-a", actor_id="owner-a", key="request-1",
        )
        self.assertFalse(created)
        self.assertEqual(again.task_id, first.task_id)
        self.assertEqual(len(self.registry.list_tasks(kind="registry_probe")), 1)

    def test_progress_is_monotonic_and_terminal_is_frozen(self):
        record = self._register()
        self.registry.update(record.task_id, status="running", progress=60)
        self.registry.update(record.task_id, progress=25)  # late callback
        self.assertEqual(self.registry.get(record.task_id).progress, 60)

        self.registry.update(record.task_id, status="done", progress=100, result={"rows": 3})
        final = self.registry.get(record.task_id)
        self.assertTrue(final.terminal)
        self.assertEqual(final.result, {"rows": 3})
        with self.assertRaises(TaskRegistryError):
            self.registry.update(record.task_id, status="running")

    def test_contract_rejects_an_unknown_transition(self):
        record = self._register()
        with self.assertRaises(TaskRegistryError):
            self.registry.update(record.task_id, status="done")  # queued -> done is not allowed

    def test_owner_scoped_reads_and_writes(self):
        record = self._register(owner="owner-a")
        self.assertIsNone(self.registry.get(record.task_id, owner_id="owner-b"))
        with self.assertRaises(TaskRegistryError):
            self.registry.update(record.task_id, status="running", owner_id="owner-b")

    def test_events_are_recorded_in_order(self):
        record = self._register()
        self.registry.update(record.task_id, status="running", progress=40)
        self.registry.update(record.task_id, status="done", progress=100)
        history = self.registry.events(record.task_id)
        self.assertEqual([event["status"] for event in history], ["queued", "running", "done"])
        self.assertEqual([event["progress"] for event in history[1:]], [40, 100])
        self.assertEqual(self.registry.events(record.task_id, after=history[1]["seq"]),
                         history[2:])

    def test_cancel_uses_the_contract_cancellable_set(self):
        record = self._register()
        self.registry.update(record.task_id, status="running")
        self.assertEqual(self.registry.cancel(record.task_id).status, "cancelled")
        with self.assertRaises(TaskRegistryError):
            self.registry.cancel(record.task_id)  # terminal tasks are not cancellable

    def test_restart_reconciliation_never_revives_a_terminal_task(self):
        running = self._register(key="still-running")
        self.registry.update(running.task_id, status="running")
        finished = self._register(key="finished")
        self.registry.update(finished.task_id, status="running")
        self.registry.update(finished.task_id, status="done", progress=100)

        interrupted = self.registry.reconcile_interrupted()
        self.assertEqual(interrupted, [running.task_id])
        reopened = self.registry.get(running.task_id)
        self.assertEqual((reopened.status, reopened.error), ("failed", "controller_restart"))
        self.assertTrue(reopened.terminal)
        self.assertEqual(self.registry.get(finished.task_id).status, "done")

    def test_records_survive_a_new_owner_instance(self):
        record = self._register()
        self.registry.update(record.task_id, status="running", progress=55)
        reopened = TaskRegistry(Path(self.temp.name) / "tasks.db")
        stored: TaskRecord = reopened.get(record.task_id)
        self.assertEqual((stored.status, stored.progress, stored.phase), ("running", 55, TaskPhase.RUNNING))

    def test_registry_path_is_built_from_the_data_root(self):
        from foundation.task_registry import default_registry_path

        self.assertEqual(default_registry_path("/data"), Path("/data/tasks/task_registry.db"))


if __name__ == "__main__":
    unittest.main()
