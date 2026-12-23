import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from features.automation.execution_fence import issue_fence
from features.automation.tests.run_seed import seed_run


class AutomationExecutorTests(unittest.TestCase):
    def test_stub_executor_returns_deterministic_stage_results(self):
        from features.automation.executors import StubAutomationExecutor

        executor = StubAutomationExecutor()
        run = {
            "id": "run_1",
            "artifact_path": "/tmp/update.img",
            "devices_json": '[{"serial":"ABC123"}]',
            "test_plan_json": '{"test_type":"CTS"}',
        }

        self.assertEqual(executor.select_devices(run)["success"], True)
        self.assertEqual(executor.flash(run)["success"], True)
        self.assertEqual(executor.start_test(run)["success"], True)
        self.assertEqual(executor.collect_report(run)["report_timestamp"], "stub_report_run_1")


class AutomationOrchestratorTests(unittest.TestCase):
    def test_same_orchestrator_cannot_reenter_or_cancel_an_active_claim(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_active"))
            orchestrator = AutomationOrchestrator(store, StubAutomationExecutor())
            entered, release = Event(), Event()
            claims = []
            original = orchestrator._advance_with_heartbeat

            def pause(run):
                claims.append(run["lease_owner"])
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release claim")
                return original(run)

            with patch.object(orchestrator, "_advance_with_heartbeat", side_effect=pause):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(orchestrator.advance_run, "run_active")
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertEqual(orchestrator.advance_run("run_active")["status"], "queued")
                        with self.assertRaisesRegex(RuntimeError, "being advanced"):
                            orchestrator.cancel_run("run_active")
                        self.assertEqual(len(claims), 1)
                    finally:
                        release.set()
                    self.assertEqual(future.result(timeout=5)["status"], "waiting_device")
                orchestrator.advance_run("run_active")
            self.assertEqual(len(claims), 2)
            self.assertNotEqual(claims[0], claims[1])
            # Every attempt writes under a distinct registry-issued fence.

    def test_unconfirmed_remote_stop_stays_active_until_the_exit_is_confirmed(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_stop"))
            seed_run(store, "run_stop", status="testing", current_stage="testing")
            executor = StubAutomationExecutor()
            calls = {"cancel": 0}

            def cancel(run):
                calls["cancel"] += 1
                if calls["cancel"] == 1:
                    return {
                        "success": True,
                        "stop_requested": True,
                        "remote_confirmation": "unconfirmed",
                    }
                if calls["cancel"] == 2:
                    return {"success": True, "remote_exit_confirmed": False}
                return {"success": True, "stop_requested": True, "remote_confirmation": "stop_confirmed"}

            executor.cancel = cancel
            with patch.object(executor, "release_resources", create=True) as release:
                orchestrator = AutomationOrchestrator(store, executor)
                requested = orchestrator.cancel_run("run_stop", "stop the remote test")
                self.assertEqual(requested["status"], "testing")
                self.assertEqual(store.get_run("run_stop")["status"], "testing")
                pending = json.loads(requested["result_json"])
                self.assertTrue(pending["stop_requested"])
                self.assertEqual(pending["remote_confirmation"], "unconfirmed")
                release.assert_not_called()

                waiting = orchestrator.advance_run("run_stop")
                self.assertEqual(waiting["status"], "testing")
                self.assertEqual(json.loads(waiting["result_json"])["remote_confirmation"], "unconfirmed")
                confirmed = orchestrator.advance_run("run_stop")

            self.assertEqual(confirmed["status"], "cancelled")
            self.assertEqual(store.get_run("run_stop")["status"], "cancelled")
            self.assertEqual(calls["cancel"], 3)

    def test_unconfirmed_ssh_build_cancel_holds_resources_until_terminal(self):
        from types import SimpleNamespace

        from features.automation.executors import HttpAutomationExecutor

        executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001")
        run = {
            "id": "run_ssh_cancel",
            "status": "jenkins_building",
            "jenkins_build_number": "job-ssh-1",
            "test_plan_json": json.dumps({"build": {"provider": "ssh", "server_id": "srv-1"}}),
        }
        build_svc = SimpleNamespace(cancel_job=lambda _job_id: {"id": "job-ssh-1", "status": "running"})
        with patch("features.build.get_build_service", return_value=build_svc), \
             patch.object(executor, "release_resources") as release:
            pending = executor.cancel(run)
        self.assertTrue(pending["success"])
        self.assertTrue(pending["stop_requested"])
        self.assertEqual(pending["remote_confirmation"], "unconfirmed")
        release.assert_not_called()

        done_svc = SimpleNamespace(cancel_job=lambda _job_id: {"id": "job-ssh-1", "status": "cancelled"})
        with patch("features.build.get_build_service", return_value=done_svc), \
             patch.object(executor, "release_resources", return_value={"success": True}) as release:
            confirmed = executor.cancel(run)
        self.assertTrue(confirmed["success"])
        release.assert_called_once_with(run)

    def test_expired_claim_cannot_execute_failure_side_effects_before_takeover(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_expired"))
            executor = StubAutomationExecutor()
            orchestrator = AutomationOrchestrator(store, executor)
            self.assertTrue(store.claim_run("run_expired", issue_fence))
            stale = store.get_run("run_expired")
            stale_token = stale["lease_owner"]
            seed_run(store, "run_expired", lease_expires_at="2000-01-01T00:00:00Z")
            with patch.object(executor, "release_resources", create=True) as release, patch.object(
                executor, "report_result",
            ) as report:
                self.assertEqual(orchestrator._fail(stale, "failed", "late failure")["status"], "queued")
                release.assert_not_called()
                report.assert_not_called()
            # A live-but-expired lease cannot be extended, and the run stays
            # unclaimed until the expired lease is actually recoverable.
            self.assertFalse(store.renew_claim("run_expired", stale_token))
            self.assertTrue(store.claim_run("run_expired", issue_fence))
            successor_token = store.get_run("run_expired")["lease_owner"]
            self.assertNotEqual(successor_token, stale_token)
            store.release_claim("run_expired", stale_token)
            self.assertEqual(store.get_run("run_expired")["lease_owner"], successor_token)

    def test_advance_next_schedules_least_recently_advanced_run(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / 'automation.sqlite3')
            older = AutomationRunCreateRequest().to_run_dict('run_older')
            older['created_at'] = older['updated_at'] = '2026-01-01T00:00:00Z'
            newer = AutomationRunCreateRequest().to_run_dict('run_newer')
            newer['created_at'] = newer['updated_at'] = '2026-01-02T00:00:00Z'
            newer['status'] = newer['current_stage'] = 'waiting_device'
            store.create_run(older)
            store.create_run(newer)

            result = AutomationOrchestrator(store, StubAutomationExecutor()).advance_next()

            self.assertEqual(result['id'], 'run_older')
            self.assertEqual(result['status'], 'waiting_device')
            self.assertEqual(store.get_run('run_newer')['status'], 'waiting_device')

    def test_waiting_run_yields_to_other_active_runs_after_retry(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class WaitingExecutor(StubAutomationExecutor):
            def select_devices(self, run):
                return {"success": False, "retry": True, "error": "busy"}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            for run_id, timestamp in (
                ("run_first", "2026-01-01T00:00:00Z"),
                ("run_second", "2026-01-02T00:00:00Z"),
            ):
                data = AutomationRunCreateRequest().to_run_dict(run_id)
                data["status"] = data["current_stage"] = "waiting_device"
                data["created_at"] = data["updated_at"] = timestamp
                store.create_run(data)
            orchestrator = AutomationOrchestrator(store, WaitingExecutor())

            first = orchestrator.advance_next()
            second = orchestrator.advance_next()

            self.assertEqual(first["id"], "run_first")
            self.assertEqual(second["id"], "run_second")

    def test_stale_transition_cannot_revive_a_cancelled_run(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import RUN_STATUS_CANCELLED, AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(devices=["ABC123"]).to_run_dict("run_cancelled"))
            stale = store.get_run("run_cancelled")
            seed_run(store, "run_cancelled", status=RUN_STATUS_CANCELLED, current_stage=RUN_STATUS_CANCELLED)
            orchestrator = AutomationOrchestrator(store, StubAutomationExecutor())

            result = orchestrator._transition(stale, "testing", "stale worker result")

            self.assertEqual(result["status"], RUN_STATUS_CANCELLED)

    def test_expired_claim_cannot_advance_or_fail_after_another_worker_recovers(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest().to_run_dict("run_handoff"))
            stale_owner = AutomationOrchestrator(store, StubAutomationExecutor())

            self.assertTrue(store.claim_run("run_handoff", issue_fence))
            stale = store.get_run("run_handoff")
            # Simulate a long-running worker missing its lease renewals.
            seed_run(store, "run_handoff", lease_expires_at="2000-01-01T00:00:00Z")
            self.assertTrue(store.claim_run("run_handoff", issue_fence))
            recovered = store.get_run("run_handoff")

            self.assertEqual(
                stale_owner._transition(stale, "waiting_device", "late completion")["status"],
                "queued",
            )
            stale_owner._stay(stale, "late poll", {"running": True})
            stale_owner._fail(stale, "failed", "late failure")
            current = store.get_run("run_handoff")
            self.assertEqual(current["status"], "queued")
            self.assertEqual(current["state_version"], recovered["state_version"])
            self.assertEqual(current["updated_at"], recovered["updated_at"])
            self.assertEqual(current["lease_owner"], recovered["lease_owner"])

    def test_real_style_test_start_waits_for_poll_before_collecting_report(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_REPORT_COLLECTING,
            RUN_STATUS_TEST_RUNNING,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class PollingExecutor(StubAutomationExecutor):
            def __init__(self):
                super().__init__()
                self.poll_count = 0

            def poll_test(self, run):
                self.poll_count += 1
                return {"success": True, "running": self.poll_count == 1}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest(
                artifact_path="/tmp/update.img", devices=["ABC123"], test_plan={"test_type": "CTS"}
            ).to_run_dict("run_poll")
            data["status"] = "testing"
            data["current_stage"] = "testing"
            store.create_run(data)
            orchestrator = AutomationOrchestrator(store, PollingExecutor())

            self.assertEqual(orchestrator.advance_run("run_poll")["status"], RUN_STATUS_TEST_RUNNING)
            self.assertEqual(orchestrator.advance_run("run_poll")["status"], RUN_STATUS_TEST_RUNNING)
            self.assertEqual(orchestrator.advance_run("run_poll")["status"], RUN_STATUS_REPORT_COLLECTING)

    def test_orchestrator_advances_manual_run_to_completed(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import RUN_STATUS_COMPLETED, AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(
                profile_id="manual-smoke",
                artifact_path="/tmp/update.img",
                devices=["ABC123"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("run_1"))
            orchestrator = AutomationOrchestrator(store, StubAutomationExecutor())

            for _ in range(14):
                orchestrator.advance_run("run_1")

            run = store.get_run("run_1")
            events = store.list_events("run_1")

            self.assertEqual(run["status"], RUN_STATUS_COMPLETED)
            self.assertEqual(run["report_timestamp"], "stub_report_run_1")
            self.assertIn("reporting", [event["stage"] for event in events])
            self.assertTrue(any(event["stage"] == "completed" for event in events))

    def test_orchestrator_records_flash_failure(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import RUN_STATUS_FLASH_FAILED, AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(
                profile_id="manual-smoke",
                artifact_path="/tmp/update.img",
                devices=["ABC123"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("run_1"))
            orchestrator = AutomationOrchestrator(store, StubAutomationExecutor(fail_stage="flash"))

            for _ in range(4):
                orchestrator.advance_run("run_1")

            run = store.get_run("run_1")

            self.assertEqual(run["status"], RUN_STATUS_FLASH_FAILED)
            self.assertIn("flash failed by stub", run["error"])

    def test_orchestrator_records_analysis_failure_stage(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_ANALYSIS_FAILED,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest().to_run_dict("run_analysis")
            data["status"] = data["current_stage"] = "analyzing"
            data["report_timestamp"] = "report-1"
            store.create_run(data)

            run = AutomationOrchestrator(
                store, StubAutomationExecutor(fail_stage="analyze_report")
            ).advance_run("run_analysis")

            self.assertEqual(run["status"], RUN_STATUS_ANALYSIS_FAILED)

    def test_reporting_failure_does_not_send_notifications_twice(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_REPORTING_FAILED,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class FailingReporter(StubAutomationExecutor):
            calls = 0

            def report_result(self, run):
                self.calls += 1
                return {
                    "success": False,
                    "error": "required notification failed",
                    "notifications": {"ok": False},
                }

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest().to_run_dict("run_reporting")
            data["status"] = data["current_stage"] = "reporting"
            store.create_run(data)
            executor = FailingReporter()

            run = AutomationOrchestrator(store, executor).advance_run("run_reporting")

            self.assertEqual(run["status"], RUN_STATUS_REPORTING_FAILED)
            self.assertEqual(executor.calls, 1)

    def test_orchestrator_runs_jenkins_stages_before_device_stages(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import RUN_STATUS_WAITING_DEVICE, AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run_data = AutomationRunCreateRequest(
                profile_id="gerrit-smoke",
                source_type="gerrit_webhook",
                source_key="gerrit:project:123:7:gerrit-smoke",
                devices=["ABC123"],
                test_plan={
                    "test_type": "CTS",
                    "jenkins": {"parameters": {"GERRIT_CHANGE": "123"}, "artifact_pattern": ".*update.*\\.img$"},
                },
            ).to_run_dict("run_jenkins")
            run_data["jenkins_job"] = "GMS_BUILD"
            store.create_run(run_data)
            orchestrator = AutomationOrchestrator(store, StubAutomationExecutor())

            statuses = [orchestrator.advance_run("run_jenkins")["status"] for _ in range(4)]
            run = store.get_run("run_jenkins")

            self.assertEqual(statuses[:4], ["jenkins_queued", "jenkins_building", "artifact_ready", "waiting_device"])
            self.assertEqual(run["status"], RUN_STATUS_WAITING_DEVICE)
            self.assertEqual(run["jenkins_build_number"], "1")
            self.assertEqual(run["artifact_url"], "stub://jenkins/GMS_BUILD/1/update.img")

    def test_aoa_recovery_stage_runs_between_flash_and_testing(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_AOA_FAILED,
            RUN_STATUS_AOA_RECOVERING,
            RUN_STATUS_TESTING,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class AoaExecutor(StubAutomationExecutor):
            def __init__(self, fail=False):
                super().__init__()
                self._fail = fail
                self.calls = 0

            def aoa_enabled(self, run):
                return True

            def aoa_recover(self, run):
                self.calls += 1
                if self._fail:
                    return {"success": False, "error": "AOA probe rejected the sequence"}
                return {"success": True, "running": False, "command_id": "cmd-aoa-1",
                        "aoa_result": {"success": True, "adb_recovered": True, "adb_state": "device"}}

        plan = {"test_type": "CTS", "aoa": {"mode": "user_build_recovery",
                                            "commands": ["wake", "home"]}}
        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest(
                artifact_path="/tmp/update.img", devices=["ABC123"], test_plan=plan,
            ).to_run_dict("run_aoa")
            data["status"] = data["current_stage"] = "flash_verified"
            store.create_run(data)

            orchestrator = AutomationOrchestrator(store, AoaExecutor())
            self.assertEqual(
                orchestrator.advance_run("run_aoa")["status"], RUN_STATUS_AOA_RECOVERING)
            self.assertEqual(orchestrator.advance_run("run_aoa")["status"], "post_flash_verifying")
            self.assertEqual(orchestrator.advance_run("run_aoa")["status"], "flash_verified")
            self.assertEqual(orchestrator.advance_run("run_aoa")["status"], RUN_STATUS_TESTING)

            # 重新进入 AOA 阶段并注入执行失败 → 终态 aoa_failed。
            seed_run(store, "run_aoa", status="flash_verified", current_stage="flash_verified", result_json="{}")
            orchestrator.advance_run("run_aoa")
            self.assertEqual(store.get_run("run_aoa")["status"], RUN_STATUS_AOA_RECOVERING)
            failing = AutomationOrchestrator(store, AoaExecutor(fail=True))
            failing.advance_run("run_aoa")
            self.assertEqual(store.get_run("run_aoa")["status"], RUN_STATUS_AOA_FAILED)

    def test_aoa_recovery_fails_when_adb_does_not_return(self):
        """命令成功但 adb_state 非 device：判 aoa_failed，不带病进测试。"""
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_AOA_FAILED,
            RUN_STATUS_AOA_RECOVERING,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class AoaStateExecutor(StubAutomationExecutor):
            def __init__(self, adb_state):
                super().__init__()
                self._adb_state = adb_state

            def aoa_enabled(self, run):
                return True

            def aoa_recover(self, run):
                return {"success": True, "running": False, "command_id": "cmd-aoa-1",
                        "aoa_result": {"success": True, "adb_recovered": self._adb_state == "device", "adb_state": self._adb_state}}

        plan = {"test_type": "CTS", "aoa": {"mode": "user_build_recovery",
                                            "commands": ["wake", "home"]}}
        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest(
                artifact_path="/tmp/update.img", devices=["ABC123"], test_plan=plan,
            ).to_run_dict("run_aoa")
            data["status"] = data["current_stage"] = RUN_STATUS_AOA_RECOVERING
            store.create_run(data)

            stuck = AutomationOrchestrator(store, AoaStateExecutor("offline"))
            stuck.advance_run("run_aoa")
            self.assertEqual(store.get_run("run_aoa")["status"], RUN_STATUS_AOA_FAILED)

            # A terminal run cannot be rewound, so the successful path is a
            # separate run at the same stage.
            healthy_data = dict(data, id="run_aoa_ok", trace_id="run_aoa_ok")
            store.create_run(healthy_data)
            healthy = AutomationOrchestrator(store, AoaStateExecutor("device"))
            self.assertEqual(
                healthy.advance_run("run_aoa_ok")["status"], "post_flash_verifying")

    def test_aoa_recovery_skipped_without_plan_config(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            data = AutomationRunCreateRequest(
                artifact_path="/tmp/update.img", devices=["ABC123"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("run_plain")
            data["status"] = data["current_stage"] = "flash_verified"
            store.create_run(data)

            result = AutomationOrchestrator(store, StubAutomationExecutor()).advance_run("run_plain")

            self.assertEqual(result["status"], "post_flash_verifying")


    def test_wifi_stage_blocks_testing_until_verified_and_resumes_receipt(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class WifiExecutor(StubAutomationExecutor):
            def connect_wifi(self, run):
                checkpoint = json.loads(run["result_json"]).get("wifi_connection", {})
                if not checkpoint:
                    return {"success": True, "running": True, "command_id": "cmd-wifi-1"}
                assert checkpoint["command_id"] == "cmd-wifi-1"
                return {"success": True, "verified": True, "command_id": "cmd-wifi-1"}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest(
                devices=["ABC123"], test_plan={"test_type": "CTS", "wifi": {"ssid": "Lab"}},
            ).to_run_dict("run_wifi")
            run["status"] = run["current_stage"] = "flash_verified"
            run["result_json"] = '{"post_flash":{"verified":true}}'
            store.create_run(run)
            first = AutomationOrchestrator(store, WifiExecutor())
            self.assertEqual(first.advance_run("run_wifi")["status"], "wifi_connecting")
            self.assertEqual(first.advance_run("run_wifi")["status"], "wifi_connecting")
            resumed = AutomationOrchestrator(store, WifiExecutor())
            self.assertEqual(resumed.advance_run("run_wifi")["status"], "testing")
            self.assertTrue(json.loads(store.get_run("run_wifi")["result_json"])["wifi_connection"]["verified"])

            failed = dict(run, id="run_wifi_failed", trace_id="run_wifi_failed",
                          status="wifi_connecting", current_stage="wifi_connecting")
            store.create_run(failed)
            self.assertEqual(AutomationOrchestrator(store, StubAutomationExecutor("connect_wifi"))
                             .advance_run("run_wifi_failed")["status"], "wifi_failed")


    def test_failed_first_flash_receipt_is_preserved_and_uncertain_exit_retains_claim(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class FailedFlash(StubAutomationExecutor):
            def flash(self, run):
                return {"success": False, "command_id": "cmd-flash",
                        "reconcile_required": True, "error": "Worker disconnected"}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest(devices=["ABC"], test_plan={"test_type": "CTS"}).to_run_dict("run_uncertain")
            run.update(status="flashing", current_stage="flashing", device_reservation_id="reservation")
            store.create_run(run)
            executor = FailedFlash()
            with patch.object(executor, "release_resources") as release:
                result = AutomationOrchestrator(store, executor).advance_run(run["id"])
            release.assert_not_called()
            self.assertEqual(result["status"], "flash_failed")
            self.assertEqual(result["flash_command_id"], "cmd-flash")
            snapshot = json.loads(result["result_json"])
            self.assertEqual(snapshot["resource_cleanup"]["state"], "reconcile_required")

    def test_post_flash_retry_is_paced_persisted_and_exhausted_after_restart(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class Probe(StubAutomationExecutor):
            calls = 0

            def verify_post_flash(self, run):
                self.calls += 1
                return {"success": True, "running": True, "retry": True,
                        "error": "Device still booting"}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest(test_plan={
                "flash": {"verify": {"retries": 2, "retry_delay": 10}},
            }).to_run_dict("run_retry_budget")
            run.update(status="post_flash_verifying", current_stage="post_flash_verifying")
            store.create_run(run)
            executor = Probe()
            first = AutomationOrchestrator(store, executor).advance_run(run["id"])
            self.assertEqual(first["status"], "post_flash_verifying")
            self.assertEqual(json.loads(first["result_json"])["stage_retry"]["attempts"], 1)
            self.assertTrue(first["not_before"])
            reopened = AutomationOrchestrator(store, executor)
            reopened.advance_run(run["id"])
            self.assertEqual(executor.calls, 1)
            seed_run(store, run["id"], not_before="2000-01-01T00:00:00.000000Z")
            last = reopened.advance_run(run["id"])
            self.assertEqual(last["status"], "flash_failed")
            self.assertEqual(executor.calls, 2)
            self.assertEqual(last["not_before"], "")

    def test_delayed_stage_can_still_be_cancelled_without_waiting(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest().to_run_dict("run_delayed_cancel")
            run.update(status="report_collecting", current_stage="report_collecting",
                       not_before="2099-01-01T00:00:00.000000Z")
            store.create_run(run)
            executor = StubAutomationExecutor()
            orchestrator = AutomationOrchestrator(store, executor)
            self.assertEqual(orchestrator.advance_run(run["id"])["status"], "report_collecting")
            result = orchestrator.cancel_run(run["id"])
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(result["not_before"], "")

    def test_recovered_jenkins_intent_does_not_submit_second_build(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest(jenkins_job="build").to_run_dict("run_build_uncertain")
            run.update(status="jenkins_queued", current_stage="jenkins_queued",
                       result_json=json.dumps({"build_dispatch": {"provider": "jenkins"}}))
            store.create_run(run)
            executor = StubAutomationExecutor()
            with patch.object(executor, "trigger_build") as trigger:
                result = AutomationOrchestrator(store, executor).advance_run(run["id"])
            trigger.assert_not_called()
            self.assertEqual(result["status"], "jenkins_failed")
            self.assertTrue(json.loads(result["result_json"])["failure_checkpoint"]["reconcile_required"])

    def test_wifi_receipt_retry_exhaustion_keeps_device_reservation(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class WifiProbe(StubAutomationExecutor):
            def connect_wifi(self, run):
                return {"success": True, "running": True, "retry": True}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest().to_run_dict("run_wifi_uncertain")
            run.update(status="wifi_connecting", current_stage="wifi_connecting",
                       device_reservation_id="reservation")
            store.create_run(run)
            executor = WifiProbe()
            with patch.object(executor, "release_resources") as release:
                for _ in range(2):
                    result = AutomationOrchestrator(store, executor).advance_run(run["id"])
                    self.assertEqual(result["status"], "wifi_connecting")
                    self.assertTrue(result["not_before"])
                    seed_run(store, run["id"], not_before="2000-01-01T00:00:00.000000Z")
                result = AutomationOrchestrator(store, executor).advance_run(run["id"])
            release.assert_not_called()
            self.assertEqual(result["status"], "wifi_failed")
            self.assertTrue(json.loads(result["result_json"])["failure_checkpoint"]["reconcile_required"])

    def test_unhandled_stage_exception_backs_off_and_fails_after_limit(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class ExplodingTestStart(StubAutomationExecutor):
            def start_test(self, run):
                raise RuntimeError("transient 502 from test gateway")

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest().to_run_dict("run_exploding_test")
            run.update(status="testing", current_stage="testing", device_reservation_id="res-1")
            store.create_run(run)
            executor = ExplodingTestStart()
            orch = AutomationOrchestrator(store, executor)

            # Attempts 1 and 2 back off via not_before without failing or raising.
            for expected_attempt in (1, 2):
                updated = orch.advance_run(run["id"])
                self.assertEqual(updated["status"], "testing")
                self.assertTrue(updated["not_before"])
                exc_state = json.loads(updated["result_json"])["stage_exception"]
                self.assertEqual(exc_state["attempts"], expected_attempt)
                seed_run(store, run["id"], not_before="2000-01-01T00:00:00.000000Z")

            # Attempt 3 trips the circuit breaker and transitions to test_failed.
            failed = orch.advance_run(run["id"])
            self.assertEqual(failed["status"], "test_failed")
            self.assertIn("阶段执行异常", failed["error"])
            self.assertTrue(json.loads(failed["result_json"])["failure_checkpoint"]["reconcile_required"])

    def test_testing_and_analyzing_retry_on_transient_failure(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore

        class FlakyStartAndAnalyze(StubAutomationExecutor):
            def __init__(self):
                self.start_calls = 0
                self.analyze_calls = 0

            def start_test(self, run):
                self.start_calls += 1
                if self.start_calls == 1:
                    return {"success": False, "retry": True, "error": "503 Service Unavailable"}
                return {"success": True, "running": True, "cluster_job_id": "job-1", "attempt_id": "att-1"}

            def analyze_report(self, run):
                self.analyze_calls += 1
                if self.analyze_calls == 1:
                    return {"success": False, "retry": True, "error": "502 Bad Gateway"}
                return {"success": True, "summary": "ok"}

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run = AutomationRunCreateRequest().to_run_dict("run_flaky")
            run.update(status="testing", current_stage="testing")
            store.create_run(run)
            executor = FlakyStartAndAnalyze()
            orch = AutomationOrchestrator(store, executor)

            first = orch.advance_run(run["id"])
            self.assertEqual(first["status"], "testing")
            self.assertTrue(first["not_before"])
            seed_run(store, run["id"], not_before="2000-01-01T00:00:00.000000Z")
            second = orch.advance_run(run["id"])
            self.assertEqual(second["status"], "test_running")
            self.assertEqual(second["cluster_job_id"], "job-1")

            seed_run(store, run["id"], status="analyzing", current_stage="analyzing", not_before="")
            analyze_first = orch.advance_run(run["id"])
            self.assertEqual(analyze_first["status"], "analyzing")
            self.assertTrue(analyze_first["not_before"])
            seed_run(store, run["id"], not_before="2000-01-01T00:00:00.000000Z")
            analyze_second = orch.advance_run(run["id"])
            self.assertEqual(analyze_second["status"], "reporting")

    def test_resume_from_aoa_failed_skips_build_and_flash(self):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.models import (
            RUN_STATUS_AOA_FAILED,
            RUN_STATUS_AOA_RECOVERING,
            RUN_STATUS_DEVICE_LOCKED,
            RUN_STATUS_WAITING_DEVICE,
            AutomationRunCreateRequest,
        )
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore
        from features.automation.service import resume_plan_for_run

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            failed_run = AutomationRunCreateRequest(
                artifact_path="/sdk/out/update.img",
                test_plan={"build": {"server_id": "srv-1"}, "flash": {"mode": "verify"}, "aoa": {"mode": "user_build_recovery"}},
            ).to_run_dict("ats_aoa_fail")
            failed_run.update(
                status=RUN_STATUS_AOA_FAILED,
                current_stage=RUN_STATUS_AOA_FAILED,
                jenkins_build_number="job-42",
                flash_command_id="cmd-flash-1",
                result_json=json.dumps({
                    "build_receipt": {"job_id": "job-42", "artifact_sha256": "a" * 64},
                    "flash_receipt": {"command_id": "cmd-flash-1", "firmware_sha256": "a" * 64},
                    "failure_checkpoint": {"stage": RUN_STATUS_AOA_RECOVERING, "reconcile_required": False},
                    "resource_cleanup": {"state": "released"},
                }),
            )
            plan = resume_plan_for_run(failed_run)
            self.assertIsNotNone(plan)
            self.assertEqual(plan["target_stage"], RUN_STATUS_AOA_RECOVERING)
            self.assertEqual(plan["start_status"], RUN_STATUS_WAITING_DEVICE)
            self.assertEqual(plan["skipped_stages"], ["固件编译", "固件烧写"])

            resumed = AutomationRunCreateRequest().to_run_dict("ats_aoa_resumed")
            resumed.update(
                status=RUN_STATUS_DEVICE_LOCKED,
                current_stage=RUN_STATUS_DEVICE_LOCKED,
                device_reservation_id="res-new",
                result_json=json.dumps({
                    "flash_receipt": {"command_id": "cmd-flash-1", "firmware_sha256": "a" * 64},
                    "resume_target_stage": RUN_STATUS_AOA_RECOVERING,
                }),
            )
            store.create_run(resumed)
            orch = AutomationOrchestrator(store, StubAutomationExecutor())
            advanced = orch.advance_run(resumed["id"])
            self.assertEqual(advanced["status"], RUN_STATUS_AOA_RECOVERING)
            self.assertNotIn("resume_target_stage", json.loads(advanced["result_json"]))


