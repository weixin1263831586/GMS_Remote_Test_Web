"""The shared task lifecycle contract: one vocabulary over four native machines.

Each business state machine stays the source of truth for its own transitions;
these tests pin that the contract view (phase, terminal, recovery, progress) is
derived from it rather than drifting beside it, and that a mis-declared contract
is rejected instead of silently accepted.
"""

from __future__ import annotations

import asyncio
import threading
import unittest
from unittest.mock import patch

import pytest

from foundation.task_runtime import lifecycle as task_lifecycle
from foundation.task_runtime.execution import OwnedExecution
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
from foundation.task_runtime.mirror import bind_task_registry, bound_task_registry
from foundation.task_runtime.registry import TaskRegistry, TaskRegistryError
from foundation.task_runtime.tasks import (
    LeaseLostError,
    TaskLeaseScope,
    cancel_keyed_task,
    renew_lease_until_lost,
    run_owned_thread,
    start_keyed_task,
)
from foundation.web.error_model import ApiError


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

KIND = "owned_execution_probe"
SYSTEM_KIND = "owned_execution_system_probe"
_ACCOUNT_CONTRACT = TaskKindContract(
    kind=KIND,
    scope=TaskScope.ACCOUNT,
    transitions={
        "queued": {"parsing", "stopping"},
        "parsing": {"completed", "stopping"},
        "stopping": {"cancelled"},
    },
    phases={
        "queued": TaskPhase.QUEUED,
        "parsing": TaskPhase.RUNNING,
        "stopping": TaskPhase.STOPPING,
        "completed": TaskPhase.SUCCEEDED,
        "cancelled": TaskPhase.CANCELLED,
        "failed": TaskPhase.FAILED,
    },
    terminal=frozenset({"completed", "cancelled", "failed"}),
    cancellable=frozenset({"queued", "parsing"}),
    global_targets=frozenset({"failed"}),
)
_SYSTEM_CONTRACT = TaskKindContract(
    kind=SYSTEM_KIND,
    scope=TaskScope.SYSTEM,
    transitions={"queued": {"completed"}},
    phases={"queued": TaskPhase.QUEUED, "completed": TaskPhase.SUCCEEDED, "failed": TaskPhase.FAILED},
    terminal=frozenset({"completed", "failed"}),
    global_targets=frozenset({"failed"}),
)


# Synthetic contracts must not enter the deployment registry during collection.
# The ownership gate inspects the complete production registry, not a test allowlist.
def setUpModule():
    registry_patch = patch.dict(task_lifecycle._CONTRACTS)
    registry_patch.start()
    unittest.addModuleCleanup(registry_patch.stop)
    register_task_kind(PERCENT_TASK)
    register_task_kind(NO_PERCENT_TASK)


@pytest.fixture(scope="module", autouse=True)
def _register_probe_contracts(monkeypatch_session=None):
    del monkeypatch_session
    with patch.dict(task_lifecycle._CONTRACTS):
        register_task_kind(_ACCOUNT_CONTRACT)
        register_task_kind(_SYSTEM_CONTRACT)
        yield


@pytest.fixture
def registry(tmp_path):
    previous = bound_task_registry()
    registry = TaskRegistry(tmp_path / "tasks.sqlite3")
    bind_task_registry(registry)
    try:
        yield registry
    finally:
        bind_task_registry(previous)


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


class TaskLeaseFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_exception_invalidates_scope(self):
        def renew():
            raise OSError("registry unavailable")

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0) as scope:
                await asyncio.wait_for(scope._heartbeat, timeout=2)
                self.assertTrue(scope.lost)
                scope.check()


class LeaseScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_finishing_after_lease_loss_is_not_reported_as_success(self):
        calls = {"n": 0}

        def renew():
            calls["n"] += 1
            return calls["n"] < 2  # ownership refused on the second renewal

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0.01) as lease:
                while not lease.lost:
                    await asyncio.sleep(0.01)
                # The work finished, but ownership was already gone.
        self.assertTrue(lease.lost)

    async def test_check_lets_the_caller_stop_before_committing(self):
        executed = []

        def renew():
            return False  # lost on the first renewal

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0.01) as lease:
                executed.append("model call")
                await asyncio.sleep(0.05)
                # The loss is observed before the result is committed.
                lease.check()
                executed.append("commit")

        self.assertEqual(executed, ["model call"])

    async def test_held_lease_completes_and_stops_the_heartbeat(self):
        async with TaskLeaseScope(lambda: True, interval=0.01) as lease:
            await asyncio.sleep(0.05)
            lease.check()
        self.assertFalse(lease.lost)
        self.assertTrue(lease._heartbeat.done())

    async def test_renewal_reports_whether_it_ended_by_loss(self):
        lost = []
        held = asyncio.Event()

        async def run(renew, *, on_lost):
            return await renew_lease_until_lost(renew, interval=0.01, on_lost=on_lost)

        # Ownership refused: the pace returns False and reports the loss.
        self.assertFalse(await run(lambda: False, on_lost=lambda: lost.append("lost")))
        self.assertEqual(lost, ["lost"])

        # Ownership held: the pace keeps running until the owner cancels it.
        task = asyncio.create_task(run(lambda: True, on_lost=lambda: held.set()))
        await asyncio.sleep(0.05)
        self.assertFalse(held.is_set())
        self.assertFalse(task.done())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RenewalContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_renewal_calls_on_error_not_on_lost(self):
        events = []

        def renew():
            raise RuntimeError("database busy")

        with self.assertRaises(RuntimeError):
            await renew_lease_until_lost(renew, interval=0.01)
        self.assertEqual(events, [])

        task = asyncio.create_task(
            renew_lease_until_lost(renew, interval=0.01, on_error=lambda: events.append("error")),
        )
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(events)


