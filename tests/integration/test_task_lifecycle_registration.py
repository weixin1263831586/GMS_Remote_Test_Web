"""Lifecycle contracts exposed by the application's registered features."""

import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import features.apk.service
import features.assistant.turn_task
import features.automation.models
import features.build.models
import features.cluster.state_machine
import features.devices.serial.task_contract
import features.diagnosis.repository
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
from features.gms.repository import connect as connect_gms
from features.gms.sources import SOURCES
from features.redmine.repository import RedmineAgentDB
from foundation.database import connect_sqlite
from foundation.task_lifecycle import (
    TaskPhase,
    can_cancel,
    can_resume,
    common_phase,
    is_terminal,
    registered_task_kinds,
    task_kind,
    validate_transition,
)
from foundation.task_mirror import bind_task_registry, flush_task_outbox
from foundation.task_registry import TaskRegistry


class RegisteredContractTests(unittest.TestCase):
    def test_every_business_kind_declares_one_contract(self):
        self.assertTrue(
            {"ai_execution", "apk_analysis", "assistant_turn", "automation_run", "build_job",
             "cluster_job", "daily_brief_run", "device_command", "device_log", "diagnosis",
             "evidence_snapshot", "firmware_burn", "gms_update_scan", "radar_scan", "redmine_scan",
             "report_parse", "suite_transfer", "knowledge_import"}
            <= set(registered_task_kinds())
        )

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

    def test_device_commands_and_update_scans_follow_their_machines(self):
        self.assertIs(common_phase("device_command", "delivered"), TaskPhase.QUEUED)
        self.assertTrue(validate_transition("device_command", "delivered", "running"))
        self.assertTrue(validate_transition("device_command", "queued", "completed"))
        self.assertFalse(validate_transition("device_command", "completed", "queued"))
        self.assertTrue(is_terminal("device_command", "cancelled"))
        self.assertTrue(can_cancel("device_command", "running"))
        self.assertFalse(can_cancel("device_command", "completed"))
        self.assertTrue(validate_transition("gms_update_scan", "running", "interrupted"))
        self.assertFalse(validate_transition("gms_update_scan", "interrupted", "completed"))
        self.assertIs(common_phase("gms_update_scan", "partial"), TaskPhase.PARTIAL)

    def test_global_terminal_targets_stay_reachable(self):
        run = task_kind("automation_run")
        self.assertTrue(run.allows("testing", "cancelled"))
        brief = task_kind("daily_brief_run")
        self.assertFalse(is_terminal("daily_brief_run", "completed"))
        self.assertTrue(brief.allows("completed", "pending"))
        self.assertTrue(brief.allows("analyzing", "cancelled"))
        self.assertTrue(is_terminal("ai_execution", "unknown"))
        self.assertFalse(validate_transition("ai_execution", "completed", "pending"))
        self.assertTrue(run.allows("queued", "failed"))
        self.assertFalse(run.allows("completed", "testing"))


    def test_build_and_redmine_terminal_rules(self):
        self.assertTrue(validate_transition("build_job", "queued", "running"))
        self.assertFalse(validate_transition("build_job", "completed", "running"))
        self.assertTrue(validate_transition("redmine_scan", "running", "done"))
        self.assertFalse(validate_transition("redmine_scan", "interrupted", "done"))

    def test_knowledge_import_has_observable_terminal_and_nonresumable_states(self):
        self.assertTrue(validate_transition("knowledge_import", "received", "parsing"))
        self.assertFalse(validate_transition("knowledge_import", "saving", "parsing"))
        self.assertTrue(can_cancel("knowledge_import", "parsing"))
        self.assertFalse(can_cancel("knowledge_import", "saving"))
        self.assertTrue(is_terminal("knowledge_import", "partial"))
        self.assertFalse(can_resume("knowledge_import", "parsing"))


class ScanOutboxIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = TaskRegistry(self.root / "tasks.db")
        bind_task_registry(None)
        self.addCleanup(bind_task_registry, None)

    def _assert_replayed(self, path, kind, expected):
        bind_task_registry(self.registry)
        self.assertEqual(flush_task_outbox(path), len(expected))
        records = self.registry.list_tasks(owner_id="", kind=kind)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, expected[-1])
        self.assertEqual(
            [event["status"] for event in self.registry.events(records[0].task_id, owner_id="")],
            expected,
        )
        self.assertEqual(flush_task_outbox(path), 0)

    def test_redmine_scan_keeps_committed_events_while_registry_unbound(self):
        path = self.root / "redmine.db"
        db = RedmineAgentDB(db_path=path, docs_dir=self.root / "docs")
        self.assertTrue(db.create_run("run-1", "manual", "2026-12-01", "2026-12-02", 10))
        db.update_run("run-1", status="done")
        self.assertEqual(db.get_run("run-1")["status"], "done")
        self.assertEqual(self.registry.list_tasks(owner_id="", kind="redmine_scan"), [])
        self._assert_replayed(path, "redmine_scan", ["running", "done"])

    def test_gms_interruption_rollback_cannot_publish_a_terminal_event(self):
        path = self.root / "gms.db"
        scanner = features.gms.scanner
        with closing(connect_gms(path)) as conn:
            run_id = scanner.begin_run(conn, "full", [SOURCES[0]], "manual")
            with self.assertRaisesRegex(RuntimeError, "rollback"), conn:
                scanner.interrupt_run(conn, run_id)
                raise RuntimeError("rollback")
            self.assertEqual(conn.execute(
                "SELECT state FROM gms_update_scan_runs WHERE id=?", (run_id,),
            ).fetchone()[0], "running")
            with conn:
                scanner.interrupt_run(conn, run_id)
        with connect_sqlite(path) as conn:
            rows = conn.execute("SELECT status FROM task_status_outbox ORDER BY seq").fetchall()
            self.assertEqual([row[0] for row in rows], ["running", "interrupted"])
        self._assert_replayed(path, "gms_update_scan", ["running", "interrupted"])
