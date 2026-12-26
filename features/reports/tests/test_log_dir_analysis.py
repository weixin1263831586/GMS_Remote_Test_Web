import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from bootstrap.application import create_app
from features.reports.analysis_api import _resolve_suite_log_dir


class ResolveSuiteLogDirTests(unittest.TestCase):
    """Path resolution + boundary checks for the suite log-dir analyzer."""

    def _config(self, suites_path: str) -> dict:
        return {"suites_path": suites_path}

    def test_resolves_relative_path_inside_suite(self):
        with TemporaryDirectory() as tmp:
            suite_root = str(Path(tmp) / "android-vts" / "android-vts")
            abs_path, err = _resolve_suite_log_dir(
                f"{suite_root}/tools",
                "logs/2026.06.25_10.57.05",
                self._config(tmp),
            )
            self.assertIsNone(err)
            self.assertEqual(abs_path, f"{suite_root}/logs/2026.06.25_10.57.05")

    def test_rejects_parent_traversal(self):
        with TemporaryDirectory() as tmp:
            _abs, err = _resolve_suite_log_dir(
                f"{tmp}/android-vts/tools",
                "../../../etc",
                self._config(tmp),
            )
            self.assertEqual(err, "非法路径")

    def test_rejects_path_outside_suites_root(self):
        with TemporaryDirectory() as tmp:
            _abs, err = _resolve_suite_log_dir(
                "/opt/secret/tools",
                "logs",
                self._config(tmp),
            )
            self.assertEqual(err, "测试套件不在配置的套件目录内")

    def test_rejects_non_absolute_suite_path(self):
        _abs, err = _resolve_suite_log_dir(
            "relative/android-vts/tools",
            "logs",
            self._config("/tmp"),
        )
        self.assertEqual(err, "无效的测试套件路径")

    def test_fail_closed_when_suites_path_unconfigured(self):
        """suites_path 为空时必须 fail-closed 拒绝，绝不退化为无边界校验。"""
        with TemporaryDirectory() as tmp:
            for config in ({}, {"suites_path": ""}, {"suites_path": "   "}):
                _abs, err = _resolve_suite_log_dir(
                    f"{tmp}/android-vts/tools", "logs", config
                )
                self.assertEqual(err, "尚未配置测试套件根目录")
                self.assertEqual(_abs, "")

    def test_expands_home_in_configured_suites_path(self):
        suite_root = Path.home() / "GMS-Suite" / "android-vts" / "android-vts"
        abs_path, err = _resolve_suite_log_dir(
            f"{suite_root}/tools",
            "logs/2026.06.25_10.57.05",
            {"suites_path": "~/GMS-Suite"},
        )
        self.assertIsNone(err)
        self.assertEqual(
            abs_path,
            str(suite_root / "logs" / "2026.06.25_10.57.05"),
        )


