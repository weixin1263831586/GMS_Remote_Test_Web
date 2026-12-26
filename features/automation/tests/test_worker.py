"""Tests for the background automation worker.

The worker functions accept injected automation/build services so tests do not
touch the module-level singletons.
"""

import asyncio
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from features.automation.tests.run_seed import seed_run


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _FakeBuildService:
    """Minimal build service stub exercising the worker code paths."""

    def __init__(self, store, running_jobs=None):
        self.store = store
        self.polled = []
        self._running_override = running_jobs

    def list_jobs(self, status="", limit=50):
        if status == "running" and self._running_override is not None:
            return list(self._running_override)
        return self.store.list_jobs(status=status, limit=limit)

    def poll_job(self, job_id):
        self.polled.append(job_id)
        return self.store.get_job(job_id)

    def start_queued_jobs(self):
        return 0


class _FakeAutomationService:
    def __init__(self, store, executor_name="http"):
        self.store = store
        self.ticks = 0
        self._executor_name = executor_name

    def list_runs(self, status="", limit=50):
        return self.store.list_runs(status=status, limit=limit)

    def orchestrator(self, executor_name="stub"):
        from features.automation.executors import StubAutomationExecutor
        from features.automation.orchestrator import AutomationOrchestrator

        return AutomationOrchestrator(self.store, StubAutomationExecutor())

    def list_events(self, run_id):
        return self.store.list_events(run_id)

    def worker_tick(self, executor_name="stub"):
        # Advance exactly one run per tick, like the real advance_next.
        orch = self.orchestrator(self._executor_name)
        result = orch.advance_next()
        self.ticks += 1
        return result


def _make_build_job(store, *, job_id, status, started_at, created_at=None):
    return store.create_job({
        "id": job_id,
        "server_id": "srv",
        "template_id": "tpl",
        "source_type": "test",
        "source_key": f"key:{job_id}",
        "owner": "tester",
        "actor_id": "actor-a",
        "automation_run_id": "",
        "status": status,
        "remote_session": "",
        "remote_workspace": "/ws",
        "remote_log_path": "",
        "command": "./build.sh",
        "parameters_json": "{}",
        "artifact_json": "[]",
        "error": "",
        "created_at": created_at or started_at,
        "updated_at": started_at,
        "started_at": started_at,
        "finished_at": "",
    })


