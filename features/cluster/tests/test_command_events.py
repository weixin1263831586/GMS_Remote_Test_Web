"""Worker 命令实时日志通道（command events）单元测试。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.cluster import commands_api
from features.cluster.repository import ClusterRepository
from foundation import task_mirror
from foundation.error_model import ApiError, register_api_error_handler
from foundation.task_registry import TaskRegistry


def _repository(tmp: str) -> ClusterRepository:
    repo = ClusterRepository(Path(tmp) / "cluster.sqlite3")
    with repo.connect() as conn:
        conn.execute("""INSERT INTO cluster_workers
            (id,name,hostname,address,agent_version,status,capabilities_json,
             registered_at,last_heartbeat_at,updated_at)
            VALUES('worker-A','A','h','a','v','online','{}',
                   '2026-01-01','2026-01-01','2026-01-01')""")
        conn.execute("""INSERT INTO cluster_commands
            (id,worker_id,command_type,job_id,attempt_id,dispatch_token,
             payload_json,status,result_json,error,created_at,updated_at,
             delivered_at,acknowledged_at)
            VALUES('cmd-1','worker-A','flash_gsi','','',
                   'tok','{}','running','{}','','2026-01-01','2026-01-01',
                   '','')""")
    return repo


class CommandEventsRepositoryTests(unittest.TestCase):
    def test_append_and_list_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            inserted = repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "fastboot flash system"},
                {"sequence": 1, "message": "OKAY", "level": "info"},
            ])
            self.assertEqual(inserted, 2)
            events = repo.list_command_events("cmd-1", after=-1)
            self.assertEqual([e["message"] for e in events],
                             ["fastboot flash system", "OKAY"])
            self.assertEqual([e["sequence"] for e in events], [0, 1])

    def test_sequence_dedup_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "line"}])
            # Worker 重发同一批（重试）：UNIQUE 约束去重，不重复入库。
            inserted = repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "line"}])
            self.assertEqual(inserted, 0)
            self.assertEqual(len(repo.list_command_events("cmd-1")), 1)

    def test_wrong_worker_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            inserted = repo.append_command_events("worker-B", "cmd-1", [
                {"sequence": 0, "message": "spoof"}])
            self.assertEqual(inserted, 0)
            self.assertEqual(repo.list_command_events("cmd-1"), [])

    def test_after_cursor_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": i, "message": f"line-{i}"} for i in range(5)])
            events = repo.list_command_events("cmd-1", after=2)
            self.assertEqual([e["sequence"] for e in events], [3, 4])

    def test_prune_terminal_command_events(self):
        """终态命令超保留期的事件被清理，进行中命令保留。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            with repo.connect() as conn:
                # cmd-1 已完成且过期（updated_at 早于 cutoff）
                conn.execute(
                    "UPDATE cluster_commands SET status='completed',"
                    "updated_at='2026-01-01T00:00:00Z' WHERE id='cmd-1'")
                # cmd-2 进行中，事件必须保留
                conn.execute("""INSERT INTO cluster_commands
                    (id,worker_id,command_type,job_id,attempt_id,dispatch_token,
                     payload_json,status,result_json,error,created_at,updated_at,
                     delivered_at,acknowledged_at)
                    VALUES('cmd-2','worker-A','flash_gsi','','',
                           'tok','{}','running','{}','','2026-01-01',
                           '2026-01-01','','')""")
            repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "a"}, {"sequence": 1, "message": "b"}])
            repo.append_command_events("worker-A", "cmd-2", [
                {"sequence": 0, "message": "live"}])
            deleted = repo.prune_terminal_command_events(retention_hours=1)
            self.assertEqual(deleted, 2)
            self.assertEqual(repo.list_command_events("cmd-1"), [])
            self.assertEqual(len(repo.list_command_events("cmd-2")), 1)

    def test_prune_skips_old_commands_that_no_longer_have_events(self):
        """An empty oldest batch must not starve later event-bearing rows."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            with repo.connect() as conn:
                conn.execute(
                    "UPDATE cluster_commands SET status='completed',"
                    " updated_at='2020-01-01T00:00:00Z' WHERE id='cmd-1'"
                )
                conn.execute("""INSERT INTO cluster_commands
                    (id,worker_id,command_type,job_id,attempt_id,dispatch_token,
                     payload_json,status,result_json,error,created_at,updated_at,
                     delivered_at,acknowledged_at)
                    VALUES('cmd-2','worker-A','flash_gsi','','','tok','{}',
                           'completed','{}','','2020-01-01','2020-01-02','','')""")
            repo.append_command_events("worker-A", "cmd-2", [
                {"sequence": 0, "message": "later event"},
            ])
            self.assertEqual(repo.prune_terminal_command_events(retention_hours=1, limit=1), 1)
            self.assertEqual(repo.list_command_events("cmd-2"), [])

    def test_delete_worker_cleans_command_events(self):
        """删除 Worker 时同步清理其命令事件，不留孤儿行。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "flash output"},
            ])
            self.assertTrue(repo.delete_worker("worker-A"))
            with repo.connect() as conn:
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM cluster_command_events"
                ).fetchone()[0]
            self.assertEqual(remaining, 0)


