"""Alert rule engine tests (phase 2)."""

import unittest

from features.ops.rules import evaluate


class RuleEngineTests(unittest.TestCase):
    def test_offline_worker_produces_warning(self):
        incidents = evaluate({"workers": [
            {"id": "worker-a", "status": "offline"},
            {"id": "worker-b", "status": "online"},
        ]})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["kind"], "worker_offline")
        self.assertEqual(incidents[0]["severity"], "warning")
        self.assertEqual(incidents[0]["dedup_key"], "worker_offline:worker-a")

    def test_consecutive_failures_critical_after_threshold(self):
        runs = [{"profile_id": "p", "status": s} for s in (
            "flash_failed", "flash_failed", "flash_failed",
        )]
        incidents = evaluate({"recent_runs": runs})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["kind"], "consecutive_failures")
        self.assertEqual(incidents[0]["severity"], "critical")

    def test_consecutive_test_failed_triggers_and_independent_profiles(self):
        # test_failed 曾被遗漏：连续三次测试失败必须触发告警。
        runs = [{"profile_id": "p", "status": "test_failed"} for _ in range(3)]
        incidents = evaluate({"recent_runs": runs})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["kind"], "consecutive_failures")
        self.assertEqual(incidents[0]["subject"], "p")
        self.assertEqual(incidents[0]["severity"], "critical")

        # 成功运行打断连败；不同 profile 各自独立计数。
        mixed = [
            {"profile_id": "p", "status": "test_failed"},
            {"profile_id": "p", "status": "test_failed"},
            {"profile_id": "p", "status": "completed"},
            {"profile_id": "p", "status": "test_failed"},
            {"profile_id": "q", "status": "test_failed"},
            {"profile_id": "q", "status": "test_failed"},
            {"profile_id": "q", "status": "test_failed"},
        ]
        incidents = evaluate({"recent_runs": mixed})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["subject"], "q")

    def test_success_run_breaks_streak(self):
        runs = [{"profile_id": "p", "status": s} for s in (
            "flash_failed", "flash_failed", "completed", "flash_failed",
        )]
        self.assertEqual(evaluate({"recent_runs": runs}), [])

    def test_disk_pressure_below_threshold(self):
        incidents = evaluate({"disk_free_gb": 5.0}, min_free_gb=20)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["kind"], "disk_pressure")
        self.assertEqual(evaluate({"disk_free_gb": 25.0}, min_free_gb=20), [])

    def test_worker_loop_not_running_is_critical(self):
        incidents = evaluate({"worker_status": {"running": False}})
        self.assertEqual(incidents[0]["kind"], "worker_loop_stalled")

    def test_unprofiled_runs_are_skipped_and_latest_run_id_dedups_forever(self):
        unprofiled = [{"id": f"r{i}", "profile_id": "", "status": "aoa_failed"} for i in range(4)]
        self.assertEqual(evaluate({"recent_runs": unprofiled}), [])

        profiled = [
            {"id": "run-104", "profile_id": "nightly", "status": "aoa_failed"},
            {"id": "run-103", "profile_id": "nightly", "status": "aoa_failed"},
            {"id": "run-102", "profile_id": "nightly", "status": "aoa_failed"},
        ]
        incidents = evaluate({"recent_runs": profiled})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["dedup_key"], "consecutive_failures:nightly:aoa_failed:run-104")
        self.assertTrue(incidents[0]["dedup_forever"])

    def test_worker_loop_stalled_tick(self):
        incidents = evaluate({
            "worker_status": {"running": True, "interval_seconds": 10,
                              "last_tick_seconds_ago": 120},
        })
        self.assertEqual(len(incidents), 1)
        self.assertEqual(evaluate({
            "worker_status": {"running": True, "interval_seconds": 10,
                              "last_tick_seconds_ago": 20},
        }), [])
        # 5s 轮询间隔下，16s/30s 的正常慢 tick 不得误报假死（下限 60s）。
        self.assertEqual(evaluate({
            "worker_status": {"running": True, "interval_seconds": 5,
                              "last_tick_seconds_ago": 30},
        }), [])
        self.assertEqual(len(evaluate({
            "worker_status": {"running": True, "interval_seconds": 5,
                              "last_tick_seconds_ago": 61},
        })), 1)

    def test_empty_snapshot_is_quiet(self):
        self.assertEqual(evaluate({}), [])


if __name__ == "__main__":
    unittest.main()
