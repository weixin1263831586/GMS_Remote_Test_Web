"""The shared task lifecycle contract: one vocabulary over four native machines.

Each business state machine stays the source of truth for its own transitions;
these tests pin that the contract view (phase, terminal, recovery, progress) is
derived from it rather than drifting beside it, and that a mis-declared contract
is rejected instead of silently accepted.
"""

import asyncio
import unittest
from unittest.mock import patch

from foundation.task_runtime import lifecycle as task_lifecycle
from foundation.task_runtime.lifecycle import (
    TaskIdentity,
    TaskKindContract,
    TaskPhase,
    TaskResourceScope,
    TaskScope,
    advance_progress,
    idempotency_key,
    normalize_progress,
    register_task_kind,
    task_identity,
)
from foundation.task_runtime.tasks import LeaseLostError, TaskLeaseScope


PERCENT_TASK = TaskKindContract(
    kind="test_percent",
    scope=TaskScope.ACCOUNT,
    transitions={"queued": {"completed"}},
    phases={"queued": TaskPhase.QUEUED, "completed": TaskPhase.SUCCEEDED},
    terminal=frozenset({"completed"}),
    global_targets=frozenset({"completed"}),
    progress_field="progress",
)
NO_PERCENT_TASK = TaskKindContract(
    kind="test_no_percent",
    scope=TaskScope.SYSTEM,
    transitions={"running": {"completed"}},
    phases={"running": TaskPhase.RUNNING, "completed": TaskPhase.SUCCEEDED},
    terminal=frozenset({"completed"}),
)


# Synthetic contracts must not enter the deployment registry during collection.
# The ownership gate inspects the complete production registry, not a test allowlist.
def setUpModule():
    registry_patch = patch.dict(task_lifecycle._CONTRACTS)
    registry_patch.start()
    unittest.addModuleCleanup(registry_patch.stop)
    register_task_kind(PERCENT_TASK)
    register_task_kind(NO_PERCENT_TASK)


class ProgressTests(unittest.TestCase):
    def test_progress_is_read_from_the_declared_field(self):
        self.assertEqual(normalize_progress("test_percent", {"progress": 42}), 42)
        self.assertEqual(normalize_progress("test_percent", {}), 0)
        self.assertEqual(normalize_progress("test_percent", {"progress": 130}), 100)
        self.assertEqual(normalize_progress("test_percent", {"progress": -5}), 0)

    def test_unusable_progress_is_not_invented(self):
        self.assertIsNone(normalize_progress("test_percent", {"progress": "not-a-number"}))
        self.assertIsNone(normalize_progress("test_percent", {"progress": float("nan")}))
        # Kinds that report page counts have no percent to show.
        self.assertIsNone(normalize_progress("test_no_percent", {"progress": 5}))
        self.assertIsNone(normalize_progress("test_percent", {"progress": float("inf")}))

    def test_late_callbacks_do_not_move_progress_backwards(self):
        self.assertEqual(advance_progress(60, 40), 60)
        self.assertEqual(advance_progress(60, 80), 80)
        self.assertEqual(advance_progress(None, 0), 0)
        # No new reading keeps the current value instead of clearing the bar.
        self.assertEqual(advance_progress(30, None), 30)
        self.assertEqual(advance_progress(-5, 150), 100)


