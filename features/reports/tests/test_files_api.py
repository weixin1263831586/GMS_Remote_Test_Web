import asyncio
import base64
import contextlib
import hashlib
import json
import os
import shutil
import threading
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
from foundation.config.paths import runtime_tmp_root
from foundation.observability import evidence_delivery
from foundation.storage import files as evidence_files
from foundation.storage.files import FileUtils
from foundation.web.error_model import ApiError
from tests.support.cluster_doubles import service_double


CURRENT_USER = CurrentUser(
    id="NqWo58sh1jr5c6ZiyxxPtQ",
    username="hcq",
    role="user",
)


class ReportFilesApiTests(unittest.TestCase):
    def test_worker_only_directory_reports_incomplete_exports(self):
        folder = "2026.07.31_18.04.00"
        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "results.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(folder + "/test_result.xml", "<Result/>")
            report = {
                "report_id": "r1", "owner_id": CURRENT_USER.id, "worker_id": "remote",
                "suite_path": "/suite", "source_timestamp": folder,
            }
            fetch = AsyncMock(return_value={f"results/{folder}": archive})
            request = SimpleNamespace(state=SimpleNamespace(current_user=CURRENT_USER))
            with patch.object(files_api.test_report_db, "get_report", return_value=report), patch(
                "foundation.ports.cluster.get_cluster_service", return_value=SimpleNamespace(fetch_suite_exports=fetch),
            ):
                response = asyncio.run(download_report(
                    request, report_id="r1", report_timestamp=None, download=False, file=None,
                    directory_offset=0, path=None,
                ))
            self.assertEqual(response.status_code, 200)
            data = json.loads(response.body)
            self.assertEqual([item["file"] for item in data["files"]], ["test_result.xml"])
            self.assertFalse(data["coverage"]["source_complete"])
            self.assertFalse(data["coverage"]["response_complete"])
            self.assertFalse(archive.exists())

    def test_worker_only_byte_page_fetches_one_file_and_keeps_its_owner(self):
        folder = "2026.07.31_18.04.00"
        with TemporaryDirectory() as tmp:
            member = Path(tmp) / "transfer-stdout.log"
            member.write_bytes(b"abcdef")
            selected = f"logs/{folder}/stdout.log"
            report = {
                "report_id": "r1", "owner_id": CURRENT_USER.id, "worker_id": "remote",
                "suite_path": "/suite", "source_timestamp": folder,
            }
            fetch = AsyncMock(return_value={selected: member})
            request = SimpleNamespace(state=SimpleNamespace(current_user=CURRENT_USER))
            with patch.object(files_api.test_report_db, "get_report", return_value=report), patch(
                "foundation.ports.cluster.get_cluster_service", return_value=SimpleNamespace(fetch_suite_exports=fetch),
            ):
                response = asyncio.run(download_report(
                    request, report_id="r1", report_timestamp=None, download=False,
                    file="logs/stdout.log", byte_offset=0, byte_limit=2, path=None,
                ))
            self.assertEqual(response.status_code, 200)
            data = json.loads(response.body)["data"]
            self.assertEqual(data["sha256"], hashlib.sha256(b"abcdef").hexdigest())
            self.assertEqual(fetch.call_args.args[2], [selected])
            self.assertFalse(fetch.call_args.kwargs["directory"])
            self.assertEqual(fetch.call_args.kwargs["owner_id"], CURRENT_USER.id)
            self.assertFalse(member.exists())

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
            cluster = service_double(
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


@contextlib.contextmanager
def _pinned_copies():
    """Record every private evidence directory the shared pin creates."""
    created = []
    real_scratch_dir = evidence_delivery.make_runtime_scratch_dir

    def recording_scratch_dir(prefix):
        directory = real_scratch_dir(prefix)
        created.append(Path(directory))
        return directory

    with patch.object(
        evidence_delivery, "make_runtime_scratch_dir", side_effect=recording_scratch_dir
    ):
        yield created


def _released(created):
    """Private evidence directories that are still on disk."""
    return [str(path) for path in created if path.exists()]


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
        self.addCleanup(evidence_delivery.discard_pinned_evidence, response.evidence_directory)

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
        self.addCleanup(evidence_delivery.discard_pinned_evidence, response.evidence_directory)

        self.assertEqual(
            response.headers["x-evidence-sha256"],
            hashlib.sha256(other.read_bytes()).hexdigest(),
        )
        self.assertNotEqual(response.headers["x-evidence-sha256"], self.digest)

    def test_raw_download_serves_logs_member_inside_logs_root(self):
        response = self._call(raw=True, file="logs/host_log.txt")
        self.addCleanup(evidence_delivery.discard_pinned_evidence, response.evidence_directory)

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
        self.addCleanup(evidence_delivery.discard_pinned_evidence, response.evidence_directory)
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
        self.addCleanup(evidence_delivery.discard_pinned_evidence, matching.evidence_directory)
        stale = self._call(raw=True)
        self.addCleanup(evidence_delivery.discard_pinned_evidence, stale.evidence_directory)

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
        self.addCleanup(evidence_delivery.discard_pinned_evidence, response.evidence_directory)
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
        # 成员在登记校验与打开之间消失：复制线程里的打开失败映射为类型化 404。
        with patch.object(
            evidence_delivery,
            "pin_evidence_file",
            side_effect=FileNotFoundError(str(self.report_file)),
        ), _pinned_copies() as created, self.assertLogs(files_api.logger, level="WARNING"):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(payload["code"], "NOT_FOUND")
        self.assertNotIn(str(self.result_dir), response.body.decode("utf-8"))
        self.assertEqual(created, [])

    def test_raw_download_reports_unreadable_file_as_dependency_failure(self):
        with patch.object(
            evidence_delivery,
            "pin_evidence_file",
            side_effect=PermissionError("permission denied: /srv/secret/report.bin"),
        ), _pinned_copies() as created, self.assertLogs(files_api.logger, level="ERROR"):
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["code"], "DEPENDENCY_UNAVAILABLE")
        self.assertNotIn("/srv/secret", response.body.decode("utf-8"))
        self.assertEqual(created, [])

    def test_raw_download_refuses_digest_when_bytes_change_during_pinning(self):
        original = evidence_files.evidence_file_version
        calls = {"count": 0}

        def _version_after_growth(handle):
            version = original(handle)
            calls["count"] += 1
            if calls["count"] == 1:
                with open(self.report_file, "ab") as extra:
                    extra.write(b"grew while pinning")
            return version

        with patch.object(
            evidence_files, "evidence_file_version", side_effect=_version_after_growth
        ), _pinned_copies() as created:
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(payload["code"], "STATE_CONFLICT")
        # 版本变化不是摘要判定：既不交付字节，也不上报 expected/actual 摘要。
        self.assertNotIn(self.digest, response.body.decode("utf-8"))
        self.assertNotIn("details", payload)
        self.assertNotIn(self.PAYLOAD[:8], response.body)
        self.assertEqual(_released(created), [])

    def test_raw_download_refuses_to_serve_without_a_bound_checksum(self):
        # 没有强校验器时绝不用 Starlette 的 mtime+size 元数据 ETag 顶替内容绑定。
        with patch.object(
            evidence_files,
            "evidence_download_headers",
            return_value={"Cache-Control": "private, no-store"},
        ), _pinned_copies() as created, self.assertRaises(ApiError) as raised:
            asyncio.run(
                files_api._report_evidence_response(
                    str(self.report_file), root=str(self.result_dir)
                )
            )

        self.assertEqual(raised.exception.code, "INTERNAL_ERROR")
        self.assertEqual(_released(created), [])

    def test_raw_download_releases_the_copy_when_the_client_disconnects(self):
        response = self._call(raw=True)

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

        messages = asyncio.run(_disconnect_after_headers())

        # 断开也必须清理，不能把私有副本留在磁盘上。
        self.assertEqual(messages[0]["status"], 200)
        self.assertFalse(Path(response.evidence_directory).exists())

    def test_raw_download_releases_the_copy_on_unsatisfiable_range(self):
        response = self._call(raw=True)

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
        ), _pinned_copies() as created:
            response = self._call(raw=True)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(payload["code"], "FORBIDDEN")
        self.assertIn("reports.read", response.body.decode("utf-8"))
        # 权限在钉住之前判定：被拒的请求不产生任何原件副本。
        self.assertEqual(created, [])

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
        ), patch.object(files_api.dependencies, "file_utils", object()), _pinned_copies() as created:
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
        # 账户访问检查先于钉住：被拒的请求不产生任何原件副本。
        self.assertEqual(created, [])

    async def test_raw_download_cancellation_joins_the_copy_and_removes_it(self):
        # 线程已开始复制时协程被取消：to_thread 停不下线程，副本目录仍会落地，
        # 而负责清理的响应永远不会创建；共享 handoff 必须先并入复制再传播取消。
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        created = {}
        real_pin = evidence_delivery.pin_evidence_file

        def slow_pin(open_source, *, expected_sha256=None, name=""):
            started.set()
            release.wait(timeout=10)
            try:
                result = real_pin(open_source, expected_sha256=expected_sha256, name=name)
                created["directory"] = result.directory
                return result
            finally:
                finished.set()

        with patch.object(evidence_delivery, "pin_evidence_file", side_effect=slow_pin):
            task = asyncio.create_task(
                files_api._report_evidence_response(
                    str(self.report_file), root=str(self.result_dir)
                )
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 10))
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(await asyncio.to_thread(finished.wait, 10))

        # 取消先于副本完成，但目录在取消传播前已被并入并清理，不会泄漏到磁盘。
        self.assertFalse(Path(created["directory"]).exists())

    async def test_raw_download_second_cancellation_during_join_still_cleans_up(self):
        # 并入等待期间再次被取消：不能因此放弃线程，副本完成后仍要清理。
        started = threading.Event()
        release = threading.Event()
        created = {}
        real_pin = evidence_delivery.pin_evidence_file

        def slow_pin(open_source, *, expected_sha256=None, name=""):
            started.set()
            release.wait(timeout=10)
            result = real_pin(open_source, expected_sha256=expected_sha256, name=name)
            created["directory"] = result.directory
            return result

        with patch.object(evidence_delivery, "pin_evidence_file", side_effect=slow_pin):
            task = asyncio.create_task(
                files_api._report_evidence_response(
                    str(self.report_file), root=str(self.result_dir)
                )
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 10))
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertFalse(Path(created["directory"]).exists())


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


