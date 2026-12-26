"""Cluster start_cluster_test execution-unification tests.

The workflow must derive argv from the shared ExecutionSpec builder instead
of assembling its own command string; a second assembler would drift from
features/cluster/jobs/execution_spec.py and let the automation path bypass spec
validation.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from features.cluster.jobs.cluster_test_execution import start_cluster_test
from features.cluster.repository import ClusterRepository
from tests.support.cluster_doubles import service_double


def _repository(tmp: Path, tools_path: str = "/srv/GMS-Suite/android-cts/tools") -> ClusterRepository:
    repository = ClusterRepository(tmp / "cluster.sqlite3")
    repository.register_worker({
        "worker_id": "worker-1", "agent_version": "1", "max_jobs": 2,
        "name": "remote", "hostname": "host", "address": "10.0.0.1",
        "capabilities": {},
    })
    repository.heartbeat("worker-1", {
        "running_jobs": [],
        "devices": [{"serial": "ABC", "state": "available"}, {
            "serial": "DEF", "state": "available"}],
        "suites": [{
            "suite_type": "CTS", "suite_version": "17_r1", "suite_key": "CTS:17_r1",
            "tools_path": tools_path, "available": True,
        }],
    })
    return repository


def _request(**overrides):
    request = SimpleNamespace(
        worker_id="worker-1",
        test_suite="/srv/GMS-Suite/android-cts/tools",
        test_type="cts",
        test_module="CtsSecurityTestCases",
        test_case="",
        retry_dir="",
        devices=["worker-1:ABC", "worker-1:DEF"],
        local_server="",
        automation_run_id="",
        idempotency_key="",
        device_reservation_id="",
        build_id="",
        build_artifact_id="",
        gerrit_change_id="",
        gerrit_patchset="",
        redmine_issue_id="",
    )
    for key, value in overrides.items():
        setattr(request, key, value)
    return request


class StartClusterTestArgvUnificationTests(unittest.TestCase):
    def test_legacy_job_without_receipt_still_checks_all_business_parameters(self):
        for field, changed in {
            "build_id": "build-new", "build_artifact_id": "artifact-new",
            "gerrit_change_id": "change-new", "gerrit_patchset": "2",
            "redmine_issue_id": "123", "test_type": "gts",
        }.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                repository = _repository(Path(directory))
                with patch("features.cluster.jobs.cluster_test_execution.get_cluster_service") as get_service:
                    get_service.return_value = service_double(repository=repository)
                    first = start_cluster_test(_request(automation_run_id="op-legacy"), "alice", actor_id="alice")
                    self.assertEqual(first.status_code, 200, first.body)
                    with repository.connect() as conn:
                        conn.execute("DELETE FROM cluster_job_requests")
                    same = start_cluster_test(_request(automation_run_id="op-legacy"), "alice", actor_id="alice")
                    self.assertEqual(same.status_code, 200, same.body)
                    changed_response = start_cluster_test(
                        _request(automation_run_id="op-legacy", **{field: changed}), "alice", actor_id="alice",
                    )
                self.assertEqual(changed_response.status_code, 409, changed_response.body)
                self.assertEqual(json.loads(changed_response.body)["code"], "STATE_CONFLICT")
                self.assertEqual(len(repository.list_jobs(owner_id="alice")), 1)

    def test_busy_submission_preserves_error_code_and_retry_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch("features.cluster.jobs.cluster_test_execution.get_cluster_service") as get_service:
                get_service.return_value = service_double(repository=repository)
                with repository.job_request_guard("alice", "op-busy"):
                    result = start_cluster_test(_request(automation_run_id="op-busy"), "alice")
            self.assertEqual(result.status_code, 409, result.body)
            payload = json.loads(result.body)
            self.assertEqual(payload["code"], "STATE_CONFLICT")
            self.assertIn("Retry", payload["next_actions"][0]["action"])

    def test_argv_is_built_from_shared_execution_spec_builder(self):

        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with (
                patch("features.cluster.jobs.cluster_test_execution.get_cluster_service")
                as get_service,
            ):
                get_service.return_value = service_double(
                    repository=repository
                )
                result = start_cluster_test(_request(), "alice", actor_id="agent:creator")

            self.assertEqual(result.status_code, 200, result.body)
            content = json.loads(result.body)
            self.assertTrue(content["success"], content)
            job_id = content["data"]["cluster_job_id"]
            self.assertEqual(repository.get_job(job_id)["actor_id"], "agent:creator")
            commands = repository.poll_commands("worker-1", limit=10)
            start = next(command for command in commands if command.get("job_id") == job_id)
            self.assertEqual(repository.get_command(start["id"])["actor_id"], "agent:creator")
            payload = next(
                command["payload"]
                for command in commands
                if command.get("job_id") == job_id
            )

            # Sharding comes from the shared builder, not hand-rolled assembly.
            self.assertIn("--shard-count 2 -s ABC -s DEF", payload["argv"])
            self.assertEqual(
                payload["execution_spec"]["module"], "CtsSecurityTestCases"
            )
            # argv equals what the shared builder derives from the stored spec.
            from foundation.task_runtime.execution_spec import build_argv_from_spec

            self.assertEqual(
                payload["argv"], build_argv_from_spec(payload["execution_spec"])
            )

    def test_invalid_spec_returns_error_without_creating_job(self):

        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(
                    repository=repository
                )
                result = start_cluster_test(
                    _request(test_case="Case#test", test_module=""), "alice"
                )

        self.assertEqual(result.status_code, 400)
        self.assertIn(
            "test_case requires module", json.loads(result.body)["error"]
        )

    @staticmethod
    def _suite_with_testcases(directory: str) -> tuple[Path, str]:
        tools = Path(directory) / "android-cts" / "tools"
        testcases = tools.parent / "testcases"
        testcases.mkdir(parents=True, exist_ok=True)
        (testcases / "CtsHardwareTestCases.apk").write_bytes(b"apk")
        (testcases / "CtsCameraTestCases.apk").write_bytes(b"apk")
        return tools, str(tools)

    def test_instrumentation_package_module_is_rejected_with_suggestion(self):
        # android.hardware.cts 是 apk 内的 java 包名，不是 tradefed 模块名；
        # 必须在建任务前被拒绝并给出可用的模块建议。
        with tempfile.TemporaryDirectory() as directory:
            _tools, tools_path = self._suite_with_testcases(directory)
            repository = _repository(Path(directory), tools_path=tools_path)
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(
                    repository=repository
                )
                from foundation.ports.cluster import get_local_worker_id

                local_id = get_local_worker_id()
                repository.register_worker({
                    "worker_id": local_id, "agent_version": "1", "max_jobs": 2,
                    "name": "local", "hostname": "local", "address": "127.0.0.1",
                    "capabilities": {},
                })
                repository.heartbeat(local_id, {
                    "running_jobs": [], "devices": [],
                    "suites": [{
                        "suite_type": "CTS", "suite_version": "17_r1",
                        "suite_key": "CTS:17_r1", "tools_path": tools_path,
                        "available": True,
                    }],
                })
                result = start_cluster_test(
                    _request(test_suite=tools_path, test_module="android.hardware.cts",
                             worker_id=local_id),
                    "alice",
                )

        self.assertEqual(result.status_code, 400, result.body)
        error = json.loads(result.body)["error"]
        self.assertIn("instrumentation", error)
        self.assertIn("CtsHardwareTestCases", error)
        # 未创建任何任务
        self.assertEqual(repository.list_jobs(), [])

    def test_unknown_module_is_rejected_when_testcases_dir_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            _tools, tools_path = self._suite_with_testcases(directory)
            repository = _repository(Path(directory), tools_path=tools_path)
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(
                    repository=repository
                )
                from foundation.ports.cluster import get_local_worker_id

                local_id = get_local_worker_id()
                repository.register_worker({
                    "worker_id": local_id, "agent_version": "1", "max_jobs": 2,
                    "name": "local", "hostname": "local", "address": "127.0.0.1",
                    "capabilities": {},
                })
                repository.heartbeat(local_id, {
                    "running_jobs": [], "devices": [],
                    "suites": [{
                        "suite_type": "CTS", "suite_version": "17_r1",
                        "suite_key": "CTS:17_r1", "tools_path": tools_path,
                        "available": True,
                    }],
                })
                result = start_cluster_test(
                    _request(test_suite=tools_path, test_module="NoSuchModuleAnywhere",
                             worker_id=local_id),
                    "alice",
                )

        self.assertEqual(result.status_code, 400, result.body)
        self.assertIn("testcases", json.loads(result.body)["error"])

    def test_valid_module_passes_when_testcases_dir_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            _tools, tools_path = self._suite_with_testcases(directory)
            repository = _repository(Path(directory), tools_path=tools_path)
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(
                    repository=repository
                )
                from foundation.ports.cluster import get_local_worker_id

                local_id = get_local_worker_id()
                repository.register_worker({
                    "worker_id": local_id, "agent_version": "1", "max_jobs": 2,
                    "name": "local", "hostname": "local", "address": "127.0.0.1",
                    "capabilities": {},
                })
                repository.heartbeat(local_id, {
                    "running_jobs": [], "devices": [
                        {"serial": "ABC", "state": "available"},
                        {"serial": "DEF", "state": "available"},
                    ],
                    "suites": [{
                        "suite_type": "CTS", "suite_version": "17_r1",
                        "suite_key": "CTS:17_r1", "tools_path": tools_path,
                        "available": True,
                    }],
                })
                result = start_cluster_test(
                    _request(test_suite=tools_path, test_module="CtsCameraTestCases",
                             worker_id=local_id,
                             devices=[f"{local_id}:ABC", f"{local_id}:DEF"]),
                    "alice",
                    actor_id="alice",
                )

        self.assertEqual(result.status_code, 200, result.body)
        self.assertTrue(json.loads(result.body)["success"])


class StartClusterTestOperationIdempotencyTests(unittest.TestCase):
    def test_same_agent_operation_id_returns_existing_job(self):
        """agent-op: 前缀的 automation_run_id 提供跨重启幂等。

        任务已持久化而成功响应未到达时（Controller 中断/客户端重试），
        同一 operation_id 的再次提交必须返回既有任务（deduplicated），
        而不是创建第二个 job 抢占同样的设备。
        """
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                first = start_cluster_test(
                    _request(automation_run_id="agent-op:op-123"), "alice", actor_id="alice",
                )
                retry = start_cluster_test(
                    _request(automation_run_id="agent-op:op-123"), "alice", actor_id="alice",
                )

            self.assertEqual(first.status_code, 200, first.body)
            self.assertEqual(retry.status_code, 200, retry.body)
            first_body = json.loads(first.body)["data"]
            retry_body = json.loads(retry.body)["data"]
            self.assertEqual(
                first_body["cluster_job_id"], retry_body["cluster_job_id"]
            )
            self.assertTrue(retry_body.get("deduplicated"))
            job_ids = [item["id"] for item in repository.list_jobs(owner_id="alice")]
            self.assertEqual(job_ids, [first_body["cluster_job_id"]])
            # 回执与任务同事务落库：后续同 ID 提交走原子回执去重，不再
            # 依赖 request_json 扫描。
            with repository.connect() as conn:
                receipt = conn.execute(
                    "SELECT request_hash FROM cluster_job_requests"
                    " WHERE owner_id='alice' AND request_key='agent-op:op-123'"
                ).fetchone()
            self.assertIsNotNone(receipt)

    def test_test_start_contract_rejects_conflicting_run_and_key(self):
        from pydantic import ValidationError

        from foundation.config.runtime_contracts import TestStartRequest

        legacy = TestStartRequest(automation_run_id="agent-op:old")
        self.assertEqual(legacy.automation_run_id, "")
        self.assertEqual(legacy.idempotency_key, "agent-op:old")
        ats = TestStartRequest(automation_run_id="ats-real")
        self.assertEqual(ats.automation_run_id, "ats-real")
        self.assertEqual(ats.idempotency_key, "ats-real")
        for key in ("agent-op:wrong", "another-key"):
            with self.assertRaises(ValidationError):
                TestStartRequest(automation_run_id="ats-real", idempotency_key=key)

    def test_explicit_agent_key_reuses_legacy_receipt_without_ats_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch("features.cluster.jobs.cluster_test_execution.get_cluster_service") as get_service:
                get_service.return_value = service_double(repository=repository)
                first = start_cluster_test(
                    _request(automation_run_id="agent-op:op-migration"), "alice", actor_id="alice",
                )
                self.assertEqual(first.status_code, 200, first.body)
                job_id = json.loads(first.body)["data"]["cluster_job_id"]
                # Emulate a database produced by the old binary, including the
                # original receipt. A new binary must not create a second job.
                with repository.connect() as conn:
                    row = conn.execute("SELECT request_json FROM cluster_jobs WHERE id=?", (job_id,)).fetchone()
                    old = json.loads(row["request_json"])
                    old.pop("idempotency_key", None)
                    old["automation_run_id"] = "agent-op:op-migration"
                    conn.execute("UPDATE cluster_jobs SET request_json=?, source_type='automation' WHERE id=?",
                                 (json.dumps(old), job_id))
                retry = start_cluster_test(
                    _request(idempotency_key="agent-op:op-migration"), "alice", actor_id="alice",
                )
                self.assertEqual(retry.status_code, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["data"]["cluster_job_id"], job_id)
                request = repository.get_job(job_id)["request"]
                self.assertEqual(request["automation_run_id"], "")
                self.assertEqual(request["idempotency_key"], "agent-op:op-migration")
                self.assertIsNone(repository.get_job_by_automation_run("agent-op:op-migration"))
                self.assertEqual(len(repository.list_jobs(owner_id="alice")), 1)
                with repository.connect() as conn:
                    conn.execute("DELETE FROM cluster_job_requests WHERE job_id=?", (job_id,))
                recovered = start_cluster_test(
                    _request(idempotency_key="agent-op:op-migration"), "alice", actor_id="alice",
                )
                self.assertEqual(recovered.status_code, 200, recovered.body)
                self.assertEqual(json.loads(recovered.body)["data"]["cluster_job_id"], job_id)

    def test_same_operation_id_with_different_params_conflicts(self):
        """同 ID 换参数必须显式 409，不得静默复用原任务。"""
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                first = start_cluster_test(
                    _request(automation_run_id="agent-op:op-xyz"), "alice", actor_id="alice",
                )
                second = start_cluster_test(
                    _request(
                        automation_run_id="agent-op:op-xyz",
                        test_module="CtsCameraTestCases",
                    ),
                    "alice",
                    actor_id="alice",
                )

            self.assertEqual(first.status_code, 200, first.body)
            self.assertEqual(second.status_code, 409, second.body)
            self.assertEqual(json.loads(second.body)["code"], "STATE_CONFLICT")
            job_count = len(repository.list_jobs(owner_id="alice"))
            self.assertEqual(job_count, 1)

    def test_concurrent_same_operation_id_creates_exactly_one_job(self):
        """并发同 ID 提交只创建一个 Job（跨进程 guard 串行化创建段）。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                barrier = threading.Barrier(4, timeout=30)

                def submit(_index):
                    barrier.wait()
                    return start_cluster_test(
                        _request(automation_run_id="agent-op:op-race"), "alice", actor_id="alice",
                    )

                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(submit, range(4)))

            statuses = [item.status_code for item in results]
            # 恰好一个成功创建；其余要么幂等复用（200+deduplicated），
            # 要么被创建段 guard 顶回 409 busy——绝不出现第二个 Job。
            self.assertEqual(statuses.count(200) + statuses.count(409), 4, statuses)
            job_ids = [item["id"] for item in repository.list_jobs(owner_id="alice")]
            self.assertEqual(len(job_ids), 1, statuses)
            replays = [
                json.loads(item.body)["data"]
                for item in results if item.status_code == 200
            ]
            self.assertEqual(
                sum(1 for r in replays if not r.get("deduplicated")),
                1,
                replays,
            )

    def test_other_owner_operation_id_is_not_replayed(self):
        """operation_id 属于首个 owner：他人同 ID 提交不接管既有任务。"""
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                first = start_cluster_test(
                    _request(automation_run_id="agent-op:op-shared"), "alice", actor_id="alice",
                )
                second = start_cluster_test(
                    _request(automation_run_id="agent-op:op-shared"), "bob", actor_id="bob",
                )

            self.assertEqual(first.status_code, 200, first.body)
            self.assertEqual(second.status_code, 409, second.body)


