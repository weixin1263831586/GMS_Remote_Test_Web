"""Lifecycle contracts exposed by the application's registered features."""

import unittest

import features.apk.service
import features.automation.models
import features.build.models
import features.cluster.state_machine
import features.diagnosis.repository
import features.gms.radar.repository
import features.gms.scanner
import features.knowledge.upload_progress
import features.redmine.evidence.store
import features.redmine.repository.schema
import features.test_execution.suite_tasks  # noqa: F401 -- registers suite transfers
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


class RegisteredContractTests(unittest.TestCase):
    def test_every_business_kind_declares_one_contract(self):
        self.assertTrue(
            {"apk_analysis", "automation_run", "build_job", "cluster_job", "device_command", "diagnosis",
             "evidence_snapshot", "gms_update_scan", "radar_scan", "redmine_scan", "suite_transfer",
             "knowledge_import"} <= set(registered_task_kinds())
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
        self.assertFalse(validate_transition("device_command", "queued", "completed"))
        self.assertTrue(is_terminal("device_command", "cancelled"))
        self.assertTrue(can_cancel("device_command", "running"))
        self.assertFalse(can_cancel("device_command", "completed"))
        self.assertTrue(validate_transition("gms_update_scan", "running", "interrupted"))
        self.assertFalse(validate_transition("gms_update_scan", "interrupted", "completed"))
        self.assertIs(common_phase("gms_update_scan", "partial"), TaskPhase.PARTIAL)

    def test_global_terminal_targets_stay_reachable(self):
        run = task_kind("automation_run")
        self.assertTrue(run.allows("testing", "cancelled"))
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