class ReportFileBytePageTests(unittest.TestCase):
    """byte_offset pages the member selected by file= over its opened descriptor."""

    # 多字节 UTF-8 混排不可解码字节：按字符切片/解码的实现都会破坏分页内容。
    PAYLOAD = (
        "本机报告：STS/CTS\n".encode()
        + bytes(range(0x80, 0x88))
        + b"\xff\xfe\x00tail"
    )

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
            "report_id": "rep-2026.07.20_12.00.00",
            "timestamp": self.result_dir.name,
            "result_dir": str(self.result_dir),
            "owner_id": CURRENT_USER.id,
        }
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

    def _call(self, selected=_UNSET, accessible=True, **overrides):
        """Invoke the handler; ``selected`` replaces the report resolved by timestamp."""
        kwargs = {
            "report_id": None,
            "report_timestamp": self.result_dir.name,
            "download": False,
            "file": self.report_file.name,
            "raw": False,
            "byte_offset": None,
            "byte_limit": files_api.REPORT_FILE_PAGE_MAX_BYTES,
            "expected_sha256": None,
            "path": None,
        }
        kwargs.update(overrides)
        reports = [self.report, self.sibling_report]
        fake_db = type(
            "FakeDb",
            (),
            {"get_reports": lambda _self, **_kw: reports},
        )()
        with patch("features.reports.files_api.test_report_db", fake_db), patch(
            "features.reports.files_api.get_accessible_report_by_timestamp",
            return_value=self.report if selected is _UNSET else selected,
        ), patch(
            "features.reports.files_api.can_access_report",
            return_value=accessible,
        ), patch.object(files_api.dependencies, "file_utils", FileUtils):
            return asyncio.run(download_report(self.request, **kwargs))

    def _page(self, response):
        payload = json.loads(response.body)
        return payload["data"], base64.b64decode(payload["data"]["content"])

    def test_byte_page_returns_exact_bytes_bound_to_the_member_digest(self):
        with patch.object(
            files_api, "make_runtime_scratch_dir"
        ) as scratch, patch.object(
            evidence_files, "evidence_file_sha256", wraps=evidence_files.evidence_file_sha256
        ) as digest_cache:
            response = self._call(byte_offset=0, byte_limit=16)

        data, content = self._page(response)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.body)["success"])
        self.assertEqual(content, self.PAYLOAD[:16])
        self.assertEqual(data["sha256"], self.digest)
        self.assertEqual(data["encoding"], "base64")
        self.assertEqual(data["report_id"], "rep-2026.07.20_12.00.00")
        self.assertEqual(data["report_timestamp"], self.result_dir.name)
        self.assertEqual(data["file"], "device_info.bin")
        self.assertEqual(
            data["coverage"],
            {
                "unit": "bytes",
                "start": 0,
                "end": 16,
                "total": len(self.PAYLOAD),
                "source_complete": True,
                "response_complete": False,
                "next_offset": 16,
            },
        )
        self.assertNotIn("x-evidence-sha256", response.headers)
        # JSON 分页直接读已打开的成员：既不建私有副本，也不写任何临时文件。
        scratch.assert_not_called()
        # 共享摘要缓存以通过认证的账号为键，而非合成 actor id 或报告行 owner。
        self.assertEqual(
            digest_cache.call_args.kwargs["owner_id"],
            CURRENT_USER.resource_owner_id,
        )

    def test_byte_pages_replay_the_whole_binary_member(self):
        limit = 9
        offset = 0
        replayed = bytearray()
        while True:
            response = self._call(byte_offset=offset, byte_limit=limit)
            data, content = self._page(response)
            coverage = data["coverage"]
            self.assertEqual(data["sha256"], self.digest)
            self.assertEqual(coverage["start"], offset)
            self.assertEqual(coverage["total"], len(self.PAYLOAD))
            replayed.extend(content)
            if coverage["next_offset"] is None:
                self.assertEqual(coverage["end"], len(self.PAYLOAD))
                self.assertFalse(coverage["response_complete"])
                break
            self.assertEqual(coverage["next_offset"], coverage["end"])
            offset = coverage["next_offset"]

        self.assertEqual(bytes(replayed), self.PAYLOAD)

    def test_single_page_covers_the_whole_member(self):
        response = self._call(byte_offset=0)

        data, content = self._page(response)

        self.assertEqual(content, self.PAYLOAD)
        self.assertTrue(data["coverage"]["response_complete"])
        self.assertIsNone(data["coverage"]["next_offset"])

    def test_byte_offset_past_the_end_returns_an_empty_window(self):
        response = self._call(byte_offset=len(self.PAYLOAD) + 5)

        data, content = self._page(response)

        self.assertEqual(content, b"")
        self.assertEqual(data["sha256"], self.digest)
        self.assertEqual(data["coverage"]["start"], len(self.PAYLOAD))
        self.assertEqual(data["coverage"]["end"], len(self.PAYLOAD))
        self.assertIsNone(data["coverage"]["next_offset"])

    def test_byte_page_accepts_expected_digest_in_either_case(self):
        lower = self._call(byte_offset=4, byte_limit=4, expected_sha256=self.digest)
        upper = self._call(
            byte_offset=4, byte_limit=4, expected_sha256=self.digest.upper()
        )

        self.assertEqual(lower.status_code, 200)
        self.assertEqual(upper.status_code, 200)
        self.assertEqual(self._page(lower)[1], self.PAYLOAD[4:8])
        self.assertEqual(self._page(upper)[1], self.PAYLOAD[4:8])

    def test_byte_page_refuses_a_mismatching_expected_digest(self):
        other = hashlib.sha256(b"another revision").hexdigest()

        response = self._call(byte_offset=0, expected_sha256=other)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(payload["code"], "STATE_CONFLICT")
        self.assertNotIn("content", payload)
        self.assertNotIn(base64.b64encode(self.PAYLOAD).decode("ascii"), response.body.decode("utf-8"))

    def test_byte_page_refuses_a_rewritten_member_before_returning_bytes(self):
        replacement = b"rewritten while paging " * 3
        self.report_file.write_bytes(replacement)

        # 调用方绑定了此前看到的摘要：路径已指向另一份内容时不得返回任何字节。
        response = self._call(byte_offset=0, expected_sha256=self.digest)
        unbound = self._call(byte_offset=0)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["code"], "STATE_CONFLICT")
        self.assertNotIn(base64.b64encode(replacement).decode("ascii"), response.body.decode("utf-8"))
        # 未绑定摘要时返回的是当前成员，摘要如实描述所返回的字节。
        data, content = self._page(unbound)
        self.assertEqual(content, replacement)
        self.assertEqual(data["sha256"], hashlib.sha256(replacement).hexdigest())

    def test_byte_page_refuses_bytes_changed_during_the_read(self):
        original = evidence_files.evidence_file_version
        calls = {"count": 0}

        def _version_after_growth(handle):
            version = original(handle)
            calls["count"] += 1
            if calls["count"] == 1:
                with open(self.report_file, "ab") as extra:
                    extra.write(b"grew while paging")
            return version

        with patch.object(
            evidence_files, "evidence_file_version", side_effect=_version_after_growth
        ):
            response = self._call(byte_offset=0)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["code"], "STATE_CONFLICT")
        self.assertNotIn('"content"', response.body.decode("utf-8"))

    def test_byte_page_serves_logs_member_inside_logs_root(self):
        response = self._call(file="logs/host_log.txt", byte_offset=0, byte_limit=5)

        data, content = self._page(response)

        self.assertEqual(content, b"host ")
        self.assertEqual(data["file"], "logs/host_log.txt")
        self.assertEqual(
            data["sha256"], hashlib.sha256(self.log_file.read_bytes()).hexdigest()
        )

    def test_byte_page_refuses_members_outside_the_selected_report_root(self):
        outside = self.suite_root / "results" / "outside-log.txt"
        outside.write_bytes(b"outside the logs root")
        os.symlink(outside, self.logs_dir / "linked-log.txt")
        secret = Path(self._tmp.name) / "secret.txt"
        secret.write_bytes(b"outside payload")
        os.symlink(secret, self.result_dir / "linked.bin")

        # 注册扫描即使放行，分页仍只以本次选中报告的 result/logs 根为界。
        with patch.object(
            files_api, "_is_registered_report_file_path", return_value=True
        ):
            sibling = self._call(file="../2026.07.21_09.00.00/sibling.bin", byte_offset=0)
            escaped_log = self._call(file="logs/linked-log.txt", byte_offset=0)
            escaped_link = self._call(file="linked.bin", byte_offset=0)

        for response in (sibling, escaped_log, escaped_link):
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("content", json.loads(response.body))
        body = b"".join(
            response.body for response in (sibling, escaped_log, escaped_link)
        )
        self.assertNotIn(b"sibling report evidence", body)
        self.assertNotIn(b"outside the logs root", body)
        self.assertNotIn(b"outside payload", body)

    def test_byte_page_refuses_a_disappeared_member_with_typed_404(self):
        os.remove(self.report_file)
        # isfile 仍在授权后被满足的场景：打开阶段才发现成员已消失。
        with patch("features.reports.files_api.os.path.isfile", return_value=True):
            response = self._call(byte_offset=0)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(payload["code"], "NOT_FOUND")
        self.assertNotIn(str(self.result_dir), response.body.decode("utf-8"))

    def test_byte_page_reports_unreadable_member_as_dependency_failure(self):
        with patch.object(
            files_api,
            "_open_report_member",
            side_effect=PermissionError("permission denied: /srv/secret/report.bin"),
        ), self.assertLogs(files_api.logger, level="ERROR"):
            response = self._call(byte_offset=0)

        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["code"], "DEPENDENCY_UNAVAILABLE")
        self.assertNotIn("/srv/secret", response.body.decode("utf-8"))

    def test_byte_page_requires_a_selected_report(self):
        missing_report = self._call(report_timestamp=None, report_id=None)
        unknown_timestamp = self._call(byte_offset=0, selected=None)

        self.assertEqual(missing_report.status_code, 400)
        self.assertEqual(json.loads(missing_report.body)["code"], "MALFORMED_REQUEST")
        self.assertEqual(unknown_timestamp.status_code, 404)
        self.assertNotIn(b"content", unknown_timestamp.body)

    def test_byte_page_keeps_reports_read_scope_and_account_access(self):
        scope_denied = SimpleNamespace(
            role="agent",
            resource_owner_id=CURRENT_USER.resource_owner_id,
            has_permission=lambda _scope: False,
        )
        with patch(
            "features.reports.files_api.require_authenticated_user",
            return_value=scope_denied,
        ):
            denied_scope = self._call(byte_offset=0)
        wrong_owner = self._call(byte_offset=0, accessible=False)

        self.assertEqual(denied_scope.status_code, 403)
        self.assertEqual(json.loads(denied_scope.body)["code"], "FORBIDDEN")
        self.assertIn("reports.read", denied_scope.body.decode("utf-8"))
        self.assertEqual(wrong_owner.status_code, 404)
        self.assertNotIn(b"content", wrong_owner.body)

    def test_byte_page_switches_are_mutually_exclusive(self):
        with patch(
            "features.reports.files_api.create_local_report_bundle"
        ) as bundle:
            with_raw = self._call(byte_offset=0, raw=True)
            with_zip = self._call(byte_offset=0, download=True)
            without_file = self._call(byte_offset=0, file=None)

        for response in (with_raw, with_zip, without_file):
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.body)["code"], "MALFORMED_REQUEST")
        bundle.assert_not_called()

    def test_expected_digest_needs_a_byte_page_and_canonical_hex(self):
        without_page = self._call(expected_sha256=self.digest)
        with_raw = self._call(raw=True, expected_sha256=self.digest)
        short = self._call(byte_offset=0, expected_sha256="abc")
        padded = self._call(byte_offset=0, expected_sha256=self.digest + "00")
        blank = self._call(byte_offset=0, expected_sha256="")

        for response in (without_page, with_raw, short, padded, blank):
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.body)["code"], "MALFORMED_REQUEST")

    def test_directory_preview_discloses_truncation_and_pages_all_members(self):
        for number in range(105):
            (self.result_dir / f"evidence-{number:03}.txt").write_bytes(b"evidence")
        preview = json.loads(self._call(file=None).body)
        self.assertFalse(preview["coverage"]["response_complete"])
        self.assertEqual(preview["coverage"]["next_directory_offset"], 0)
        first = json.loads(self._call(file=None, directory_offset=0, directory_limit=50).body)
        self.assertEqual(first["coverage"]["total_files"], 107)
        self.assertEqual(first["coverage"]["next_directory_offset"], 50)
        files = list(first["files"])
        offset = first["coverage"]["next_directory_offset"]
        while offset is not None:
            page = json.loads(self._call(
                file=None, directory_offset=offset, directory_limit=50,
                expected_directory_sha256=first["directory_sha256"],
            ).body)
            files.extend(page["files"])
            offset = page["coverage"]["next_directory_offset"]
        self.assertEqual(len({item["file"] for item in files}), 107)
        self.assertIn("logs/host_log.txt", [item["file"] for item in files])
        self.assertTrue(all("path" not in item for item in files))

    def test_directory_continuation_requires_matching_metadata_digest(self):
        first = json.loads(self._call(file=None, directory_offset=0, directory_limit=1).body)
        self.assertEqual(self._call(file=None, directory_offset=1).status_code, 400)
        (self.result_dir / "new.txt").write_bytes(b"new")
        changed = self._call(
            file=None, directory_offset=1,
            expected_directory_sha256=first["directory_sha256"],
        )
        self.assertEqual(changed.status_code, 409)

    def test_directory_page_rejects_member_and_unauthorized_access(self):
        self.assertEqual(self._call(directory_offset=0).status_code, 400)
        self.assertEqual(self._call(file=None, directory_offset=0, accessible=False).status_code, 404)

    def test_legacy_modes_are_untouched_by_the_page_switches(self):
        preview = self._call()
        listing = self._call(file=None)

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(
            json.loads(preview.body)["content"],
            self.PAYLOAD.decode("utf-8", errors="replace"),
        )
        self.assertNotIn("coverage", preview.body.decode("utf-8"))
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(
            [item["file"] for item in json.loads(listing.body)["files"]],
            ["device_info.bin", "logs/host_log.txt"],
        )


