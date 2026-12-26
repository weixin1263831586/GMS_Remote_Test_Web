"""Cluster Job lifecycle tests: leases, reservations, recovery, cancellation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster import api as cluster_api
from features.cluster import commands_api
from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.net.remote_execution import (
    begin_remote_execution,
    bind_remote_execution_journal,
    find_open_remote_executions,
    load_remote_execution,
)


class ClusterJobLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = ClusterRepository(Path(self.temp.name) / "cluster.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def register(self):
        return self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "capabilities": {"adb": True},
        })

    def test_cluster_job_projection_is_committed_and_replayable(self):
        from foundation.task_runtime.registry import TaskRegistry

        registry = TaskRegistry(Path(self.temp.name) / "tasks.db")
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        with patch("foundation.task_runtime.mirror._registry", registry):
            job = self.repo.create_job_with_leases({
                "worker_id": "worker-246", "owner_id": "tester", "actor_id": "agent:creator",
                "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
            })
            self.assertEqual(job["actor_id"], "agent:creator")
            with self.assertRaisesRegex(RuntimeError, "rollback"), self.repo.connect() as conn:
                self.repo._transition_job_conn(conn, job["id"], "dispatching",
                                               source="test", message="rollback")
                raise RuntimeError("rollback")
            self.assertEqual(self.repo.flush_task_status_events(), 1)
            self.assertEqual(self.repo.get_job(job["id"])["status"], "assigned")
            stored = registry.list_tasks(owner_id="tester", kind="cluster_job")[0]
            self.assertEqual((stored.actor_id, stored.status), ("agent:creator", "assigned"))
            self.assertTrue(self.repo.transition_job(job["id"], "dispatching"))
            self.assertTrue(self.repo.transition_job(job["id"], "running"))
            self.assertTrue(self.repo.transition_job(job["id"], "completed"))
            self.assertEqual(self.repo.flush_task_status_events(), 3)
            final = registry.get(stored.task_id, owner_id="tester")
            self.assertEqual((final.actor_id, final.status), ("agent:creator", "completed"))
            self.assertEqual([e["status"] for e in registry.events(stored.task_id, owner_id="tester")],
                             ["assigned", "dispatching", "running", "completed"])

    def test_completed_cluster_job_records_a_diagnosis_receipt(self):
        from foundation.diagnosis import DiagnosisRepository, bind_diagnosis_repository

        repository = DiagnosisRepository(Path(self.temp.name) / "diagnosis.sqlite3")
        bind_diagnosis_repository(repository)
        try:
            self.register()
            self.repo.heartbeat("worker-246", {
                "agent_version": "1", "running_jobs": [], "suites": [],
                "devices": [{"serial": "ABC", "state": "available"}],
            })
            job = self.repo.create_job_with_leases({
                "worker_id": "worker-246", "owner_id": "tester", "actor_id": "agent:creator",
                "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
            })
            self.assertTrue(self.repo.transition_job(job["id"], "dispatching"))
            self.assertTrue(self.repo.transition_job(job["id"], "running"))
            running = self.repo.get_job(job["id"])
            self.assertIsNone(repository.find_reusable(
                "tester", "agent:creator", job["id"], str(running["state_version"]),
                subject_type="cluster_job", subject_id=job["id"],
            ))
            self.assertTrue(self.repo.transition_job(job["id"], "completed"))
            done = self.repo.get_job(job["id"])
            found = repository.find_reusable(
                "tester", "agent:creator", job["id"], str(done["state_version"]),
                subject_type="cluster_job", subject_id=job["id"],
            )
            self.assertEqual(found["result"]["outcome"], "completed")
            self.assertEqual(found["result"]["read_model"]["job_id"], job["id"])
        finally:
            bind_diagnosis_repository(None)

    def test_unowned_host_command_has_explicit_system_scope(self):
        """A Worker host command is deployment work, never an owned device task."""
        from foundation.task_runtime.registry import TaskRegistry

        registry = TaskRegistry(Path(self.temp.name) / "tasks.db")
        self.register()
        with patch("foundation.task_runtime.mirror._registry", registry):
            command = self.repo.create_command({
                "worker_id": "worker-246", "command_type": "refresh_suites", "payload": {},
            })
            self.repo.poll_commands("worker-246")
            self.repo.flush_task_status_events()
            records = registry.list_tasks(owner_id="", kind="worker_host_command")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].status, "delivered")
            self.assertEqual(registry.list_tasks(owner_id="", kind="device_command"), [])
            self.assertEqual(self.repo.command_owner(command["id"]), "")

    def test_job_leases_device_and_releases_after_command_completion(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.assertEqual(job["status"], "assigned")
        self.assertEqual(self.repo.list_devices()[0]["state"], "allocated")
        command = self.repo.create_command({
            "worker_id": "worker-246", "command_type": "start_test",
            "actor_id": job["actor_id"],
            "job_id": job["id"], "attempt_id": job["current_attempt_id"],
            "payload": {},
        })
        command = self.repo.ack_command("worker-246", command["id"], {
            "status": "completed", "result": {"worker_job_id": "wj-1"}, "error": "",
        })
        # The job commit and the shared claim release use separate databases.
        with (
            patch.object(
                self.repo.claims, "release_source_if_current",
                side_effect=RuntimeError("interrupted"),
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            self.repo.sync_job_from_command(command)
        self.assertEqual(self.repo.get_job(job["id"])["status"], "completed")
        self.assertIsNotNone(self.repo.claims.active_claim("worker-246:ABC"))
        self.repo.sync_job_from_command(command)
        self.assertIsNone(self.repo.claims.active_claim("worker-246:ABC"))
        finished = self.repo.get_job(job["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["leases"][0]["status"], "released")
        self.assertEqual(self.repo.list_devices()[0]["state"], "available")

        # Released leases are historical records and must not block reuse.
        second = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester-2",
            "actor_id": "tester-2",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.assertEqual(second["leases"][0]["status"], "active")
        self.assertEqual(
            second["leases"][0]["generation"],
            finished["leases"][0]["generation"] + 1,
        )

    def test_failed_stop_keeps_lease_when_process_survives_sigkill(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.repo.transition_job(
            job["id"], "stopping", source="api", message="cancel",
            worker_id="worker-246",
        )
        self.repo.sync_job_from_command({
            "job_id": job["id"],
            "attempt_id": job["current_attempt_id"],
            "worker_id": "worker-246",
            "command_type": "stop_test",
            "status": "failed",
            "error": "Worker could not confirm the process stopped",
            "result": {},
        })
        kept = self.repo.get_job(job["id"])
        self.assertEqual(kept["status"], "stopping")
        self.assertEqual(kept["leases"][0]["status"], "active")
        self.assertEqual(self.repo.list_devices()[0]["state"], "allocated")

    def test_stop_result_without_exit_confirmation_does_not_cancel_the_job(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.repo.transition_job(
            job["id"], "stopping", source="api", message="cancel",
            worker_id="worker-246",
        )
        bind_remote_execution_journal(Path(self.temp.name) / "remote_executions.sqlite3")
        self.addCleanup(bind_remote_execution_journal, None)
        execution = begin_remote_execution("cluster_job_stop", task_id=job["id"])
        with patch.object(commands_api, "service", return_value=ClusterService(self.repo)):
            commands_api.synchronize_command({
                "job_id": job["id"],
                "attempt_id": job["current_attempt_id"],
                "worker_id": "worker-246",
                "command_type": "stop_test",
                "status": "completed",
                "payload": {"remote_execution_id": execution.execution_id, "stop_requested": True},
                "result": {"status": "cancelled", "execution_id": execution.execution_id},
            })
        receipt = load_remote_execution(execution.execution_id)
        self.assertTrue(receipt.stop_requested)
        self.assertFalse(receipt.exit_confirmed)
        kept = self.repo.get_job(job["id"])
        self.assertEqual(kept["status"], "stopping")
        self.assertEqual(kept["leases"][0]["status"], "active")

    def test_stop_result_with_exit_confirmation_cancels_the_job(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.repo.transition_job(
            job["id"], "stopping", source="api", message="cancel",
            worker_id="worker-246",
        )
        self.repo.sync_job_from_command({
            "job_id": job["id"],
            "attempt_id": job["current_attempt_id"],
            "worker_id": "worker-246",
            "command_type": "stop_test",
            "status": "completed",
            "result": {
                "status": "cancelled",
                "remote_confirmation": "stop_confirmed",
                "exit_code": 130,
            },
        })
        done = self.repo.get_job(job["id"])
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(done["leases"][0]["status"], "released")

    def test_automation_reservation_survives_heartbeat_and_converts_to_job_lease(self):
        self.register()
        heartbeat = {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        }
        self.repo.heartbeat("worker-246", heartbeat)
        reservation = self.repo.reserve_devices(
            "worker-246", ["worker-246:ABC"],
            owner_id="alice", source_id="ats-run-1",
        )
        reserved_device = self.repo.list_devices("worker-246")[0]
        self.assertEqual(reserved_device["state"], "reserved")
        self.assertEqual(reserved_device["claim_owner_id"], "alice")
        self.assertEqual(reserved_device["claim_username"], "alice")

        self.repo.heartbeat("worker-246", heartbeat)
        self.assertEqual(self.repo.list_devices("worker-246")[0]["state"], "reserved")
        with self.assertRaisesRegex(ValueError, "not available"):
            self.repo.reserve_devices(
                "worker-246", ["worker-246:ABC"],
                owner_id="bob", source_id="ats-run-2",
            )

        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "alice",
            "actor_id": "alice",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
            "automation_run_id": "ats-run-1",
            "device_reservation_id": reservation["id"],
        })
        self.assertEqual(job["leases"][0]["status"], "active")
        self.assertEqual(self.repo.get_reservation(reservation["id"])["status"], "converted")
        self.assertEqual(self.repo.list_devices("worker-246")[0]["state"], "allocated")

    def test_job_rejects_reservation_from_another_owner(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        reservation = self.repo.reserve_devices(
            "worker-246", ["ABC"], owner_id="alice", source_id="ats-run-1"
        )
        with self.assertRaisesRegex(ValueError, "another owner"):
            self.repo.create_job_with_leases({
                "worker_id": "worker-246", "owner_id": "bob",
                "actor_id": "bob",
                "devices": ["ABC"], "suite_key": "CTS:17_r1",
                "automation_run_id": "ats-run-1",
                "device_reservation_id": reservation["id"],
            })

    def test_early_cancel_queues_deterministic_worker_job_id(self):
        bind_remote_execution_journal(Path(self.temp.name) / "remote_executions.sqlite3")
        self.addCleanup(bind_remote_execution_journal, None)
        self.register()
        self.repo.heartbeat("worker-246", {"agent_version": "1", "running_jobs": [],
            "suites": [], "devices": [{"serial": "ABC", "state": "available"}]})
        job = self.repo.create_job_with_leases({"worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1"})
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            @app.middleware("http")
            async def identify_test_owner(request, call_next):
                request.state.current_user = CurrentUser(
                    id="tester", username="tester", role="user"
                )
                return await call_next(request)
            app.include_router(cluster_api.router)
            with TestClient(app) as client:
                response = client.post(f"/api/cluster/jobs/{job['id']}/cancel")
                replay = client.post(f"/api/cluster/jobs/{job['id']}/cancel")
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["command"]["payload"]["worker_job_id"], f"wj-{job['id']}")
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["command"]["id"], response.json()["command"]["id"])
        self.assertEqual(replay.json()["execution_id"], response.json()["execution_id"])
        self.assertEqual(len(find_open_remote_executions(task_id=job["id"])), 1)

    def test_cancel_race_with_terminal_transition_returns_refreshed_job(self):
        """终态判定与 transition_job 之间的竞态返回刷新后的终态（200）。

        Worker 在 already_terminal 检查之后、stopping 过渡之前完成任务：
        transition_job 按 completed->stopping 拒绝过渡并抛
        InvalidJobTransitionError，端点必须降级为幂等取消应答而不是 500。
        """
        self.register()
        self.repo.heartbeat("worker-246", {"agent_version": "1", "running_jobs": [],
            "suites": [], "devices": [{"serial": "ABC", "state": "available"}]})
        job = self.repo.create_job_with_leases({"worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1"})
        original_transition = self.repo.transition_job

        def racing_transition(job_id, to_status, **kwargs):
            if to_status == "stopping":
                # 模拟并发 Worker 完成：任务先进入 completed，随后真实的
                # stopping 过渡按状态机被拒绝。
                original_transition(job_id, "completed", source="worker")
            return original_transition(job_id, to_status, **kwargs)

        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            @app.middleware("http")
            async def identify_test_owner(request, call_next):
                request.state.current_user = CurrentUser(
                    id="tester", username="tester", role="user"
                )
                return await call_next(request)
            app.include_router(cluster_api.router)
            with TestClient(app) as client, patch.object(
                self.repo, "transition_job", side_effect=racing_transition
            ):
                response = client.post(f"/api/cluster/jobs/{job['id']}/cancel")
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertTrue(payload["already_terminal"])
        self.assertEqual(payload["job"]["status"], "completed")

    def test_agent_cancel_requires_tests_cancel_scope(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246",
            "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"],
            "suite_key": "CTS:17_r1",
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()

            @app.middleware("http")
            async def identify_agent(request, call_next):
                request.state.current_user = CurrentUser(
                    id="agent:token-1",
                    username="agent:token-1",
                    role="agent_service",
                    extra_permissions=frozenset({"tests.execute"}),
                    resource_owner_id="tester",
                )
                request.state.auth_method = "agent_token"
                return await call_next(request)

            app.include_router(cluster_api.router)
            with patch.dict(
                "os.environ", {"GMS_AUTH_REQUIRED": "true"}
            ), TestClient(app) as client:
                response = client.post(
                    f"/api/cluster/jobs/{job['id']}/cancel"
                )
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.repo.get_job(job["id"])["status"], "assigned")

    def test_running_attempt_reconciles_orphaned_lease_after_worker_returns(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        attempt_id = job["current_attempt_id"]
        self.repo.mark_worker_offline("worker-246")
        assert self.repo.get_job(job["id"])["leases"][0]["status"] == "orphaned"

        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "capabilities": {"adb": True},
        })
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "devices": [{"serial": "ABC", "state": "available"}],
            "suites": None, "running_jobs": [{"worker_job_id": "wj-1", "job_id": job["id"],
                "attempt_id": attempt_id, "status": "running", "devices": ["ABC"]}],
        })
        recovered = self.repo.get_job(job["id"])
        assert recovered["status"] == "running"
        assert recovered["error"] == ""
        assert recovered["state_version"] == 3
        assert recovered["recovery_count"] == 1
        assert recovered["leases"][0]["status"] == "active"
        assert self.repo.list_devices("worker-246")[0]["state"] == "allocated"
        transitions = [
            (item["from_state"], item["to_state"])
            for item in self.repo.list_timeline(job_id=job["id"])
            if item["event_type"] == "job.transition"
        ]
        assert transitions == [("assigned", "worker_lost"), ("worker_lost", "running")]

    def test_stale_worker_lost_job_is_failed_and_leases_released(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.repo.mark_worker_offline("worker-246")
        assert self.repo.get_job(job["id"])["status"] == "worker_lost"

        # 刚失联的任务在宽限期内保持 worker_lost，等待 Worker 接回。
        self.assertEqual(self.repo.fail_abandoned_worker_lost_jobs(3600), [])

        failed = self.repo.fail_abandoned_worker_lost_jobs(0)
        self.assertEqual(failed, [job["id"]])
        reloaded = self.repo.get_job(job["id"])
        self.assertEqual(reloaded["status"], "failed")
        self.assertIn("did not reconnect", reloaded["error"])
        self.assertEqual(reloaded["attempt"]["status"], "failed")
        self.assertEqual(reloaded["leases"][0]["status"], "revoked")
        self.assertEqual(self.repo.list_devices("worker-246")[0]["state"], "available")
        # 回收是幂等的。
        self.assertEqual(self.repo.fail_abandoned_worker_lost_jobs(0), [])
        transitions = [
            (item["from_state"], item["to_state"])
            for item in self.repo.list_timeline(job_id=job["id"])
            if item["event_type"] == "job.transition"
        ]
        assert transitions == [("assigned", "worker_lost"), ("worker_lost", "failed")]

    def test_unconfirmed_worker_exit_keeps_tradefed_claim_for_review(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "running_jobs": [], "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        command = self.repo.create_command({
            "worker_id": "worker-246", "job_id": job["id"], "attempt_id": job["current_attempt_id"],
            "actor_id": "tester", "command_type": "start_test", "payload": {},
        })
        self.assertEqual(self.repo.poll_commands("worker-246")[0]["id"], command["id"])
        acknowledged = self.repo.ack_command("worker-246", command["id"], {
            "status": "failed", "result": {"remote_exit_confirmed": False},
        })
        with patch.object(commands_api, "service", return_value=ClusterService(self.repo)), patch(
            "features.cluster.report_index.update_cluster_report_status",
        ) as publish_report:
            commands_api.synchronize_command(acknowledged)
        publish_report.assert_not_called()
        self.assertEqual(self.repo.get_job(job["id"])["status"], "worker_lost")
        self.assertIsNotNone(self.repo.claims.active_claim("worker-246:ABC"))

        self.assertEqual(self.repo.fail_abandoned_worker_lost_jobs(0), [job["id"]])
        device, = self.repo.list_devices("worker-246")
        self.assertTrue(device["claimed"])
        self.assertEqual(device["claim_status"], "review_required")
        self.assertEqual(self.repo.get_job(job["id"])["status"], "failed")

    def test_running_attempt_is_revoked_when_unified_claim_was_lost(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["ABC"], "suite_key": "CTS:17_r1",
        })
        attempt_id = job["current_attempt_id"]
        self.repo.mark_worker_offline("worker-246")
        self.repo.claims.release(f"job:{job['id']}", status="expired")

        response = self.repo.heartbeat("worker-246", {
            "agent_version": "1", "devices": [{"serial": "ABC", "state": "available"}],
            "suites": None, "running_jobs": [{
                "worker_job_id": "wj-old", "job_id": job["id"],
                "attempt_id": attempt_id, "status": "running",
                "devices": ["ABC"],
            }],
        })

        revoked = self.repo.get_job(job["id"])
        assert response["revoked_attempt_ids"] == [attempt_id]
        assert revoked["status"] == "failed"
        assert revoked["leases"][0]["status"] == "revoked"


if __name__ == "__main__":
    unittest.main()


class PhysicalDeviceAliasLeaseTests(unittest.TestCase):
    """The same physical device reachable via ADB Proxy aliases must
    not be leased concurrently through different worker routes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = ClusterRepository(Path(self.temp.name) / "cluster.sqlite3")
        self.repo.register_worker({
            "worker_id": "source", "name": "src", "hostname": "src",
            "address": "10.0.0.1", "agent_version": "1", "max_jobs": 2,
            "capabilities": {},
        })
        self.repo.register_worker({
            "worker_id": "target", "name": "tgt", "hostname": "tgt",
            "address": "10.0.0.2", "agent_version": "1", "max_jobs": 2,
            "capabilities": {},
        })
        self.repo.heartbeat("source", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "SERIAL", "state": "available"}],
        })
        self.repo.heartbeat("target", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{
                "serial": "localhost:5038", "state": "available",
                "transport": "adb_proxy",
                "properties": {
                    "adb_proxy_source_worker_id": "source",
                    "adb_proxy_source_serial": "SERIAL",
                },
            }],
        })

    def tearDown(self):
        self.temp.cleanup()

    def test_proxy_alias_cannot_be_leased_while_source_is_leased(self):
        job = self.repo.create_job_with_leases({
            "worker_id": "source", "owner_id": "alice",
            "actor_id": "alice",
            "devices": ["source:SERIAL"], "suite_key": "CTS:17_r1",
        })
        self.assertEqual(job["status"], "assigned")
        # The claim layer now acquires the alias AND its source key in
        # one atomic acquire, so the conflict surfaces as "already claimed
        # by <owner>" before the lease metadata guard runs.
        with self.assertRaisesRegex(ValueError, "already claimed"):
            self.repo.create_job_with_leases({
                "worker_id": "target", "owner_id": "bob",
                "actor_id": "bob",
                "devices": ["target:localhost:5038"], "suite_key": "CTS:17_r1",
            })

    def test_source_device_cannot_be_leased_while_proxy_alias_is_leased(self):
        job = self.repo.create_job_with_leases({
            "worker_id": "target", "owner_id": "bob",
            "actor_id": "bob",
            "devices": ["target:localhost:5038"], "suite_key": "CTS:17_r1",
        })
        self.assertEqual(job["status"], "assigned")
        # The claim layer now acquires the alias AND its source key in
        # one atomic acquire, so the conflict surfaces as "already claimed
        # by <owner>" before the lease metadata guard runs.
        with self.assertRaisesRegex(ValueError, "already claimed"):
            self.repo.create_job_with_leases({
                "worker_id": "source", "owner_id": "alice",
                "actor_id": "alice",
                "devices": ["source:SERIAL"], "suite_key": "CTS:17_r1",
            })

    def test_alias_is_reusable_after_lease_release(self):
        job = self.repo.create_job_with_leases({
            "worker_id": "source", "owner_id": "alice",
            "actor_id": "alice",
            "devices": ["source:SERIAL"], "suite_key": "CTS:17_r1",
        })
        command = self.repo.create_command({
            "worker_id": "source", "command_type": "start_test",
            "actor_id": job["actor_id"],
            "job_id": job["id"], "attempt_id": job["current_attempt_id"],
            "payload": {},
        })
        command = self.repo.ack_command("source", command["id"], {
            "status": "completed", "result": {}, "error": "",
        })
        self.repo.sync_job_from_command(command)
        second = self.repo.create_job_with_leases({
            "worker_id": "target", "owner_id": "bob",
            "actor_id": "bob",
            "devices": ["target:localhost:5038"], "suite_key": "CTS:17_r1",
        })
        self.assertEqual(second["status"], "assigned")