class CommandOutboxTests(unittest.TestCase):
    def test_unavailable_registry_replays_delivery_and_late_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            registry = TaskRegistry(Path(tmp) / "tasks.sqlite3")
            with mock.patch.object(task_mirror, "_registry", None):
                command = repo.create_command({
                    "worker_id": "worker-A",
                    "command_type": "flash_gsi",
                    "payload": {"owner_id": "owner-A"},
                    "actor_id": "automation:run-1",
                })
                command_id = command["id"]
                repo.poll_commands("worker-A")
                with repo.connect() as conn:
                    conn.execute(
                        "UPDATE cluster_commands SET delivered_at='2000-01-01' WHERE id=?",
                        (command_id,),
                    )
                repo.poll_commands("worker-A", limit=0, redelivery_seconds=1)
                repo.ack_command("worker-A", command_id, {"status": "completed"})
                repo.ack_command("worker-A", command_id, {"status": "running"})
                self.assertEqual(repo.get_command(command_id)["status"], "completed")
                with repo.connect() as conn:
                    rows = conn.execute(
                        "SELECT status,actor_id FROM task_status_outbox WHERE task_id=? ORDER BY seq",
                        (command_id,),
                    ).fetchall()
                self.assertEqual(
                    [row[0] for row in rows], ["queued", "delivered", "queued", "completed"]
                )
                self.assertEqual({row[1] for row in rows}, {"automation:run-1"})
            with mock.patch.object(task_mirror, "_registry", registry):
                self.assertEqual(repo.flush_task_status_events(), 4)
                self.assertEqual(repo.flush_task_status_events(), 0)
            records = registry.list_tasks(owner_id="owner-A", kind="device_command")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].status, "completed")
            self.assertEqual(records[0].actor_id, "automation:run-1")

    def test_outbox_insert_failure_rolls_back_command_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            with mock.patch.object(task_mirror, "_registry", None):
                command = repo.create_command({
                    "worker_id": "worker-A",
                    "command_type": "flash_gsi",
                    "actor_id": "actor-A",
                    "payload": {"owner_id": "owner-A"},
                })
                with mock.patch(
                    "features.cluster.repository.commands.stage_task_mirror",
                    side_effect=RuntimeError("injected outbox failure"),
                ), self.assertRaisesRegex(RuntimeError, "injected outbox"):
                    repo.ack_command("worker-A", command["id"], {"status": "completed"})
                self.assertEqual(repo.get_command(command["id"])["status"], "queued")
                with repo.connect() as conn:
                    rows = conn.execute(
                        "SELECT status FROM task_status_outbox WHERE task_id=? ORDER BY seq",
                        (command["id"],),
                    ).fetchall()
                self.assertEqual([row[0] for row in rows], ["queued"])


