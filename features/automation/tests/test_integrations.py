import hashlib
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tests.support.cluster_doubles import service_double


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json_data = json_data or {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")


class FakeSession:
    def __init__(self):
        self.calls = []
        self.auth = None
        self.verify = True
        self.headers = {}
        self.responses = []

    def queue(self, response):
        self.responses.append(response)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)


class _JenkinsSessionStub:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass


class JenkinsClientTests(unittest.TestCase):
    def test_only_owned_session_is_closed_after_failed_request(self):
        from features.automation.jenkins_client import JenkinsClient

        config = {'base_url': 'http://jenkins', 'crumb': False}
        with patch('features.automation.jenkins_client.create_http_session') as factory:
            factory.return_value.post.side_effect = OSError('request failed')
            with self.assertRaisesRegex(OSError, 'request failed'), JenkinsClient(config) as client:
                client.trigger_build('build')
            factory.return_value.close.assert_called_once()

        with patch('features.automation.jenkins_client.create_http_session') as factory:
            with JenkinsClient(config, session=factory.return_value):
                pass
            factory.assert_not_called()
            factory.return_value.close.assert_not_called()

    def test_trigger_build_uses_jenkins_queue_location(self):
        from features.automation.jenkins_client import JenkinsClient

        session = FakeSession()
        session.queue(FakeResponse(json_data={"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"}))
        session.queue(FakeResponse(status_code=201, headers={"Location": "http://jenkins/queue/item/9/"}))
        client = JenkinsClient(
            {"base_url": "http://jenkins/", "username": "user", "api_token": "token", "verify_ssl": False},
            session=session,
        )

        result = client.trigger_build("GMS_JOB", {"GERRIT_CHANGE": "123"})

        self.assertEqual(result["success"], True)
        self.assertEqual(result["queue_url"], "http://jenkins/queue/item/9/")
        self.assertEqual(session.auth, ("user", "token"))
        self.assertEqual(session.verify, False)
        self.assertEqual(session.calls[1][0], "POST")
        self.assertIn("/job/GMS_JOB/buildWithParameters", session.calls[1][1])

    def test_poll_build_and_select_artifact(self):
        from features.automation.jenkins_client import JenkinsClient

        session = FakeSession()
        session.queue(FakeResponse(json_data={
            "building": False,
            "result": "SUCCESS",
            "url": "http://jenkins/job/GMS_JOB/12/",
            "artifacts": [
                {"relativePath": "logs/console.txt"},
                {"relativePath": "out/update.img"},
            ],
        }))
        client = JenkinsClient({"base_url": "http://jenkins"}, session=session)

        build = client.get_build("GMS_JOB", "12")
        artifact = client.select_artifact(build, r".*update.*\.img$")

        self.assertEqual(build["success"], True)
        self.assertEqual(build["result"], "SUCCESS")
        self.assertEqual(artifact["url"], "http://jenkins/job/GMS_JOB/12/artifact/out/update.img")

    def test_build_poll_classifies_transient_status_without_following_redirects(self):
        from features.automation.jenkins_client import JenkinsClient

        for status, retry in ((503, True), (504, True), (403, False), (302, False)):
            with self.subTest(status=status):
                session = FakeSession()
                session.queue(FakeResponse(status_code=status))
                client = JenkinsClient({"base_url": "http://jenkins"}, session=session)
                result = client.get_build("GMS_JOB", "12")
                self.assertFalse(result["success"])
                self.assertEqual(result.get("retry", False), retry)
                self.assertFalse(session.calls[0][2]["allow_redirects"])

    def test_build_submission_requires_same_origin_queue_receipt(self):
        from features.automation.jenkins_client import JenkinsClient

        for location in ("", "http://elsewhere/queue/item/9/"):
            with self.subTest(location=location):
                session = FakeSession()
                session.queue(FakeResponse(status_code=201, headers={"Location": location}))
                client = JenkinsClient({"base_url": "http://jenkins", "crumb": False}, session=session)
                self.assertFalse(client.trigger_build("GMS_JOB")["success"])
                self.assertFalse(session.calls[0][2]["allow_redirects"])

    def test_cancel_queue_item_and_running_build(self):
        from features.automation.jenkins_client import JenkinsClient

        session = FakeSession()
        session.queue(FakeResponse(status_code=200))
        session.queue(FakeResponse(status_code=200))
        client = JenkinsClient(
            {"base_url": "http://jenkins", "crumb": False}, session=session
        )

        queue_result = client.cancel_queue_item("http://jenkins/queue/item/9/")
        build_result = client.cancel_build("folder/GMS_JOB", "12")

        self.assertTrue(queue_result["success"])
        self.assertEqual(session.calls[0][2]["data"], {"id": "9"})
        self.assertTrue(session.calls[0][1].endswith("/queue/cancelItem"))
        self.assertTrue(build_result["success"])
        self.assertIn("/job/folder/job/GMS_JOB/12/stop", session.calls[1][1])


class GerritTriggerTests(unittest.TestCase):
    def test_normalize_patchset_created_event_and_match_profile(self):
        from features.automation.profiles import match_profiles, normalize_gerrit_event

        event = normalize_gerrit_event({
            "type": "patchset-created",
            "change": {
                "project": "rk3576_android16",
                "branch": "master",
                "number": "123",
                "subject": "Fix GMS",
                "owner": {"email": "dev@rock-chips.com"},
            },
            "patchSet": {"number": "7", "revision": "abcdef"},
        })
        profiles = [
            {"id": "p1", "enabled": True, "gerrit": {"project_regex": "rk3576.*", "branch_regex": "master"}},
            {"id": "p2", "enabled": True, "gerrit": {"project_regex": "rk3588.*"}},
        ]

        matches = match_profiles(event, profiles)

        self.assertEqual(event["change_id"], "123")
        self.assertEqual(event["patchset"], "7")
        self.assertEqual(event["source_key"], "gerrit:rk3576_android16:123:7")
        self.assertEqual([profile["id"] for profile in matches], ["p1"])