def test_owned_execution_requires_identity_when_bound(registry):
    for owner, actor in (("", "actor"), ("owner", "")):
        with pytest.raises(ApiError):
            OwnedExecution(KIND, owner, actor).open()
    assert registry.count_open(KIND) == 0


def test_revoked_handle_rejects_mutations(registry):
    handle = OwnedExecution(KIND, "owner", "actor")
    handle.open()
    handle.mark("parsing")
    handle._stop_heartbeat()
    handle.engaged = False
    for operation in (
        lambda: handle.mark("completed"),
        handle.request_cancel,
        handle.confirm_stop,
    ):
        with pytest.raises(TaskRegistryError):
            operation()
    assert registry.get(handle.task_id, owner_id="owner").status == "parsing"


def test_unbinding_registry_revokes_handle_and_attach_fails_closed(registry):
    handle = OwnedExecution(KIND, "owner", "actor")
    handle.open()
    handle.mark("parsing")
    bind_task_registry(None)
    with pytest.raises(TaskRegistryError, match="no longer bound"):
        handle.mark("completed")
    assert not handle.engaged
    record = registry.get(handle.task_id, owner_id="owner")
    with pytest.raises(ApiError) as unavailable:
        OwnedExecution.attach(record, None)
    assert unavailable.value.status_code == 503

    bind_task_registry(registry)
    with pytest.raises(TaskRegistryError, match="fence is required"):
        OwnedExecution.attach(record, None)
    with pytest.raises(ApiError) as forbidden:
        OwnedExecution(SYSTEM_KIND, "owner", "actor").open()
    assert forbidden.value.status_code == 403

    duplicate_key = "explicit-key"
    first = OwnedExecution(KIND, "owner", "actor", key=duplicate_key)
    first.open()
    first._stop_heartbeat()
    with pytest.raises(ApiError) as conflict:
        OwnedExecution(KIND, "owner", "other-actor", key=duplicate_key).open()
    assert conflict.value.status_code == 409


def test_repeated_cancellation_keeps_owned_resource_until_worker_exits(tmp_path):
    path = tmp_path / "staged.txt"
    path.write_text("data")
    entered = threading.Event()
    cancelled = threading.Event()
    proceed = threading.Event()

    def worker():
        entered.set()
        assert cancelled.wait(5)
        assert proceed.wait(5)
        assert path.read_text() == "data"

    async def run():
        async def owner():
            try:
                await run_owned_thread(worker, cancel_event=cancelled)
            finally:
                path.unlink()

        task = asyncio.create_task(owner())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            assert await asyncio.to_thread(cancelled.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            assert path.exists()
            assert not task.done()
        finally:
            proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()

    asyncio.run(run())


def test_owned_thread_preserves_normal_result_and_error():
    def fail():
        raise ValueError("worker failed")

    assert asyncio.run(run_owned_thread(lambda: 42)) == 42
    with pytest.raises(ValueError, match="worker failed"):
        asyncio.run(run_owned_thread(fail))


def test_prestart_cancel_reclaims_registration():
    async def run():
        tasks = {}

        async def never_started():
            pytest.fail("cancelled before first tick")

        task = start_keyed_task(tasks, "a", never_started())
        cancel_keyed_task(tasks, "a", detach=False)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tasks == {}

    asyncio.run(run())


def test_replaced_task_cannot_remove_new_registration():
    async def run():
        tasks = {}
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first():
            entered.set()
            await asyncio.sleep(60)

        async def second():
            await release.wait()

        old = start_keyed_task(tasks, "a", first())
        await entered.wait()
        new = start_keyed_task(tasks, "a", second())
        with pytest.raises(asyncio.CancelledError):
            await old
        assert tasks["a"] is new
        release.set()
        await new
        assert tasks == {}

    asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