class CommandAccessOwnerTests(unittest.TestCase):
    def test_job_owner_is_authoritative_even_when_payload_spoofs_other_owner(self):
        repository = mock.Mock()
        repository.get_job.return_value = {"owner_id": "owner-A"}
        fake_service = SimpleNamespace(repository=repository)
        command = {"job_id": "job-one", "payload": {"owner_id": "owner-B"}}
        browser = SimpleNamespace(role="user", resource_owner_id="owner-B")
        request = object()

        with mock.patch.object(commands_api, "get_authenticated_user", return_value=browser), \
             mock.patch.object(commands_api, "is_elevated", return_value=False), \
             mock.patch.object(commands_api, "service", return_value=fake_service):
            with self.assertRaises(ApiError) as rejected:
                commands_api._require_command_access(request, command)
            self.assertEqual(rejected.exception.status_code, 404)
            repository.get_job.assert_called_with("job-one")

            browser.resource_owner_id = "owner-A"
            commands_api._require_command_access(request, command)

            # A deleted or inaccessible job cannot delegate access to its
            # stale command payload.
            repository.get_job.return_value = None
            with self.assertRaises(ApiError) as missing:
                commands_api._require_command_access(request, command)
            self.assertEqual(missing.exception.status_code, 404)

    def test_jobless_command_still_uses_payload_owner(self):
        command = {"job_id": "", "payload": {"owner_id": "owner-A"}}
        browser = SimpleNamespace(role="user", resource_owner_id="owner-A")
        with mock.patch.object(commands_api, "get_authenticated_user", return_value=browser), \
             mock.patch.object(commands_api, "is_elevated", return_value=False), \
             mock.patch.object(commands_api, "service") as service_mock:
            commands_api._require_command_access(object(), command)
            service_mock.assert_not_called()


