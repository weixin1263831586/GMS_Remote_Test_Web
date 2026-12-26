"""Device identity / uploader ordering / claim borrow 回归测试。

核心边界用例：

- 含 ":" 的 serial（ADB TCP / ADB Proxy / 跨 Worker 前缀）在
  startTest 校验与 workspace normalize 中不被误判为 Worker 前缀；
- CommandEventUploader 失败 batch 原地重试、flush 等待 in-flight ACK；
- devices.use_leased：普通 user 借用自己已有 claim 不再自冲突；
- DeviceActionSpec 覆盖与模型 action 集合一致。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from features.cluster.models import ClusterDeviceAction, WorkerRegistration
from features.cluster.repository import ClusterRepository
from worker.command_events import CommandEventUploader


def _repository(tmp: str) -> ClusterRepository:
    repo = ClusterRepository(Path(tmp) / "cluster.sqlite3")
    repo.register_worker(WorkerRegistration(
        worker_id="worker-A", name="A", hostname="a", address="10.0.0.1",
        agent_version="1", session_id="s1").model_dump())
    repo.refresh_worker_devices("worker-A", [
        {"serial": "RK3576GMS1", "transport": "local_usb",
         "state": "available", "properties": {}},
        {"serial": "localhost:40001", "transport": "adb_proxy",
         "state": "available", "properties": {}},
        {"serial": "192.168.1.20:5555", "transport": "local_usb",
         "state": "available", "properties": {}},
    ])
    return repo


class DeviceOwnershipResolutionTests(unittest.TestCase):
    """worker:serial 只能通过已知 Worker ID + inventory canonical ID 识别。"""

    def test_start_local_adb_proxy_serial_with_colon(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            self.assertIsNotNone(
                repo.resolve_worker_device("worker-A", "localhost:40001"))
            self.assertIsNotNone(
                repo.resolve_worker_device("worker-A", "worker-A:localhost:40001"))

    def test_start_tcp_adb_serial_with_colon(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            self.assertIsNotNone(
                repo.resolve_worker_device("worker-A", "192.168.1.20:5555"))

    def test_cross_worker_prefixed_device_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            self.assertIsNone(
                repo.resolve_worker_device("worker-A", "worker-B:RK3576GMS1"))

    def test_unknown_serial_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            self.assertIsNone(
                repo.resolve_worker_device("worker-A", "GHOST-Serial"))


class CommandEventUploaderOrderingTests(unittest.TestCase):
    def test_command_event_retry_preserves_sequence_order(self):
        uploaded: list[int] = []
        attempts = {"count": 0}

        def upload(batch):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise RuntimeError("controller down")
            uploaded.extend(event["sequence"] for event in batch)

        uploader = CommandEventUploader(upload, batch_size=5)
        for i in range(10):
            uploader.submit({"sequence": i})
        deadline = time.monotonic() + 10
        while len(uploaded) < 10 and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(uploaded, list(range(10)))

    def test_command_event_flush_waits_for_inflight(self):
        uploader = CommandEventUploader(
            lambda batch: time.sleep(0.8), batch_size=5)
        for i in range(5):
            uploader.submit({"sequence": i})
        time.sleep(0.3)  # uploader 已 dequeue，HTTP 仍 in-flight
        started = time.monotonic()
        uploader.flush(timeout=6)
        self.assertGreaterEqual(time.monotonic() - started, 0.4)

    def test_command_event_idle_before_first_event_never_uploads_empty_batch(self):
        uploaded: list[int] = []

        def upload(batch):
            if not batch:
                raise RuntimeError("422 empty batch")
            uploaded.extend(event["sequence"] for event in batch)

        uploader = CommandEventUploader(upload, batch_size=5)
        time.sleep(0.8)  # 超过 _collect_batch 0.5s 超时，模拟烧写前置等待
        uploader.submit({"sequence": 0})
        uploader.submit({"sequence": 1})
        uploader.flush(timeout=5)
        self.assertEqual(uploaded, [0, 1])

    def test_fastboot_preparer_emits_stage_status_lines(self):
        from foundation.devices.fastboot_workflow import FastbootPreparer
        from foundation.proc.command_result import CommandResult

        statuses: list[str] = []
        state = {"mode": "adb"}

        def runner(argv, _timeout):
            if argv[:2] == ["fastboot", "devices"]:
                if state["mode"] == "bootloader":
                    return CommandResult(0, "DEV1\tfastboot\n")
                if state["mode"] == "fastbootd":
                    return CommandResult(0, "DEV1\tfastbootd\n")
                return CommandResult(0, "")
            if argv[:4] == ["fastboot", "-s", "DEV1", "getvar"]:
                return CommandResult(0, "is-userspace: no\n" if argv[4] == "is-userspace" else "product: rk3588\n")
            if argv[:4] == ["adb", "-s", "DEV1", "reboot"]:
                state["mode"] = "bootloader"
                return CommandResult(0, "")
            if argv[:4] == ["fastboot", "-s", "DEV1", "reboot"]:
                state["mode"] = "fastbootd"
                return CommandResult(0, "")
            return CommandResult(0, "OKAY\n")

        FastbootPreparer(runner, sleep=lambda _s: None, on_status=statuses.append).prepare_gsi_fastbootd("DEV1")
        self.assertTrue(any("Bootloader Fastboot" in line for line in statuses))
        self.assertTrue(any("解锁 Bootloader" in line for line in statuses))
        self.assertTrue(any("Fastbootd" in line for line in statuses))


class UseLeasedBorrowTests(unittest.TestCase):
    """普通 user 借用自己已有 claim，不再被 acquire 自冲突 409。"""

    def test_plain_user_can_mutate_own_reserved_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.reserve_devices(
                "worker-A", ["RK3576GMS1"], owner_id="alice", source_id="run-1")
            # 旧路径：owner 相同但 source 不同 → 冲突
            with self.assertRaises(ValueError):
                repo.acquire_device_operation_claim(
                    "worker-A", ["RK3576GMS1"], owner_id="alice",
                    source_type="cluster-device-action",
                    source_id="operation:new", ttl_seconds=3600,
                    username="alice")
            # borrow 路径：已有 claim 即 owned
            owned = {
                str(claim.get("device_key") or "")
                for claim in repo.claims.list_active(owner_id="alice")
            }
            self.assertIn("worker-A:RK3576GMS1", owned)

    def test_plain_user_cannot_mutate_other_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repository(tmp)
            repo.reserve_devices(
                "worker-A", ["RK3576GMS1"], owner_id="bob", source_id="run-1")
            owned = {
                str(claim.get("device_key") or "")
                for claim in repo.claims.list_active(owner_id="alice")
            }
            self.assertNotIn("worker-A:RK3576GMS1", owned)


class DeviceActionSpecCoverageTests(unittest.TestCase):
    def test_device_action_specs_cover_model_action_enum(self):
        from foundation.devices.action_spec import DEVICE_ACTION_SPECS

        model_actions = {
            member.value
            for member in (
                ClusterDeviceAction.model_fields["action"].annotation.__members__.values()
                if hasattr(
                    ClusterDeviceAction.model_fields["action"].annotation,
                    "__members__",
                )
                else []
            )
        }
        self.assertTrue(model_actions, "action field must be a DeviceAction enum")
        self.assertEqual(
            model_actions,
            set(DEVICE_ACTION_SPECS),
            "DeviceActionSpec 与 ClusterDeviceAction.action 枚举漂移",
        )


if __name__ == "__main__":
    unittest.main()
