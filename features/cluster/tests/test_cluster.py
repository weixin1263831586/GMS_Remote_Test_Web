from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster import api as cluster_api
from features.cluster import commands_api
from features.cluster.config import ClusterConfig
from features.cluster.models import WorkerHeartbeat
from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.observability.log_setup import correlated_logs


class ClusterRepositoryTests(unittest.TestCase):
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

    def test_recreates_schema_after_runtime_data_directory_is_deleted(self):
        self.register()
        shutil.rmtree(self.temp.name)
        self.assertEqual(self.repo.list_workers(), [])
        with sqlite3.connect(self.repo.db_path) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()}
        self.assertTrue(self.repo._REQUIRED_TABLES.issubset(tables))
        acquired, claims = self.repo.claims.acquire(
            [{"device_key": "ats-worker-controller:ABC", "worker_id": "ats-worker-controller", "serial": "ABC"}],
            owner_id="alice",
            username="Alice",
            source_type="test",
            source_id="test:runtime-recovery",
            ttl_seconds=90,
        )
        self.assertTrue(acquired)
        self.assertEqual(claims[0]["device_key"], "ats-worker-controller:ABC")

    def test_heartbeat_persists_namespaced_devices_and_suites(self):
        self.register()
        worker = self.repo.heartbeat("worker-246", {
            "agent_version": "1", "cpu_percent": 12, "memory_percent": 20,
            "disk_free_gb": 100, "running_jobs": [],
            "devices": [{"serial": "ABC", "transport": "local_usb",
                         "state": "available", "properties": {"product": "rk"}}],
            "suites": [{"suite_type": "CTS", "suite_version": "17_r1",
                        "suite_key": "CTS:17_r1", "tools_path": "/suite/tools",
                        "available": True}],
        })
        self.assertEqual(worker["status"], "online")
        device = self.repo.list_devices("worker-246")[0]
        self.assertEqual(device["id"], "worker-246:ABC")
        self.assertEqual(device["properties"]["product"], "rk")
        self.assertEqual(self.repo.list_suites("worker-246")[0]["suite_key"], "CTS:17_r1")

    def test_worker_disk_percent_is_optional_and_follows_latest_heartbeat(self):
        self.register()
        capacities = {"disk_total_gb": 100, "disk_free_gb": 20}
        measured = WorkerHeartbeat(**capacities, disk_percent=78)
        self.repo.heartbeat("worker-246", measured.model_dump())
        self.assertEqual(self.repo.get_worker("worker-246")["disk_percent"], 78)

        older_worker = WorkerHeartbeat(**capacities)
        self.repo.heartbeat("worker-246", older_worker.model_dump())
        worker = self.repo.get_worker("worker-246")
        self.assertIsNone(worker["disk_percent"])
        self.assertEqual(worker["disk_total_gb"], 100)
        self.assertEqual(worker["disk_free_gb"], 20)

    def test_refresh_devices_replaces_inventory_without_touching_worker_session(self):
        """本地烧写完成的库存刷新：只写设备表，不碰会话/状态/心跳时间。"""
        self.register()
        before = self.repo.get_worker("worker-246")
        self.repo.refresh_worker_devices("worker-246", [
            {"serial": "ABC", "transport": "local_usb", "state": "usb_only",
             "properties": {"usb": "1-13"}},
        ])
        stale = self.repo.list_devices("worker-246")[0]
        self.assertEqual(stale["state"], "usb_only")
        self.repo.refresh_worker_devices("worker-246", [
            {"serial": "ABC", "transport": "local_usb", "state": "available",
             "properties": {"usb": "1-13", "android_version": "17"}},
        ])
        device = self.repo.list_devices("worker-246")[0]
        self.assertEqual(device["id"], "worker-246:ABC")
        self.assertEqual(device["state"], "available")
        self.assertEqual(device["properties"]["android_version"], "17")
        after = self.repo.get_worker("worker-246")
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["last_heartbeat_at"], before["last_heartbeat_at"])

    def test_heartbeat_updates_transport_for_same_device_id(self):
        self.register()
        base = {
            "agent_version": "1",
            "running_jobs": [],
            "suites": [],
        }
        self.repo.heartbeat("worker-246", {
            **base,
            "devices": [{
                "serial": "ABC",
                "transport": "adb_proxy",
                "state": "available",
                "properties": {"adb_proxy_source_worker_id": "ats-worker-controller"},
            }],
        })

        worker = self.repo.heartbeat("worker-246", {
            **base,
            "devices": [{
                "serial": "ABC",
                "transport": "local_usb",
                "state": "available",
                "properties": {"usb": "2-1"},
            }],
        })

        self.assertEqual(worker["status"], "online")
        devices = self.repo.list_devices("worker-246")
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["id"], "worker-246:ABC")
        self.assertEqual(devices[0]["transport"], "local_usb")
        self.assertEqual(devices[0]["properties"], {"usb": "2-1"})

    def test_device_api_resolves_claim_owner_without_exposing_internal_id(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "suites": [],
            "devices": [{
                "serial": "ABC",
                "transport": "local_usb",
                "state": "available",
            }],
        })
        acquired, _claims = self.repo.claims.acquire(
            [{
                "device_key": "worker-246:ABC",
                "worker_id": "worker-246",
                "serial": "ABC",
            }],
            owner_id="N387pLbIBhpMw5JsWUL9hg",
            username="N387pLbIBhpMw5JsWUL9hg",
            source_type="cluster-job",
            source_id="job:1",
            ttl_seconds=60,
        )
        self.assertTrue(acquired)
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch(
                "features.users.resolve_client_display_id",
                return_value="hcq@172.16.14.66",
            ), TestClient(app) as client:
                response = client.get(
                    "/api/cluster/devices?worker_id=worker-246"
                )
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 200, response.text)
        device = response.json()["devices"][0]
        self.assertEqual(device["claimed_by"], "hcq@172.16.14.66")
        self.assertNotIn("claim_owner_id", device)
        self.assertNotIn("claim_username", device)

    def test_device_api_hides_other_owner_from_regular_user(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        acquired, _claims = self.repo.claims.acquire(
            [{
                "device_key": "worker-246:ABC",
                "worker_id": "worker-246",
                "serial": "ABC",
            }],
            owner_id="other-id",
            # Even matching login/display names must never imply ownership.
            username="viewer",
            source_type="cluster-job",
            source_id="job:privacy",
            ttl_seconds=60,
        )
        self.assertTrue(acquired)
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()

            @app.middleware("http")
            async def regular_identity(request, call_next):
                request.state.current_user = CurrentUser(
                    id="viewer-id", username="viewer", role="user"
                )
                return await call_next(request)

            app.include_router(cluster_api.router)
            with patch.dict("os.environ", {"GMS_AUTH_REQUIRED": "true"}), \
                    TestClient(app) as client:
                response = client.get(
                    "/api/cluster/devices?worker_id=worker-246"
                )
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["devices"][0]["claimed_by"], "occupied")

    def test_device_api_marks_inventory_offline_with_its_worker(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch.object(
                cluster_api.cluster_service,
                "list_workers",
                return_value=[{"id": "worker-246", "status": "offline"}],
            ), TestClient(app) as client:
                response = client.get(
                    "/api/cluster/devices?worker_id=worker-246"
                )
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["devices"][0]["state"], "offline")

    def test_suite_api_includes_cluster_inventory_display_fields(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1",
            "running_jobs": [],
            "devices": [],
            "suites": [{
                "suite_type": "CTS",
                "suite_version": "17_r1",
                "suite_key": "CTS:17_r1",
                "tools_path": "/suite/tools",
                "available": True,
            }],
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with TestClient(app) as client:
                response = client.get("/api/cluster/suites?worker_id=worker-246")
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 200, response.text)
        suite = response.json()["suites"][0]
        self.assertEqual(suite["worker_id"], "worker-246")
        self.assertEqual(suite["suite_type"], "CTS")
        self.assertEqual(suite["suite_version"], "17_r1")
        self.assertEqual(suite["test_type"], "cts")
        self.assertEqual(suite["version"], "android-cts-17_r1")

    def test_refresh_command_result_restores_suite_inventory(self):
        self.register()
        command = self.repo.create_command({
            "worker_id": "worker-246",
            "command_type": "refresh_suites",
            "payload": {},
        })
        command = self.repo.ack_command("worker-246", command["id"], {
            "status": "completed",
            "result": {"suites": [{
                "suite_type": "CTS",
                "suite_version": "17_r1",
                "suite_key": "CTS:17_r1",
                "tools_path": "/suite/tools",
                "available": True,
            }]},
            "error": "",
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            commands_api.synchronize_command(command)
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(
            self.repo.list_suites("worker-246")[0]["suite_key"], "CTS:17_r1"
        )

    def test_registration_without_inventory_queues_suite_refresh(self):
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            tokens_path = Path(self.temp.name) / "cluster.json"
            tokens_path.write_text(
                json.dumps({"worker_tokens": {"worker-246": "token"}}),
                encoding="utf-8",
            )
            with patch.dict(
                "os.environ", {"GMS_WORKER_TOKENS_FILE": str(tokens_path)}
            ), TestClient(app) as client:
                response = client.post(
                    "/api/cluster/workers/register",
                    headers={"Authorization": "Bearer token"},
                    json={
                        "worker_id": "worker-246",
                        "hostname": "ats-246",
                        "address": "172.16.14.246",
                    },
                )
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(response.status_code, 200, response.text)
        queued = self.repo.poll_commands("worker-246")
        self.assertEqual([item["command_type"] for item in queued], ["refresh_suites"])

    def test_suite_results_allows_anonymous_development_mode(self):
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch.dict(
                "os.environ",
                {"GMS_ENV": "development", "GMS_AUTH_REQUIRED": "false"},
            ), patch(
                "features.cluster.api._run_worker_command",
                new=AsyncMock(return_value={"raw_output": "", "launcher": "vts-tradefed"}),
            ), TestClient(app) as client:
                response = client.post(
                    "/api/cluster/suites/results",
                    params={"worker_id": "worker-246", "suite_path": "/suite/tools"},
                )
        finally:
            cluster_api.cluster_service = previous

        self.assertEqual(response.status_code, 200, response.text)

    def test_commands_are_delivered_once_and_acknowledged(self):
        self.register()
        with correlated_logs("web-request", "web-trace"):
            command = self.repo.create_command({
                "worker_id": "worker-246", "command_type": "refresh_devices",
                "payload": {},
            })
        delivered = self.repo.poll_commands("worker-246")
        self.assertEqual([item["id"] for item in delivered], [command["id"]])
        self.assertEqual(delivered[0]["trace_id"], "web-trace")
        self.assertEqual(self.repo.poll_commands("worker-246"), [])
        ack = self.repo.ack_command("worker-246", command["id"], {
            "status": "completed", "result": {"count": 3}, "error": "",
        })
        self.assertEqual(ack["status"], "completed")
        self.assertEqual(ack["result"]["count"], 3)

    def test_operation_id_deduplicates_command_and_records_timeline(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["ABC"], "suite_key": "CTS:17_r1",
            "automation_run_id": "ats-trace-1",
        })
        request = {
            "worker_id": "worker-246", "command_type": "start_test",
            "job_id": job["id"], "attempt_id": job["current_attempt_id"],
            "actor_id": "tester",
            "operation_id": f"{job['current_attempt_id']}:start_test",
            "payload": {},
        }
        command = self.repo.create_command(request)
        duplicate = self.repo.create_command(request)
        self.assertEqual(duplicate["id"], command["id"])
        self.repo.attach_command_to_job(job["id"], command)
        running = self.repo.ack_command("worker-246", command["id"], {
            "status": "running", "result": {"worker_job_id": "wj-1"}, "error": "",
        })
        self.repo.sync_job_from_command(running)

        current = self.repo.get_job(job["id"])
        self.assertEqual(current["trace_id"], "ats-trace-1")
        self.assertEqual(current["state_version"], 3)
        timeline = self.repo.list_timeline(job_id=job["id"])
        self.assertEqual(
            [item["event_type"] for item in timeline],
            ["job.created", "command.queued", "job.transition",
             "command.acknowledged", "job.transition"],
        )

    def test_worker_session_generation_rejects_stale_agent(self):
        first = self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        self.assertEqual(first["connection_generation"], 1)
        same = self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        self.assertEqual(same["connection_generation"], 1)
        replacement = self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-b", "capabilities": {},
        })
        self.assertEqual(replacement["connection_generation"], 2)
        self.assertFalse(self.repo.validate_worker_session("worker-246", "session-a", 1))
        self.assertTrue(self.repo.validate_worker_session("worker-246", "session-b", 2))
        with self.assertRaisesRegex(ValueError, "stale worker session"):
            self.repo.heartbeat("worker-246", {
                "session_id": "session-a", "connection_generation": 1,
                "running_jobs": [], "devices": [], "suites": None,
            })

    def test_stale_connection_generation_cannot_ack_or_poll_a_command(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        command = self.repo.create_command({
            "worker_id": "worker-246", "command_type": "refresh_devices",
            "payload": {},
        })
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-b", "capabilities": {},
        })
        self.assertEqual(
            self.repo.poll_commands("worker-246", expected_generation=1), [],
        )
        self.assertEqual(self.repo.get_command(command["id"])["status"], "queued")
        stale = self.repo.ack_command(
            "worker-246", command["id"],
            {"status": "completed", "result": {"count": 1}, "error": ""},
            expected_generation=1,
        )
        self.assertEqual(stale["status"], "queued")
        self.assertEqual(self.repo.get_command(command["id"])["status"], "queued")
        delivered = self.repo.poll_commands("worker-246", expected_generation=2)
        self.assertEqual([item["id"] for item in delivered], [command["id"]])
        completed = self.repo.ack_command(
            "worker-246", command["id"],
            {"status": "completed", "result": {"count": 1}, "error": ""},
            expected_generation=2,
        )
        self.assertEqual(completed["status"], "completed")

    def test_stale_connection_generation_cannot_append_command_events(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        command = self.repo.create_command({
            "worker_id": "worker-246", "command_type": "refresh_devices",
            "payload": {},
        })
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-b", "capabilities": {},
        })
        stale = self.repo.append_command_events(
            "worker-246", command["id"],
            [{"sequence": 0, "message": "stale"}],
            expected_generation=1,
        )
        self.assertEqual(stale, 0)
        self.assertEqual(self.repo.list_command_events(command["id"]), [])
        inserted = self.repo.append_command_events(
            "worker-246", command["id"],
            [{"sequence": 0, "message": "live"}],
            expected_generation=2,
        )
        self.assertEqual(inserted, 1)
        self.assertEqual(
            [item["message"] for item in self.repo.list_command_events(command["id"])],
            ["live"],
        )

    def test_stale_connection_generation_cannot_append_job_events(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        self.repo.heartbeat("worker-246", {
            "session_id": "session-a", "connection_generation": 1,
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        attempt_id = job["current_attempt_id"]
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-b", "capabilities": {},
        })
        stale = self.repo.add_events(
            job["id"], attempt_id, [{"sequence": 0, "message": "stale"}],
            expected_generation=1, worker_id="worker-246",
        )
        self.assertEqual(stale, 0)
        wrong_attempt = self.repo.add_events(
            job["id"], "attempt-old", [{"sequence": 0, "message": "old-attempt"}],
            expected_generation=2, worker_id="worker-246",
        )
        self.assertEqual(wrong_attempt, 0)
        self.assertEqual(self.repo.list_events(job["id"]), [])
        inserted = self.repo.add_events(
            job["id"], attempt_id, [{"sequence": 0, "message": "live"}],
            expected_generation=2, worker_id="worker-246",
        )
        self.assertEqual(inserted, 1)
        self.assertEqual(
            [item["message"] for item in self.repo.list_events(job["id"])],
            ["live"],
        )

    def test_job_event_route_accepts_only_the_current_worker_generation(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        self.repo.heartbeat("worker-246", {
            "session_id": "session-a", "connection_generation": 1,
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-b", "capabilities": {},
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch("features.cluster.jobs.api._authenticate", return_value=None), TestClient(app) as client:
                stale = client.post(
                    f"/api/cluster/jobs/{job['id']}/events",
                    headers={
                        "Authorization": "Bearer token",
                        "X-GMS-Worker-ID": "worker-246",
                        "X-GMS-Worker-Session": "session-a",
                        "X-GMS-Worker-Generation": "1",
                    },
                    json={
                        "attempt_id": job["current_attempt_id"],
                        "events": [{"sequence": 0, "message": "stale"}],
                    },
                )
                self.assertEqual(stale.status_code, 409, stale.text)
                current = client.post(
                    f"/api/cluster/jobs/{job['id']}/events",
                    headers={
                        "Authorization": "Bearer token",
                        "X-GMS-Worker-ID": "worker-246",
                        "X-GMS-Worker-Session": "session-b",
                        "X-GMS-Worker-Generation": "2",
                    },
                    json={
                        "attempt_id": job["current_attempt_id"],
                        "events": [{"sequence": 0, "message": "live"}],
                    },
                )
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(current.json()["inserted"], 1)
        self.assertEqual(
            [item["message"] for item in self.repo.list_events(job["id"])],
            ["live"],
        )

    def test_stale_connection_generation_cannot_publish_job_artifact(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        self.repo.heartbeat("worker-246", {
            "session_id": "session-a", "connection_generation": 1,
            "agent_version": "1", "running_jobs": [], "suites": [],
            "devices": [{"serial": "ABC", "state": "available"}],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester", "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        content = b"one"
        digest = hashlib.sha256(content).hexdigest()
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch("features.cluster.artifacts_api._authenticate", return_value=None), TestClient(app) as client:
                live = {
                    "Authorization": "Bearer token",
                    "X-GMS-Worker-ID": "worker-246",
                    "X-GMS-Worker-Session": "session-a",
                    "X-GMS-Worker-Generation": "1",
                }
                base = f"/api/cluster/jobs/{job['id']}/artifacts/uploads"
                initialized = client.post(base, headers=live, json={
                    "attempt_id": job["current_attempt_id"],
                    "filename": "result.zip",
                    "artifact_type": "file",
                    "size_bytes": len(content),
                    "sha256": digest,
                    "chunk_size": 65536,
                    "chunk_count": 1,
                })
                self.assertEqual(initialized.status_code, 200, initialized.text)
                upload_id = initialized.json()["upload"]["id"]
                chunk = client.put(
                    f"{base}/{upload_id}/chunks/0",
                    headers={**live, "X-Chunk-SHA256": digest},
                    content=content,
                )
                self.assertEqual(chunk.status_code, 200, chunk.text)
                self.repo.register_worker({
                    "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
                    "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
                    "session_id": "session-b", "capabilities": {},
                })
                stale = {
                    **live,
                    "X-GMS-Worker-Session": "session-a",
                    "X-GMS-Worker-Generation": "1",
                }
                current = {**live, "X-GMS-Worker-Session": "session-b", "X-GMS-Worker-Generation": "2"}
                stale_chunk = client.put(
                    f"{base}/{upload_id}/chunks/0",
                    headers={**stale, "X-Chunk-SHA256": digest},
                    content=content,
                )
                self.assertEqual(stale_chunk.status_code, 409, stale_chunk.text)
                stale_complete = client.post(
                    f"{base}/{upload_id}/complete",
                    headers=stale,
                    json={"chunk_count": 1},
                )
                self.assertEqual(stale_complete.status_code, 409, stale_complete.text)
                stale_put = client.put(
                    f"/api/cluster/jobs/{job['id']}/artifacts/stdout.log"
                    f"?attempt_id={job['current_attempt_id']}",
                    headers=stale,
                    content=content,
                )
                self.assertEqual(stale_put.status_code, 409, stale_put.text)
                self.assertEqual(self.repo.list_artifacts(job["id"]), [])
                with self.repo.connect() as conn:
                    upload_status = conn.execute(
                        "SELECT status FROM cluster_artifact_uploads WHERE id=?",
                        (upload_id,),
                    ).fetchone()[0]
                self.assertEqual(upload_status, "uploading")
                published = client.post(
                    f"{base}/{upload_id}/complete",
                    headers=current,
                    json={"chunk_count": 1},
                )
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(self.repo.list_artifacts(job["id"])[0]["sha256"], digest)

    def test_stale_connection_generation_cannot_complete_transfer(self):
        from foundation.transfer import TransferStore

        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "session_id": "session-a", "capabilities": {},
        })
        transfer = self.repo.create_transfer("worker-246", owner_id="tester")
        content = b"one"
        digest = hashlib.sha256(content).hexdigest()
        store = TransferStore(self.repo.db_path.parent / "unified_transfers")
        session = store.ingest_bytes_stream(
            iter([content]),
            owner_id="worker:worker-246",
            filename="report.zip",
            size_bytes=len(content),
        )
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with patch(
                "features.cluster.transfers.ingest._authenticate", return_value=None,
            ), patch(
                "features.cluster.transfers.ingest.get_active_transfer_store",
                return_value=store,
            ), TestClient(app) as client:
                live = {
                    "Authorization": "Bearer token",
                    "X-GMS-Worker-ID": "worker-246",
                    "X-GMS-Worker-Session": "session-a",
                    "X-GMS-Worker-Generation": "1",
                }
                endpoint = f"/api/cluster/transfers/{transfer['id']}"
                self.repo.register_worker({
                    "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
                    "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
                    "session_id": "session-b", "capabilities": {},
                })
                stale = {**live, "X-GMS-Worker-Generation": "1"}
                current = {**live, "X-GMS-Worker-Session": "session-b", "X-GMS-Worker-Generation": "2"}
                payload = {
                    "filename": "report.zip",
                    "size_bytes": len(content),
                    "sha256": digest,
                    "unified_transfer_id": session.transfer_id,
                }
                stale_complete = client.post(f"{endpoint}/complete", headers=stale, json=payload)
                self.assertEqual(stale_complete.status_code, 409, stale_complete.text)
                self.assertEqual(self.repo.get_transfer(transfer["id"])["status"], "created")
                published = client.post(f"{endpoint}/complete", headers=current, json=payload)
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(self.repo.get_transfer(transfer["id"])["status"], "completed")
        self.assertEqual(self.repo.get_transfer(transfer["id"])["sha256"], digest)

    def test_unacknowledged_command_is_redelivered_after_delivery_lease(self):
        self.register()
        command = self.repo.create_command({
            "worker_id": "worker-246", "command_type": "refresh_devices",
            "payload": {},
        })
        self.assertEqual(len(self.repo.poll_commands("worker-246")), 1)

        with self.repo.connect() as conn:
            conn.execute(
                "UPDATE cluster_commands SET delivered_at='2000-01-01T00:00:00Z' WHERE id=?",
                (command["id"],),
            )

        redelivered = self.repo.poll_commands("worker-246")
        self.assertEqual([item["id"] for item in redelivered], [command["id"]])

    def test_late_ack_cannot_regress_terminal_command(self):
        self.register()
        command = self.repo.create_command({
            "worker_id": "worker-246", "command_type": "refresh_devices",
            "payload": {},
        })
        completed = self.repo.ack_command("worker-246", command["id"], {
            "status": "completed", "result": {"count": 1}, "error": "",
        })
        late = self.repo.ack_command("worker-246", command["id"], {
            "status": "running", "result": {}, "error": "",
        })

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(late["status"], "completed")
        self.assertEqual(late["result"], {"count": 1})

    def test_transfer_state_is_persisted(self):
        self.register()
        transfer = self.repo.create_transfer("worker-246")
        updated = self.repo.update_transfer(transfer["id"], status="uploading", size_bytes=123)
        self.assertEqual(updated["status"], "uploading")
        self.assertEqual(updated["size_bytes"], 123)

    def test_delete_worker_removes_inventory(self):
        self.register()
        self.repo.create_command({
            "worker_id": "worker-246", "command_type": "refresh_devices", "payload": {},
        })
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [],
            "devices": [{"serial": "ABC"}],
            "suites": [{"suite_key": "CTS:17", "tools_path": "/suite/tools"}],
        })
        self.assertTrue(self.repo.delete_worker("worker-246"))
        self.assertIsNone(self.repo.get_worker("worker-246"))
        self.assertEqual(self.repo.list_devices("worker-246"), [])
        self.assertEqual(self.repo.list_suites("worker-246"), [])
        self.assertEqual(self.repo.poll_commands("worker-246"), [])

    def test_delete_job_removes_artifact_directory(self):
        """删除历史任务时同步清理 on-disk 工件目录（data/cluster/artifacts/<job_id>/）。"""
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [],
            "devices": [
                {"serial": "ABC", "state": "available"},
                {"serial": "DEF", "state": "available"},
            ],
            "suites": [],
        })
        job = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:ABC"], "suite_key": "CTS:17_r1",
        })
        artifacts_root = self.repo.db_path.parent / "artifacts"
        job_dir = artifacts_root / job["id"] / job["current_attempt_id"]
        job_dir.mkdir(parents=True)
        (job_dir / "stdout.log").write_text("done", encoding="utf-8")
        self.repo.transition_job(job["id"], "completed", source="worker")

        # 另一任务使用独立设备：验证 delete_job 只清理目标任务目录。
        other = self.repo.create_job_with_leases({
            "worker_id": "worker-246", "owner_id": "tester",
            "actor_id": "tester",
            "devices": ["worker-246:DEF"], "suite_key": "CTS:17_r1",
        })
        other_dir = artifacts_root / other["id"]
        other_dir.mkdir(parents=True)

        self.assertTrue(self.repo.delete_job(job["id"]))

        self.assertFalse(job_dir.exists())
        self.assertFalse((artifacts_root / job["id"]).exists())
        # 未删除任务的工件目录不受影响。
        self.assertTrue(other_dir.exists())
        self.repo.transition_job(other["id"], "completed", source="worker")
        self.assertTrue(self.repo.delete_job(other["id"]))
        self.assertFalse(other_dir.exists())

    def test_missing_devices_are_marked_offline(self):
        self.register()
        base = {"agent_version": "1", "running_jobs": [], "suites": None}
        self.repo.heartbeat("worker-246", {**base, "devices": [{"serial": "ABC"}]})
        self.repo.heartbeat("worker-246", {**base, "devices": []})
        self.assertEqual(self.repo.list_devices()[0]["state"], "offline")

    def test_service_preserves_recent_worker_status(self):
        self.register()
        workers = ClusterService(self.repo, offline_seconds=45).list_workers()
        self.assertEqual(workers[0]["status"], "online")

    def test_service_lists_local_worker_before_remote_workers(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote 246", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "capabilities": {},
        })
        self.repo.register_worker({
            "worker_id": "ats-worker-controller", "name": "local", "hostname": "controller",
            "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1,
            "capabilities": {},
        })
        self.repo.register_worker({
            "worker_id": "worker-118", "name": "remote 118", "hostname": "ats-118",
            "address": "172.16.14.118", "agent_version": "1", "max_jobs": 1,
            "capabilities": {},
        })
        repository_order = [worker["id"] for worker in self.repo.list_workers()]
        expected = ["ats-worker-controller"] + [
            worker_id for worker_id in repository_order if worker_id != "ats-worker-controller"
        ]

        workers = ClusterService(
            self.repo,
            config=ClusterConfig(local_worker_id="ats-worker-controller"),
        ).list_workers()

        self.assertEqual([worker["id"] for worker in workers], expected)

    def test_hosts_exposes_worker_connection_metadata(self):
        self.repo.register_worker({
            "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
            "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
            "capabilities": {"ssh_user": "wlq"},
        })
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()

            @app.middleware("http")
            async def tester_identity(request, call_next):
                request.state.current_user = CurrentUser(
                    id="tester", username="tester", role="user"
                )
                return await call_next(request)

            app.include_router(cluster_api.router)
            with TestClient(app) as client:
                host = client.get("/api/cluster/hosts").json()["hosts"][0]
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(host["ssh_connection"], "wlq@172.16.14.246")

    def test_registration_uses_source_ip_when_worker_reports_hostname(self):
        previous = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(self.repo)
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            tokens_path = Path(self.temp.name) / "cluster.json"
            tokens_path.write_text(
                json.dumps({"worker_tokens": {"worker-246": "token"}}),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"GMS_WORKER_TOKENS_FILE": str(tokens_path)}), TestClient(
                app,
                client=("172.16.14.246", 50000),
            ) as client:
                response = client.post(
                    "/api/cluster/workers/register",
                    headers={"Authorization": "Bearer token"},
                    json={"worker_id": "worker-246", "hostname": "ats-043056-64g",
                          "address": "ats-043056-64g"},
                )
        finally:
            cluster_api.cluster_service = previous
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["worker"]["address"], "172.16.14.246")

    def test_runtime_single_host_mode_hides_remote_resources(self):
        self.repo.register_worker({
            "worker_id": "ats-worker-controller", "name": "local", "hostname": "controller",
            "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1,
            "capabilities": {},
        })
        self.register()
        self.repo.heartbeat("ats-worker-controller", {
            "agent_version": "1", "running_jobs": [],
            "devices": [{"serial": "LOCAL", "state": "available"}], "suites": [],
        })
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [],
            "devices": [{"serial": "REMOTE", "state": "available"}], "suites": [],
        })
        previous = cluster_api.cluster_service
        svc = ClusterService(self.repo, config=ClusterConfig(enabled=False))
        cluster_api.cluster_service = svc
        try:
            app = FastAPI()
            from foundation.web.error_model import register_api_error_handler
            register_api_error_handler(app)
            app.include_router(cluster_api.router)
            with TestClient(app) as client:
                self.assertFalse(client.get("/api/cluster/status").json()["enabled"])
                self.assertEqual(
                    [item["worker_id"] for item in client.get("/api/cluster/hosts").json()["hosts"]],
                    ["ats-worker-controller"],
                )
                self.assertEqual(
                    [item["id"] for item in client.get("/api/cluster/devices").json()["devices"]],
                    ["ats-worker-controller:LOCAL"],
                )
                self.assertEqual(client.get("/api/cluster/devices?worker_id=worker-246").status_code, 409)
        finally:
            cluster_api.cluster_service = previous

    def test_scheduler_selects_worker_with_suite_and_available_device(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [],
            "devices": [{"serial": "ABC", "state": "available"}],
            "suites": [{"suite_type": "CTS", "suite_version": "17_r1",
                        "suite_key": "CTS:17_r1", "tools_path": "/suite/tools",
                        "available": True}],
        })
        worker_id, devices = ClusterService(self.repo).select_worker("CTS:17_r1", 1)
        self.assertEqual(worker_id, "worker-246")
        self.assertEqual(devices, ["worker-246:ABC"])

    def test_scheduler_can_exclude_adb_proxy_devices(self):
        self.register()
        self.repo.heartbeat("worker-246", {
            "agent_version": "1", "running_jobs": [],
            "devices": [
                {"serial": "PROXY", "state": "available", "transport": "adb_proxy"},
                {"serial": "USB", "state": "available", "transport": "usbip"},
            ],
            "suites": [{
                "suite_type": "CTS", "suite_version": "17_r1",
                "suite_key": "CTS:17_r1", "tools_path": "/suite/tools",
                "available": True,
            }],
        })

        worker_id, devices = ClusterService(self.repo).select_worker(
            "CTS:17_r1", 1, excluded_transports={"adb_proxy"}
        )

        self.assertEqual(worker_id, "worker-246")
        self.assertEqual(devices, ["worker-246:USB"])

    def test_scheduler_can_exclude_controller_local_worker(self):
        for worker_id in ("ats-worker-controller", "worker-246"):
            self.repo.register_worker({
                "worker_id": worker_id,
                "name": worker_id,
                "hostname": worker_id,
                "address": "127.0.0.1",
                "agent_version": "1",
                "max_jobs": 1,
                "capabilities": {},
            })
            self.repo.heartbeat(worker_id, {
                "agent_version": "1",
                "running_jobs": [],
                "devices": [{"serial": worker_id, "state": "available"}],
                "suites": [{
                    "suite_type": "CTS",
                    "suite_version": "17_r1",
                    "suite_key": "CTS:17_r1",
                    "tools_path": f"/{worker_id}/cts/tools",
                    "available": True,
                }],
            })

        worker_id, devices = ClusterService(self.repo).select_worker(
            "CTS:17_r1",
            include_local=False,
        )

        self.assertEqual(worker_id, "worker-246")
        self.assertEqual(devices, ["worker-246:worker-246"])
