import asyncio
import hashlib
import json
import os
import shutil
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from features.auth import CurrentUser
from features.cluster import ClusterService, index_cluster_report
from features.reports import files_api
from features.reports.downloads import (
    create_remote_report_bundle,
    merge_remote_report_exports,
    remove_report_bundle,
)
from features.reports.files_api import (
    _decorate_report_for_client,
    _is_registered_report_file_path,
    download_report,
    list_reports,
)
from foundation.config_paths import make_runtime_scratch_dir, runtime_tmp_root
from foundation.error_model import ApiError


CURRENT_USER = CurrentUser(
    id="NqWo58sh1jr5c6ZiyxxPtQ",
    username="hcq",
    role="user",
)


class ReportFilesApiTests(unittest.TestCase):
    def test_missing_report_directory_is_not_exposed_in_response(self):
        missing = "/srv/customer-secret/results/report-1"
        report = {
            "report_id": "report-1",
            "timestamp": "report-1",
            "result_dir": missing,
            "owner_id": CURRENT_USER.id,
        }
        fake_db = SimpleNamespace(get_report=lambda *args, **kwargs: report)
        request = SimpleNamespace(
            state=SimpleNamespace(current_user=CURRENT_USER)
        )

        with self.assertLogs(files_api.logger, level="ERROR") as captured, patch(
            "features.reports.files_api.test_report_db", fake_db
        ), patch(
            "features.reports.files_api.can_access_report", return_value=True
        ), patch.object(files_api.dependencies, "file_utils", object()):
            response = asyncio.run(download_report(
                request,
                report_id="report-1",
                report_timestamp=None,
                download=False,
                file=None,
                path=None,
            ))

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(missing, response.body.decode("utf-8"))
        self.assertNotIn(missing, "\n".join(captured.output))

    def test_report_file_preview_reads_registered_local_file_without_ssh(self):
        with TemporaryDirectory() as tmp:
            result_dir = Path(tmp) / "android-cts" / "results" / "2026.07.20_12.00.00"
            result_dir.mkdir(parents=True)
            report_file = result_dir / "test_result.html"
            report_file.write_text("<html>本机报告</html>", encoding="utf-8")
            report = {
                "timestamp": result_dir.name,
                "result_dir": str(result_dir),
                "owner_id": CURRENT_USER.id,
            }
            fake_db = type(
                "FakeDb",
                (),
                {
                    "get_reports": lambda self, limit=500, owner_id=None, include_all=False: [report],
                },
            )()
            request = SimpleNamespace(state=SimpleNamespace(current_user=CURRENT_USER))

            with patch("features.reports.files_api.test_report_db", fake_db), patch(
                "features.reports.files_api.get_accessible_report_by_timestamp",
                return_value=report,
            ), patch(
                "features.reports.files_api.can_access_report",
                return_value=True,
            ), patch.object(files_api.dependencies, "file_utils", object()):
                response = asyncio.run(download_report(
                    request,
                    report_id=None,
                    report_timestamp=result_dir.name,
                    download=False,
                    file=report_file.name,
                    path=None,
                ))

            payload = json.loads(response.body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(payload["content"], "<html>本机报告</html>")
            self.assertEqual(payload["content_type"], "text/html")

    def test_cluster_report_download_uses_tradefed_report_name(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            suite_root = root / "android-gts"
            run_folder = "2026.07.31_18.04.00.815_7887"
            result_dir = suite_root / "results" / run_folder
            logs_dir = suite_root / "logs" / run_folder
            (suite_root / "tools").mkdir(parents=True)
            result_dir.mkdir(parents=True)
            logs_dir.mkdir(parents=True)
            (result_dir / "test_result.xml").write_text(
                "<Result />", encoding="utf-8"
            )
            (logs_dir / "host_log.txt").write_text("log", encoding="utf-8")
            report = {
                "report_id": "cluster:job-1:attempt-1",
                "timestamp": "cluster-job-1",
                "report_name": run_folder,
                "source_timestamp": run_folder,
                "result_dir": str(result_dir),
                "suite_path": str(suite_root / "tools"),
                "worker_id": "ats-worker-controller",
                "owner_id": CURRENT_USER.id,
            }
            fake_db = SimpleNamespace(
                get_report=lambda *args, **kwargs: report,
            )
            request = SimpleNamespace(
                state=SimpleNamespace(current_user=CURRENT_USER)
            )

            with patch("features.reports.files_api.test_report_db", fake_db), patch(
                "features.reports.files_api.can_access_report",
                return_value=True,
            ):
                response = asyncio.run(download_report(
                    request,
                    report_id=report["report_id"],
                    report_timestamp=None,
                    download=True,
                    file=None,
                    path=None,
                ))

        expected = "2026.07.31_18.04.00.815_7887.zip"
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'filename="{expected}"', response.headers["content-disposition"])
        bundle_path = Path(response.path)
        try:
            with zipfile.ZipFile(bundle_path) as bundle:
                self.assertEqual(
                    set(bundle.namelist()),
                    {
                        f"results/{run_folder}/test_result.xml",
                        f"logs/{run_folder}/host_log.txt",
                    },
                )
        finally:
            remove_report_bundle(bundle_path)

    def test_remote_report_exports_are_merged_under_results_and_logs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_export = root / "results.zip"
            logs_export = root / "logs.zip"
            run_folder = "2026.07.31_18.04.00.815_7887"
            with zipfile.ZipFile(results_export, "w") as archive:
                archive.writestr(f"{run_folder}/test_result.xml", "result")
                archive.writestr("../escape.txt", "ignored")
            with zipfile.ZipFile(logs_export, "w") as archive:
                archive.writestr(f"{run_folder}/inv_1/host_log.txt", "log")

            bundle = merge_remote_report_exports({
                "results": results_export,
                "logs": logs_export,
            })

        self.assertIsNotNone(bundle)
        try:
            with zipfile.ZipFile(bundle.path) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        f"results/{run_folder}/test_result.xml",
                        f"logs/{run_folder}/inv_1/host_log.txt",
                    },
                )
        finally:
            remove_report_bundle(bundle.path)

    def test_remote_report_download_uses_existing_worker_export_channel(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            transfer_root = root / "transfers"
            transfer_root.mkdir()
            run_folder = "2026.07.31_18.04.00.815_7887"
            for kind, filename in (("results", "test_result.xml"), ("logs", "host_log.txt")):
                with zipfile.ZipFile(transfer_root / f"{kind}.zip", "w") as archive:
                    archive.writestr(f"{run_folder}/{filename}", kind)

            class FakeRepository:
                db_path = root / "cluster.sqlite3"

                @staticmethod
                def get_worker(_worker_id):
                    return {"status": "online"}

                @staticmethod
                def create_transfer(_worker_id, owner_id="", metadata=None):
                    kind = str((metadata or {}).get("path") or "").split("/", 1)[0]
                    return {"id": f"transfer-{kind}"}

                @staticmethod
                def create_command(data):
                    kind = str(data["payload"]["path"]).split("/", 1)[0]
                    return {"id": f"command-{kind}"}

                @staticmethod
                def get_transfer(transfer_id):
                    kind = transfer_id.removeprefix("transfer-")
                    return {
                        "status": "completed",
                        "relative_path": f"{kind}.zip",
                    }

                @staticmethod
                def get_command(_command_id):
                    return {"status": "completed"}

                @staticmethod
                def update_transfer(*_args, **_kwargs):
                    return None

            cluster = ClusterService(FakeRepository())
            report = {
                "report_id": "cluster:job-1:attempt-1",
                "timestamp": "cluster-job-1",
                "report_name": run_folder,
                "source_timestamp": run_folder,
                "suite_path": str(root / "android-gts" / "tools"),
                "worker_id": "worker-remote",
            }
            with patch(
                "features.cluster.get_cluster_service",
                return_value=cluster,
            ):
                bundle = asyncio.run(create_remote_report_bundle(
                    report,
                    owner_id=CURRENT_USER.id,
                    actor_id=CURRENT_USER.actor_id,
                    timeout_seconds=1,
                ))

        self.assertIsNotNone(bundle)
        try:
            with zipfile.ZipFile(bundle.path) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        f"results/{run_folder}/test_result.xml",
                        f"logs/{run_folder}/host_log.txt",
                    },
                )
        finally:
            remove_report_bundle(bundle.path)

    def test_registered_report_file_path_allows_result_and_logs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            result_dir = root / "android-cts" / "results" / "2026.06.30_10.00.00"
            result_dir.mkdir(parents=True)
            report_file = result_dir / "test_result.xml"
            report_file.write_text("<Result />", encoding="utf-8")
            log_dir = root / "android-cts" / "logs" / result_dir.name
            log_dir.mkdir(parents=True)
            log_file = log_dir / "host_log.txt"
            log_file.write_text("ok", encoding="utf-8")

            fake_db = type(
                "FakeDb",
                (),
                {
                    "get_reports": lambda self, limit=500, owner_id=None, include_all=False: [
                        {
                            "timestamp": result_dir.name,
                            "result_dir": str(result_dir),
                            "owner_id": CURRENT_USER.id,
                        }
                    ]
                },
            )()

            request = SimpleNamespace(
                state=SimpleNamespace(current_user=CURRENT_USER)
            )
            with patch("features.reports.files_api.test_report_db", fake_db):
                self.assertTrue(_is_registered_report_file_path(str(report_file), request))
                self.assertTrue(_is_registered_report_file_path(str(log_file), request))
                self.assertFalse(_is_registered_report_file_path(str(root / "other.txt"), request))

    def test_list_reports_user_only_matches_platform_id_and_returns_display_client(self):
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host="172.16.14.66"))

        fake_db = type(
            "FakeDb",
            (),
            {
                "get_reports": lambda self, limit=50, owner_id=None, include_all=False, **_filters: [
                    {"timestamp": "1", "owner_id": "NqWo58sh1jr5c6ZiyxxPtQ"},
                    {"timestamp": "2", "owner_id": "other-user"},
                ][:limit] if owner_id is None else [
                    item for item in [
                        {"timestamp": "1", "owner_id": "NqWo58sh1jr5c6ZiyxxPtQ"},
                        {"timestamp": "2", "owner_id": "other-user"},
                    ] if item["owner_id"] == owner_id
                ][:limit]
            },
        )()

        with patch("features.reports.files_api.test_report_db", fake_db), patch(
            "features.reports.access.get_authenticated_user",
            return_value=CURRENT_USER,
        ), patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=CURRENT_USER,
        ):
            response = asyncio.run(list_reports(request, user_only=True))

        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(len(payload["reports"]), 1)
        self.assertEqual(payload["reports"][0]["display_client_id"], "hcq")
        self.assertNotIn("owner_id", payload["reports"][0])

    def test_report_id_notification_lookup_stays_owner_scoped(self):
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
        calls = []
        records = {
            "report-a": {"report_id": "report-a", "timestamp": "t-a",
                         "owner_id": CURRENT_USER.resource_owner_id},
            "report-b": {"report_id": "report-b", "timestamp": "t-b",
                         "owner_id": "another-account"},
        }

        class FakeDb:
            def get_report(self, report_id, *, owner_id=None, include_all=False):
                calls.append((report_id, owner_id, include_all))
                record = records.get(report_id)
                return record if record and (include_all or record["owner_id"] == owner_id) else None

        with patch("features.reports.files_api.test_report_db", FakeDb()), patch(
            "features.reports.access.get_authenticated_user", return_value=CURRENT_USER
        ), patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=CURRENT_USER,
        ):
            own = asyncio.run(list_reports(request, report_id="report-a"))
            other = asyncio.run(list_reports(request, report_id="report-b"))

        own_data = json.loads(own.body.decode("utf-8"))
        other_data = json.loads(other.body.decode("utf-8"))
        self.assertEqual([r["report_id"] for r in own_data["reports"]], ["report-a"])
        self.assertNotIn("owner_id", own_data["reports"][0])
        self.assertEqual(other_data["reports"], [])
        self.assertEqual(calls, [
            ("report-a", CURRENT_USER.resource_owner_id, False),
            ("report-b", CURRENT_USER.resource_owner_id, False),
        ])

    def test_report_display_client_uses_current_principal_display(self):
        report = _decorate_report_for_client(
            {"owner_id": "NqWo58sh1jr5c6ZiyxxPtQ"}, "hcq"
        )
        self.assertEqual(report["display_client_id"], "hcq")

    def test_cluster_report_uses_worker_connection_and_tradefed_folder_name(self):
        with TemporaryDirectory() as tmp:
            result_dir = Path(tmp)
            (result_dir / "stdout.log").write_text(
                "RESULT DIRECTORY : "
                "/suite/results/2026.07.30_10.39.50.173_6846\n",
                encoding="utf-8",
            )
            cluster = SimpleNamespace(
                repository=SimpleNamespace(
                    get_worker=lambda worker_id: {
                        "id": worker_id,
                        "address": "172.16.14.233",
                        "capabilities": {"ssh_user": "hcq"},
                    }
                )
            )
            with patch(
                "features.cluster.get_cluster_service",
                return_value=cluster,
            ):
                report = _decorate_report_for_client({
                    "timestamp": "cluster-job-941843984fd44e1b9111532981e188c9",
                    "owner_id": "N387pLbIBhpMw5JsWUL9hg",
                    "display_client_id": "N387pLbIBhpMw5JsWUL9hg",
                    "worker_id": "ats-worker-controller",
                    "result_dir": str(result_dir),
                })

        self.assertEqual(
            report["display_client_id"],
            "hcq@172.16.14.233",
        )
        self.assertEqual(
            report["report_name"],
            "2026.07.30_10.39.50.173_6846",
        )
        self.assertEqual(
            report["source_timestamp"],
            "2026.07.30_10.39.50.173_6846",
        )

    def test_legacy_cluster_start_display_is_replaced_by_report_folder(self):
        report = _decorate_report_for_client({
            "timestamp": "cluster-job-d5568545c51946c58915dab6c110ad29",
            "owner_id": CURRENT_USER.id,
            "report_name": "2026.07.31_18.04.00.815_7887",
            "source_timestamp": "Fri Jul 31 18:04:53 CST 2026",
        })

        self.assertEqual(
            report["source_timestamp"],
            "2026.07.31_18.04.00.815_7887",
        )

    def test_cluster_index_keeps_start_display_separate_from_result_folder(self):
        with TemporaryDirectory() as tmp:
            result_dir = Path(tmp)
            folder_name = "2026.07.31_18.04.00.815_7887"
            (result_dir / "stdout.log").write_text(
                f"RESULT DIRECTORY : /suite/results/{folder_name}\n",
                encoding="utf-8",
            )
            (result_dir / "test_result.xml").write_text(
                '<Result suite_name="GTS" start_display="Fri Jul 31 18:04:53 CST 2026">'
                '<Summary pass="1" failed="0" /></Result>',
                encoding="utf-8",
            )
            saved = []
            fake_db = SimpleNamespace(
                get_report_by_timestamp=lambda *args, **kwargs: None,
                add_report=lambda report: saved.append(report) or True,
            )
            job = {
                "id": "job-1",
                "owner_id": CURRENT_USER.id,
                "suite_key": "GTS:14_r1",
                "suite_path": "/suite/tools",
                "request": {},
                "leases": [],
            }
            artifact = {
                "id": "artifact-1",
                "attempt_id": "attempt-1",
                "filename": "test_result.xml",
                "artifact_type": "report",
            }

            with patch("features.reports.test_report_db", fake_db), patch(
                "features.reports.display.report_client_display_id",
                return_value="hcq",
            ):
                index_cluster_report(job, result_dir, artifact)

        self.assertEqual(saved[0]["report_name"], folder_name)
        self.assertEqual(saved[0]["source_timestamp"], folder_name)
        self.assertEqual(
            saved[0]["start_time"],
            "Fri Jul 31 18:04:53 CST 2026",
        )

    def test_list_reports_filters_exact_automation_job_attempt(self):
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
        reports = [
            {
                "timestamp": "cluster-job-1", "cluster_job_id": "job-1",
                "attempt_id": "attempt-1", "automation_run_id": "ats-1",
                "owner_id": "NqWo58sh1jr5c6ZiyxxPtQ",
            },
            {
                "timestamp": "cluster-job-2", "cluster_job_id": "job-2",
                "attempt_id": "attempt-2", "automation_run_id": "ats-2",
                "owner_id": "other-user",
            },
        ]
        fake_db = type(
            "FakeDb",
            (),
            {
                "get_reports": lambda self, limit=500, owner_id=None, include_all=False, **_filters: [
                    item for item in reports
                    if owner_id is None or item["owner_id"] == owner_id
                ][:limit],
                "get_report_by_timestamp": lambda self, timestamp, owner_id=None, include_all=False: next(
                    (item for item in reports if item["timestamp"] == timestamp and (include_all or item["owner_id"] == owner_id)), None
                ),
            },
        )()

        with patch("features.reports.files_api.test_report_db", fake_db), patch(
            "features.reports.access.get_authenticated_user",
            return_value=CURRENT_USER,
        ), patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=CURRENT_USER,
        ):
            response = asyncio.run(list_reports(
                request,
                cluster_job_id="job-1",
                attempt_id="attempt-1",
                automation_run_id="ats-1",
            ))

        payload = json.loads(response.body.decode("utf-8"))
        self.assertEqual(
            [item["timestamp"] for item in payload["reports"]], ["cluster-job-1"]
        )


