"""One ownership rule for every registered task kind.

A task record that cannot say whose work it is has no reader: another process
cannot list it, a restart cannot ask the owning account what happened, and the
idempotency key cannot be scoped to a principal. This gate therefore walks every
kind the application registers and requires the same behaviour: an
account-scoped kind refuses an owner-less projection and accepts an owned one,
and a deployment-scoped kind declares that choice explicitly instead of leaving
ownership undecided.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import features.apk.service
import features.assistant.turn_task
import features.automation.models
import features.build.models
import features.cluster.state_machine
import features.devices.serial.task_contract
import features.firmware.task_contract
import features.gms.radar.repository
import features.gms.scanner
import features.knowledge.upload_progress
import features.redmine.ai_execution_ledger
import features.redmine.daily_brief.repository
import features.redmine.evidence.store
import features.redmine.repository.schema
import features.reports.task_contract
import features.test_execution.suite_tasks
import foundation.diagnosis.repository
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.lifecycle import TaskScope, iter_contracts
from foundation.task_runtime.mirror import (
    bind_task_registry,
    ensure_task_outbox,
    flush_task_outbox,
    stage_task_mirror,
)
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


# Importing these modules is what registers their task contracts; the gate below
# then runs over everything the application actually declares.
_CONTRACT_MODULES = (
    features.apk.service,
    features.assistant.turn_task,
    features.automation.models,
    features.build.models,
    features.cluster.state_machine,
    features.devices.serial.task_contract,
    foundation.diagnosis.repository,
    features.firmware.task_contract,
    features.gms.radar.repository,
    features.gms.scanner,
    features.knowledge.upload_progress,
    features.redmine.ai_execution_ledger,
    features.redmine.daily_brief.repository,
    features.redmine.evidence.store,
    features.redmine.repository.schema,
    features.reports.task_contract,
    features.test_execution.suite_tasks,
)


class TaskOwnershipContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.registry = TaskRegistry(Path(self.directory.name) / "tasks.db")
        # One domain journal standing in for any feature database.
        self.journal = Path(self.directory.name) / "domain.db"
        bind_task_registry(self.registry)
        self.addCleanup(bind_task_registry, None)

    def _initial(self, kind: str) -> str:
        return next(status for status in self._contract(kind).transitions)

    def _contract(self, kind: str):
        return next(contract for contract in iter_contracts() if contract.kind == kind)

    def test_every_kind_declares_who_owns_it(self):
        self.assertTrue(_CONTRACT_MODULES)
        kinds = {contract.kind: contract for contract in iter_contracts()}
        self.assertTrue(kinds)
        for kind, contract in kinds.items():
            self.assertIsInstance(contract.scope, TaskScope, kind)
            self.assertEqual(contract.owner_required, contract.scope is TaskScope.ACCOUNT, kind)

    def _project(self, kind: str, task_id: str, status: str, **identity) -> int:
        """Commit one receipt through the outbox; return delivered count."""
        with connect_sqlite(self.journal) as conn:
            ensure_task_outbox(conn)
            conn.execute("BEGIN IMMEDIATE")
            stage_task_mirror(conn, kind, task_id, owner_id=identity.get("owner_id", ""),
                              actor_id=identity.get("actor_id", ""), status=status)
        return flush_task_outbox(self.journal)

    def test_account_scoped_kind_refuses_an_unidentified_record(self):
        for contract in iter_contracts():
            if contract.scope is not TaskScope.ACCOUNT:
                continue
            with self.subTest(kind=contract.kind):
                status = next(iter(contract.transitions))
                # No owner, an owner without an acting principal, and an actor
                # without an owner: none may reach the journal, and each must
                # fail the caller's domain transaction instead of being skipped.
                for identity in ({}, {"owner_id": "owner-a"}, {"actor_id": "actor-a"}):
                    with self.assertRaises(ValueError):
                        self._project(contract.kind, f"{contract.kind}-x", status, **identity)
                self.assertEqual([], self.registry.list_tasks(owner_id="", kind=contract.kind))
                self.assertEqual([], self.registry.list_tasks(owner_id="owner-a", kind=contract.kind))

    def test_account_scoped_kind_records_the_identity_it_was_given(self):
        for contract in iter_contracts():
            if contract.scope is not TaskScope.ACCOUNT:
                continue
            with self.subTest(kind=contract.kind):
                status = next(iter(contract.transitions))
                self.assertEqual(1, self._project(
                    contract.kind, f"{contract.kind}-owned", status,
                    owner_id="owner-a", actor_id="actor-a",
                ))
                records = self.registry.list_tasks(owner_id="owner-a", kind=contract.kind)
                self.assertEqual(1, len(records))
                self.assertEqual(("owner-a", "actor-a"), (records[0].owner_id, records[0].actor_id))

    def test_only_deployment_scans_are_scoped_to_the_deployment(self):
        # Deployment scans and automatic Worker inventory discovery have
        # no owning account. All other kinds must retain account ownership.
        system = {c.kind for c in iter_contracts() if c.scope is TaskScope.SYSTEM}
        self.assertEqual({"gms_update_scan", "redmine_scan", "radar_system_scan",
                          "worker_host_command"}, system)


    def test_assistant_turn_cannot_inherit_another_request_execution(self):
        turns = features.assistant.turn_task
        session = {"session_id": "concurrent-turn", "owner_id": "owner-a"}
        turns.start_assistant_turn(session, "actor-a")
        self.addCleanup(turns.release_assistant_turn, "concurrent-turn", "failed", owner="request")
        with self.assertRaises(ApiError) as conflict:
            turns.start_assistant_turn(session, "actor-b")
        self.assertEqual(conflict.exception.status_code, 409)
        records = self.registry.list_tasks(owner_id="owner-a", kind="assistant_turn")
        self.assertEqual([(r.actor_id, r.status) for r in records], [("actor-a", "running")])
        turns.release_assistant_turn("concurrent-turn", "completed", owner="request")
        turns.start_assistant_turn(session, "actor-b")
        turns.release_assistant_turn("concurrent-turn", "completed", owner="request")
        self.assertEqual(len(self.registry.list_tasks(owner_id="owner-a", kind="assistant_turn")), 2)

    def test_assistant_registration_failure_blocks_business_execution(self):
        turns = features.assistant.turn_task
        session = {"session_id": "failed-turn", "owner_id": "owner-a"}
        with (
            patch.object(self.registry, "register", side_effect=OSError("unavailable")),
            self.assertRaises(ApiError) as unavailable,
        ):
            turns.start_assistant_turn(session, "actor-a")
        self.assertEqual(unavailable.exception.status_code, 503)
        self.assertEqual(turns.turn_owner("failed-turn"), "")
        self.assertEqual(self.registry.list_tasks(owner_id="owner-a", kind="assistant_turn"), [])
        with self.assertRaises(ApiError) as forbidden:
            turns.start_assistant_turn(session, "")
        self.assertEqual(forbidden.exception.status_code, 403)

    def test_assistant_failure_while_stopping_does_not_claim_cancelled(self):
        turns = features.assistant.turn_task
        session = {"session_id": "stop-failure", "owner_id": "owner-a"}
        turns.start_assistant_turn(session, "actor-a")
        self.addCleanup(turns.release_assistant_turn, "stop-failure", "failed", owner="request")
        turns.request_stop_assistant_turn("stop-failure")
        records = self.registry.list_tasks(owner_id="owner-a", kind="assistant_turn")
        self.assertEqual(records[0].status, "stopping")
        turns.release_assistant_turn("stop-failure", "failed", owner="request")
        record = self.registry.get(records[0].task_id, owner_id="owner-a")
        self.assertEqual(record.status, "failed")
        self.assertEqual(turns.turn_owner("stop-failure"), "")


if __name__ == "__main__":
    unittest.main()
