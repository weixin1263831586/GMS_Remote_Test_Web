"""The shared task lifecycle contract: one vocabulary over four native machines.

Each business state machine stays the source of truth for its own transitions;
these tests pin that the contract view (phase, terminal, recovery, progress) is
derived from it rather than drifting beside it, and that a mis-declared contract
is rejected instead of silently accepted.
"""

import unittest

# Import the owning features so their contracts register, exactly as the app
# does at startup; the tests then verify the shared view of those machines.
import features.apk.service
import features.automation.models
import features.cluster.state_machine
import features.gms.radar.repository  # noqa: F401
from foundation.task_lifecycle import (
    TaskIdentity,
    TaskKindContract,
    TaskPhase,
    TaskResourceScope,
    advance_progress,
    can_cancel,
    can_resume,
    common_phase,
    idempotency_key,
    is_terminal,
    normalize_progress,
    register_task_kind,
    registered_task_kinds,
    task_identity,
    task_kind,
)


class RegisteredContractTests(unittest.TestCase):
    def test_every_business_kind_declares_one_contract(self):
        self.assertEqual(
            registered_task_kinds(),
            ("apk_analysis", "automation_run", "cluster_job", "radar_scan"),
        )

    def test_the_contract_table_is_the_business_transition_table(self):
        from features.apk.service import _APK_TRANSITIONS
        from features.cluster.state_machine import _ALLOWED_TRANSITIONS
        from features.gms.radar.repository import _SCAN_TRANSITIONS

        self.assertIs(task_kind("apk_analysis").transitions, _APK_TRANSITIONS)
        self.assertIs(task_kind("cluster_job").transitions, _ALLOWED_TRANSITIONS)
        self.assertIs(task_kind("radar_scan").transitions, _SCAN_TRANSITIONS)

    def test_common_phases_cover_every_kind(self):
        self.assertIs(common_phase("apk_analysis", "uploaded"), TaskPhase.QUEUED)
        self.assertIs(common_phase("apk_analysis", "error"), TaskPhase.FAILED)
        self.assertIs(common_phase("cluster_job", "stopping"), TaskPhase.STOPPING)
        self.assertIs(common_phase("radar_scan", "partial"), TaskPhase.PARTIAL)
        self.assertIs(common_phase("automation_run", "waiting_device"), TaskPhase.QUEUED)
        self.assertIs(common_phase("automation_run", "flash_verified"), TaskPhase.RUNNING)
        # An unmapped status is surfaced, never guessed into a phase.
        self.assertIs(common_phase("cluster_job", "worker_lost"), TaskPhase.UNKNOWN)

    def test_terminal_and_recovery_follow_each_machine(self):
        self.assertTrue(is_terminal("apk_analysis", "completed"))
        self.assertFalse(is_terminal("apk_analysis", "error"))
        self.assertTrue(can_resume("apk_analysis", "error"))
        self.assertTrue(is_terminal("cluster_job", "cancelled"))
        self.assertTrue(can_resume("cluster_job", "worker_lost"))
        self.assertFalse(can_cancel("cluster_job", "stopping"))
        self.assertTrue(is_terminal("radar_scan", "partial"))
        self.assertFalse(can_resume("automation_run", "completed"))
        self.assertTrue(can_resume("automation_run", "testing"))

    def test_global_terminal_targets_stay_reachable(self):
        run = task_kind("automation_run")
        self.assertTrue(run.allows("testing", "cancelled"))
        self.assertTrue(run.allows("queued", "failed"))
        self.assertFalse(run.allows("completed", "testing"))


class ProgressTests(unittest.TestCase):
    def test_progress_is_read_from_the_declared_field(self):
        self.assertEqual(normalize_progress("apk_analysis", {"progress": 42}), 42)
        self.assertEqual(normalize_progress("apk_analysis", {}), 0)
        self.assertEqual(normalize_progress("apk_analysis", {"progress": 130}), 100)
        self.assertEqual(normalize_progress("apk_analysis", {"progress": -5}), 0)

    def test_unusable_progress_is_not_invented(self):
        self.assertIsNone(normalize_progress("apk_analysis", {"progress": "not-a-number"}))
        self.assertIsNone(normalize_progress("apk_analysis", {"progress": float("nan")}))
        # Kinds that report page counts have no percent to show.
        self.assertIsNone(normalize_progress("radar_scan", {"progress": 5}))
        self.assertIsNone(normalize_progress("cluster_job", {"progress": 5}))

    def test_late_callbacks_do_not_move_progress_backwards(self):
        self.assertEqual(advance_progress(60, 40), 60)
        self.assertEqual(advance_progress(60, 80), 80)
        self.assertEqual(advance_progress(None, 0), 0)
        # No new reading keeps the current value instead of clearing the bar.
        self.assertEqual(advance_progress(30, None), 30)


class ContractValidationTests(unittest.TestCase):
    """A mis-declared contract must fail at import time, not behave differently at runtime."""

    def test_status_without_a_phase_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED},
                terminal=frozenset({"b"}),
            )

    def test_terminal_status_with_outgoing_transitions_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", transitions={"a": {"b"}, "b": {"a"}},
                phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}),
            )

    def test_terminal_status_cannot_be_resumable_or_cancellable(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}), resumable=frozenset({"b"}),
            )

    def test_unknown_status_in_terminal_or_flags_is_rejected(self):
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b", "ghost"}),
            )
        with self.assertRaises(ValueError):
            TaskKindContract(
                kind="t", transitions={"a": {"b"}}, phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED},
                terminal=frozenset({"b"}), cancellable=frozenset({"ghost"}),
            )

    def test_re_registering_a_kind_with_a_different_contract_is_rejected(self):
        other = TaskKindContract(
            kind="cluster_job", transitions={"a": {"b"}},
            phases={"a": TaskPhase.QUEUED, "b": TaskPhase.SUCCEEDED}, terminal=frozenset({"b"}),
        )
        with self.assertRaises(ValueError):
            register_task_kind(other)


class IdentityTests(unittest.TestCase):
    def test_identity_requires_a_task_id_and_rejects_self_parenting(self):
        identity = task_identity("apk_analysis", {"task_id": " t1 ", "owner_id": "u1"})
        self.assertEqual((identity.task_id, identity.owner_id, identity.parent_id), ("t1", "u1", ""))
        with self.assertRaises(ValueError):
            task_identity("apk_analysis", {"owner_id": "u1"})
        with self.assertRaises(ValueError):
            TaskIdentity(kind="apk_analysis", task_id="t1", parent_id="t1")

    def test_idempotency_key_is_stable_and_separates_fields(self):
        self.assertEqual(idempotency_key("k", "a", "b"), idempotency_key("k", "a", "b"))
        self.assertNotEqual(idempotency_key("k", "a", "b"), idempotency_key("k", "ab"))
        self.assertNotEqual(idempotency_key("k", "a"), idempotency_key("other", "a"))
        self.assertEqual(len(idempotency_key("k", None, " a ")), 64)


class ResourceScopeTests(unittest.TestCase):
    def test_all_steps_run_once_even_when_one_fails(self):
        released = []
        scope = TaskResourceScope("cluster_job")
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
        scope = TaskResourceScope("apk_analysis")
        scope.release()
        with self.assertRaises(RuntimeError):
            scope.defer("late", lambda: None)


if __name__ == "__main__":
    unittest.main()
