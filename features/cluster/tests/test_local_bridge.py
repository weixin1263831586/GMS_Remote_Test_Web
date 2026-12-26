"""Tests for the Local Worker Bridge that keeps the Controller registered
as ats-worker-controller inside the cluster database."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from features.cluster.config import ClusterConfig
from features.cluster.repository import ClusterRepository


class LocalBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = ClusterRepository(Path(self.temp.name) / "cluster.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_bridge_registers_local_worker(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        config = ClusterConfig(
            enabled=False,
            local_worker_id="ats-worker-controller",
        )
        bridge = LocalWorkerBridge(self.repo, config)
        bridge._register()
        worker = self.repo.get_worker("ats-worker-controller")
        self.assertIsNotNone(worker)
        self.assertEqual(worker["name"], "ats-worker-controller")
        self.assertEqual(worker["status"], "online")
        self.assertIn("adb", worker["capabilities"])
        self.assertEqual(worker["session_id"], bridge.session_id)
        self.assertEqual(worker["connection_generation"], bridge.connection_generation)
        self.assertTrue(worker["session_id"].startswith("controller-bridge-session-"))

    def test_bridge_normalizes_environment_capacity(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        bridge = LocalWorkerBridge(self.repo, ClusterConfig(enabled=False))
        for value, expected in [("-1", 1), ("0", 1), ("32", 32), ("33", 32)]:
            with self.subTest(value=value), patch.dict(
                "os.environ", {"GMS_LOCAL_WORKER_MAX_JOBS": value}
            ):
                bridge._register()
                self.assertEqual(self.repo.get_worker(bridge.config.local_worker_id)["max_jobs"], expected)

    def test_bridge_reports_tradefed_capabilities_from_local_suites(self):
        """本地 bridge 与真实 Worker 同规：按本机套件启动器如实上报
        cts/gts/vts/sts，不再恒为 True。"""
        from features.cluster.local_bridge import LocalWorkerBridge

        suites_root = Path(self.temp.name) / "GMS-Suite"
        tools_dir = suites_root / "android-gts" / "tools"
        tools_dir.mkdir(parents=True)
        launcher = tools_dir / "gts-tradefed"
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)

        bridge = LocalWorkerBridge(self.repo, ClusterConfig(
            enabled=False, local_worker_id="ats-worker-controller"))
        with patch("features.cluster.local_bridge._suite_roots",
                   return_value=[suites_root]):
            bridge._register()

        capabilities = self.repo.get_worker("ats-worker-controller")["capabilities"]
        self.assertTrue(capabilities["tradefed"])
        self.assertTrue(capabilities["gts"])
        self.assertFalse(capabilities["cts"])

        # 无套件根目录：能力位归 False（注册仍成功）。
        empty_bridge = LocalWorkerBridge(
            self.repo,
            ClusterConfig(enabled=False, local_worker_id="ats-worker-controller"),
        )
        with patch("features.cluster.local_bridge._suite_roots",
                   return_value=[Path(self.temp.name) / "nowhere"]):
            empty_bridge._register()
        empty = self.repo.get_worker("ats-worker-controller")["capabilities"]
        self.assertFalse(empty["tradefed"])
        self.assertFalse(empty["gts"])

    def test_shared_suite_inventory_deduplicates_roots_and_preserves_availability(self):
        from worker.suite_actions import scan_suite_roots

        root = Path(self.temp.name) / "suites"
        directory = root / "android-gts" / "tools"
        directory.mkdir(parents=True)
        launcher = directory / "gts-tradefed"
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)
        result = scan_suite_roots([root, root])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["suite_type"], "GTS")
        self.assertEqual(result[0]["tools_path"], str(directory))
        self.assertTrue(result[0]["available"])

    def test_bridge_heartbeat_updates_devices_and_metrics(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        config = ClusterConfig(enabled=False, local_worker_id="ats-worker-controller")
        bridge = LocalWorkerBridge(self.repo, config)
        bridge._register()
        gib = 1024 ** 3
        with patch(
            "foundation.adb.proxy.recover_managed_state",
            return_value={"recovered": ["target"], "errors": []},
        ) as recover, patch(
            "features.devices.local_proxy_secret",
            return_value=b"x" * 32,
        ), patch(
            "foundation.storage.files.shutil.disk_usage",
            return_value=SimpleNamespace(total=100 * gib, used=69 * gib, free=20 * gib),
        ):
            bridge._heartbeat()
        worker = self.repo.get_worker("ats-worker-controller")
        self.assertIsNotNone(worker)
        self.assertEqual(worker["disk_total_gb"], 100)
        self.assertEqual(worker["disk_free_gb"], 20)
        self.assertEqual(worker["disk_percent"], 78)
        recover.assert_called_once_with(secret=b"x" * 32)

    def test_bridge_takes_over_stale_worker_session_before_heartbeat(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        worker_id = "ats-worker-controller"
        self.repo.register_worker({
            "worker_id": worker_id,
            "name": worker_id,
            "agent_version": "0.5.1",
            "session_id": "worker-session-stale",
        })
        self.repo.mark_worker_offline(worker_id)

        bridge = LocalWorkerBridge(
            self.repo,
            ClusterConfig(enabled=False, local_worker_id=worker_id),
        )
        bridge._register()

        worker = self.repo.get_worker(worker_id)
        self.assertEqual(worker["session_id"], bridge.session_id)
        self.assertEqual(worker["connection_generation"], 2)
        self.assertEqual(bridge.connection_generation, 2)
        with patch.object(bridge, "_real_agent_active", return_value=False), patch(
            "foundation.adb.proxy.recover_managed_state",
            return_value={"recovered": [], "errors": []},
        ), patch(
            "features.devices.local_proxy_secret",
            return_value=b"x" * 32,
        ):
            bridge._heartbeat()

    def test_bridge_re_registers_after_offline(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        config = ClusterConfig(enabled=False, local_worker_id="ats-worker-controller")
        bridge = LocalWorkerBridge(self.repo, config)
        bridge._register()
        self.repo.mark_worker_offline("ats-worker-controller")
        self.assertEqual(self.repo.get_worker("ats-worker-controller")["status"], "offline")
        bridge._registered = False
        bridge._register()
        self.assertEqual(self.repo.get_worker("ats-worker-controller")["status"], "online")

    def test_bridge_start_is_idempotent_and_stop_joins_thread(self):
        from features.cluster.local_bridge import LocalWorkerBridge

        bridge = LocalWorkerBridge(
            self.repo,
            ClusterConfig(enabled=False, local_worker_id="ats-worker-controller"),
        )
        bridge._heartbeat_interval = 0.01
        with patch.object(bridge, "_register"), patch.object(bridge, "_heartbeat"):
            bridge.start()
            first_thread = bridge._thread
            bridge.start()
            self.assertIs(bridge._thread, first_thread)
            self.assertTrue(bridge.stop(timeout=1))

        self.assertFalse(bridge.is_running)

    def test_start_local_bridge_replaces_bridge_for_new_repository(self):
        from features.cluster import local_bridge

        second_repo = ClusterRepository(Path(self.temp.name) / "second.sqlite3")
        config = ClusterConfig(enabled=False, local_worker_id="ats-worker-controller")
        original = local_bridge._bridge
        local_bridge._bridge = None
        try:
            with patch.object(local_bridge.LocalWorkerBridge, "start"), patch.object(
                local_bridge.LocalWorkerBridge,
                "stop",
                return_value=True,
            ) as stop:
                first = local_bridge.start_local_bridge(self.repo, config)
                second = local_bridge.start_local_bridge(second_repo, config)

            self.assertIsNot(first, second)
            stop.assert_called_once()
            self.assertIs(second.repository, second_repo)
        finally:
            local_bridge._bridge = original