class CommandEventsApiTests(unittest.TestCase):
    def _client(self, repo, patches):
        """构造 TestClient 并注册 patch 清理。

        注意这里必须是普通方法而不是生成器：调用方 ``next(self._client(...))``
        会立刻丢弃生成器引用，GC 触发 GeneratorExit 时 finally 会把刚启动的
        patch 全部 stop 掉，端点请求时 service 已被还原成未配置状态。
        """
        app = FastAPI()
        register_api_error_handler(app)
        app.include_router(commands_api.router, prefix="/api/cluster")
        holder = mock.Mock()
        holder.return_value.repository = repo
        started = [mock.patch.object(commands_api, "service", lambda: holder())]
        started.extend(patches)
        for item in started:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in started])
        return TestClient(app)

    def test_session_header_accepts_current_generation_and_rejects_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = ClusterRepository(Path(tmp) / "cluster.sqlite3")
            repo.register_worker({
                "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
                "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
                "session_id": "session-a", "capabilities": {},
            })
            command = repo.create_command({
                "worker_id": "worker-246", "command_type": "refresh_devices",
                "payload": {},
            })
            repo.register_worker({
                "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
                "address": "172.16.14.246", "agent_version": "1", "max_jobs": 1,
                "session_id": "session-b", "capabilities": {},
            })
            client = self._client(repo, [
                mock.patch.object(commands_api, "_authenticate", return_value=None),
            ])
            current = client.post(
                f"/api/cluster/workers/worker-246/commands/{command['id']}/events",
                headers={
                    "Authorization": "Bearer token",
                    "X-GMS-Worker-Session": "session-b",
                    "X-GMS-Worker-Generation": "2",
                },
                json={"events": [{"sequence": 0, "message": "live"}]},
            )
            self.assertEqual(current.status_code, 200, current.text)
            self.assertEqual(current.json()["inserted"], 1)
            stale = client.post(
                f"/api/cluster/workers/worker-246/commands/{command['id']}/events",
                headers={
                    "Authorization": "Bearer token",
                    "X-GMS-Worker-Session": "session-a",
                    "X-GMS-Worker-Generation": "1",
                },
                json={"events": [{"sequence": 1, "message": "stale"}]},
            )
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(
                [item["message"] for item in repo.list_command_events(command["id"])],
                ["live"],
            )

    def test_worker_events_endpoint_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            patches = [
                mock.patch.object(commands_api, "_authenticate", return_value=None),
                mock.patch.object(commands_api, "_require_worker_session", return_value=None),
            ]
            client = self._client(repo, patches)
            response = client.post(
                "/api/cluster/workers/worker-A/commands/cmd-1/events",
                json={"events": [{"sequence": 0, "message": "hello"}]},
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["success"])
            events = repo.list_command_events("cmd-1")
            self.assertEqual(events[0]["message"], "hello")

    def test_command_events_rejects_wrong_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            patches = [
                mock.patch.object(commands_api, "_authenticate", return_value=None),
                mock.patch.object(commands_api, "_require_worker_session", return_value=None),
            ]
            client = self._client(repo, patches)
            client.post(
                "/api/cluster/workers/worker-OTHER/commands/cmd-1/events",
                json={"events": [{"sequence": 0, "message": "spoof"}]},
            )
            # Repository 层按 worker_id 归属校验，伪造 Worker 不会入库。
            self.assertEqual(repo.list_command_events("cmd-1"), [])

    def test_command_events_repository_level(self):
        """repository 层幂等/归属校验已由上面用例覆盖；这里验证 GET 端点集成。

        GET /commands/{id}/events 需要 _require_command_access（走真实 auth），
        单元层以 e2e 覆盖；此处直接验证响应结构（mock 掉权限）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.append_command_events("worker-A", "cmd-1", [
                {"sequence": 0, "message": "line-0"},
                {"sequence": 1, "message": "line-1"},
            ])
            patches = [
                mock.patch.object(commands_api, "_require_command_access", return_value=None),
            ]
            client = self._client(repo, patches)
            response = client.get("/api/cluster/commands/cmd-1/events?after=0")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data["success"])
            self.assertEqual([e["sequence"] for e in data["events"]], [1])
            self.assertEqual(data["command"], {"id": "cmd-1", "status": "running"})

    def test_create_command_rejects_incomplete_identity_and_unattached_job_inheritance(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.heartbeat("worker-A", {
                "agent_version": "1",
                "running_jobs": [],
                "devices": [{"serial": "DEV-1", "state": "available"}],
                "suites": [],
            })
            job = repo.create_job_with_leases({
                "worker_id": "worker-A",
                "owner_id": "owner-A",
                "actor_id": "actor-job",
                "devices": ["worker-A:DEV-1"],
            })
            # Non-host command without owner+actor must be refused before DB insert.
            with self.assertRaises(ApiError):
                repo.create_command({
                    "worker_id": "worker-A",
                    "command_type": "flash_gsi",
                    "payload": {"owner_id": "owner-A"},
                })
            # Targeting a job without attach_to_job must not implicitly borrow job['actor_id'].
            with self.assertRaises(ApiError):
                repo.create_command({
                    "worker_id": "worker-A",
                    "command_type": "stop_test",
                    "job_id": job["id"],
                    "payload": {},
                })
            with repo.connect() as conn:
                rows = conn.execute(
                    "SELECT COUNT(*) FROM cluster_commands WHERE id != 'cmd-1' "
                    "AND command_type IN ('flash_gsi', 'stop_test')"
                ).fetchone()
            self.assertEqual(rows[0], 0)
            # Explicit host command remains allowed without account identity.
            host_cmd = repo.create_command({
                "worker_id": "worker-A",
                "command_type": "refresh_suites",
                "payload": {},
            })
            self.assertEqual(host_cmd["status"], "queued")