class StaleSweepTests(unittest.TestCase):
    def test_marks_stale_running_build_and_cancels_old_run(self):
        from features.automation.models import RUN_STATUS_CANCELLED, AutomationRunCreateRequest
        from features.automation.repository import AutomationStore
        from features.automation.worker import stale_sweep_once
        from features.build import JOB_FAILED, BuildStore

        cfg = {
            "stale_build_seconds": 7200,
            "stale_run_seconds": 86400,
            "waiting_device_timeout_seconds": 1800,
            "executor": "stub",
        }
        long_ago = _iso(datetime.now(timezone.utc) - timedelta(hours=25))
        recent = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with TemporaryDirectory() as tmp:
            build_store = BuildStore(Path(tmp) / "build.sqlite3")
            _make_build_job(build_store, job_id="j_old", status="running", started_at=long_ago)
            _make_build_job(build_store, job_id="j_new", status="running", started_at=recent)

            auto_store = AutomationStore(Path(tmp) / "automation.sqlite3")
            auto_store.create_run(AutomationRunCreateRequest(
                profile_id="p", artifact_path="/tmp/x", devices=["S1"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("r_old"))
            # seed_run forces updated_at=now, so backdate via raw SQL.
            with auto_store._connect() as conn:
                conn.execute(
                    "UPDATE automation_runs SET updated_at = ? WHERE id = ?",
                    (long_ago, "r_old"),
                )

            build_svc = _FakeBuildService(build_store)
            auto_svc = _FakeAutomationService(auto_store)
            real_orchestrator = auto_svc.orchestrator()
            real_orchestrator.cancel_run = MagicMock(
                wraps=real_orchestrator.cancel_run
            )
            auto_svc.orchestrator = MagicMock(return_value=real_orchestrator)

            result = stale_sweep_once(cfg, automation_service=auto_svc, build_service=build_svc)

            self.assertEqual(result["builds_marked"], 1)
            self.assertEqual(build_store.get_job("j_old")["status"], JOB_FAILED)
            self.assertEqual(build_store.get_job("j_new")["status"], "running")
            self.assertEqual(auto_store.get_run("r_old")["status"], RUN_STATUS_CANCELLED)
            real_orchestrator.cancel_run.assert_called_once_with(
                "r_old", reason="stale before worker start", cleanup=True
            )

    def test_sweep_closes_a_claimed_build_with_its_fence_and_cancels_queued(self):
        from features.automation.worker import stale_sweep_once
        from features.build import JOB_CANCELLED, JOB_FAILED, BuildStore

        cfg = {
            "stale_build_seconds": 7200,
            "stale_run_seconds": 86400,
            "executor": "stub",
        }
        long_ago = _iso(datetime.now(timezone.utc) - timedelta(hours=25))
        with TemporaryDirectory() as tmp:
            build_store = BuildStore(Path(tmp) / "build.sqlite3")
            _make_build_job(build_store, job_id="claimed", status="queued", started_at=long_ago)
            _make_build_job(build_store, job_id="queued", status="queued", started_at=long_ago)
            claimed = build_store.claim_queued_job(
                "claimed", server_id="srv", max_concurrent=2,
            )
            self.assertIsNotNone(claimed)
            with build_store._connect() as conn:
                conn.execute(
                    "UPDATE build_jobs SET started_at = ? WHERE id = ?",
                    (long_ago, "claimed"),
                )
            from features.automation.repository import AutomationStore

            auto_store = AutomationStore(Path(tmp) / "automation.sqlite3")
            result = stale_sweep_once(
                cfg,
                automation_service=_FakeAutomationService(auto_store),
                build_service=_FakeBuildService(build_store),
            )
            self.assertEqual(build_store.get_job("claimed")["status"], JOB_FAILED)
            self.assertEqual(build_store.get_job("queued")["status"], JOB_CANCELLED)
            self.assertEqual(result["builds_marked"], 2)


class PollRunningBuildsTests(unittest.TestCase):
    def test_polling_never_runs_archive_reconciliation(self):
        from features.automation.worker import poll_running_builds_sync

        service = MagicMock()
        service.list_jobs.return_value = [{"id": "running"}]
        self.assertEqual(poll_running_builds_sync(service), 1)
        service.poll_job.assert_called_once_with("running")
        service.reconcile_log_archives.assert_not_called()

    def test_polls_each_running_job(self):
        from features.automation.worker import poll_running_builds_sync
        from features.build import BuildStore

        with TemporaryDirectory() as tmp:
            store = BuildStore(Path(tmp) / "build.sqlite3")
            now = _iso(datetime.now(timezone.utc))
            _make_build_job(store, job_id="j1", status="running", started_at=now)
            _make_build_job(store, job_id="j2", status="running", started_at=now)
            svc = _FakeBuildService(store)

            count = poll_running_builds_sync(svc)

            self.assertEqual(count, 2)
            self.assertEqual(sorted(svc.polled), ["j1", "j2"])


class WaitingDeviceTimeoutTests(unittest.TestCase):
    def test_cancels_timed_out_waiting_run_only(self):
        from features.automation.models import (
            RUN_STATUS_CANCELLED,
            RUN_STATUS_WAITING_DEVICE,
            AutomationRunCreateRequest,
        )
        from features.automation.repository import AutomationStore
        from features.automation.worker import sweep_waiting_device_timeouts

        cfg = {"waiting_device_timeout_seconds": 1800, "executor": "stub"}
        long_ago = _iso(datetime.now(timezone.utc) - timedelta(hours=2))

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            store.create_run(AutomationRunCreateRequest(
                profile_id="p", artifact_path="/tmp/x", devices=["S1"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("r_old"))
            seed_run(store, "r_old", status=RUN_STATUS_WAITING_DEVICE)
            with store._connect() as conn:
                conn.execute(
                    "UPDATE automation_runs SET updated_at = ? WHERE id = ?",
                    (long_ago, "r_old"),
                )

            store.create_run(AutomationRunCreateRequest(
                profile_id="p", artifact_path="/tmp/x", devices=["S2"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("r_new"))
            seed_run(store, "r_new", status=RUN_STATUS_WAITING_DEVICE)

            svc = _FakeAutomationService(store)
            cancelled = sweep_waiting_device_timeouts(cfg, automation_service=svc)

            self.assertEqual(cancelled, 1)
            self.assertEqual(store.get_run("r_old")["status"], RUN_STATUS_CANCELLED)
            self.assertEqual(store.get_run("r_new")["status"], RUN_STATUS_WAITING_DEVICE)


class ActiveStageTimeoutTests(unittest.TestCase):
    def test_stage_entry_time_survives_poll_updates_and_cancels_safe_stages(self):
        from features.automation.models import (
            RUN_STATUS_CANCELLED,
            RUN_STATUS_REPORT_COLLECTING,
            RUN_STATUS_TEST_RUNNING,
            AutomationRunCreateRequest,
        )
        from features.automation.repository import AutomationStore
        from features.automation.worker import sweep_active_stage_timeouts

        cfg = {
            "executor": "stub",
            "test_timeout_seconds": 3600,
            "report_collection_timeout_seconds": 600,
        }
        long_ago = _iso(datetime.now(timezone.utc) - timedelta(hours=2))

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            request = AutomationRunCreateRequest(
                profile_id="p",
                artifact_path="/tmp/x",
                devices=["S1"],
                test_plan={"test_type": "CTS"},
            )

            for run_id, stage in (
                ("r_dispatch_old", "testing"),
                ("r_test_old", RUN_STATUS_TEST_RUNNING),
                ("r_report_old", RUN_STATUS_REPORT_COLLECTING),
                ("r_analyze_old", "analyzing"),
                ("r_test_new", RUN_STATUS_TEST_RUNNING),
            ):
                store.create_run(request.to_run_dict(run_id))
                seed_run(store, run_id, status=stage, current_stage=stage)
                event = store.append_event(run_id, stage, "info", "entered stage")
                if run_id.endswith("_old"):
                    with store._connect() as conn:
                        conn.execute(
                            "UPDATE automation_run_events SET created_at = ? WHERE id = ?",
                            (long_ago, event["id"]),
                        )
                    # Polling refreshes updated_at; timeout must still use the
                    # first stage event instead of this recent heartbeat.
                    seed_run(store, run_id, current_stage=stage)

            service = _FakeAutomationService(store)
            counts = sweep_active_stage_timeouts(cfg, automation_service=service)

            self.assertEqual(
                counts,
                {"testing": 1, "test_running": 1, "report_collecting": 1, "analyzing": 1},
            )
            self.assertEqual(store.get_run("r_dispatch_old")["status"], RUN_STATUS_CANCELLED)
            self.assertEqual(store.get_run("r_test_old")["status"], RUN_STATUS_CANCELLED)
            self.assertEqual(store.get_run("r_report_old")["status"], RUN_STATUS_CANCELLED)
            self.assertEqual(store.get_run("r_analyze_old")["status"], RUN_STATUS_CANCELLED)
            self.assertEqual(store.get_run("r_test_new")["status"], RUN_STATUS_TEST_RUNNING)


class RunTickSyncTests(unittest.TestCase):
    def test_tick_advances_runs_and_polls_builds(self):
        from features.automation.models import RUN_STATUS_COMPLETED, AutomationRunCreateRequest
        from features.automation.repository import AutomationStore
        from features.automation.worker import run_tick_sync
        from features.build import BuildStore

        cfg = {
            "stale_build_seconds": 7200,
            "stale_run_seconds": 86400,
            "waiting_device_timeout_seconds": 1800,
            "executor": "stub",
        }
        with TemporaryDirectory() as tmp:
            build_store = BuildStore(Path(tmp) / "build.sqlite3")
            now = _iso(datetime.now(timezone.utc))
            _make_build_job(build_store, job_id="j1", status="running", started_at=now)
            build_svc = _FakeBuildService(build_store)

            auto_store = AutomationStore(Path(tmp) / "automation.sqlite3")
            auto_store.create_run(AutomationRunCreateRequest(
                profile_id="p", artifact_path="/tmp/x", devices=["S1"],
                test_plan={"test_type": "CTS"},
            ).to_run_dict("r1"))
            auto_svc = _FakeAutomationService(auto_store)

            result = run_tick_sync(cfg, automation_service=auto_svc, build_service=build_svc)

            self.assertEqual(result["polled_builds"], 1)
            self.assertGreaterEqual(result["advanced_runs"], 1)
            self.assertEqual(auto_store.get_run("r1")["status"], RUN_STATUS_COMPLETED)
            self.assertEqual(build_svc.polled, ["j1"])

    def test_tick_honors_build_poll_interval(self):
        from features.automation import worker
        from features.automation.repository import AutomationStore
        from features.build import BuildStore

        cfg = {
            "build_poll_interval_seconds": 60,
            "stale_build_seconds": 7200,
            "stale_run_seconds": 86400,
            "waiting_device_timeout_seconds": 1800,
            "executor": "stub",
        }
        previous_poll = worker._last_build_poll_at
        previous_swept = worker._stale_swept
        try:
            worker._last_build_poll_at = 0.0
            worker._stale_swept = True
            with TemporaryDirectory() as tmp:
                build_store = BuildStore(Path(tmp) / "build.sqlite3")
                now = _iso(datetime.now(timezone.utc))
                _make_build_job(
                    build_store, job_id="j1", status="running", started_at=now
                )
                build_svc = _FakeBuildService(build_store)
                auto_svc = _FakeAutomationService(
                    AutomationStore(Path(tmp) / "automation.sqlite3")
                )

                first = worker.run_tick_sync(
                    cfg, automation_service=auto_svc, build_service=build_svc
                )
                second = worker.run_tick_sync(
                    cfg, automation_service=auto_svc, build_service=build_svc
                )

            self.assertEqual(first["polled_builds"], 1)
            self.assertEqual(second["polled_builds"], 0)
            self.assertEqual(build_svc.polled, ["j1"])
        finally:
            worker._last_build_poll_at = previous_poll
            worker._stale_swept = previous_swept


class WorkerLifecycleTests(unittest.TestCase):
    def test_shutdown_signal_stops_claiming_after_the_current_stage(self):
        from features.automation import worker

        requested = threading.Event()
        service = MagicMock()

        def finish_current_stage(_executor):
            requested.set()
            return {'id': 'run-1', 'status': 'waiting_device'}

        service.worker_tick.side_effect = finish_current_stage
        with patch('foundation.ports.automation.advancement_paused', return_value=False):
            result = worker.advance_runs_sync({'executor': 'stub'}, automation_service=service, stop_requested=requested)
            self.assertEqual(result, {'advanced_runs': 1})
            service.worker_tick.assert_called_once_with('stub')
            service.reset_mock()
            result = worker.advance_runs_sync({'executor': 'stub'}, automation_service=service, stop_requested=requested)
            self.assertEqual(result, {'advanced_runs': 0})
            service.schedule_tick.assert_not_called()
            service.worker_tick.assert_not_called()

    def test_start_resets_stale_sweep_guard(self):
        from features.automation import worker

        previous_task = worker._task
        previous_swept = worker._stale_swept
        previous_poll = worker._last_build_poll_at
        worker._task = None
        worker._stale_swept = True
        worker._last_build_poll_at = 42.0
        task = MagicMock()
        try:
            with patch.object(
                worker, "_load_worker_config", return_value={"enabled": True}
            ), patch.object(worker.asyncio, "create_task", return_value=task) as create:
                self.assertIs(worker.start_automation_worker(), task)
            create.call_args.args[0].close()
            self.assertFalse(worker._stale_swept)
            self.assertEqual(worker._last_build_poll_at, 0.0)
        finally:
            worker._task = previous_task
            worker._stale_swept = previous_swept
            worker._last_build_poll_at = previous_poll

    def test_advancement_starts_before_slow_maintenance_io(self):
        from features.automation import worker

        previous_advancement = worker._advancement_task
        worker._advancement_task = None
        maintenance_release = asyncio.Event()
        advancement_started = asyncio.Event()

        async def fake_to_thread(function, _cfg, **_kwargs):
            if function is worker.run_maintenance_sync:
                await maintenance_release.wait()
                return {"polled_builds": 1}
            advancement_started.set()
            return {"advanced_runs": 1}

        async def exercise():
            with patch.object(worker.asyncio, "to_thread", side_effect=fake_to_thread):
                tick = asyncio.create_task(worker._tick_once({"executor": "stub"}))
                await asyncio.wait_for(advancement_started.wait(), timeout=1)
                assert not tick.done()
                maintenance_release.set()
                await tick
                await worker._advancement_task

        try:
            asyncio.run(exercise())
        finally:
            worker._advancement_task = previous_advancement

    def test_maintenance_ticks_continue_while_advancement_is_running(self):
        from features.automation import worker

        previous_advancement = worker._advancement_task
        worker._advancement_task = None
        maintenance_calls = []
        release = asyncio.Event()

        async def fake_to_thread(function, _cfg, **_kwargs):
            if function is worker.run_maintenance_sync:
                maintenance_calls.append("maintenance")
                return {"polled_builds": 1}
            await release.wait()
            return {"advanced_runs": 1}

        async def exercise():
            with patch.object(worker.asyncio, "to_thread", side_effect=fake_to_thread):
                await worker._tick_once({"executor": "stub"})
                await asyncio.sleep(0)
                await worker._tick_once({"executor": "stub"})
                self.assertEqual(maintenance_calls, ["maintenance", "maintenance"])
                self.assertTrue(worker._advancement_task)
                release.set()
                await worker._advancement_task

        try:
            asyncio.run(exercise())
        finally:
            worker._advancement_task = previous_advancement


class ControllerBuildArchiveTests(unittest.TestCase):
    def test_archive_reconciliation_is_controller_owned_and_independent_of_ats(self):
        from bootstrap import lifecycle
        from features.automation import worker

        service = MagicMock()
        service.reconcile_log_archives.return_value = 1

        async def periodic(tick, **kwargs):
            await tick()
            await tick()

        async def exercise():
            with patch("features.build.get_build_service", return_value=service), \
                    patch.object(worker, "_load_worker_config", return_value={"enabled": False}), \
                    patch.object(lifecycle, "run_periodic", side_effect=periodic):
                self.assertIsNone(worker.start_automation_worker())
                await lifecycle._periodic_build_log_archives()

        asyncio.run(exercise())
        self.assertEqual(service.reconcile_log_archives.call_count, 2)

    def test_advance_runs_sync_polls_stayed_run_once_while_advancing_other_runs(self):
        from features.automation import worker
        from features.automation.models import AutomationRunCreateRequest
        from features.automation.repository import AutomationStore
        from features.automation.service import AutomationService

        with TemporaryDirectory() as tmp:
            store = AutomationStore(Path(tmp) / "automation.sqlite3")
            run_a = store.create_run(
                AutomationRunCreateRequest(test_type="CTS").to_run_dict("run_stayed"),
            )
            store.update_run_if_status(
                run_a["id"], "queued",
                status="jenkins_queued", current_stage="jenkins_queued",
            )
            store.update_run_if_status(
                run_a["id"], "jenkins_queued",
                status="jenkins_building", current_stage="jenkins_building",
            )
            store.create_run(
                AutomationRunCreateRequest(test_type="CTS").to_run_dict("run_ready"),
            )
            service = AutomationService(store=store, profiles_path=Path(tmp) / "profiles.json")

            poll_calls: list[str] = []

            class MixedExecutor:
                def poll_build(self, run):
                    poll_calls.append(run["id"])
                    return {"success": True, "building": True}

                def select_devices(self, run):
                    return {"success": False, "retry": True, "error": "busy"}

            orig_orch = service.orchestrator
            from features.automation.orchestrator import AutomationOrchestrator

            service.orchestrator = lambda _name='stub': AutomationOrchestrator(store, MixedExecutor())
            try:
                with patch("foundation.ports.automation.advancement_paused", return_value=False):
                    result = worker.advance_runs_sync({"executor": "stub"}, automation_service=service)
            finally:
                service.orchestrator = orig_orch

            # run_stayed polls once (no back-to-back duplicate stage.poll), while
            # run_ready still advances queued -> waiting_device -> stay in the same tick.
            self.assertEqual(poll_calls, ["run_stayed"])
            self.assertEqual(result["advanced_runs"], 3)
            stayed_polls = [ev for ev in store.list_events("run_stayed") if ev.get("event_type") == "stage.poll"]
            self.assertEqual(len(stayed_polls), 1)
            self.assertEqual(store.get_run("run_ready")["status"], "waiting_device")

    def test_worker_default_interval_is_5_seconds(self):
        from features.automation import worker

        with patch.object(worker, "config_manager") as cfg_mgr:
            cfg_mgr.load_config.return_value = {}
            cfg = worker._load_worker_config()
        self.assertEqual(cfg["interval_seconds"], 5)
        self.assertEqual(cfg["build_poll_interval_seconds"], 5)
        self.assertGreaterEqual(cfg["max_concurrency"], 2)

    def test_tick_once_runs_control_plane_sync_while_advancement_is_busy(self):
        from features.automation import worker

        control_plane_calls = 0

        def fake_control_plane(*, automation_service=None, stop_requested=None):
            nonlocal control_plane_calls
            control_plane_calls += 1
            return {}

        async def exercise():
            busy = asyncio.Event()

            async def slow_lane():
                await busy.wait()

            prev_tasks = list(worker._advancement_tasks)
            prev_task = worker._advancement_task
            try:
                lane = asyncio.create_task(slow_lane())
                worker._advancement_tasks[:] = [lane]
                worker._advancement_task = lane
                cfg = {
                    "enabled": True,
                    "executor": "stub",
                    "max_concurrency": 1,
                    "interval_seconds": 5,
                    "build_poll_interval_seconds": 5,
                    "stale_build_seconds": 7200,
                    "stale_run_seconds": 86400,
                    "waiting_device_timeout_seconds": 1800,
                }
                with patch.object(worker, "_resolve_services", return_value=(MagicMock(), MagicMock())), \
                     patch.object(worker, "enforce_extra_timeouts", return_value={"device_timeouts": 0, "stage_timeouts": 0}), \
                     patch.object(worker, "stale_sweep_once", return_value={"builds": 0, "runs": 0}), \
                     patch.object(worker, "_run_control_plane_sync", side_effect=fake_control_plane):
                    await worker._tick_once(cfg)
            finally:
                busy.set()
                await asyncio.gather(*worker._advancement_tasks, return_exceptions=True)
                worker._advancement_tasks[:] = prev_tasks
                worker._advancement_task = prev_task

        asyncio.run(exercise())
        self.assertEqual(control_plane_calls, 1)

    def test_worker_tick_transitioned_flag_is_thread_local(self):
        import threading
        from types import SimpleNamespace

        from features.automation.service import AutomationService

        svc = AutomationService.__new__(AutomationService)
        barrier = threading.Barrier(2)
        observed: dict[str, bool | None] = {}

        def _make_orch(transitioned: bool):
            def _advance_next(**_kwargs):
                return {"id": f"run-{int(transitioned)}", "status": "building"}

            return SimpleNamespace(
                advance_next=_advance_next,
                last_advance_transitioned=transitioned,
            )

        svc.orchestrator = lambda name: _make_orch(name == "true")

        def _worker(tag: str, executor: str):
            svc.worker_tick(executor)
            barrier.wait(timeout=5)
            observed[tag] = svc._last_worker_tick_transitioned

        t1 = threading.Thread(target=_worker, args=("lane1", "true"))
        t2 = threading.Thread(target=_worker, args=("lane2", "false"))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(observed, {"lane1": True, "lane2": False})


if __name__ == "__main__":
    unittest.main()