class StartClusterTestTransportPolicyTests(unittest.TestCase):
    def test_adb_proxy_device_rejects_physical_usb_module(self):
        """The /api/test/start workflow path must enforce the same
        transport compatibility policy as /api/cluster/jobs — a test that
        requires a physical USB channel cannot run on an ADB Proxy device."""
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            # Mark ABC as an ADB Proxy device via a heartbeat refresh that
            # preserves the suite inventory.
            repository.heartbeat("worker-1", {
                "running_jobs": [],
                "devices": [
                    {"serial": "ABC", "state": "available",
                     "transport": "adb_proxy"},
                    {"serial": "DEF", "state": "available"},
                ],
                "suites": [{
                    "suite_type": "CTS", "suite_version": "17_r1",
                    "suite_key": "CTS:17_r1",
                    "tools_path": "/srv/GMS-Suite/android-cts/tools",
                    "available": True,
                }],
            })
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                result = start_cluster_test(
                    _request(test_module="CtsUsbTests", test_case=""), "alice"
                )

        self.assertEqual(result.status_code, 409, result.body)
        self.assertIn("USB/Fastboot", json.loads(result.body)["error"])


class StartClusterTestDispatchCompensationTests(unittest.TestCase):
    def test_command_failure_fails_job_and_releases_claims(self):
        """When the dispatch-command write fails after the job was
        persisted, the job must be transitioned to failed and its claims
        released — instead of leaving an `assigned` job with no commands."""
        from foundation.proc.command_result import CommandResult  # noqa: F401

        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                def failing_create_command(data, **kwargs):
                    raise RuntimeError("disk full")

                repository.create_command = failing_create_command
                result = start_cluster_test(_request(), "alice", actor_id="alice")

            self.assertEqual(result.status_code, 503, result.body)
            body = json.loads(result.body)
            self.assertIn("失败", body["error"])

            # The error envelope doesn't carry the job id; look up the job
            # via repository state instead.
            jobs = repository.list_jobs(owner_id="alice")
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job["status"], "failed")
            # Claims were released: devices are no longer claimed by the job.
            active_claims = [
                claim for claim in repository.claims.list_active()
                if claim.get("source_id") == f"job:{job['id']}"
            ]
            self.assertEqual(active_claims, [])