class HttpAutomationExecutorTests(unittest.TestCase):
    def test_select_devices_rejects_adb_proxy_for_firmware_flash(self):
        from features.automation.executors import HttpAutomationExecutor

        class Repository:
            @staticmethod
            def get_reservation_by_source(_source_id):
                return None

            @staticmethod
            def list_devices(_worker_id):
                return [{
                    "id": "worker-1:ABC",
                    "serial": "ABC",
                    "state": "available",
                    "transport": "adb_proxy",
                    "properties": {},
                }]

            @staticmethod
            def reserve_devices(*_args, **_kwargs):
                raise AssertionError("ADB Proxy device must not be reserved for flashing")

        cluster = service_double(
            config=SimpleNamespace(local_worker_id="ats-worker-controller"),
            repository=Repository(),
            has_command_agent=lambda _worker_id: True,
        )
        run = {
            "id": "run_proxy_flash",
            "worker_id": "worker-1",
            "created_by": "owner-1",
            "devices_json": '[{"serial":"worker-1:ABC"}]',
            "test_plan_json": '{"worker_id":"worker-1","flash":{"mode":"firmware"}}',
        }

        with patch("features.cluster.get_cluster_service", return_value=cluster):
            result = HttpAutomationExecutor().select_devices(run)

        self.assertFalse(result["success"])
        self.assertIn("ADB Proxy devices cannot be used", result["error"])

    def test_jenkins_flash_stages_artifact_url_instead_of_using_relative_path(self):
        from features.automation.executors import HttpAutomationExecutor

        with TemporaryDirectory() as tmp:
            image = Path(tmp) / "ats_update.img"
            image.write_bytes(b"firmware")

            class StagingExecutor(HttpAutomationExecutor):
                def _stage_http_artifact(self, run, artifact_url, *, on_progress=None):
                    self.staged_url = artifact_url
                    return {"success": True, "firmware_path": str(image)}

            session = FakeSession()
            session.queue(FakeResponse(json_data={
                "success": True, "stage_id": "fw-1", "command_id": "cmd-1", "sha256": hashlib.sha256(image.read_bytes()).hexdigest()
            }))
            executor = StagingExecutor(base_url="http://127.0.0.1:5001", session=session)
            run = {
                "id": "run_jenkins",
                "artifact_path": "out/update.img",
                "artifact_url": "http://jenkins/job/gms/1/artifact/out/update.img",
                "worker_id": "worker-246",
                "device_reservation_id": "reservation-1",
                "devices_json": '[{"serial":"worker-246:ABC123"}]',
                "test_plan_json": '{"worker_id":"worker-246","jenkins":{"base_url":"http://jenkins"}}',
            }
            cluster = service_double(
                repository=SimpleNamespace(
                    renew_reservation=lambda _reservation_id: True,
                    find_correlated_command=lambda *a: None,
                )
            )
            with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
                "foundation.config.config_manager.load_config",
                return_value={"firmware_shares": {"allowed_prefixes": [tmp]}},
            ):
                result = executor.flash(run)

            self.assertTrue(result["success"])
            self.assertTrue(result["running"])
            self.assertEqual(result["command_id"], "cmd-1")
            self.assertEqual(executor.staged_url, run["artifact_url"])
            self.assertIn("/api/cluster/firmware/stage", session.calls[0][1])
            self.assertIn("multipart/form-data", session.calls[0][2]["headers"]["Content-Type"])

    def test_local_worker_flash_uses_controller_source_path_without_multipart(self):
        from features.automation.executors import HttpAutomationExecutor

        with TemporaryDirectory() as tmp:
            image = Path(tmp) / "ats_local.img"
            image.write_bytes(b"local-firmware")
            expected_sha = hashlib.sha256(b"local-firmware").hexdigest()
            session = FakeSession()
            session.queue(FakeResponse(json_data={
                "success": True, "stage_id": "fw-local", "command_id": "cmd-local", "sha256": expected_sha
            }))
            executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001", session=session)
            run = {
                "id": "run_local_fast",
                "artifact_path": str(image),
                "worker_id": "ats-worker-controller",
                "device_reservation_id": "reservation-local",
                "devices_json": '[{"serial":"ats-worker-controller:ABC123"}]',
                "test_plan_json": '{"worker_id":"ats-worker-controller"}',
            }
            cluster = service_double(
                config=SimpleNamespace(local_worker_id="ats-worker-controller"),
                repository=SimpleNamespace(
                    renew_reservation=lambda _reservation_id: True,
                    find_correlated_command=lambda *a: None,
                ),
            )
            with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
                "foundation.config.config_manager.load_config",
                return_value={"firmware_shares": {"allowed_prefixes": [tmp]}},
            ):
                result = executor.flash(run)

            self.assertTrue(result["success"])
            self.assertEqual(result["stage_id"], "fw-local")
            endpoint = session.calls[0][1]
            kwargs = session.calls[0][2]
            self.assertIn("/api/cluster/firmware/stage", endpoint)
            self.assertNotIn("Content-Type", kwargs.get("headers", {}))
            self.assertEqual(kwargs["data"]["controller_source_path"], str(image.resolve()))
            self.assertEqual(kwargs["data"]["expected_sha256"], expected_sha)

    def test_http_executor_uses_embedded_jenkins_config_and_selects_artifact(self):
        from features.automation.executors import HttpAutomationExecutor

        executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001")
        run = {
            "id": "run_jenkins",
            "jenkins_job": "GMS_BUILD",
            "jenkins_queue_url": "http://jenkins/queue/item/9/",
            "jenkins_build_number": "12",
            "test_plan_json": """
            {
              "jenkins": {
                "base_url": "http://jenkins/",
                "username": "user",
                "api_token": "token",
                "parameters": {"GERRIT_CHANGE": "123"},
                "artifact_pattern": ".*update.*\\\\.img$"
              }
            }
            """,
        }

        class FakeJenkinsClient(_JenkinsSessionStub):
            def __init__(self, config):
                self.config = config

            def trigger_build(self, job, params):
                return {"success": True, "queue_url": "http://jenkins/queue/item/9/", "job": job, "params": params}

            def get_build(self, job, number):
                return {
                    "success": True,
                    "job": job,
                    "build_number": str(number),
                    "building": False,
                    "result": "SUCCESS",
                    "url": "http://jenkins/job/GMS_BUILD/12/",
                    "artifacts": [{"relativePath": "out/update.img"}],
                }

            @staticmethod
            def select_artifact(build, artifact_pattern):
                return {"success": True, "url": "http://jenkins/job/GMS_BUILD/12/artifact/out/update.img"}

        import features.automation.executors as executors
        old_client = executors.JenkinsClient
        executors.JenkinsClient = FakeJenkinsClient
        try:
            triggered = executor.trigger_build(run)
            polled = executor.poll_build(run)
        finally:
            executors.JenkinsClient = old_client

        self.assertEqual(triggered["success"], True)
        self.assertEqual(triggered["jenkins_queue_url"], "http://jenkins/queue/item/9/")
        self.assertEqual(polled["success"], True)
        self.assertEqual(polled["artifact_url"], "http://jenkins/job/GMS_BUILD/12/artifact/out/update.img")

    def test_http_executor_treats_cancelled_jenkins_queue_as_failure(self):
        from features.automation.executors import HttpAutomationExecutor

        class CancelledQueueClient(_JenkinsSessionStub):
            def __init__(self, _config):
                pass

            def get_queue_item(self, _queue_url):
                return {"success": True, "cancelled": True, "build_number": ""}

        run = {
            "jenkins_job": "GMS_BUILD",
            "jenkins_queue_url": "http://jenkins/queue/item/9/",
            "jenkins_build_number": "",
            "test_plan_json": '{"jenkins":{"base_url":"http://jenkins"}}',
        }
        with patch(
            "features.automation.executors.JenkinsClient", CancelledQueueClient
        ):
            result = HttpAutomationExecutor().poll_build(run)

        self.assertFalse(result["success"])
        self.assertIn("cancelled", result["error"])

    def test_ssh_poll_build_treats_cancelled_job_as_failure(self):
        from features.automation.executors import HttpAutomationExecutor

        class CancelledJobs:
            @staticmethod
            def poll_job(job_id):
                return {"id": job_id, "status": "cancelled", "artifacts": []}

        run = {
            "id": "run_cancelled_build",
            "jenkins_build_number": "job-1",
            "test_plan_json": json.dumps({"build": {"provider": "ssh", "server_id": "builder"}}),
        }
        with patch("features.build.get_build_service", return_value=CancelledJobs()):
            result = HttpAutomationExecutor().poll_build(run)

        self.assertFalse(result["success"])
        self.assertFalse(result["building"])
        self.assertIn("cancelled", result["error"].lower())

    def test_http_executor_cancels_jenkins_queue_item(self):
        from features.automation.executors import HttpAutomationExecutor

        calls = []

        class CancellableQueueClient(_JenkinsSessionStub):
            def __init__(self, _config):
                pass

            def cancel_queue_item(self, queue_url):
                calls.append(queue_url)
                return {"success": True, "cancelled": True}

        run = {
            "status": "jenkins_queued",
            "jenkins_job": "GMS_BUILD",
            "jenkins_queue_url": "http://jenkins/queue/item/9/",
            "jenkins_build_number": "",
            "device_reservation_id": "",
            "test_plan_json": '{"jenkins":{"base_url":"http://jenkins"}}',
        }
        with patch(
            "features.automation.executors.JenkinsClient", CancellableQueueClient
        ):
            result = HttpAutomationExecutor().cancel(run)

        self.assertTrue(result["success"])
        self.assertEqual(calls, ["http://jenkins/queue/item/9/"])

    def test_resolve_firmware_share_stages_and_validates_controller_path(self):
        from features.automation.executors import HttpAutomationExecutor

        staged = {"ok": True, "firmware_path": "/stage/run/fw.img",
                  "sha256": "abc123"}
        progress = []

        def resolve(share_id, run_id="", max_bytes=0, on_progress=None):
            on_progress({"downloaded_bytes": 4, "total_bytes": 4})
            return staged

        with (
            patch("features.firmware.resolve_firmware_share_record", resolve),
            patch("features.automation.executors._validated_controller_artifact",
                  lambda value: Path(value)),
        ):
            result = HttpAutomationExecutor().resolve_firmware_share({
                "id": "run-1",
                "test_plan_json": json.dumps(
                    {"flash": {"mode": "firmware", "firmware_share_id": "share-1"}}),
            }, on_progress=progress.append)

        self.assertTrue(result["success"])
        self.assertEqual(result["artifact_path"], "/stage/run/fw.img")
        self.assertEqual(result["firmware_share_id"], "share-1")
        self.assertEqual(result["firmware_sha256"], "abc123")
        self.assertEqual(progress, [{"downloaded_bytes": 4, "total_bytes": 4}])

    def test_resolve_firmware_share_rejects_missing_share_id(self):
        from features.automation.executors import HttpAutomationExecutor

        result = HttpAutomationExecutor().resolve_firmware_share(
            {"id": "run-1", "test_plan_json": '{"flash":{"mode":"firmware"}}'})
        self.assertFalse(result["success"])
        self.assertIn("firmware_share_id", result["error"])

    def test_resolve_firmware_share_keeps_existing_artifact(self):
        from features.automation.executors import HttpAutomationExecutor

        run = {"id": "run-1", "artifact_path": "/stage/other/fw.img",
               "test_plan_json": json.dumps(
                   {"flash": {"mode": "firmware", "firmware_share_id": "share-1"}})}
        result = HttpAutomationExecutor().resolve_firmware_share(run)
        self.assertTrue(result["success"])
        self.assertEqual(result["artifact_path"], "/stage/other/fw.img")

    def test_resolve_firmware_share_surfaces_share_errors(self):
        from features.automation.executors import HttpAutomationExecutor

        with patch("features.firmware.resolve_firmware_share_record",
                   lambda share_id, run_id="", max_bytes=0, on_progress=None:
                   {"ok": False, "reason": "固件分享不存在: x"}):
            result = HttpAutomationExecutor().resolve_firmware_share({
                "id": "run-1",
                "test_plan_json": json.dumps(
                    {"flash": {"mode": "firmware", "firmware_share_id": "x"}}),
            })
        self.assertFalse(result["success"])
        self.assertIn("固件分享不存在", result["error"])

    def test_http_executor_stages_flash_and_uses_durable_cluster_test_api(self):
        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        with TemporaryDirectory() as tmp:
            image = Path(tmp) / "update.img"
            image.write_bytes(b"firmware")
            session.queue(FakeResponse(json_data={
                "success": True, "stage_id": "fw-1", "command_id": "cmd-flash", "sha256": hashlib.sha256(image.read_bytes()).hexdigest()
            }))
            session.queue(FakeResponse(json_data={"success": True, "data": {
                "cluster_job_id": "job-1", "attempt_id": "attempt-1",
                "worker_id": "worker-246",
            }}))
            session.queue(FakeResponse(json_data={"success": True, "job": {
                "id": "job-1", "status": "running",
                "current_attempt_id": "attempt-1", "assigned_worker_id": "worker-246",
            }}))
            executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001", session=session)
            run = {
                "id": "run_1",
                "artifact_path": str(image),
                "worker_id": "worker-246",
                "device_reservation_id": "reservation-1",
                "devices_json": '[{"serial":"worker-246:ABC123"}]',
                "test_plan_json": '{"worker_id":"worker-246","test_type":"CTS","test_module":"CtsAppSecurityHostTestCases","test_suite":"/tmp/android-cts/tools","flash":{"mode":"firmware"}}',
            }
            cluster = service_double(
                repository=SimpleNamespace(
                    renew_reservation=lambda _reservation_id: True,
                    find_correlated_command=lambda *a: None,
                )
            )
            with patch("features.cluster.get_cluster_service", return_value=cluster), patch(
                "foundation.config.config_manager.load_config",
                return_value={"firmware_shares": {"allowed_prefixes": [tmp]}},
            ):
                flash = executor.flash(run)
                start = executor.start_test(run)
            run["cluster_job_id"] = start["cluster_job_id"]
            run["attempt_id"] = start["attempt_id"]
            poll = executor.poll_test(run)

            self.assertTrue(flash["success"])
            self.assertTrue(flash["running"])
            self.assertTrue(start["success"])
            self.assertTrue(start["running"])
            self.assertTrue(poll["running"])
            self.assertIn("/api/cluster/firmware/stage", session.calls[0][1])
            self.assertIn("/api/test/start", session.calls[1][1])
            self.assertEqual(
                session.calls[1][2]["json"]["devices"], ["worker-246:ABC123"]
            )
            self.assertEqual(session.calls[1][2]["json"]["automation_run_id"], "run_1")
            self.assertIn("/api/cluster/jobs/job-1", session.calls[2][1])

    def test_poll_test_returns_the_exact_report_created_by_the_run(self):
        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        session.queue(FakeResponse(json_data={"success": True, "job": {
            "id": "job-1", "status": "completed", "assigned_worker_id": "worker-246",
            "current_attempt_id": "attempt-1",
        }}))
        session.queue(FakeResponse(json_data={"reports": [{
            "timestamp": "cluster-job-1", "report_id": "cluster:job-1:attempt-1",
            "cluster_job_id": "job-1", "attempt_id": "attempt-1",
            "automation_run_id": "run_1",
        }]}))
        executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001", session=session)

        result = executor.poll_test({
            "id": "run_1", "cluster_job_id": "job-1", "attempt_id": "attempt-1"
        })

        self.assertEqual(result["success"], True)
        self.assertEqual(result["report_timestamp"], "cluster-job-1")
        self.assertEqual(result["report_id"], "cluster:job-1:attempt-1")
        self.assertEqual(result["report"]["report_id"], "cluster:job-1:attempt-1")

    def test_poll_test_to_collect_report_avoids_duplicate_reports_list_call(self):
        from features.automation.executors import HttpAutomationExecutor
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.orchestrator import AutomationOrchestrator
        from features.automation.repository import AutomationStore
        from features.automation.tests.run_seed import seed_run

        session = FakeSession()
        session.queue(FakeResponse(json_data={"success": True, "job": {
            "id": "job-1", "status": "completed", "assigned_worker_id": "worker-246",
            "current_attempt_id": "attempt-1",
        }}))
        session.queue(FakeResponse(json_data={"reports": [{
            "timestamp": "cluster-job-1", "report_id": "cluster:job-1:attempt-1",
            "cluster_job_id": "job-1", "attempt_id": "attempt-1",
            "automation_run_id": "ats_nodup", "worker_id": "worker-246",
        }]}))
        executor = HttpAutomationExecutor(base_url="http://127.0.0.1:5001", session=session)
        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(test_type="CTS").to_run_dict("ats_nodup"))
            seed_run(
                store, "ats_nodup", status="test_running", current_stage="test_running",
                worker_id="worker-246", cluster_job_id="job-1", attempt_id="attempt-1",
            )
            orch = AutomationOrchestrator(store, executor)
            # Step 1: poll_test transitions test_running -> report_collecting
            orch.advance_next()
            # Step 2: collect_report transitions report_collecting -> analyzing without a 2nd /api/reports/list call
            executor.analyze_report = lambda _run: {"success": True}
            orch.advance_next()
            list_calls = [call for call in session.calls if "/api/reports/list" in call[1]]
            self.assertEqual(len(list_calls), 1)
            stored = store.get_run("ats_nodup")
            self.assertEqual(stored["status"], "analyzing")
            self.assertNotIn("_pending_report", json.loads(stored["result_json"] or "{}"))

    def test_collect_report_waits_for_exact_job_instead_of_using_latest(self):
        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        session.queue(FakeResponse(json_data={"reports": []}))
        executor = HttpAutomationExecutor(base_url="http://controller", session=session)

        result = executor.collect_report({
            "id": "ats-1", "cluster_job_id": "job-1", "attempt_id": "attempt-1",
        })

        self.assertFalse(result["success"])
        self.assertTrue(result["retry"])
        self.assertEqual(session.calls[0][2]["params"]["cluster_job_id"], "job-1")
        self.assertEqual(session.calls[0][2]["params"]["automation_run_id"], "ats-1")

    def test_report_collection_persists_only_verified_firmware_provenance(self):
        from features.automation.executors import HttpAutomationExecutor

        digest = "a" * 64
        run = {
            "id": "ats-1", "cluster_job_id": "job-1", "attempt_id": "attempt-1",
            "worker_id": "worker-1", "flash_command_id": "cmd-1",
            "test_plan_json": '{"flash":{"mode":"firmware"}}',
            "result_json": json.dumps({
                "flash_staging": {"command_id": "cmd-1", "firmware_sha256": digest},
                "flash_receipt": {"command_id": "cmd-1", "firmware_sha256": digest},
                "post_flash": {"verified": True, "fingerprint": "verified/device/build"},
            }),
        }
        report = {
            "timestamp": "report-1", "report_id": "report-1",
            "automation_run_id": "ats-1", "cluster_job_id": "job-1",
            "attempt_id": "attempt-1", "worker_id": "worker-1",
        }

        first = FakeSession()
        first.queue(FakeResponse(json_data={"reports": [report]}))
        result = HttpAutomationExecutor(base_url="http://controller", session=first).collect_report(run)
        self.assertTrue(result["success"])
        self.assertEqual(result["provenance"]["firmware_sha256"], digest)
        self.assertEqual(result["provenance"]["device_fingerprint"], "verified/device/build")

        # An ambiguous failed/restarted flash may still have a report. A
        # matching job ID alone must not authorize it as trusted provenance.
        changed = dict(run)
        state = json.loads(run["result_json"])
        state["post_flash"] = {"verified": False, "fingerprint": ""}
        changed["result_json"] = json.dumps(state)
        second = FakeSession()
        second.queue(FakeResponse(json_data={"reports": [report]}))
        rejected = HttpAutomationExecutor(base_url="http://controller", session=second).collect_report(changed)
        self.assertFalse(rejected["success"])
        self.assertTrue(rejected["reconcile_required"])
        self.assertIn("provenance", rejected["error"])

    def test_cancel_without_a_correlated_cluster_job_preserves_other_tests(self):
        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        executor = HttpAutomationExecutor(base_url="http://controller", session=session)
        self.assertFalse(executor.cancel({"id": "run", "status": "testing"})["success"])
        self.assertEqual(session.calls, [])

    def test_cluster_test_routes_start_poll_and_cancel_by_cluster_job_id(self):
        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        session.queue(FakeResponse(json_data={"success": True, "data": {
            "cluster_job_id": "job-1", "worker_id": "worker-246"}}))
        session.queue(FakeResponse(json_data={"success": True, "job": {
            "id": "job-1", "status": "running", "assigned_worker_id": "worker-246"}}))
        session.queue(FakeResponse(json_data={"success": True, "job": {
            "id": "job-1", "status": "stopping"}}))
        executor = HttpAutomationExecutor(base_url="http://controller", session=session)
        run = {"id": "run-cluster", "status": "testing",
               "devices_json": '[{"serial":"worker-246:ABC"}]',
               "test_plan_json": '{"worker_id":"worker-246","test_type":"CTS","test_suite":"/suite/tools"}',
               "result_json": '{"cluster_job_id":"job-1"}'}

        started = executor.start_test(run)
        polled = executor.poll_test(run)
        cancelled = executor.cancel(run)

        self.assertEqual(started["cluster_job_id"], "job-1")
        self.assertTrue(polled["running"])
        self.assertTrue(cancelled["success"])
        self.assertEqual(session.calls[0][2]["json"]["worker_id"], "worker-246")
        self.assertIn("/api/cluster/jobs/job-1", session.calls[1][1])
        self.assertIn("/api/cluster/jobs/job-1/cancel", session.calls[2][1])

    def test_controller_artifact_roots_fail_closed_without_configured_prefixes(self):
        from features.automation.artifacts import (
            controller_artifact_roots as _controller_artifact_roots,
        )
        from features.automation.artifacts import (
            validated_controller_artifact as _validated_controller_artifact,
        )
        from foundation.config import settings

        with TemporaryDirectory() as tmp:
            controller_data = Path(tmp) / "controller-data"
            share = Path(tmp) / "firmware-share"
            share.mkdir()
            image = share / "update.img"
            image.write_bytes(b"firmware")

            with patch("foundation.config.settings", replace(settings, data_root=controller_data)):
                # 未配置 firmware_shares.allowed_prefixes：不再回退到
                # /home/、/data/、/mnt/ 等宽允许根，仅保留工件暂存目录。
                for empty_config in ({}, {"firmware_shares": {"allowed_prefixes": []}}):
                    with patch(
                        "foundation.config.config_manager.load_config",
                        return_value=empty_config,
                    ):
                        self.assertEqual(
                            _controller_artifact_roots(),
                            [(controller_data / "automation" / "artifact-stage").resolve()],
                        )
                        with self.assertRaisesRegex(
                            ValueError, "outside the configured Controller roots"
                        ):
                            _validated_controller_artifact(str(image))

                # 配置存在（含 legacy 平铺键）时按白名单收容。
                for config in (
                    {"firmware_shares": {"allowed_prefixes": [str(share)]}},
                    {"firmware_share_allowed_prefixes": [str(share)]},
                ):
                    with patch(
                        "foundation.config.config_manager.load_config",
                        return_value=config,
                    ):
                        roots = _controller_artifact_roots()
                        self.assertIn((controller_data / "automation" / "artifact-stage").resolve(), roots)
                        self.assertIn(share.resolve(), roots)
                        self.assertEqual(
                            _validated_controller_artifact(str(image)),
                            image.resolve(),
                        )

    def test_flash_is_rejected_without_configured_firmware_roots(self):
        from features.automation.executors import HttpAutomationExecutor

        with TemporaryDirectory() as tmp:
            image = Path(tmp) / "update.img"
            image.write_bytes(b"firmware")
            executor = HttpAutomationExecutor(
                base_url="http://127.0.0.1:5001", session=FakeSession()
            )
            run = {
                "id": "run_fail_closed",
                "artifact_path": str(image),
                "worker_id": "worker-246",
                "device_reservation_id": "reservation-1",
                "devices_json": '[{"serial":"worker-246:ABC123"}]',
                "test_plan_json": '{"worker_id":"worker-246","flash":{"mode":"firmware"}}',
            }
            cluster = service_double(
                repository=SimpleNamespace(
                    renew_reservation=lambda _reservation_id: True,
                    find_correlated_command=lambda *a: None,
                )
            )
            with patch(
                "features.cluster.get_cluster_service", return_value=cluster
            ), patch(
                "foundation.config.config_manager.load_config", return_value={},
            ):
                result = executor.flash(run)

            self.assertFalse(result["success"])
            self.assertIn("outside the configured Controller roots", result["error"])

    def test_stage_ssh_build_artifact_streams_through_public_build_api(self):
        from contextlib import contextmanager
        from io import BytesIO

        from features.automation.executors import HttpAutomationExecutor
        from foundation.config import settings

        payload = b"firmware-image-bytes"
        opened = {}

        @contextmanager
        def fake_open(job_id, path, *, automation_run_id=None):
            opened["args"] = (job_id, path, automation_run_id)
            yield BytesIO(payload), len(payload)

        with TemporaryDirectory() as tmp, patch(
            "features.build.open_build_artifact", fake_open
        ), patch("foundation.config.settings", replace(settings, data_root=Path(tmp))):
            executor = HttpAutomationExecutor()
            result = executor._stage_ssh_build_artifact(
                {"id": "run_ssh", "jenkins_build_number": "12"}, "out/update.img"
            )

            self.assertTrue(result["success"])
            # 公共 API 必须收到归属校验参数（不再伸入 build 私有内部）。
            self.assertEqual(opened["args"], ("12", "out/update.img", "run_ssh"))
            staged = Path(result["firmware_path"])
            self.assertTrue(staged.is_file())
            self.assertEqual(staged.read_bytes(), payload)
            self.assertEqual(result["size_bytes"], len(payload))
            self.assertEqual(result["cleanup_path"], str(staged))
            self.assertEqual(staged.parent.parent.name, "artifact-stage")
            self.assertEqual(staged.parent.name, "run_ssh")

    def test_stage_ssh_build_artifact_maps_public_api_errors(self):
        from features.automation.executors import HttpAutomationExecutor
        from features.build import BuildExecutionError

        executor = HttpAutomationExecutor()

        missing = executor._stage_ssh_build_artifact(
            {"id": "run_ssh"}, "out/update.img"
        )
        self.assertFalse(missing["success"])
        self.assertIn("job id is missing", missing["error"])

        with patch("features.build.open_build_artifact", side_effect=BuildExecutionError(
            "Build job belongs to another automation run",
        )):
            denied = executor._stage_ssh_build_artifact(
                {"id": "run_ssh", "jenkins_build_number": "12"}, "out/update.img"
            )
        self.assertFalse(denied["success"])
        self.assertIn("another automation run", denied["error"])

    def test_stage_ssh_build_artifact_enforces_size_limit(self):
        import os
        from contextlib import contextmanager
        from io import BytesIO

        from features.automation.executors import HttpAutomationExecutor

        @contextmanager
        def fake_open(_job_id, _path, *, automation_run_id=None):
            yield BytesIO(b"toolarge"), len(b"toolarge")

        with patch("features.build.open_build_artifact", fake_open), patch.dict(
            os.environ, {"GMS_AUTOMATION_ARTIFACT_MAX_BYTES": "4"}
        ):
            result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                {"id": "run_ssh", "jenkins_build_number": "12"}, "out/update.img"
            )

        self.assertFalse(result["success"])
        self.assertIn("exceeds the ATS size limit", result["error"])

    def test_stage_ssh_build_artifact_publishes_only_after_the_build_source_confirms(self):
        """The staged file appears when the build context already revalidated on exit."""
        from contextlib import contextmanager
        from io import BytesIO

        from features.automation.build_artifact_transfer import _artifact_stage_target
        from features.automation.executors import HttpAutomationExecutor
        from foundation.config import settings

        payload = b"firmware-image-bytes"
        observed = {}

        with TemporaryDirectory() as tmp:
            with patch("foundation.config.settings", replace(settings, data_root=Path(tmp))):
                target = _artifact_stage_target("run_ssh", "update.img")

                @contextmanager
                def fake_open(_job_id, _path, *, automation_run_id=None):
                    yield BytesIO(payload), len(payload)
                    # This exit is the build source confirming the read, so the
                    # publication that follows it must still be pending here.
                    observed["published_at_source_exit"] = target.is_file()
                    observed["entries_at_source_exit"] = sorted(
                        entry.name for entry in target.parent.iterdir()
                    )

                with patch("features.build.open_build_artifact", fake_open):
                    result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                        {"id": "run_ssh", "jenkins_build_number": "12"},
                        "out/update.img",
                    )

                self.assertTrue(result["success"])
                self.assertEqual(Path(result["firmware_path"]), target)
                self.assertEqual(result["size_bytes"], len(payload))
            self.assertFalse(observed["published_at_source_exit"])
            # Only the private temporary file exists while the source is open.
            self.assertEqual(len(observed["entries_at_source_exit"]), 1)
            self.assertTrue(observed["entries_at_source_exit"][0].endswith(".tmp"))

            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(
                sorted(entry.name for entry in target.parent.iterdir()), ["update.img"]
            )

    def test_stage_ssh_build_artifact_leaves_no_target_when_the_source_fails_late(self):
        """A late build-source failure discards the transfer and keeps old bytes."""
        from contextlib import contextmanager
        from io import BytesIO

        from features.automation.build_artifact_transfer import _artifact_stage_target
        from features.automation.executors import HttpAutomationExecutor
        from features.build import BuildArtifactConflictError
        from foundation.config import settings

        with TemporaryDirectory() as tmp, patch(
            "foundation.config.settings", replace(settings, data_root=Path(tmp))
        ):
            target = _artifact_stage_target("run_ssh", "update.img")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"previous-image")

            @contextmanager
            def fake_open(_job_id, _path, *, automation_run_id=None):
                try:
                    yield BytesIO(b"new-image-bytes"), len(b"new-image-bytes")
                finally:
                    # What open_build_artifact does when the job context moved
                    # during the transfer.
                    raise BuildArtifactConflictError(
                        "Build job left the completed state while its artifact was being read"
                    )

            with patch("features.build.open_build_artifact", fake_open):
                result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                    {"id": "run_ssh", "jenkins_build_number": "12"}, "out/update.img"
                )

            self.assertFalse(result["success"])
            self.assertIn("left the completed state", result["error"])
            self.assertEqual(target.read_bytes(), b"previous-image")
            self.assertEqual(
                sorted(entry.name for entry in target.parent.iterdir()), ["update.img"]
            )

    def test_stage_ssh_build_artifact_rejection_never_publishes_an_empty_file(self):
        """A rejected size publishes nothing, so an older staged file survives."""
        from contextlib import contextmanager
        from io import BytesIO

        from features.automation.build_artifact_transfer import _artifact_stage_target
        from features.automation.executors import HttpAutomationExecutor
        from foundation.config import settings

        with TemporaryDirectory() as tmp, patch(
            "foundation.config.settings", replace(settings, data_root=Path(tmp))
        ):
            target = _artifact_stage_target("run_ssh", "update.img")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"previous-image")

            @contextmanager
            def empty_open(_job_id, _path, *, automation_run_id=None):
                yield BytesIO(b""), 0

            with patch("features.build.open_build_artifact", empty_open):
                result = HttpAutomationExecutor()._stage_ssh_build_artifact(
                    {"id": "run_ssh", "jenkins_build_number": "12"}, "out/update.img"
                )

            self.assertFalse(result["success"])
            self.assertEqual(result["error"], "SSH build artifact is empty")
            self.assertEqual(target.read_bytes(), b"previous-image")
            self.assertEqual(
                sorted(entry.name for entry in target.parent.iterdir()), ["update.img"]
            )

    def test_http_executor_adopts_cluster_tls_endpoint_and_pins_ca(self):
        import json
        import os
        import tempfile
        from pathlib import Path

        from features.automation.executors import HttpAutomationExecutor

        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "gms-local.crt"
            cert.write_text("CERT")
            config = Path(tmp) / "cluster.json"
            config.write_text(json.dumps({
                "controller_url": "https://127.0.0.1:5001",
                "controller_ca": str(cert),
            }))
            with patch.dict(os.environ, {
                "GMS_CLUSTER_CONFIG": str(config),
                "GMS_PORT": "5001",
            }):
                os.environ.pop("GMS_AUTOMATION_BASE_URL", None)
                os.environ.pop("GMS_CONTROLLER_CA", None)
                executor = HttpAutomationExecutor()

            self.assertEqual(executor.base_url, "https://127.0.0.1:5001")
            self.assertEqual(executor.session.verify, str(cert))
            executor.session.close()

    def test_http_executor_keeps_plain_http_default_without_cluster_url(self):
        import json
        import os
        import tempfile
        from pathlib import Path

        from features.automation.executors import HttpAutomationExecutor

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "cluster.json"
            config.write_text(json.dumps({"enabled": True}))
            with patch.dict(os.environ, {
                "GMS_CLUSTER_CONFIG": str(config),
                "GMS_PORT": "5001",
            }):
                os.environ.pop("GMS_AUTOMATION_BASE_URL", None)
                executor = HttpAutomationExecutor()

            self.assertEqual(executor.base_url, "http://127.0.0.1:5001")
            executor.session.close()

    def test_http_executor_leaves_injected_session_verify_untouched(self):
        import tempfile
        from pathlib import Path

        from features.automation.executors import HttpAutomationExecutor

        class MarkerSession:
            verify = "SENTINEL"

        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "gms-local.crt"
            cert.write_text("CERT")
            executor = HttpAutomationExecutor(
                base_url="https://127.0.0.1:5001",
                session=MarkerSession(),
            )

        self.assertIs(executor.session, executor.session)
        self.assertEqual(executor.session.verify, "SENTINEL")

    def test_start_test_renews_reservation_and_wraps_transport_errors(self):
        from types import SimpleNamespace

        from features.automation.executors import HttpAutomationExecutor

        class BrokenSession:
            def post(self, *args, **kwargs):
                raise ConnectionError("controller gateway 503")

            def get(self, *args, **kwargs):
                raise ConnectionError("controller gateway 503")

        executor = HttpAutomationExecutor(base_url="http://controller", session=BrokenSession())
        run = {
            "id": "ats_res_check",
            "status": "testing",
            "worker_id": "w1",
            "device_reservation_id": "res-1",
            "devices_json": '[{"serial":"w1:DEV1"}]',
            "test_plan_json": '{"worker_id":"w1","test_type":"CTS-ON-GSI","test_suite":"/suite/tools"}',
            "cluster_job_id": "job-1",
            "attempt_id": "att-1",
            "report_timestamp": "2026.12.22_09.00.00",
        }
        fake_cluster = SimpleNamespace(config=SimpleNamespace(local_worker_id="w1"))
        with (
            patch("features.automation.executors.cluster_port.get_cluster_service", return_value=fake_cluster),
            patch("features.automation.executors.cluster_port.renew_reservation", return_value=False) as renew,
        ):
            expired = executor.start_test(run)
        renew.assert_called_once_with(fake_cluster, "res-1")
        self.assertFalse(expired["success"])
        self.assertIn("Device reservation is missing or expired", expired["error"])

        with (
            patch("features.automation.executors.cluster_port.get_cluster_service", return_value=fake_cluster),
            patch("features.automation.executors.cluster_port.renew_reservation", return_value=True),
        ):
            retried_start = executor.start_test(run)
        self.assertFalse(retried_start["success"])
        self.assertTrue(retried_start["retry"])

        retried_poll = executor.poll_test(run)
        self.assertFalse(retried_poll["success"])
        self.assertTrue(retried_poll["retry"])

        retried_collect = executor.collect_report(run)
        self.assertFalse(retried_collect["success"])
        self.assertTrue(retried_collect["retry"])

        retried_analyze = executor.analyze_report(run)
        self.assertFalse(retried_analyze["success"])
        self.assertTrue(retried_analyze["retry"])

    def test_cancel_testing_without_job_releases_reservation_when_cluster_confirms_none(self):
        from types import SimpleNamespace

        from features.automation.executors import HttpAutomationExecutor

        session = FakeSession()
        executor = HttpAutomationExecutor(base_url="http://controller", session=session)
        run = {
            "id": "ats_stuck_testing",
            "status": "testing",
            "device_reservation_id": "res-stuck",
        }
        fake_repo = SimpleNamespace(get_job_by_request_key=lambda key: None)
        fake_cluster = SimpleNamespace(repository=fake_repo)
        with (
            patch("features.automation.executors.cluster_port.get_cluster_service", return_value=fake_cluster),
            patch.object(executor, "release_resources", return_value={"success": True}) as release,
        ):
            cancelled = executor.cancel(run)
        self.assertTrue(cancelled["success"])
        self.assertTrue(cancelled["cancelled"])
        release.assert_called_once_with(run)

    def test_plan_validation_rejects_invalid_execution_spec_up_front(self):
        from features.automation.plan_models import validate_persisted_execution_plan

        with self.assertRaisesRegex(ValueError, "invalid test_type"):
            validate_persisted_execution_plan({"test_type": "NOT-A-SUITE"})

        with self.assertRaisesRegex(ValueError, "retry_dir cannot be combined"):
            validate_persisted_execution_plan({
                "test_type": "CTS-ON-GSI",
                "retry_dir": "2026.12.19_16.21.20.429_3876",
                "test_module": "CtsHardwareTestCases",
            })

        # Valid CTS-ON-GSI retry plan passes up-front validation.
        validate_persisted_execution_plan({
            "test_type": "CTS-ON-GSI",
            "retry_dir": "2026.12.19_16.21.20.429_3876",
        })

    def test_dispatch_summary_reads_gsi_recovery_command_id(self):
        from features.automation.run_history import run_dispatch_overview

        run = {
            "id": "ats_gsi_trace",
            "worker_id": "ats-worker-controller",
            "devices_json": '[{"serial":"rk3588hcq"}]',
            "test_plan_json": json.dumps({
                "test_type": "CTS-ON-GSI",
                "gsi": {
                    "system_path": "/tmp/system.img",
                    "recovery_profile": "GSI_RK3588_evb1_A17_dpi320_usb-debug",
                },
            }),
            "result_json": json.dumps({
                "gsi_receipt": {"command_id": "cmd-gsi-1"},
                "gsi_recovery": {"command_id": "cmd-gsi-aoa-2", "verified": True},
            }),
        }
        summary = run_dispatch_overview(run)
        gsi_aoa = next(item for item in summary["commands"] if item["stage"] == "gsi_aoa")
        self.assertEqual(gsi_aoa["status"], "dispatched")
        self.assertIn("cmd-gsi-aoa-2", gsi_aoa["detail"])