class AnalyzeLogDirEndpointTests(unittest.TestCase):
    """End-to-end: a real logs/<timestamp>/inv_*/host_log_*.txt tree."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        # 使用隔离的认证数据库。
        from features.auth import auth_service
        self._orig_auth_db = auth_service.db_path
        auth_service.db_path = Path(self.tmp.name) / "platform_auth.sqlite3"
        auth_service._initialized = False
        self.suite_root = Path(self.tmp.name) / "android-vts-17_r1" / "android-vts"
        logs_dir = self.suite_root / "logs" / "2026.06.25_10.57.05" / "inv_123"
        logs_dir.mkdir(parents=True)
        # 构造解析器可接受的最小 host_log。
        (logs_dir / "host_log_111.txt").write_text(
            "07-01 10:00:00 I/Test: sample host log line\n", encoding="utf-8"
        )

        # Point suites_path at the temp root so the boundary check passes.
        from features.reports import analysis_api
        from foundation.config import config_manager as _cm
        config_values = {
            **(_cm.load_config() or {}),
            "suites_path": str(self.tmp.name),
        }
        self._config_load_patch = patch.object(
            analysis_api.config_manager,
            "load_config",
            return_value=config_values,
        )
        self._config_load_patch.start()
        self.client = TestClient(create_app())
        # The endpoint is auth-gated like all /api routes; create + log in an
        # admin so the requests pass the gate.
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "strongpass1"},
        )
        owner_id = setup.json()["user"]["id"]
        self.owner_id = owner_id

        class OwnedReportStore:
            @staticmethod
            def get_report_by_timestamp(
                timestamp,
                *,
                owner_id=None,
                include_all=False,
            ):
                if timestamp != "2026.06.25_10.57.05":
                    return None
                if not include_all and owner_id != owner_id_value:
                    return None
                return {
                    "report_id": "report-log-dir-test",
                    "timestamp": timestamp,
                    "owner_id": owner_id_value,
                }

        owner_id_value = owner_id

        self._report_store_patch = patch(
            "features.reports.analysis_api.test_report_db",
            OwnedReportStore(),
        )
        self._report_store_patch.start()

    def tearDown(self):
        self._report_store_patch.stop()
        self.client.close()
        self._config_load_patch.stop()
        from features.auth import auth_service
        auth_service.db_path = self._orig_auth_db
        auth_service._initialized = False
        self.tmp.cleanup()

    def test_analyzes_real_log_folder(self):
        resp = self.client.post(
            "/api/reports/analyze-log-dir",
            data={
                "suite_path": f"{self.suite_root}/tools",
                "path": "logs/2026.06.25_10.57.05",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["mode"], "suite_log_dir")
        self.assertEqual(body["data"]["report_type"], "log")
        self.assertEqual(body["data"]["report_name"], "2026.06.25_10.57.05")

    def test_suite_log_analysis_registers_account_owned_task(self):
        from foundation.task_runtime.mirror import bind_task_registry, bound_task_registry
        from foundation.task_runtime.registry import TaskRegistry

        registry = TaskRegistry(Path(self.tmp.name) / "report-tasks.sqlite3")
        previous = bound_task_registry()
        bind_task_registry(registry)
        try:
            response = self.client.post(
                "/api/reports/analyze-log-dir",
                data={
                    "suite_path": f"{self.suite_root}/tools",
                    "path": "logs/2026.06.25_10.57.05",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            records = registry.list_tasks(owner_id=self.owner_id, kind="report_parse")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].actor_id, self.owner_id)
            self.assertEqual(records[0].status, "completed")
            self.assertTrue(str(records[0].payload["report_id"]).startswith("suite-log:"))
            self.assertEqual(
                [event["status"] for event in registry.events(records[0].task_id, owner_id=self.owner_id)],
                ["queued", "parsing", "summary_ready", "completed"],
            )
        finally:
            bind_task_registry(previous)

    def test_authenticated_user_can_analyze_unregistered_manual_run(self):
        """手工 tradefed run 未注册报告时，套件日志目录分析不应 404。"""

        class EmptyReportStore:
            @staticmethod
            def get_report_by_timestamp(*_args, **_kwargs):
                return None

        with patch(
            "features.reports.analysis_api.test_report_db", EmptyReportStore()
        ):
            resp = self.client.post(
                "/api/reports/analyze-log-dir",
                data={
                    "suite_path": f"{self.suite_root}/tools",
                    "path": "logs/2026.06.25_10.57.05",
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["mode"], "suite_log_dir")
        self.assertEqual(body["data"]["report_type"], "log")

    def test_multi_file_upload_keeps_host_module_listener_prefix(self):
        """XML plus host_log uploaded together must not drop the original log."""
        from features.reports.tests.test_analysis_agent import HOST_LOG_ONE, TEST_XML

        response = self.client.post(
            "/api/reports/analyze",
            data={"mode": "upload"},
            files=[
                ("files[]", ("test_result.xml", TEST_XML, "application/xml")),
                ("files[]", ("host_log_3164372127909839935.txt",
                            HOST_LOG_ONE, "text/plain")),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertTrue(result["success"], result)
        report = result["data"]
        self.assertEqual(report["summary"]["fail"], 1)
        self.assertEqual(len(report["analysis_sources"]["host_logs"]), 1)
        self.assertEqual(
            report["failures"][0]["name"],
            "com.google.android.gts.SampleTest#testFailure",
        )
        self.assertTrue(report["failures"][0]["raw_log"].startswith(
            "03-07 08:50:02 I/ModuleListener: FAILURE:"
        ))

    def test_multi_file_upload_rejects_incomplete_scan_with_explicit_reason(self):
        """An XML at the end must not be silently skipped by max_files."""
        from features.reports.analysis_agent import ReportAnalysisAgent
        from features.reports.tests.test_analysis_agent import TEST_XML

        with patch(
            "features.reports.analysis_api.ReportAnalysisAgent",
            side_effect=lambda **kwargs: ReportAnalysisAgent(max_files=1, **kwargs),
        ):
            response = self.client.post(
                "/api/reports/analyze",
                data={"mode": "upload"},
                files=[
                    ("files[]", ("noise.log", "not a report", "text/plain")),
                    ("files[]", ("test_result.xml", TEST_XML, "application/xml")),
                ],
            )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("不完整", response.text)
        self.assertIn("1 个上限", response.text)

    def test_saved_report_returns_scan_limit_reason(self):
        from unittest.mock import Mock

        from features.reports import analysis_api
        from features.reports.analysis_agent import ReportAnalysisAgent

        report = {"report_id": "saved-id", "timestamp": "test-run", "result_dir": str(self.suite_root)}
        store = Mock()
        store.get_report.return_value = report
        with (
            patch.object(analysis_api, "test_report_db", store),
            patch.object(analysis_api.test_report_manager, "test_report_db", store),
            patch("features.reports.service.ReportAnalysisAgent",
                  side_effect=lambda **kwargs: ReportAnalysisAgent(max_files=0, **kwargs)),
        ):
            response = self.client.post("/api/reports/analyze", data={"mode": "saved", "report_id": "saved-id"})
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("不完整", response.text)

    def test_returns_clear_error_when_dir_not_local(self):
        resp = self.client.post(
            "/api/reports/analyze-log-dir",
            data={
                "suite_path": f"{self.suite_root}/tools",
                "path": "logs/does_not_exist",
            },
        )
        self.assertEqual(resp.status_code, 400)
        body = resp.json()
        self.assertFalse(body["success"])
        self.assertNotIn(str(self.suite_root), resp.text)

    def test_anonymous_development_mode_can_analyze_local_log_folder(self):
        self.client.cookies.clear()
        with patch.dict(
            "os.environ",
            {"GMS_ENV": "development", "GMS_AUTH_REQUIRED": "false"},
        ):
            resp = self.client.post(
                "/api/reports/analyze-log-dir",
                data={
                    "suite_path": f"{self.suite_root}/tools",
                    "path": "logs/2026.06.25_10.57.05",
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["success"])

    def test_optional_admin_session_does_not_require_deleted_report_index(self):
        class EmptyReportStore:
            @staticmethod
            def get_report_by_timestamp(*_args, **_kwargs):
                return None

        with patch(
            "features.reports.analysis_api.test_report_db", EmptyReportStore()
        ), patch.dict(
            "os.environ",
            {"GMS_ENV": "development", "GMS_AUTH_REQUIRED": "false"},
        ):
            resp = self.client.post(
                "/api/reports/analyze-log-dir",
                data={
                    "suite_path": f"{self.suite_root}/tools",
                    "path": "logs/2026.06.25_10.57.05",
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["success"])


if __name__ == "__main__":
    unittest.main()