class StartClusterTestDispatchRecoveryTests(unittest.TestCase):
    def test_retry_replays_missing_start_command_after_crash(self):
        """崩溃窗口：Job+回执已提交而派发命令未写，重试必须补派发。

        模拟 create_job_with_leases 之后、dispatch_job_start_command
        之前进程退出：直接用 repository 构造该状态（删掉 start 命令），
        再以同一 automation_run_id 重试，验证 replay_job_command 被触发
        且命令恢复。
        """
        with tempfile.TemporaryDirectory() as directory:
            repository = _repository(Path(directory))
            with patch(
                "features.cluster.jobs.cluster_test_execution.get_cluster_service"
            ) as get_service:
                get_service.return_value = service_double(repository=repository)
                first = start_cluster_test(
                    _request(automation_run_id="agent-op:op-crash"), "alice", actor_id="alice",
                )
                self.assertEqual(first.status_code, 200, first.body)
                job_id = json.loads(first.body)["data"]["cluster_job_id"]

                # 抹掉 start_test 命令，制造"Job 已提交、派发缺失"状态。
                with repository.connect() as conn:
                    conn.execute(
                        "DELETE FROM cluster_commands WHERE job_id=? AND command_type='start_test'",
                        (job_id,),
                    )
                    conn.commit()

                retry = start_cluster_test(
                    _request(automation_run_id="agent-op:op-crash"), "alice", actor_id="alice",
                )

            self.assertEqual(retry.status_code, 200, retry.body)
            body = json.loads(retry.body)["data"]
            self.assertEqual(body["cluster_job_id"], job_id)
            self.assertTrue(body.get("deduplicated"))
            # 派发命令已恢复
            with repository.connect() as conn:
                cmd = conn.execute(
                    "SELECT id FROM cluster_commands WHERE job_id=? AND command_type='start_test'",
                    (job_id,),
                ).fetchone()
            self.assertIsNotNone(cmd)


if __name__ == "__main__":
    unittest.main()
