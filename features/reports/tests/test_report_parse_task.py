"""Saved report parses are executor-owned tasks with a reclaimable checkpoint."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from features.reports.service import TestReportManager
from features.reports.task_contract import (
    DEVICE_LOG_VERSION,
    PARSER_VERSION,
    ReportParseTracker,
    compute_report_input_digests,
)
from foundation.storage.database import connect_sqlite
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry, TaskRegistryError
from foundation.web.error_model import ApiError


_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Result suite_name="GTS" suite_version="16.1_r2" build_version_release="16" devices="c3d9b8674f4b94f6">
  <Build build_version_release="16" suite_version="16.1_r2" device_serial="c3d9b8674f4b94f6" />
  <Summary pass="1" failed="0" />
  <Module name="GtsSampleTestCases">
    <TestCase name="com.google.android.gts.SampleTest">
      <Test name="testOk" result="pass" />
    </TestCase>
  </Module>
</Result>
"""


class ReportParseTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.registry = TaskRegistry(Path(self.temp.name) / 'tasks.db')
        bind_task_registry(self.registry)

    def tearDown(self):
        bind_task_registry(None)
        self.temp.cleanup()

    def test_upload_parse_completes_without_a_resumable_checkpoint(self):
        tracker = ReportParseTracker(
            'owner-a',
            'actor-a',
            'upload-1',
            '/tmp/upload',
            resumable_checkpoint=False,
        )
        tracker.open()
        tracker.complete()
        stored = self.registry.get(tracker.execution.task_id, owner_id='owner-a')
        self.assertEqual(stored.status, 'completed')
        self.assertEqual(
            [event['status'] for event in self.registry.events(stored.task_id, owner_id='owner-a')],
            ['queued', 'parsing', 'completed'],
        )

    def test_registered_report_requires_explicit_identity(self):
        for owner, actor, report_id in (
            ('', 'actor-a', 'report'),
            ('owner-a', '', 'report'),
            ('owner-a', 'actor-a', ''),
        ):
            with self.assertRaises(ApiError):
                ReportParseTracker(owner, actor, report_id, '/tmp/report').open()
        self.assertEqual(self.registry.count_open('report_parse'), 0)

    def test_live_checkpoint_cannot_spawn_another_attempt(self):
        tracker = ReportParseTracker('owner-a', 'actor-a', 'live-report', '/tmp/report')
        tracker.open()
        try:
            tracker.checkpoint({'total': 1})
            with self.assertRaises(ApiError):
                ReportParseTracker('owner-a', 'actor-a', 'live-report', '/tmp/report').open()
            self.assertEqual(self.registry.count_open('report_parse'), 1)
        finally:
            tracker.fail('test_cleanup')

    def test_checkpoint_can_be_reclaimed_by_the_same_actor(self):
        tracker = ReportParseTracker('owner-a', 'actor-a', 'report-1', '/tmp/report-1')
        tracker.open()
        tracker.checkpoint({'total': 2, 'pass': 1, 'failed': 1})
        task_id = tracker.execution.task_id
        old = tracker.execution.execution
        tracker.execution._stop_heartbeat()
        with connect_sqlite(self.registry.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE tasks SET process_id=?, process_start=? WHERE task_id=?',
                ('999999999', '1', task_id),
            )
        self.assertEqual(self.registry.reconcile_interrupted(kind='report_parse'), [])
        resumed = ReportParseTracker('owner-a', 'actor-a', 'report-1', '/tmp/report-1')
        resumed.open()
        self.assertEqual(resumed.execution.task_id, task_id)
        self.assertEqual(resumed.execution.execution.generation, 2)
        with self.assertRaisesRegex(TaskRegistryError, 'execution fence'):
            self.registry.update(task_id, execution=old, owner_id='owner-a', status='completed')
        resumed.complete()
        stored = self.registry.get(task_id, owner_id='owner-a')
        self.assertEqual(stored.status, 'completed')
        self.assertEqual(stored.actor_id, 'actor-a')
        self.assertEqual(stored.result['summary'], {'total': 2, 'pass': 1, 'failed': 1})
        self.assertEqual(stored.result['report_id'], 'report-1')
        self.assertEqual(stored.result['parser_version'], PARSER_VERSION)
        self.assertEqual(stored.result['device_log_version'], DEVICE_LOG_VERSION)
        self.assertIn('summary_ready', stored.result['stage_artifacts'])

    def test_lost_execution_cannot_return_success(self):
        tracker = ReportParseTracker('owner-a', 'actor-a', 'report-2', '/tmp/report-2')
        tracker.open()
        tracker.checkpoint({'total': 1, 'pass': 1, 'failed': 0})
        task_id = tracker.execution.task_id
        tracker.execution._stop_heartbeat()
        tracker.execution.engaged = False
        for operation in (tracker.complete, tracker.begin_device_log):
            with self.assertRaises(ApiError):
                operation()
        with self.assertRaises(ApiError):
            tracker.checkpoint({})
        self.assertEqual(self.registry.get(task_id, owner_id='owner-a').status, 'summary_ready')

    def test_cancelled_upload_closes_only_after_owned_work_exits(self):
        tracker = ReportParseTracker(
            'owner-a',
            'actor-a',
            'upload-1',
            '/tmp/upload-1',
            resumable_checkpoint=False,
        )
        tracker.open()
        task_id = tracker.execution.task_id
        tracker.cancel_after_exit()
        record = self.registry.get(task_id, owner_id='owner-a')
        self.assertEqual(record.status, 'cancelled')
        self.assertFalse(tracker.execution.engaged)
        self.assertEqual(
            [event['status'] for event in self.registry.events(task_id, owner_id='owner-a')],
            ['queued', 'parsing', 'stopping', 'cancelled'],
        )

    def test_saved_report_parse_records_device_log_phase(self):
        report_name = '2026.03.07_08.49.59.870_8298'
        with TemporaryDirectory() as tmp:
            suite = Path(tmp) / 'android-gts'
            result_dir = suite / 'results' / report_name
            log_dir = suite / 'logs' / report_name / 'inv_sample'
            result_dir.mkdir(parents=True)
            log_dir.mkdir(parents=True)
            (result_dir / 'test_result.xml').write_text(_XML, encoding='utf-8')
            (result_dir / 'invocation_summary.txt').write_text(
                f'LOG DIRECTORY : {log_dir.parent}\n',
                encoding='utf-8',
            )
            (log_dir / 'device_logcat_test_sample.txt').write_text(
                'FATAL EXCEPTION: main\njava.lang.RuntimeException: boom\n',
                encoding='utf-8',
            )
            manager = TestReportManager()
            manager.test_report_db = Mock()
            manager.test_report_db.get_report_by_timestamp.return_value = {
                'timestamp': 'saved-1',
                'report_id': 'report-9',
                'owner_id': 'owner-a',
                'report_name': report_name,
                'source_timestamp': report_name,
                'result_dir': str(result_dir),
            }
            result = manager.analyze_report(
                'saved-1',
                owner_id='owner-a',
                actor_id='actor-a',
                task_owner_id='owner-a',
            )
        self.assertIsNotNone(result)
        records = self.registry.list_tasks(owner_id='owner-a', kind='report_parse')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, 'completed')
        self.assertEqual(records[0].actor_id, 'actor-a')
        statuses = [event['status'] for event in self.registry.events(records[0].task_id, owner_id='owner-a')]
        self.assertEqual(
            statuses,
            ['queued', 'parsing', 'summary_ready', 'reading_device_log', 'completed'],
        )
        self.assertEqual(records[0].payload['parser_version'], PARSER_VERSION)
        self.assertEqual(records[0].payload['device_log_version'], DEVICE_LOG_VERSION)
        self.assertIn('result:test_result.xml', records[0].payload['input_digests'])
        self.assertIn('device_log_sha256', records[0].result['stage_artifacts']['reading_device_log'])

    def _simulate_dead_executor(self, task_id: str) -> None:
        with connect_sqlite(self.registry.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE tasks SET process_id=?, process_start=? WHERE task_id=?',
                ('999999999', '1', task_id),
            )

    def test_changed_files_at_same_result_dir_invalidate_checkpoint_and_reparse(self):
        result_dir = Path(self.temp.name) / 'same-dir'
        result_dir.mkdir()
        (result_dir / 'test_result.xml').write_text(_XML, encoding='utf-8')
        first = ReportParseTracker('owner-a', 'actor-a', 'report-same', str(result_dir))
        first.open()
        first.checkpoint({'total': 1, 'pass': 1, 'failed': 0})
        first_id = first.execution.task_id
        first.execution._stop_heartbeat()
        self._simulate_dead_executor(first_id)

        # Mutate underlying input XML at the exact same result_dir path.
        (result_dir / 'test_result.xml').write_text(_XML.replace('pass="1"', 'pass="2"'), encoding='utf-8')
        reopened = ReportParseTracker('owner-a', 'actor-a', 'report-same', str(result_dir))
        reopened.open()
        self.assertEqual(reopened.invalidated_checkpoint_task_id, first_id)
        self.assertNotEqual(reopened.execution.task_id, first_id)
        self.assertEqual(reopened.execution.execution.generation, 1)
        self.assertEqual(self.registry.get(first_id, owner_id='owner-a').status, 'failed')
        self.assertEqual(
            self.registry.get(reopened.execution.task_id, owner_id='owner-a').payload['input_digests'],
            compute_report_input_digests(result_dir),
        )
        reopened.complete()

    def test_version_or_stage_metadata_drift_invalidates_checkpoint(self):
        result_dir = Path(self.temp.name) / 'version-dir'
        result_dir.mkdir()
        (result_dir / 'test_result.xml').write_text(_XML, encoding='utf-8')
        first = ReportParseTracker('owner-a', 'actor-a', 'report-ver', str(result_dir))
        first.open()
        first.checkpoint({'total': 1, 'pass': 1, 'failed': 0})
        first_id = first.execution.task_id
        first.execution._stop_heartbeat()
        self._simulate_dead_executor(first_id)

        bumped = ReportParseTracker(
            'owner-a',
            'actor-a',
            'report-ver',
            str(result_dir),
            parser_version='report-parser/999',
        )
        bumped.open()
        self.assertEqual(bumped.invalidated_checkpoint_task_id, first_id)
        self.assertNotEqual(bumped.execution.task_id, first_id)
        bumped.complete()

        # Tampered/corrupted stage artifact metadata must also invalidate on resume.
        second = ReportParseTracker('owner-a', 'actor-a', 'report-corrupt', str(result_dir))
        second.open()
        second.checkpoint({'total': 1, 'pass': 1, 'failed': 0})
        second_id = second.execution.task_id
        second.execution._stop_heartbeat()
        self._simulate_dead_executor(second_id)
        with connect_sqlite(self.registry.path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                'UPDATE tasks SET result_json=? WHERE task_id=?', ('{"report_id": "report-corrupt"}', second_id)
            )
        fresh = ReportParseTracker('owner-a', 'actor-a', 'report-corrupt', str(result_dir))
        fresh.open()
        self.assertEqual(fresh.invalidated_checkpoint_task_id, second_id)
        self.assertNotEqual(fresh.execution.task_id, second_id)
        fresh.complete()

    def test_suite_log_directory_reclaims_its_checkpoint_after_the_executor_dies(self):
        from features.reports.analysis_api import open_suite_log_parse

        directory = Path(self.temp.name) / 'suite-logs'
        directory.mkdir()
        (directory / 'host_log_1.txt').write_text('sample\n', encoding='utf-8')
        first = open_suite_log_parse('owner-a', 'actor-a', str(directory))
        task_id = first.execution.task_id
        self.assertEqual(first.execution.status, 'summary_ready')
        self.assertTrue(str(first.report_id).startswith('suite-log:'))
        first.execution._stop_heartbeat()
        self._simulate_dead_executor(task_id)
        self.assertEqual(self.registry.reconcile_interrupted(kind='report_parse'), [])

        other = Path(self.temp.name) / 'other-logs'
        other.mkdir()
        (other / 'host_log_1.txt').write_text('sample\n', encoding='utf-8')
        unrelated = open_suite_log_parse('owner-a', 'actor-a', str(other))
        self.assertNotEqual(unrelated.execution.task_id, task_id)
        unrelated.fail('test_cleanup')

        second = open_suite_log_parse('owner-a', 'actor-a', str(directory))
        self.assertEqual(second.execution.task_id, task_id)
        self.assertEqual(second.execution.execution.generation, 2)
        second.complete()
        self.assertEqual(self.registry.get(task_id, owner_id='owner-a').status, 'completed')
        finished = open_suite_log_parse('owner-a', 'actor-a', str(directory))
        self.assertNotEqual(finished.execution.task_id, task_id)
        finished.fail('test_cleanup')

    def test_upload_parse_reclaims_its_checkpoint_after_the_executor_dies(self):
        import asyncio
        import io
        from unittest.mock import patch

        from starlette.datastructures import UploadFile
        from starlette.requests import Request

        from features.auth import CurrentUser
        from features.reports import analysis_api
        from features.reports.api_helpers import AnalysisMode
        from features.reports.archive import ReportAnalyzer

        class ExecutorDied(BaseException):
            """Process death. It must not run the request's failure handler."""

        request = Request({"type": "http", "headers": []})
        request.state.current_user = CurrentUser(id="owner-a", username="owner-a", role="user")
        observed: dict[str, object] = {"calls": 0}
        original = ReportAnalyzer.analyze_file

        def analyze(analyzer, path):
            observed["calls"] = int(observed["calls"]) + 1
            if observed["calls"] == 1:
                records = self.registry.list_tasks(owner_id="owner-a", kind="report_parse")
                observed["records"] = [
                    (record.task_id, record.status, str(record.payload.get("report_id") or ""))
                    for record in records
                ]
                raise ExecutorDied("executor died during upload parse")
            return original(analyzer, path)

        def uploaded():
            return UploadFile(filename="report.xml", file=io.BytesIO(_XML.encode("utf-8")))

        with (
            patch.object(analysis_api, "runtime_tmp_root", return_value=Path(self.temp.name)),
            patch.object(ReportAnalyzer, "analyze_file", analyze),
        ):
            with self.assertRaises(ExecutorDied):
                asyncio.run(analysis_api.analyze_reports(
                    request=request,
                    mode=AnalysisMode.UPLOAD,
                    file=uploaded(),
                ))
            ready = [
                item for item in observed["records"]
                if item[1] == "summary_ready" and item[2].startswith("upload:")
            ]
            self.assertEqual(len(ready), 1)
            task_id = ready[0][0]
            self._simulate_dead_executor(task_id)
            stored = self.registry.get(task_id, owner_id="owner-a")
            self.assertEqual(stored.status, "summary_ready")
            durable = Path(stored.payload["result_dir"])
            self.assertTrue(durable.is_dir())
            self.assertTrue(any(durable.iterdir()))
            response = asyncio.run(analysis_api.analyze_reports(
                request=request,
                mode=AnalysisMode.UPLOAD,
                file=uploaded(),
            ))

        self.assertEqual(response.status_code, 200)
        reclaimed = self.registry.get(task_id, owner_id="owner-a")
        self.assertEqual(reclaimed.status, "completed")
        self.assertEqual(reclaimed.attempt, 2)
        self.assertEqual(
            [record.task_id for record in self.registry.list_tasks(owner_id="owner-a", kind="report_parse")],
            [task_id],
        )

    def test_analyze_report_requires_explicit_actor(self):
        manager = TestReportManager()
        with self.assertRaises(ApiError) as err:
            manager.analyze_report('missing-ts', owner_id='owner-a', actor_id='')
        self.assertEqual(err.exception.status_code, 403)


if __name__ == '__main__':
    unittest.main()