class ResolveReportAttachmentsCleanupTests(unittest.TestCase):
    """附件解析的临时 ZIP/目录清理：拒绝与异常路径都不留残余。"""

    def _request(self):
        return SimpleNamespace(
            principal=SimpleNamespace(
                role="user", resource_owner_id="owner-1"
            )
        )

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.created_dirs: list[Path] = []
        real_scratch = files_api.make_runtime_scratch_dir

        def tracking_scratch(prefix, project_root=None):
            path = Path(real_scratch(prefix, project_root))
            self.created_dirs.append(path)
            return path

        self._patches = [
            patch.object(
                files_api, "make_runtime_scratch_dir", side_effect=tracking_scratch
            ),
            patch(
                "features.reports.files_api.require_authenticated_user",
                return_value=SimpleNamespace(
                    role="user", resource_owner_id="owner-1"
                ),
            ),
        ]
        for item in self._patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in self._patches])

    def tearDown(self):
        self.tmp.cleanup()
        # 断言「打包目录保留」只描述请求内的状态：发送方负责清理，测试自己
        # 也不能把 runtime scratch 目录留在 data/tmp 里跨运行堆积。
        for directory in self.created_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def _fake_db(self, reports: dict):
        class _Db:
            @staticmethod
            def get_report(report_id, **_kwargs):
                return reports.get(report_id)

        return _Db()

    def _bundle_stub(self, reports: dict):
        def _create(report):
            path = Path(self.tmp.name) / f"{report['report_id']}.zip"
            path.write_bytes(b"PK")
            return SimpleNamespace(path=path, file_count=1, sources=())

        return _create

    def test_denied_report_leaves_no_temp_bundles(self):
        from features.reports import files_api as mod

        with patch(
            "features.reports.repository.test_report_db",
            self._fake_db({"r1": {"report_id": "r1"}}),
        ), patch(
            "features.reports.access.can_access_report", return_value=False
        ), patch(
            "features.reports.downloads.create_local_report_bundle",
            side_effect=self._bundle_stub({"r1": None}),
        ) as bundle:
            attachments, denied = mod.resolve_report_attachments(
                self._request(), ["r1", "r2"]
            )
        self.assertEqual(denied, ["r1", "r2"])
        self.assertEqual(attachments, [])
        bundle.assert_not_called()
        self.assertTrue(self.created_dirs)
        for directory in self.created_dirs:
            self.assertFalse(directory.exists())

    def test_exception_during_bundling_cleans_bundle_dir(self):
        from features.reports import files_api as mod

        def exploding_bundle(_report):
            raise RuntimeError("zip boom")

        with patch(
            "features.reports.repository.test_report_db",
            self._fake_db({"r1": {"report_id": "r1"}}),
        ), patch(
            "features.reports.access.can_access_report", return_value=True
        ), patch(
            "features.reports.downloads.create_local_report_bundle",
            side_effect=exploding_bundle,
        ), self.assertRaises(RuntimeError):
            mod.resolve_report_attachments(self._request(), ["r1"])
        self.assertTrue(self.created_dirs)
        for directory in self.created_dirs:
            self.assertFalse(directory.exists())

    def test_successful_resolution_keeps_attachments(self):
        from features.reports import files_api as mod

        with patch(
            "features.reports.repository.test_report_db",
            self._fake_db({"r1": {"report_id": "r1"}}),
        ), patch(
            "features.reports.access.can_access_report", return_value=True
        ), patch(
            "features.reports.downloads.create_local_report_bundle",
            side_effect=self._bundle_stub({"r1": None}),
        ):
            attachments, denied = mod.resolve_report_attachments(
                self._request(), ["r1"]
            )
        self.assertEqual(denied, [])
        self.assertEqual(len(attachments), 1)
        self.assertTrue(attachments[0].exists())
        self.assertTrue(self.created_dirs[0].exists())


