"""Lifecycle contracts exposed by the application's registered features."""

import unittest

import features.apk.service
import features.automation.models
import features.cluster.state_machine
import features.gms.radar.repository  # noqa: F401 -- registers the radar contract
from foundation.task_lifecycle import (
    TaskPhase,
    can_cancel,
    can_resume,
    common_phase,
    is_terminal,
    registered_task_kinds,
    task_kind,
)


class RegisteredContractTests(unittest.TestCase):
    def test_every_business_kind_declares_one_contract(self):
        self.assertTrue(
            {"apk_analysis", "automation_run", "cluster_job", "radar_scan"} <= set(registered_task_kinds())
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

    def test_global_terminal_targets_stay_reachable(self):
        run = task_kind("automation_run")
        self.assertTrue(run.allows("testing", "cancelled"))
        self.assertTrue(run.allows("queued", "failed"))
        self.assertFalse(run.allows("completed", "testing"))