class ReportFileBytePageRouteTests(unittest.TestCase):
    """Exercise byte_offset through the registered HTTP route."""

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
        self.report_timestamp = result_dir.name
        report = {
            "report_id": "rep-route",
            "timestamp": result_dir.name,
            "result_dir": str(result_dir),
            "owner_id": CURRENT_USER.id,
        }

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

    def _get(self, **overrides):
        params = {"report_timestamp": self.report_timestamp, "file": self.report_file.name}
        params.update(overrides)
        return self.client.get("/api/reports/download", params=params)

    def test_route_pages_exact_bytes_across_requests(self):
        first = self._get(byte_offset=0, byte_limit=10)
        second = self._get(byte_offset=10, expected_sha256=self.digest.upper())

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            base64.b64decode(first.json()["data"]["content"]), self.PAYLOAD[:10]
        )
        self.assertEqual(
            base64.b64decode(second.json()["data"]["content"]), self.PAYLOAD[10:]
        )
        self.assertEqual(first.json()["data"]["report_id"], "rep-route")
        self.assertTrue(second.json()["data"]["coverage"]["response_complete"] is False)
        self.assertNotIn("etag", first.headers)
        self.assertEqual(first.headers["content-type"], "application/json")

    def test_route_rejects_malformed_page_values_before_the_handler(self):
        negative = self._get(byte_offset=-1)
        oversized = self._get(byte_offset=0, byte_limit=256 * 1024 + 1)
        zero_limit = self._get(byte_offset=0, byte_limit=0)
        textual = self._get(byte_offset="abc")

        for response in (negative, oversized, zero_limit, textual):
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(base64.b64encode(self.PAYLOAD).decode("ascii"), response.text)

    def test_route_declares_the_page_switches_as_optional_query_parameters(self):
        parameters = {
            item["name"]: item
            for item in self.app.openapi()["paths"]["/api/reports/download"]["get"]["parameters"]
        }

        offset = parameters["byte_offset"]
        self.assertEqual(offset["in"], "query")
        self.assertFalse(offset["required"])
        self.assertIn({"type": "integer", "minimum": 0}, offset["schema"]["anyOf"])
        self.assertIn({"type": "null"}, offset["schema"]["anyOf"])
        limit = parameters["byte_limit"]["schema"]
        self.assertEqual(
            {key: limit[key] for key in ("type", "minimum", "maximum", "default")},
            {"type": "integer", "minimum": 1, "maximum": 256 * 1024, "default": 256 * 1024},
        )
        self.assertEqual(parameters["expected_sha256"]["in"], "query")
        self.assertFalse(parameters["expected_sha256"]["required"])


if __name__ == "__main__":
    unittest.main()