class ContractValidationTests(unittest.TestCase):
    """A mis-declared contract must fail at import time, not behave differently at runtime."""

    def test_unknown_source_cannot_use_global_targets(self):
        self.assertFalse(PERCENT_TASK.allows("unknown", "completed"))

    def test_terminal_status_is_not_an_idempotent_write(self):
        contract = TaskKindContract(
            kind="idempotent_probe",
            scope=TaskScope.SYSTEM,
            transitions={"running": {"done"}},
            phases={"running": TaskPhase.RUNNING, "done": TaskPhase.SUCCEEDED},
            terminal=frozenset({"done"}),
            idempotent_updates=True,
        )
        self.assertTrue(contract.allows("running", "running"))
        self.assertFalse(contract.allows("done", "done"))
        self.assertFalse(contract.allows("done", "running"))

    def test_status_without_a_phase_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", scope=TaskScope.SYSTEM, transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED},
                terminal=frozenset({"b"}),
            )

    def test_terminal_status_with_outgoing_transitions_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", scope=TaskScope.SYSTEM, transitions={"a": {"b"}, "b": {"a"}},
                phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}),
            )

    def test_terminal_status_cannot_be_resumable_or_cancellable(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", scope=TaskScope.SYSTEM, transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}), resumable=frozenset({"b"}),
            )

    def test_unknown_status_in_terminal_or_flags_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", scope=TaskScope.SYSTEM, transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b", "ghost"}),
            )
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", scope=TaskScope.SYSTEM, transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}), cancellable=frozenset({"ghost"}),
            )

    def test_re_registering_a_kind_with_a_different_contract_is_rejected(self):
        other = TaskKindContract(
            kind="test_percent", scope=TaskScope.ACCOUNT, transitions={"a": {"b"}},
            phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED}, terminal=frozenset({"b"}),
        )
        with self.assertRaises(ValueError):
            register_task_kind(other)


class IdentityTests(unittest.TestCase):
    def test_identity_requires_a_task_id_and_rejects_self_parenting(self):
        identity = task_identity("test_percent", {"task_id": " t1 ", "owner_id": "u1"})
        self.assertEqual((identity.task_id, identity.owner_id, identity.parent_id), ("t1", "u1", ""))
        with self.assertRaises(ValueError):
            task_identity("test_percent", {"owner_id": "u1"})
        with self.assertRaises(ValueError):
            TaskIdentity(kind="test_percent", task_id="t1", owner_id="u1", parent_id="t1")

    def test_idempotency_key_is_bound_to_kind_owner_and_field_boundaries(self):
        def key(*parts):
            return idempotency_key("test_percent", *parts, owner_id="u1")

        self.assertEqual(key("a", "b"), key("a", "b"))
        self.assertNotEqual(key("a", "b"), key("ab"))
        self.assertNotEqual(key("a"), idempotency_key("test_no_percent", "a", owner_id="u1"))
        self.assertNotEqual(key("a\x1fb", "c"), key("a", "b\x1fc"))
        self.assertNotEqual(key("a"), idempotency_key("test_percent", "a", owner_id="u2"))
        self.assertEqual(len(key(None, " a ")), 64)
        with self.assertRaises(ValueError):
            idempotency_key("test_percent", "a")


class ResourceScopeTests(unittest.TestCase):
    def test_all_steps_run_once_even_when_one_fails(self):
        released = []
        scope = TaskResourceScope("test_percent")
        scope.defer("temp", lambda: released.append("temp"))
        scope.defer("lease", lambda: (_ for _ in ()).throw(RuntimeError("lease")))
        scope.defer("claim", lambda: released.append("claim"))

        failures = scope.release()
        self.assertEqual(released, ["claim", "temp"])
        self.assertEqual([description for description, _ in failures], ["lease"])
        self.assertTrue(scope.released)
        self.assertEqual(scope.release(), failures)  # idempotent
        self.assertEqual(released, ["claim", "temp"])

    def test_deferring_after_release_is_a_bug(self):
        scope = TaskResourceScope("test_percent")
        scope.release()
        with self.assertRaises(RuntimeError):
            scope.defer("late", lambda: None)


class AsyncResourceScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_survives_a_cancelled_waiter_and_runs_once(self):
        started, finish = asyncio.Event(), asyncio.Event()
        calls = []
        scope = TaskResourceScope("test_percent")

        async def cleanup():
            calls.append("started")
            started.set()
            await finish.wait()
            calls.append("finished")

        scope.defer_async("release claim", cleanup)
        first = asyncio.create_task(scope.release_async())
        await started.wait()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        with self.assertRaises(RuntimeError):
            scope.release()
        finish.set()
        self.assertEqual(await scope.release_async(), ())
        self.assertEqual(scope.release(), ())
        self.assertEqual(calls, ["started", "finished"])


if __name__ == "__main__":
    unittest.main()

class TaskLeaseFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_exception_invalidates_scope(self):
        def renew():
            raise OSError("registry unavailable")

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0) as scope:
                await asyncio.wait_for(scope._heartbeat, timeout=2)
                self.assertTrue(scope.lost)
                scope.check()
