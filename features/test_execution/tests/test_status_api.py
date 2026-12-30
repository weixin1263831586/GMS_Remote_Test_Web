import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from features.auth import CurrentUser
from features.cluster import state_machine
from features.cluster.repository import ClusterRepository
from features.test_execution import status_api
from foundation.devices.usb_monitor import HAS_PYUDEV, USBMonitor
from tests.support.cluster_doubles import service_double


def _agent_principal(owner_id="alice", scopes=frozenset({"tests.execute"})):
    return CurrentUser(
        id="agent:token-1",
        username="agent:token-1",
        role="agent_service",
        extra_permissions=scopes,
        resource_owner_id=owner_id,
    )


class TestStatusApiPolling(unittest.IsolatedAsyncioTestCase):
    async def test_status_reads_owner_job_logs_from_sqlite(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = ClusterRepository(Path(tmp.name) / "cluster.sqlite3")
        job = {
            "id": "job-a", "owner_id": "alice", "status": "running",
            "assigned_worker_id": "worker-a",
            "leases": [{"device_id": "worker-a:ABC", "status": "active"}],
        }
        storage.add_events("job-a", "first-attempt", [
            {"sequence": 0, "message": "Preparing CTS", "source": "system"},
            {"sequence": 1, "message": ""},
        ])
        storage.add_events("job-a", "second-attempt", [
            {"sequence": 0, "message": "module ready", "source": "stdout", "level": "warning"},
        ])
        storage.add_events("job-b", "other-attempt", [
            {"sequence": 0, "message": "private log"},
        ])
        repository = _FakeDurableRepository([job, {**job, "id": "job-b", "owner_id": "bob"}])
        repository.test_log_snapshot = storage.test_log_snapshot
        request = SimpleNamespace(
            query_params={"since": "1"},
            state=SimpleNamespace(current_user=_agent_principal("alice")),
        )
        with (
            patch.object(status_api.runtime.get_runtime(), "generate_help_or_continue", return_value=None),
            patch.object(status_api, "get_usb_monitor", return_value=None),
            patch("foundation.ports.cluster.get_cluster_service", return_value=service_double(repository=repository)),
        ):
            response = await status_api.get_status(request)
            payload = json.loads(response.body)
            self.assertTrue(payload["running"])
            self.assertEqual(payload["devices"], ["worker-a:ABC"])
            self.assertEqual(payload["log_scope"]["job_id"], "job-a")
            self.assertEqual(payload["log_count"], 2)
            self.assertEqual(len(payload["logs"]), 1)
            entry = payload["logs"][0]
            self.assertEqual((entry["msg"], entry["source"], entry["type"]), ("module ready", "module", "warning"))

            request.query_params = {"logs": "false"}
            metadata = json.loads((await status_api.get_status(request)).body)
            self.assertEqual(metadata["log_count"], 2)
            self.assertNotIn("logs", metadata)

            request.query_params = {"job_id": "job-b"}
            self.assertEqual((await status_api.get_status(request)).status_code, 404)
            request.query_params = {"job_id": "job-a", "worker_id": "worker-b"}
            self.assertEqual((await status_api.get_status(request)).status_code, 404)
            request.query_params = {"job_id": "job-a", "worker_id": "worker-a"}
            completed = json.loads((await status_api.get_status(request)).body)
            self.assertEqual(completed["test_outcome"], "completed")
            self.assertEqual(completed["report_timestamp"], "cluster-job-a")
            self.assertEqual(completed["logs"][0]["source"], "system")

        self.assertEqual(repository.owner_filters, ["alice"] * 5)

    async def test_status_serializes_real_usb_monitor_fields(self):
        monitor = USBMonitor(device_getter=lambda: {}, use_udev=False)
        request = SimpleNamespace(
            query_params={"logs": "false"},
            state=SimpleNamespace(current_user=_agent_principal("alice")),
        )
        with (
            patch.object(status_api.runtime.get_runtime(), "generate_help_or_continue", return_value=None),
            patch.object(status_api, "get_usb_monitor", return_value=monitor),
            patch("foundation.ports.cluster.get_cluster_service", return_value=service_double(repository=_FakeDurableRepository([]))),
        ):
            response = await status_api.get_status(request)
            self.assertEqual(response.status_code, 200)
            payload = json.loads(response.body)
            self.assertEqual(
                payload["usb_monitor"],
                {
                    "mode": monitor.mode,
                    "running": monitor.is_running,
                    "pyudev_available": HAS_PYUDEV,
                },
            )


class _FakeDurableRepository:
    def __init__(self, jobs):
        self.jobs = jobs
        self.owner_filters = []

    def list_active_jobs_for_owner(self, owner_id):
        self.owner_filters.append(owner_id)
        return [job for job in self.jobs if job.get("owner_id") == owner_id]

    def get_job(self, job_id):
        # 桥接解析时任务仍在运行；随后 Worker 上报完成（流循环随即排空退出）。
        return next(
            ({**job, "status": "completed"}
             for job in self.jobs if job["id"] == job_id),
            None,
        )

    def list_events(self, job_id, after=-1, limit=1000):
        if after < 0:
            return [{"sequence": 0, "message": "worker log line"}]
        return []


class TestLogStreamOwnerResolution(unittest.IsolatedAsyncioTestCase):
    async def test_stream_bridges_to_agent_resource_owner_job(self):
        """logs/stream 对 Agent 主体同样按 resource_owner 账户解析任务。"""
        self.assertEqual(state_machine.CLUSTER_JOB.kind, "cluster_job")
        repository = _FakeDurableRepository([{
            "id": "job-agent", "owner_id": "alice", "status": "running",
        }])
        request = SimpleNamespace(
            query_params={},
            state=SimpleNamespace(current_user=_agent_principal("alice")),
        )
        with (
            patch.object(
                status_api.runtime.get_runtime(), "get_client_id_from_request",
                return_value="agent:token-1",
            ),
            patch("foundation.ports.cluster.get_cluster_service") as cluster,
        ):
            cluster.return_value = service_double(repository=repository)
            response = await status_api.stream_test_logs(request)
            chunks = [chunk async for chunk in response.body_iterator]

        self.assertEqual(repository.owner_filters, ["alice"])
        text = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            for chunk in chunks
        )
        self.assertEqual(text.count("worker log line"), 1)
        self.assertIn("=== Test complete ===", text)


    async def test_stream_never_reads_legacy_state_or_another_owner(self):
        repository = _FakeDurableRepository([{
            "id": "private-job", "owner_id": "bob", "status": "running",
        }])
        request = SimpleNamespace(
            query_params={"job_id": "private-job"},
            state=SimpleNamespace(current_user=_agent_principal("alice")),
        )
        with (
            patch("foundation.ports.cluster.get_cluster_service", return_value=service_double(repository=repository)),
        ):
            response = await status_api.stream_test_logs(request)
            self.assertEqual(response.status_code, 404)
            request.query_params = {}
            response = await status_api.stream_test_logs(request)
            self.assertEqual([part async for part in response.body_iterator], ["=== Test complete ===\n"])

    async def test_stream_sequence_zero_is_not_replayed_before_completion(self):
        repository = _FakeDurableRepository([{
            "id": "job", "owner_id": "alice", "status": "running",
        }])
        running = {"id": "job", "owner_id": "alice", "status": "running"}
        finished = {**running, "status": "completed"}
        request = SimpleNamespace(
            query_params={},
            state=SimpleNamespace(current_user=_agent_principal("alice")),
        )
        with (
            patch("foundation.ports.cluster.get_cluster_service", return_value=service_double(repository=repository)),
            patch.object(repository, "get_job", side_effect=[running, finished]),
            patch.object(status_api.asyncio, "sleep", new_callable=AsyncMock),
        ):
            response = await status_api.stream_test_logs(request)
            chunks = [part async for part in response.body_iterator]
        self.assertEqual(chunks, ["worker log line\n", "=== Test complete ===\n"])


if __name__ == "__main__":
    unittest.main()
