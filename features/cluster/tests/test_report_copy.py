from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster import api as cluster_api
from features.cluster.config import ClusterConfig
from features.cluster.repository import ClusterRepository, utc_now
from features.cluster.service import ClusterService
from foundation.web.error_model import register_api_error_handler
from worker.config import WorkerConfig


REPORT_NAME = "2026.08.07_15.56.09.558_3101"


class ReportCopyApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = ClusterRepository(self.root / "cluster.sqlite3")
        self.local_worker = "ats-worker-controller"
        self.source_worker = "worker-246"
        self.target_worker = "worker-247"
        self.local_tools = self.root / "local-suites" / "android-cts" / "tools"
        self.local_tools.mkdir(parents=True)
        self.source_tools = "/home/wlq/GMS-Suite/android-cts-17_r1/android-cts/tools"
        self.target_tools = "/home/target/GMS-Suite/android-cts-17_r1/android-cts/tools"
        for worker_id, agent_version in (
            (self.local_worker, "controller-0.1.0"),
            (self.source_worker, "1"),
            (self.target_worker, "1"),
        ):
            self.repo.register_worker({
                "worker_id": worker_id,
                "name": worker_id,
                "hostname": worker_id,
                "address": "127.0.0.1",
                "agent_version": agent_version,
                "max_jobs": 1,
                "capabilities": {},
            })
        for worker_id, tools_path in (
            (self.local_worker, str(self.local_tools)),
            (self.source_worker, self.source_tools),
            (self.target_worker, self.target_tools),
        ):
            self.repo.heartbeat(worker_id, {
                "agent_version": "controller-0.1.0" if worker_id == self.local_worker else "1",
                "running_jobs": [],
                "devices": [],
                "suites": [{
                    "suite_type": "CTS",
                    "suite_version": "17_r1",
                    "suite_key": "CTS:17_r1",
                    "tools_path": tools_path,
                    "available": True,
                }],
            })

        self.previous_service = cluster_api.cluster_service
        cluster_api.cluster_service = ClusterService(
            self.repo,
            config=ClusterConfig(
                enabled=True,
                remote_dispatch_enabled=True,
                local_worker_id=self.local_worker,
            ),
        )
        app = FastAPI()
        register_api_error_handler(app)

        @app.middleware("http")
        async def user_identity(request: Request, call_next):
            request.state.current_user = CurrentUser(
                id="owner-id", username="owner", role="user"
            )
            return await call_next(request)

        app.include_router(cluster_api.router)
        self.client = TestClient(app)
        # 报告复制入口按 features/reports 索引校验来源报告归属：默认桩
        # 模拟 repository.get_reports 的 worker 过滤语义（本地与远端来源
        # 套件各一条属于当前账号的报告），专测归属的用例再覆写。
        self.reports_index = MagicMock()

        def fake_get_reports(*_args, worker_id=None, **_kwargs):
            return [
                item for item in [
                    {
                        "owner_id": "owner-id",
                        "worker_id": self.source_worker,
                        "suite_path": self.source_tools,
                        "report_name": REPORT_NAME,
                        "source_timestamp": REPORT_NAME,
                        "timestamp": REPORT_NAME,
                    },
                    {
                        "owner_id": "owner-id",
                        "worker_id": self.local_worker,
                        "suite_path": str(self.local_tools),
                        "report_name": REPORT_NAME,
                        "source_timestamp": REPORT_NAME,
                        "timestamp": REPORT_NAME,
                    },
                ]
                if worker_id in (None, item["worker_id"])
            ]

        self.reports_index.get_reports.side_effect = fake_get_reports
        self.reports_patcher = patch(
            "features.cluster.transfers.api.test_report_db", self.reports_index
        )
        self.reports_patcher.start()
        token_file = self.root / "cluster-tokens.json"
        token_file.write_text(json.dumps({
            "worker_tokens": {
                self.source_worker: "source-token",
                self.target_worker: "target-token",
            }
        }), encoding="utf-8")
        self.token_env = patch.dict(
            "os.environ", {"GMS_WORKER_TOKENS_FILE": str(token_file)}
        )
        self.token_env.start()

    def tearDown(self):
        self.token_env.stop()
        self.reports_patcher.stop()
        self.client.close()
        cluster_api.cluster_service = self.previous_service
        self.temp.cleanup()

    def _create_copy(self, target_worker: str, target_suite_path: str) -> dict:
        response = self.client.post("/api/cluster/suites/report-copies", json={
            "source_worker_id": self.source_worker,
            "source_suite_path": self.source_tools,
            "report_name": REPORT_NAME,
            "target_worker_id": target_worker,
            "target_suite_path": target_suite_path,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _complete_copy_transfer(self, transfer_id: str) -> Path:
        directory = self.repo.db_path.parent / "transfers" / transfer_id
        directory.mkdir(parents=True)
        archive = directory / "report.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(f"{REPORT_NAME}/test_result.xml", "result")
        data = archive.read_bytes()
        self.repo.update_transfer(
            transfer_id,
            status="completed",
            filename=archive.name,
            relative_path=str(archive.relative_to(self.repo.db_path.parent / "transfers")),
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            completed_at=utc_now(),
        )
        return archive

    def test_remote_report_can_be_imported_into_controller_suite(self):
        created = self._create_copy(self.local_worker, str(self.local_tools))
        transfer_id = created["copy_id"]
        self.assertEqual(created["export_status"], "created")
        command = self.repo.get_command(created["export_command_id"])
        self.assertEqual(command["command_type"], "suite_export")
        self.assertEqual(command["payload"]["path"], f"results/{REPORT_NAME}")
        self._complete_copy_transfer(transfer_id)

        def local_config(data_root: Path) -> WorkerConfig:
            return WorkerConfig(
                worker_id=self.local_worker,
                controller_url="https://controller",
                token="unused",
                suite_roots=[self.local_tools.parents[1]],
                data_root=data_root,
            )

        with patch(
            "features.cluster.transfers.api._local_worker_config",
            side_effect=local_config,
        ):
            response = self.client.post(
                f"/api/cluster/suites/report-copies/{transfer_id}/import"
            )

        self.assertEqual(response.status_code, 200, response.text)
        destination = self.local_tools.parent / "results" / REPORT_NAME
        self.assertEqual(response.json()["result"]["destination"], str(destination))
        self.assertEqual(
            (destination / "test_result.xml").read_text(encoding="utf-8"),
            "result",
        )

    def test_controller_report_is_packaged_for_remote_target(self):
        source = self.local_tools.parent / "results" / REPORT_NAME
        source.mkdir(parents=True)
        (source / "test_result.xml").write_text("result", encoding="utf-8")

        def local_config(data_root: Path) -> WorkerConfig:
            return WorkerConfig(
                worker_id=self.local_worker,
                controller_url="https://controller",
                token="unused",
                suite_roots=[self.local_tools.parents[1]],
                data_root=data_root,
            )

        with patch(
            "features.cluster.transfers.api._local_worker_config",
            side_effect=local_config,
        ):
            response = self.client.post("/api/cluster/suites/report-copies", json={
                "source_worker_id": self.local_worker,
                "source_suite_path": str(self.local_tools),
                "report_name": REPORT_NAME,
                "target_worker_id": self.target_worker,
                "target_suite_path": self.target_tools,
            })

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["export_status"], "completed")
        transfer = self.repo.get_transfer(payload["copy_id"])
        archive = self.repo.db_path.parent / "transfers" / transfer["relative_path"]
        self.assertTrue(archive.is_file())
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(
                bundle.read(f"{REPORT_NAME}/test_result.xml"),
                b"result",
            )

    def test_remote_target_is_locked_and_receives_import_command(self):
        created = self._create_copy(self.target_worker, self.target_tools)
        transfer_id = created["copy_id"]
        archive = self._complete_copy_transfer(transfer_id)

        response = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import"
        )

        self.assertEqual(response.status_code, 200, response.text)
        command = self.repo.get_command(response.json()["command_id"])
        self.assertEqual(command["command_type"], "report_import")
        self.assertEqual(command["payload"]["target_suite_path"], self.target_tools)
        denied = self.client.get(
            f"/api/cluster/workers/{self.source_worker}/report-copies/{transfer_id}",
            headers={"Authorization": "Bearer source-token"},
        )
        allowed = self.client.get(
            f"/api/cluster/workers/{self.target_worker}/report-copies/{transfer_id}",
            headers={"Authorization": "Bearer target-token"},
        )
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.content, archive.read_bytes())

    def test_controller_can_copy_between_local_suites_without_overwriting(self):
        cluster_api.cluster_service.config = ClusterConfig(
            enabled=False, remote_dispatch_enabled=False, local_worker_id=self.local_worker,
        )
        source = self.local_tools.parent / "results" / REPORT_NAME
        source.mkdir(parents=True)
        (source / "test_result.xml").write_text("source-result", encoding="utf-8")
        for destination_exists in (False, True):
            with self.subTest(destination_exists=destination_exists):
                target_tools = self.root / "local-suites" / f"gts-r4-{destination_exists}" / "tools"
                target_tools.mkdir(parents=True)
                self.repo.replace_worker_suites(self.local_worker, [
                    {"tools_path": str(self.local_tools), "available": True},
                    {"tools_path": str(target_tools), "available": True},
                ])
                destination = target_tools.parent / "results" / REPORT_NAME
                if destination_exists:
                    destination.mkdir(parents=True)
                    (destination / "test_result.xml").write_text("retained-result", encoding="utf-8")

                def local_config(data_root: Path) -> WorkerConfig:
                    return WorkerConfig(
                        worker_id=self.local_worker, controller_url="https://controller", token="unused",
                        suite_roots=[self.root / "local-suites"], data_root=data_root,
                    )

                with patch("features.cluster.transfers.api._local_worker_config", side_effect=local_config):
                    created = self.client.post("/api/cluster/suites/report-copies", json={
                        "source_worker_id": self.local_worker, "source_suite_path": str(self.local_tools),
                        "report_name": REPORT_NAME, "target_worker_id": self.local_worker,
                        "target_suite_path": str(target_tools),
                    })
                    self.assertEqual(created.status_code, 200, created.text)
                    copy_id = created.json()["copy_id"]
                    imported = self.client.post(f"/api/cluster/suites/report-copies/{copy_id}/import")
                    self.assertEqual(imported.status_code, 409 if destination_exists else 200, imported.text)
                    if not destination_exists:
                        repeated = self.client.post(f"/api/cluster/suites/report-copies/{copy_id}/import")
                        self.assertEqual(repeated.status_code, 200, repeated.text)
                        self.assertTrue(repeated.json()["deduplicated"])

                expected = "retained-result" if destination_exists else "source-result"
                self.assertEqual((destination / "test_result.xml").read_text(encoding="utf-8"), expected)
                self.assertEqual((source / "test_result.xml").read_text(encoding="utf-8"), "source-result")

    def test_remote_worker_can_export_and_import_between_its_own_suites(self):
        target_path = "/home/wlq/GMS-Suite/android-cts-17_r2/android-cts/tools"
        self.repo.replace_worker_suites(self.source_worker, [
            {"tools_path": self.source_tools, "available": True},
            {"tools_path": target_path, "available": True},
        ])
        created = self._create_copy(self.source_worker, target_path)
        export = self.repo.get_command(created["export_command_id"])
        self.assertEqual(export["worker_id"], self.source_worker)
        self.assertEqual(export["command_type"], "suite_export")
        archive = self._complete_copy_transfer(created["copy_id"])

        imported = self.client.post(f"/api/cluster/suites/report-copies/{created['copy_id']}/import")

        self.assertEqual(imported.status_code, 200, imported.text)
        command = self.repo.get_command(imported.json()["command_id"])
        self.assertEqual(command["worker_id"], self.source_worker)
        self.assertEqual(command["command_type"], "report_import")
        self.assertEqual(command["payload"]["target_suite_path"], target_path)
        downloaded = self.client.get(
            f"/api/cluster/workers/{self.source_worker}/report-copies/{created['copy_id']}",
            headers={"Authorization": "Bearer source-token"},
        )
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        self.assertEqual(downloaded.content, archive.read_bytes())

    def test_report_copy_requires_report_ownership(self):
        # 他人账号的来源报告：创建与导入都必须拒绝（目录名可被枚举）。
        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: [{
            "owner_id": "someone-else", "worker_id": self.source_worker,
            "suite_path": self.source_tools,
            "report_name": REPORT_NAME, "source_timestamp": REPORT_NAME,
            "timestamp": REPORT_NAME,
        }]
        created = self.client.post("/api/cluster/suites/report-copies", json={
            "source_worker_id": self.source_worker,
            "source_suite_path": self.source_tools,
            "report_name": REPORT_NAME,
            "target_worker_id": self.target_worker,
            "target_suite_path": self.target_tools,
        })
        self.assertEqual(created.status_code, 404, created.text)

        # 同账号同名报告登记在另一台 Worker：不得借它机索引记录过闸
        # （report_name 是秒级时间戳，可能撞名）。
        def other_worker_index(*_args, worker_id=None, **_kwargs):
            if worker_id == self.source_worker:
                return []
            return [{
                "owner_id": "owner-id", "worker_id": self.local_worker,
                "suite_path": self.source_tools,
                "report_name": REPORT_NAME,
                "source_timestamp": REPORT_NAME, "timestamp": REPORT_NAME,
            }]

        self.reports_index.get_reports.side_effect = other_worker_index
        hijacked = self.client.post("/api/cluster/suites/report-copies", json={
            "source_worker_id": self.source_worker,
            "source_suite_path": self.source_tools,
            "report_name": REPORT_NAME,
            "target_worker_id": self.target_worker,
            "target_suite_path": self.target_tools,
        })
        self.assertEqual(hijacked.status_code, 404, hijacked.text)

        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: [{
            "owner_id": "owner-id", "worker_id": self.source_worker,
            "suite_path": self.source_tools,
            "report_name": REPORT_NAME, "source_timestamp": REPORT_NAME,
            "timestamp": REPORT_NAME,
        }]
        transfer = self._create_copy(self.target_worker, self.target_tools)
        self._complete_copy_transfer(transfer["copy_id"])
        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: []
        imported = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer['copy_id']}/import"
        )
        self.assertEqual(imported.status_code, 404, imported.text)

        # 报告索引被清空后，已完成的导入仍可幂等回显（归属检查之前返回）。
        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: [{
            "owner_id": "owner-id", "worker_id": self.source_worker,
            "suite_path": self.source_tools,
            "report_name": REPORT_NAME, "source_timestamp": REPORT_NAME,
            "timestamp": REPORT_NAME,
        }]
        self.repo.update_transfer(transfer["copy_id"], metadata_json=json.dumps(
            {**self.repo.get_transfer(transfer["copy_id"])["metadata"],
             "import_status": "completed", "import_result": {"ok": True}},
            separators=(",", ":")))
        repoll = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer['copy_id']}/import"
        )
        self.assertEqual(repoll.status_code, 200, repoll.text)
        self.assertEqual(repoll.json()["status"], "completed")

    def test_admin_can_copy_report_missing_from_the_index(self):
        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: []
        admin = CurrentUser(id="admin-id", username="admin", role="admin")
        with patch(
            "features.cluster.transfers.api.require_human_principal",
            return_value=admin,
        ):
            created = self._create_copy(self.target_worker, self.target_tools)
        self.assertEqual(created["export_status"], "created")

    def test_elevated_user_can_copy_report_missing_from_the_index(self):
        self.reports_index.get_reports.side_effect = lambda *_args, **_kwargs: []
        with patch(
            "features.cluster.transfers.api.is_elevated",
            return_value=True,
        ):
            created = self._create_copy(self.target_worker, self.target_tools)
        self.assertEqual(created["export_status"], "created")

    def test_remote_import_dedupes_by_operation_id_and_failed_allows_retry(self):
        created = self._create_copy(self.target_worker, self.target_tools)
        transfer_id = created["copy_id"]
        self._complete_copy_transfer(transfer_id)

        first = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import")
        self.assertEqual(first.status_code, 200, first.text)
        command_id = first.json()["command_id"]
        command = self.repo.get_command(command_id)
        self.assertEqual(command["operation_id"], f"report-import:{transfer_id}")

        # 元数据丢失 target_command_id 的崩溃窗口：create_command 按
        # operation_id 原子去重，仍收敛到同一条命令。
        metadata = self.repo.get_transfer(transfer_id)["metadata"]
        metadata.pop("target_command_id", None)
        self.repo.update_transfer(
            transfer_id, metadata_json=json.dumps(metadata, separators=(",", ":")))
        replayed = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import")
        self.assertEqual(replayed.status_code, 200, replayed.text)
        # create_command 按 operation_id 原子去重：收敛到同一条命令，
        # 不产生第二个 report_import 派发。
        self.assertEqual(replayed.json()["command_id"], command_id)

        # 正常重复请求：幂等透传当前状态，不新建命令。
        repeated = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import")
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["command_id"], command_id)
        self.assertTrue(repeated.json()["deduplicated"])

        # 命令 failed 后允许重试：新 attempt 的 operation_id 绑定旧命令。
        self.repo.ack_command(self.target_worker, command_id,
                              {"status": "failed", "error": "worker offline"})
        retry = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import")
        self.assertEqual(retry.status_code, 200, retry.text)
        retry_command_id = retry.json()["command_id"]
        self.assertNotEqual(retry_command_id, command_id)
        retry_command = self.repo.get_command(retry_command_id)
        self.assertEqual(
            retry_command["operation_id"],
            f"report-import:{transfer_id}:{command_id}",
        )
        followed = self.client.post(
            f"/api/cluster/suites/report-copies/{transfer_id}/import")
        self.assertEqual(followed.status_code, 200, followed.text)
        self.assertEqual(followed.json()["command_id"], retry_command_id)

    def test_report_copy_rejects_same_suite_and_unknown_target_suite(self):
        same_worker = self.client.post("/api/cluster/suites/report-copies", json={
            "source_worker_id": self.source_worker,
            "source_suite_path": self.source_tools,
            "report_name": REPORT_NAME,
            "target_worker_id": self.source_worker,
            "target_suite_path": self.source_tools,
        })
        unknown_suite = self.client.post("/api/cluster/suites/report-copies", json={
            "source_worker_id": self.source_worker,
            "source_suite_path": self.source_tools,
            "report_name": REPORT_NAME,
            "target_worker_id": self.target_worker,
            "target_suite_path": "/unregistered/tools",
        })

        self.assertEqual(same_worker.status_code, 400)
        self.assertEqual(same_worker.json()["code"], "MALFORMED_REQUEST")
        self.assertEqual(unknown_suite.status_code, 409)