_UNSET = object()


def _http_scope(request_headers=None):
    """Minimal ASGI HTTP scope for invoking a response object directly."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/reports/download",
        "raw_path": b"/api/reports/download",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (str(key).lower().encode("latin-1"), str(value).encode("latin-1"))
            for key, value in (request_headers or {}).items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


class RawReportFileDownloadTests(unittest.IsolatedAsyncioTestCase):
    """raw=true serves the member selected by file= as exact retained bytes."""

    # 多字节 UTF-8 混排不可解码字节：任何按字符切片/解码的实现都会破坏内容。
    PAYLOAD = "本机报告：STS/CTS\n".encode() + bytes(range(0x80, 0x88)) + b"\xff\xfe\x00tail"

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.suite_root = root / "android-cts"
        self.result_dir = self.suite_root / "results" / "2026.07.20_12.00.00"
        self.result_dir.mkdir(parents=True)
        self.report_file = self.result_dir / "device_info.bin"
        self.report_file.write_bytes(self.PAYLOAD)
        self.digest = hashlib.sha256(self.PAYLOAD).hexdigest()
        self.report = {
            "timestamp": self.result_dir.name,
            "result_dir": str(self.result_dir),
            "owner_id": CURRENT_USER.id,
        }
        # 同级另一个已注册报告：其目录绝不允许扩大本次 raw 下载的根。
        self.sibling_dir = self.suite_root / "results" / "2026.07.21_09.00.00"
        self.sibling_dir.mkdir(parents=True)
        self.sibling_file = self.sibling_dir / "sibling.bin"
        self.sibling_file.write_bytes(b"sibling report evidence")
        self.sibling_report = {
            "timestamp": self.sibling_dir.name,
            "result_dir": str(self.sibling_dir),
            "owner_id": CURRENT_USER.id,
        }
        self.logs_dir = self.suite_root / "logs" / self.result_dir.name
        self.logs_dir.mkdir(parents=True)
        self.log_file = self.logs_dir / "host_log.txt"
        self.log_file.write_bytes(b"host log \x00\xff bytes")
        self.request = SimpleNamespace(
            state=SimpleNamespace(current_user=CURRENT_USER)
        )

    def _call(self, *, file=_UNSET, download=False, raw=_UNSET):
        reports = [self.report, self.sibling_report]
        fake_db = type(
            "FakeDb",
            (),
            {"get_reports": lambda _self, **_kwargs: reports},
        )()
        kwargs = {
            "report_id": None,
            "report_timestamp": self.result_dir.name,
            "download": download,
            "file": self.report_file.name if file is _UNSET else file,
            "path": None,
        }
        if raw is not _UNSET:
            kwargs["raw"] = raw
        with patch("features.reports.files_api.test_report_db", fake_db), patch(
            "features.reports.files_api.get_accessible_report_by_timestamp",
            return_value=self.report,
        ), patch(
            "features.reports.files_api.can_access_report",
            return_value=True,
        ), patch.object(files_api.dependencies, "file_utils", object()):
            return asyncio.run(download_report(self.request, **kwargs))

    async def _collect(self, response, request_headers=None):
        scope = _http_scope(request_headers)
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await response(scope, receive, send)
        status = messages[0]["status"]
        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in messages[0]["headers"]
        }
        body = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        return status, headers, body

    def test_raw_download_returns_exact_bytes_with_digest_attachment(self):
        response = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)

        self.assertEqual(response.media_type, "application/octet-stream")
        self.assertNotEqual(Path(response.path), self.report_file)
        # 私有副本落在 <data_root>/tmp 下的本次请求目录里。
        self.assertTrue(
            Path(response.evidence_directory).is_relative_to(runtime_tmp_root())
        )
        self.assertEqual(
            response.headers["content-disposition"],
            'attachment; filename="device_info.bin"',
        )
        self.assertEqual(response.headers["x-evidence-sha256"], self.digest)
        self.assertEqual(response.headers["etag"], f'"{self.digest}"')
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.headers["accept-ranges"], "bytes")

        status, headers, body = asyncio.run(self._collect(response))
        self.assertEqual(status, 200)
        self.assertEqual(body, self.PAYLOAD)
        self.assertEqual(headers["content-length"], str(len(self.PAYLOAD)))
        # 响应结束后整个请求目录被清理。
        self.assertFalse(Path(response.evidence_directory).exists())

    def test_raw_download_digest_belongs_to_the_selected_member(self):
        other = self.result_dir / "device_info_extra.bin"
        other.write_bytes(b"another retained member")
        response = self._call(raw=True, file=other.name)
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)

        self.assertEqual(
            response.headers["x-evidence-sha256"],
            hashlib.sha256(other.read_bytes()).hexdigest(),
        )
        self.assertNotEqual(response.headers["x-evidence-sha256"], self.digest)

    def test_raw_download_serves_logs_member_inside_logs_root(self):
        response = self._call(raw=True, file="logs/host_log.txt")
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)

        status, headers, body = asyncio.run(self._collect(response))
        self.assertEqual(status, 200)
        self.assertEqual(body, self.log_file.read_bytes())
        self.assertEqual(
            headers["x-evidence-sha256"],
            hashlib.sha256(self.log_file.read_bytes()).hexdigest(),
        )

    def test_raw_download_refuses_logs_member_escaping_logs_root(self):
        outside = self.suite_root / "results" / "outside-log.txt"
        outside.write_bytes(b"outside the logs root")
        os.symlink(outside, self.logs_dir / "linked-log.txt")

        for name in ("logs/linked-log.txt", "logs/../results/outside-log.txt"):
            response = self._call(raw=True, file=name)

            self.assertEqual(response.status_code, 404)
            self.assertNotIn(b"outside the logs root", response.body)

    def test_raw_download_range_returns_exact_byte_slice(self):
        response = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)
        start, end = 6, 15

        status, headers, body = asyncio.run(self._collect(
            response,
            {"range": f"bytes={start}-{end}"},
        ))

        self.assertEqual(status, 206)
        self.assertEqual(body, self.PAYLOAD[start:end + 1])
        self.assertEqual(
            headers["content-range"],
            f"bytes {start}-{end}/{len(self.PAYLOAD)}",
        )
        self.assertEqual(headers["content-length"], str(end - start + 1))
        self.assertEqual(headers["etag"], f'"{self.digest}"')

    def test_raw_download_if_range_binds_range_to_digest(self):
        matching = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, matching.evidence_directory)
        stale = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, stale.evidence_directory)

        status, headers, body = asyncio.run(self._collect(
            matching,
            {"range": "bytes=0-3", "if-range": f'"{self.digest}"'},
        ))
        self.assertEqual(status, 206)
        self.assertEqual(body, self.PAYLOAD[:4])

        # 陈旧校验值不得沿用 Range：退回完整字节，且不带 content-range。
        status, headers, body = asyncio.run(self._collect(
            stale,
            {"range": "bytes=0-3", "if-range": '"stale-digest"'},
        ))
        self.assertEqual(status, 200)
        self.assertEqual(body, self.PAYLOAD)
        self.assertNotIn("content-range", headers)
        self.assertEqual(headers["content-length"], str(len(self.PAYLOAD)))

    def test_raw_download_range_is_not_ranged_after_member_replacement(self):
        response = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)
        self.report_file.write_bytes(b"replaced payload with other bytes")

        status, headers, body = asyncio.run(self._collect(
            response,
            {"range": "bytes=0-3", "if-range": f'"{self.digest}"'},
        ))

        # 已钉住的内容继续服务原始字节：Range 绝不会读到替换后的新内容。
        self.assertEqual(status, 206)
        self.assertEqual(body, self.PAYLOAD[:4])
        self.assertNotIn(b"replaced payload", body)
        self.assertEqual(headers["etag"], f'"{self.digest}"')

    def test_raw_download_refuses_traversal_outside_registered_report_dirs(self):
        outside = self.result_dir.parent / "outside.txt"
        outside.write_text("not report evidence", encoding="utf-8")

        traversal = self._call(raw=True, file="../outside.txt")

        self.assertEqual(traversal.status_code, 404)
        self.assertNotIn(b"not report evidence", traversal.body)

    def test_raw_download_refuses_symlink_escaping_report_dir(self):
        outside = Path(self._tmp.name) / "secret.txt"
        outside.write_text("outside payload", encoding="utf-8")
        os.symlink(outside, self.result_dir / "linked.bin")

        response = self._call(raw=True, file="linked.bin")

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"outside payload", response.body)

    def test_raw_containment_ignores_other_registered_report_directories(self):
        outside = Path(self._tmp.name) / "secret.txt"
        outside.write_text("outside payload", encoding="utf-8")
        os.symlink(outside, self.result_dir / "linked.bin")

        # 注册扫描即使放行，raw 仍只以本次选中报告的 result/logs 根为界。
        with patch.object(
            files_api, "_is_registered_report_file_path", return_value=True
        ):
            response = self._call(raw=True, file="linked.bin")

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"outside payload", response.body)

    def test_raw_download_refuses_member_of_another_registered_report(self):
        # 同级报告已注册（注册扫描放行），但 raw 只服务本次选中的报告根。
        with patch.object(
            files_api, "_is_registered_report_file_path", return_value=True
        ):
            response = self._call(raw=True, file="../2026.07.21_09.00.00/sibling.bin")

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"sibling report evidence", response.body)

    def test_raw_download_reports_disappeared_file_as_typed_404(self):
        with patch.object(
            files_api,
            "_pin_report_evidence",
            side_effect=FileNotFoundError(str(self.report_file)),
        ), self.assertLogs(files_api.logger, level="WARNING"):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(payload["code"], "NOT_FOUND")
        self.assertNotIn(str(self.result_dir), response.body.decode("utf-8"))

    def test_raw_download_reports_unreadable_file_as_dependency_failure(self):
        with patch.object(
            files_api,
            "_pin_report_evidence",
            side_effect=PermissionError("permission denied: /srv/secret/report.bin"),
        ), self.assertLogs(files_api.logger, level="ERROR"):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["code"], "DEPENDENCY_UNAVAILABLE")
        self.assertNotIn("/srv/secret", response.body.decode("utf-8"))

    def test_raw_download_refuses_digest_when_bytes_change_during_pinning(self):
        original = files_api.evidence_file_version
        calls = {"count": 0}

        def _version_after_growth(handle):
            version = original(handle)
            calls["count"] += 1
            if calls["count"] == 1:
                with open(self.report_file, "ab") as extra:
                    extra.write(b"grew while pinning")
            return version

        with patch.object(
            files_api, "evidence_file_version", side_effect=_version_after_growth
        ):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(payload["code"], "STATE_CONFLICT")
        self.assertNotIn(self.digest, response.body.decode("utf-8"))

    def test_pinned_evidence_response_refuses_metadata_etag_without_binding(self):
        directory = str(make_runtime_scratch_dir("gms-report-evidence-test-"))
        self.addCleanup(files_api._discard_pinned_evidence, directory)
        pinned = os.path.join(directory, "report.bin")
        with open(pinned, "wb") as handle:
            handle.write(b"pinned evidence")

        with patch.object(
            files_api,
            "evidence_download_headers",
            return_value={"Cache-Control": "private, no-store"},
        ), self.assertRaises(ApiError) as raised:
            files_api._pinned_evidence_response(directory, pinned, digest=self.digest)

        # 没有强校验器时绝不用 Starlette 的 mtime+size 元数据 ETag 顶替内容绑定。
        self.assertEqual(raised.exception.code, "INTERNAL_ERROR")
        self.assertFalse(Path(directory).exists())

    def test_pinned_evidence_response_cleans_up_when_the_client_disconnects(self):
        directory, pinned, digest = files_api._pin_report_evidence(
            str(self.report_file), root=str(self.result_dir)
        )
        response = files_api._pinned_evidence_response(
            directory, pinned, digest=digest
        )

        async def _disconnect_after_headers():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)
                # 首个 body chunk 之后客户端断开：ASGI 服务器抛出传输异常。
                if message["type"] == "http.response.body":
                    raise ConnectionResetError("client disconnected")

            with self.assertRaises(ConnectionResetError):
                await response(_http_scope(), receive, send)
            return messages

        asyncio.run(_disconnect_after_headers())

        # 断开也必须清理，不能把私有副本留在磁盘上。
        self.assertFalse(Path(directory).exists())

    def test_pinned_evidence_response_cleans_up_on_unsatisfiable_range(self):
        response = self._call(raw=True)
        self.addCleanup(files_api._discard_pinned_evidence, response.evidence_directory)

        status, headers, _body = asyncio.run(self._collect(
            response,
            {"range": f"bytes={len(self.PAYLOAD) + 10}-"},
        ))

        self.assertEqual(status, 416)
        self.assertEqual(
            headers["content-range"], f"bytes */{len(self.PAYLOAD)}"
        )
        self.assertFalse(Path(response.evidence_directory).exists())

    def test_raw_download_never_hangs_on_a_fifo_member(self):
        fifo = self.result_dir / "hanging.bin"
        os.mkfifo(fifo)

        response = self._call(raw=True, file=fifo.name)

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"hang", response.body)

    def test_preview_stays_json_without_raw(self):
        response = self._call()

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["content_type"], "text/plain")
        self.assertEqual(
            payload["content"],
            self.PAYLOAD.decode("utf-8", errors="replace"),
        )
        self.assertFalse(payload["truncated"])
        self.assertNotIn("x-evidence-sha256", response.headers)
        self.assertNotIn("etag", response.headers)

    def test_raw_requires_file_and_rejects_zip_download_combination(self):
        with patch(
            "features.reports.files_api.create_local_report_bundle"
        ) as bundle:
            without_file = asyncio.run(download_report(
                self.request,
                report_id=None,
                report_timestamp=self.result_dir.name,
                download=False,
                file=None,
                path=None,
                raw=True,
            ))
            with_zip = self._call(download=True, raw=True)

        self.assertEqual(without_file.status_code, 400)
        self.assertEqual(json.loads(without_file.body)["code"], "MALFORMED_REQUEST")
        self.assertEqual(with_zip.status_code, 400)
        self.assertEqual(json.loads(with_zip.body)["code"], "MALFORMED_REQUEST")
        bundle.assert_not_called()

    def test_raw_download_keeps_reports_read_scope(self):
        scope_denied = SimpleNamespace(
            role="agent",
            resource_owner_id=CURRENT_USER.resource_owner_id,
            has_permission=lambda _scope: False,
        )
        with patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=scope_denied,
        ):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(payload["code"], "FORBIDDEN")
        self.assertIn("reports.read", response.body.decode("utf-8"))

    def test_raw_download_keeps_account_access_check(self):
        report = self.report
        fake_db = type(
            "FakeDb",
            (),
            {"get_reports": lambda _self, **_kwargs: [report]},
        )()
        with patch("features.reports.files_api.test_report_db", fake_db), patch(
            "features.reports.files_api.get_accessible_report_by_timestamp",
            return_value=self.report,
        ), patch(
            "features.reports.files_api.can_access_report",
            return_value=False,
        ), patch.object(files_api.dependencies, "file_utils", object()):
            response = asyncio.run(download_report(
                self.request,
                report_id=None,
                report_timestamp=self.result_dir.name,
                download=False,
                file=self.report_file.name,
                path=None,
                raw=True,
            ))

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(self.PAYLOAD, response.body)


class RawReportFileRouteTests(unittest.TestCase):
    """Exercise raw=true through the registered HTTP route, not the handler only."""

    PAYLOAD = b"%PDF-1.7 \xe6\x9c\xac\xe6\x9c\xba \x00\xff" + bytes(range(0x80, 0xa0))

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        result_dir = Path(self._tmp.name) / "android-cts" / "results" / "2026.07.20_12.00.00"
        result_dir.mkdir(parents=True)
        self.report_file = result_dir / "host_log.bin"
        self.report_file.write_bytes(self.PAYLOAD)
        self.digest = hashlib.sha256(self.PAYLOAD).hexdigest()
        report = {
            "timestamp": result_dir.name,
            "result_dir": str(result_dir),
            "owner_id": CURRENT_USER.id,
        }
        self.report_timestamp = result_dir.name

        class FakeDb:
            @staticmethod
            def get_reports(_self=None, **_kwargs):
                return [report]

        self._patches = [
            patch("features.reports.files_api.test_report_db", FakeDb()),
            patch(
                "features.reports.files_api.get_accessible_report_by_timestamp",
                return_value=report,
            ),
            patch(
                "features.reports.files_api.can_access_report",
                return_value=True,
            ),
        ]
        for item in self._patches:
            item.start()
            self.addCleanup(item.stop)

        app = FastAPI()

        @app.middleware("http")
        async def test_identity(request, call_next):
            request.state.current_user = CURRENT_USER
            return await call_next(request)

        app.include_router(files_api.router)
        self.app = app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _params(self, **overrides):
        params = {
            "report_timestamp": self.report_timestamp,
            "file": self.report_file.name,
        }
        params.update(overrides)
        return params

    def test_route_serves_raw_bytes_and_honours_range_and_if_range(self):
        full = self.client.get(
            "/api/reports/download", params=self._params(raw="true")
        )
        ranged = self.client.get(
            "/api/reports/download",
            params=self._params(raw="true"),
            headers={"Range": "bytes=2-9", "If-Range": f'"{self.digest}"'},
        )
        stale = self.client.get(
            "/api/reports/download",
            params=self._params(raw="true"),
            headers={"Range": "bytes=2-9", "If-Range": '"stale"'},
        )

        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.content, self.PAYLOAD)
        self.assertEqual(full.headers["content-type"], "application/octet-stream")
        self.assertEqual(
            full.headers["content-disposition"],
            'attachment; filename="host_log.bin"',
        )
        self.assertEqual(full.headers["etag"], f'"{self.digest}"')
        self.assertEqual(full.headers["x-evidence-sha256"], self.digest)
        self.assertEqual(full.headers["accept-ranges"], "bytes")

        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(ranged.content, self.PAYLOAD[2:10])
        self.assertEqual(
            ranged.headers["content-range"],
            f"bytes 2-9/{len(self.PAYLOAD)}",
        )
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.content, self.PAYLOAD)

    def test_route_keeps_json_preview_when_raw_is_absent(self):
        response = self.client.get("/api/reports/download", params=self._params())

        payload = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["success"])
        self.assertEqual(
            payload["content"],
            self.PAYLOAD.decode("utf-8", errors="replace"),
        )
        self.assertNotIn("etag", response.headers)

    def test_route_denies_wrong_scope_and_wrong_owner_for_raw(self):
        scope_denied = SimpleNamespace(
            role="agent",
            resource_owner_id=CURRENT_USER.resource_owner_id,
            has_permission=lambda _scope: False,
        )
        with patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=scope_denied,
        ):
            denied_scope = self.client.get(
                "/api/reports/download", params=self._params(raw="true")
            )
        with patch(
            "features.reports.files_api.can_access_report",
            return_value=False,
        ):
            wrong_owner = self.client.get(
                "/api/reports/download", params=self._params(raw="true")
            )

        self.assertEqual(denied_scope.status_code, 403)
        self.assertEqual(
            denied_scope.json()["error"]["scope_required"], "reports.read"
        )
        self.assertEqual(wrong_owner.status_code, 404)
        self.assertNotIn(self.PAYLOAD, wrong_owner.content)

    def test_route_declares_raw_as_optional_boolean_query_parameter(self):
        parameter = next(
            item
            for item in self.app.openapi()["paths"]["/api/reports/download"]["get"]["parameters"]
            if item["name"] == "raw"
        )

        self.assertEqual(parameter["in"], "query")
        self.assertFalse(parameter["required"])
        self.assertEqual(parameter["schema"]["type"], "boolean")
        self.assertFalse(parameter["schema"]["default"])


if __name__ == "__main__":
    unittest.main()
