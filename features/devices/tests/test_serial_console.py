from __future__ import annotations

import asyncio
import os
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from features.auth import access as auth_access
from features.devices.serial import access as serial_console_access
from features.devices.serial import api as serial_console_api
from features.devices.serial.access import (
    SerialWriterClaim,
    device_serial_availability,
    visible_ports,
)
from features.devices.serial.service import (
    SerialConsoleService,
    _port_display_key,
    _tty_natural_key,
    schedule_idle_stop,
    serial_port_identity,
    usb_bus_node,
)
from features.devices.serial.storage import BindingStore
from foundation.devices.locks import DeviceLockManager
from foundation.observability.timestamps import parse_utc


class _FakeDevice:
    def __init__(self, device_node: str, *, action: str = "", driver: str = "ftdi_sio"):
        self.device_node = device_node
        self.action = action
        self.driver = driver
        self.parent = None
        self.sys_path = "/sys/devices/pci/usb1/1-1/ttyUSB0"
        self.properties = {
            "ID_VENDOR_ID": "0403",
            "ID_MODEL_ID": "6001",
            "ID_PATH": "pci-0000:00:14.0-usb-0:1:1.0",
            "ID_SERIAL_SHORT": "A6022883",
            "ID_VENDOR": "FTDI",
            "ID_MODEL": "FT232R_USB_UART",
        }


class _FakeContext:
    def __init__(self, devices):
        self.devices = devices

    def list_devices(self, *, subsystem: str):
        if subsystem != "tty":
            return []
        return list(self.devices)


class _FakeSerial:
    def __init__(self, chunks: list[bytes]):
        self.chunks = list(chunks)
        self.writes: list[bytes] = []
        self.closed = False
        self.data_read = threading.Event()

    @property
    def in_waiting(self):
        return len(self.chunks[0]) if self.chunks else 0

    def read(self, _size: int) -> bytes:
        if self.closed:
            raise OSError("port closed")
        if self.chunks:
            value = self.chunks.pop(0)
            self.data_read.set()
            return value
        time.sleep(0.01)
        return b""

    def write(self, value: bytes) -> int:
        self.writes.append(value)
        return len(value)

    def close(self):
        self.closed = True


class _CloseRaceSerial(_FakeSerial):
    """复现 pyserial close() 竞态：fd 已置 None、is_open 仍为 True 时 read() 抛 TypeError。"""

    def __init__(self, chunks: list[bytes]):
        super().__init__(chunks)
        self.read_blocked = threading.Event()
        self.closed_event = threading.Event()

    def read(self, size: int) -> bytes:
        if self.chunks:
            return super().read(size)
        # 模拟阻塞在 os.read() 的捕获线程：close() 并发发生后才抛出竞态错误。
        self.read_blocked.set()
        self.closed_event.wait(timeout=5)
        raise TypeError("'NoneType' object cannot be interpreted as an integer")

    def close(self):
        super().close()
        self.closed_event.set()


class SerialConsoleStoreTests(unittest.TestCase):
    def test_binding_round_trip_update_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bindings.json"
            store = BindingStore(path)
            saved = store.upsert(
                "usb-FTDI_A-if00-port0",
                {
                    "label": "RK board",
                    "note": "rack 2",
                    "baudrate": 1_500_000,
                    "capture_enabled": True,
                    "newline": "cr",
                },
            )
            self.assertEqual(saved["baudrate"], 1_500_000)
            self.assertTrue(saved["capture_enabled"])
            self.assertEqual(saved["binding_version"], 2)
            self.assertFalse(saved["identity_verified"])
            self.assertEqual(
                BindingStore(path).get("usb-FTDI_A-if00-port0")["label"],
                "RK board",
            )
            self.assertTrue(store.delete("usb-FTDI_A-if00-port0"))
            self.assertIsNone(store.get("usb-FTDI_A-if00-port0"))

    def test_structured_binding_caches_device_and_worker_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BindingStore(Path(directory) / "bindings.json")
            saved = store.upsert(
                "usb-FTDI_A-if00-port0",
                {"device_id": "DEVICE-1", "worker_id": "worker-a"},
            )
            self.assertEqual(saved["device_id"], "DEVICE-1")
            self.assertEqual(saved["worker_id"], "worker-a")
            self.assertTrue(saved["identity_verified"])

    def test_note_only_binding_without_device_is_not_verified(self):
        """设备无法开机时的绑定：无 device_id → 不标记 identity_verified。"""
        with tempfile.TemporaryDirectory() as directory:
            store = BindingStore(Path(directory) / "bindings.json")
            saved = store.upsert(
                "usb-FTDI_A-if00-port0",
                {"note": "板卡无法开机", "baudrate": 1_500_000},
            )
            self.assertEqual(saved["device_id"], "")
            self.assertEqual(saved["worker_id"], "")
            self.assertFalse(saved["identity_verified"])
            self.assertEqual(saved["note"], "板卡无法开机")

    def test_invalid_baudrate_and_port_key_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BindingStore(Path(directory) / "bindings.json")
            with self.assertRaisesRegex(ValueError, "波特率"):
                store.upsert("ttyUSB0", {"baudrate": 20})
            with self.assertRaisesRegex(ValueError, "串口标识"):
                store.upsert("../ttyUSB0", {"baudrate": 115200})


class UsbBusNodeTests(unittest.TestCase):
    def test_extracts_physical_bus_node_from_sys_path(self):
        self.assertEqual(
            usb_bus_node("/sys/devices/platform/usb/1-14:1.0/tty/ttyUSB0"),
            "1-14",
        )
        self.assertEqual(
            usb_bus_node("/sys/devices/pci/usb1/1-1.2:1.0/ttyUSB0"),
            "1-1.2",
        )
        self.assertEqual(usb_bus_node(""), "")
        self.assertEqual(usb_bus_node("/sys/devices/pci/usb1"), "")


class PortDisplayOrderTests(unittest.TestCase):
    def test_tty_natural_key_orders_numeric_suffixes_numerically(self):
        self.assertEqual(_tty_natural_key("ttyUSB2"), ("ttyUSB", 2))
        self.assertEqual(_tty_natural_key("ttyACM10"), ("ttyACM", 10))
        self.assertEqual(
            _tty_natural_key("usb-FTDI_A-if00-port0"),
            ("usb-FTDI_A-if00-port", 0),
        )
        # 无数字后缀的键排在该前缀的最前面。
        self.assertEqual(_tty_natural_key("ttyUSB"), ("ttyUSB", -1))

    def test_ports_sort_online_by_devname_then_offline_bindings(self):
        """字典序会把 ttyUSB10 排到 ttyUSB2 前；在位口自然序在前，离线绑定垫底。"""

        ports = [
            {"port_key": "ttyUSB10", "devname": "/dev/ttyUSB10"},
            {"port_key": "usb-FTDI_old-if00-port0", "devname": ""},
            {"port_key": "ttyUSB2", "devname": "/dev/ttyUSB2"},
            {"port_key": "ttyACM3", "devname": "/dev/ttyACM3"},
        ]
        ports.sort(key=_port_display_key)
        self.assertEqual(
            [item["port_key"] for item in ports],
            ["ttyACM3", "ttyUSB2", "ttyUSB10", "usb-FTDI_old-if00-port0"],
        )


class SerialConsoleServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.by_id = Path(self.temp.name) / "by-id"
        self.by_id.mkdir()
        self.stable_name = "usb-FTDI_FT232R_USB_UART_A6022883-if00-port0"
        os.symlink("/dev/ttyUSB0", self.by_id / self.stable_name)
        self.devices = [_FakeDevice("/dev/ttyUSB0")]

    def tearDown(self):
        self.temp.cleanup()

    def make_service(self, *, serial_factory=None, **kwargs):
        return SerialConsoleService(
            self.temp.name,
            serial_factory=serial_factory,
            udev_context_factory=lambda: _FakeContext(self.devices),
            by_id_root=self.by_id,
            retry_interval=0.01,
            **kwargs,
        )

    def test_enumeration_prefers_by_id_and_exposes_usb_metadata(self):
        service = self.make_service()
        ports = service.list_ports()
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["port_key"], self.stable_name)
        self.assertEqual(ports[0]["by_id"], str(self.by_id / self.stable_name))
        self.assertEqual(ports[0]["vendor_product"], "0403:6001")
        self.assertEqual(ports[0]["driver"], "ftdi_sio")
        # USB 身份扩展字段：与 lsusb / AOA usb_only 清单对账（如 FT232R 调试小板）。
        self.assertEqual(ports[0]["usb_serial"], "A6022883")
        self.assertEqual(ports[0]["usb_vendor_name"], "FTDI")
        self.assertEqual(ports[0]["usb_model_name"], "FT232R_USB_UART")
        self.assertEqual(ports[0]["usb_bus_node"], "1-1")

    def test_enumeration_uses_usb_path_instead_of_unstable_tty_number(self):
        (self.by_id / self.stable_name).unlink()
        service = self.make_service()
        port = service.list_ports()[0]
        expected = serial_port_identity(
            by_id="",
            devname="/dev/ttyUSB0",
            usb_path="pci-0000:00:14.0-usb-0:1:1.0",
        )
        self.assertEqual(port["port_key"], expected["port_key"])
        self.assertEqual(port["identity_source"], "usb-path")
        self.assertTrue(port["identity_stable"])

    def test_device_availability_requires_explicit_binding(self):
        local_worker = "ats-worker-controller"
        unbound = [{"port_key": "p1", "online": True, "binding": None}]
        result = device_serial_availability(
            unbound, device_id="D1", worker_id=local_worker
        )
        self.assertFalse(result["available"])
        self.assertEqual(result["state"], "unbound")
        # 未绑定时把候选端口键交给调用方，省掉再列一次端口的往返。
        candidate_actions = [
            item for item in result["next_actions"] if item.get("port_keys")
        ]
        self.assertEqual(candidate_actions, [{
            "action": "核对线缆后把该设备绑定到候选串口，再读取串口日志",
            "port_keys": ["p1"],
        }])
        bound = [{
            "port_key": "p1", "devname": "/dev/ttyUSB0", "online": True,
            "capture_active": True, "last_output_at": "2026-09-23T00:00:00Z",
            "binding": {"device_id": "D1", "worker_id": local_worker},
        }]
        result = device_serial_availability(
            bound, device_id="D1", worker_id=local_worker
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["confidence"], "output_verified")

    def test_unbound_without_candidates_keeps_the_plain_hint(self):
        local_worker = "ats-worker-controller"
        result = device_serial_availability(
            [], device_id="D1", worker_id=local_worker
        )
        self.assertEqual(result["state"], "unbound")
        self.assertEqual(
            result["next_actions"],
            [{"action": "由人工核对线缆后，在设备串口页完成绑定"}],
        )

    def test_usb_io_error_has_actionable_message(self):
        error = OSError(5, "Input/output error")
        self.assertEqual(
            self.make_service()._friendly_serial_error(error),
            "USB 串口通信异常：请重新插拔 FTDI 或更换 USB 端口，系统将自动重连",
        )

    def test_capture_populates_backlog_log_and_accepts_console_input(self):
        handle = _FakeSerial([b"U-Boot 2024\n", b"Starting kernel\n"])
        service = self.make_service(serial_factory=lambda **_kwargs: handle)
        kernel_recorded = threading.Event()
        record_data = service._record_data

        def record(port_key, runtime, data):
            record_data(port_key, runtime, data)
            if b'Starting kernel' in data:
                kernel_recorded.set()

        service._record_data = record
        service.update_binding(
            self.stable_name,
            {
                "label": "RK3572",
                "baudrate": 1_500_000,
                "capture_enabled": True,
                "newline": "cr",
            },
            owner_id="owner-a",
            actor_id="actor-a",
        )
        try:
            self.assertTrue(kernel_recorded.wait(timeout=5), 'capture did not persist the second chunk')
            log = service.read_log(self.stable_name)
            self.assertIn("U-Boot 2024", log["content"])
            self.assertIn("Starting kernel", log["content"])
            runtime = service._runtime(self.stable_name)
            self.assertIn("U-Boot 2024", "".join(runtime.backlog))
            claim = SerialWriterClaim(
                "serial-console:test",
                "D1",
                "ats-worker-controller:D1",
                "owner-a",
                lease_id="claim-test",
                generation=1,
            )
            with patch(
                "features.devices.serial.access.writer_claim_is_current",
                return_value=True,
            ):
                self.assertEqual(
                    service.write(self.stable_name, "help", append_newline=True, claim=claim),
                    5,
                )
            self.assertEqual(handle.writes, [b"help\r"])
        finally:
            service.stop()

    def test_console_subscription_reads_without_persistent_capture(self):
        handle = _FakeSerial([b"loader> "])
        service = self.make_service(serial_factory=lambda **_kwargs: handle)
        service.update_binding(
            self.stable_name,
            {"baudrate": 115200, "capture_enabled": False},
        )

        async def exercise():
            subscriber_id, queue, _backlog = await service.subscribe(self.stable_name)
            data = await asyncio.wait_for(queue.get(), timeout=1)
            service.unsubscribe(self.stable_name, subscriber_id)
            return data

        try:
            self.assertEqual(asyncio.run(exercise()), "loader> ")
            self.assertEqual(service.list_log_dates(self.stable_name), [])
        finally:
            service.stop()

    def test_delete_binding_disconnects_an_open_console(self):
        service = self.make_service(serial_factory=lambda **_kwargs: _FakeSerial([]))
        service.update_binding(
            self.stable_name,
            {"baudrate": 115200, "capture_enabled": False},
        )

        async def exercise():
            subscriber_id, queue, _backlog = await service.subscribe(self.stable_name)
            self.assertTrue(service.delete_binding(self.stable_name))
            self.assertIsNone(await asyncio.wait_for(queue.get(), timeout=1))
            service.unsubscribe(self.stable_name, subscriber_id)

        try:
            asyncio.run(exercise())
            self.assertIsNone(service.store.get(self.stable_name))
        finally:
            service.stop()

    def test_concurrent_close_race_does_not_record_spurious_error(self):
        handles: list[_CloseRaceSerial] = []

        def factory(**_kwargs) -> _CloseRaceSerial:
            handle = _CloseRaceSerial([b"U-Boot 2024\n"])
            handles.append(handle)
            return handle

        service = self.make_service(serial_factory=factory)
        service.update_binding(
            self.stable_name,
            {"baudrate": 115200, "capture_enabled": False},
        )

        async def exercise():
            subscriber_id, _queue, _backlog = await service.subscribe(self.stable_name)
            return subscriber_id

        try:
            subscriber_id = asyncio.run(exercise())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not handles:
                time.sleep(0.01)
            self.assertTrue(handles, "捕获线程未创建串口句柄")
            self.assertTrue(handles[0].data_read.wait(timeout=2))
            # 等捕获线程阻塞在 read() 内，再走生产路径：用户点击控制台
            # “关闭”→ 退订 → 无订阅且无采集 → _stop_worker 并发关句柄。
            self.assertTrue(handles[0].read_blocked.wait(timeout=2))
            service.unsubscribe(self.stable_name, subscriber_id)
            runtime = service._runtime(self.stable_name)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and runtime.thread and runtime.thread.is_alive():
                time.sleep(0.01)
            # pyserial close() 竞态窗口内 read() 抛出的 TypeError 不应
            # 被当作串口故障残留在 runtime.error 中展示给用户。
            self.assertEqual(runtime.error, "")
            self.assertIn("U-Boot 2024", "".join(runtime.backlog))
        finally:
            service.stop()

    def test_utf8_character_split_across_reads_is_not_corrupted(self):
        service = self.make_service()
        runtime = service._runtime(self.stable_name)
        encoded = "启动完成\n".encode()
        service._record_data(self.stable_name, runtime, encoded[:2])
        service._record_data(self.stable_name, runtime, encoded[2:])
        self.assertEqual("".join(runtime.backlog), "启动完成\n")

    def test_retention_removes_old_and_caps_total_bytes(self):
        service = self.make_service(max_log_bytes=10, retention_days=14)
        directory = service._port_log_dir(self.stable_name)
        directory.mkdir(parents=True)
        old = datetime.now().date() - timedelta(days=30)
        yesterday = datetime.now().date() - timedelta(days=1)
        today = datetime.now().date()
        (directory / f"{old:%Y%m%d}.log").write_bytes(b"old")
        (directory / f"{yesterday:%Y%m%d}.log").write_bytes(b"12345678")
        (directory / f"{today:%Y%m%d}.log").write_bytes(b"abcdefgh")
        service.cleanup_retention(self.stable_name)
        files = list(directory.glob("*.log"))
        self.assertFalse((directory / f"{old:%Y%m%d}.log").exists())
        self.assertLessEqual(sum(path.stat().st_size for path in files), 10)

    def test_hotplug_remove_and_add_updates_runtime_state(self):
        service = self.make_service()
        service.list_ports()
        runtime = service._runtime(self.stable_name)
        runtime.online = True
        self.devices.clear()
        service.handle_udev_event("remove", _FakeDevice("/dev/ttyUSB0", action="remove"))
        self.assertFalse(runtime.online)
        self.assertIn("拔出", runtime.error)
        self.devices.append(_FakeDevice("/dev/ttyUSB0", action="add"))
        service.handle_udev_event("add", self.devices[0])
        self.assertTrue(runtime.online)


class _ApiService:
    def __init__(self, log_path: Path):
        self.log_file = log_path
        self.binding = {
            "label": "board",
            "note": "",
            "baudrate": 1_500_000,
            "capture_enabled": False,
            "newline": "cr",
        }

    def list_ports(self):
        return [{"port_key": "ttyUSB0", "devname": "/dev/ttyUSB0", "binding": None}]

    def update_binding(self, _key, value, **_kwargs):
        self.binding.update(value)
        return dict(self.binding)

    def delete_binding(self, _key):
        return True

    def set_capture(self, _key, enabled, **_kwargs):
        self.binding["capture_enabled"] = enabled
        return dict(self.binding)

    def read_log(self, _key, *, date=None, tail=500):
        return {"date": date or "20260910", "content": "boot\n", "lines": 1, "available_dates": ["20260910"]}

    def log_path(self, _key, _date=None):
        return self.log_file

    def clear_logs(self, _key):
        return 1


class SerialConsoleApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temp.name) / "20260910.log"
        self.log_path.write_text("boot\n", encoding="utf-8")
        self.service = _ApiService(self.log_path)
        app = FastAPI()
        app.include_router(serial_console_api.router)
        app.include_router(serial_console_api.page_router)
        self.patch = patch.object(
            serial_console_api, "serial_console_service", self.service
        )
        self.patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.patch.stop()
        self.temp.cleanup()

    def test_rest_endpoints(self):
        ports_data = self.client.get("/api/devices/console/ports").json()["data"]
        self.assertEqual(ports_data["count"], 1)
        self.assertIsNotNone(parse_utc(ports_data["updated_at"]))
        availability = self.client.get(
            "/api/devices/console/availability/DEVICE-1"
        ).json()["data"]
        self.assertEqual(availability["state"], "unbound")
        self.assertFalse(availability["available"])
        response = self.client.put(
            "/api/devices/console/bindings/ttyUSB0",
            json={
                "label": "DEVICE-1", "device_id": "DEVICE-1",
                "baudrate": 115200, "capture_enabled": True,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["binding"]["baudrate"], 115200)
        self.assertEqual(
            self.client.post("/api/devices/console/ports/ttyUSB0/capture/stop").status_code,
            200,
        )
        logs = self.client.get(
            "/api/devices/console/ports/ttyUSB0/logs?date=20260910&tail=200"
        )
        self.assertEqual(logs.json()["data"]["content"], "boot\n")
        self.assertEqual(
            self.client.get(
                "/api/devices/console/ports/ttyUSB0/logs/download?date=20260910"
            ).content,
            b"boot\n",
        )
        self.assertEqual(
            self.client.delete("/api/devices/console/ports/ttyUSB0/logs").status_code,
            200,
        )
        self.assertEqual(
            self.client.delete("/api/devices/console/bindings/ttyUSB0").status_code,
            200,
        )

    def test_binding_without_device_allows_note_only_for_unbootable_boards(self):
        """设备无法开机拿不到 SN 时：不关联设备也可保存绑定（仅备注）。"""
        response = self.client.put(
            "/api/devices/console/bindings/ttyUSB0",
            json={"note": "7486-03# 板卡无法开机", "baudrate": 1500000},
        )
        self.assertEqual(response.status_code, 200, response.text)
        binding = response.json()["data"]["binding"]
        self.assertEqual(binding["device_id"], "")
        self.assertEqual(binding["worker_id"], "")
        # 极简 fake service 不合成 identity_verified；真实 store 行为
        # 在 BindingStore 测试里断言。
        self.assertFalse(binding.get("identity_verified"))
        self.assertEqual(binding["note"], "7486-03# 板卡无法开机")

    def test_device_binding_still_requires_local_worker(self):
        # 关联设备的绑定仍只允许本机 Worker；空设备绑定不走该校验。
        foreign = self.client.put(
            "/api/devices/console/bindings/ttyUSB0",
            json={"device_id": "DEVICE-1", "worker_id": "worker-b"},
        )
        self.assertEqual(foreign.status_code, 422)

    def test_empty_log_read_carries_capture_status_hint(self):
        # 空结果必须能区分「没接线 / 没绑定 / 没开采集」。
        self.service.read_log = lambda _key, **_kw: {
            "date": "20260910",
            "content": "",
            "lines": 0,
            "available_dates": [],
        }
        logs = self.client.get("/api/devices/console/ports/ttyUSB0/logs")
        self.assertEqual(logs.status_code, 200, logs.text)
        data = logs.json()["data"]
        self.assertEqual(data["lines"], 0)
        status = data["capture_status"]
        self.assertFalse(status["bound"])
        self.assertIn("绑定", status["hint"])

        self.service.list_ports = lambda: [
            {
                "port_key": "ttyUSB0",
                "devname": "/dev/ttyUSB0",
                "online": True,
                "binding": {"label": "board"},
                "capture_enabled": True,
                "capture_active": True,
                "error": None,
            }
        ]
        idle = self.client.get("/api/devices/console/ports/ttyUSB0/logs")
        status = idle.json()["data"]["capture_status"]
        self.assertTrue(status["bound"])
        self.assertTrue(status["device_online"])
        self.assertTrue(status["capture_enabled"])
        self.assertIn("波特率", status["hint"])

        self.service.list_ports = lambda: [
            {
                "port_key": "ttyUSB0", "devname": "/dev/ttyUSB0",
                "online": True, "binding": {"label": "board"},
                "capture_enabled": True, "capture_active": False,
                "error": "串口被占用",
            }
        ]
        busy = self.client.get("/api/devices/console/ports/ttyUSB0/logs")
        self.assertIn("被占用", busy.json()["data"]["capture_status"]["hint"])

        self.service.list_ports = lambda: [
            {
                "port_key": "ttyUSB0",
                "devname": "/dev/ttyUSB0",
                "online": False,
                "binding": {"label": "board"},
                "capture_enabled": True,
                "capture_active": False,
                "error": "拔出",
            }
        ]
        offline = self.client.get("/api/devices/console/ports/ttyUSB0/logs")
        status = offline.json()["data"]["capture_status"]
        self.assertFalse(status["device_online"])
        self.assertIn("不在线", status["hint"])

    def test_agent_console_read_requires_devices_read_scope(self):
        request = SimpleNamespace(state=SimpleNamespace(auth_method="agent_token"))
        user = object()
        scope_dependency = Mock(return_value=user)
        with patch.object(
            serial_console_api,
            "require_authenticated_user_when_auth_required",
            return_value=user,
        ), patch.object(
            serial_console_api,
            "require_agent_scope",
            return_value=scope_dependency,
        ) as require_scope:
            result = serial_console_api._require_console_read(request)

        self.assertIs(result, user)
        require_scope.assert_called_once_with("devices.read")
        scope_dependency.assert_called_once_with(request)

    def test_agent_port_visibility_applies_worker_and_device_acl(self):
        request = SimpleNamespace(
            state=SimpleNamespace(
                auth_method="agent_token",
                agent_token_record={
                    "allowed_workers": "worker-a",
                    "allowed_devices": "D1",
                },
            )
        )
        ports = [
            {"port_key": "p1", "binding": {"worker_id": "worker-a", "device_id": "D1"}},
            {"port_key": "p2", "binding": {"worker_id": "worker-a", "device_id": "D2"}},
            {"port_key": "p3", "binding": None},
        ]
        self.assertEqual([item["port_key"] for item in visible_ports(request, ports)], ["p1"])

    def test_embedded_page_inlines_assets(self):
        response = self.client.get("/devices-console")
        self.assertEqual(response.status_code, 200)
        self.assertIn("设备串口", response.text)
        self.assertNotIn("{{CONSOLE_JS}}", response.text)

    def test_websocket_rejects_failed_handshake_authentication(self):
        with patch.object(
            serial_console_api,
            "validate_websocket_request",
            return_value=(None, 4401),
        ), self.assertRaises(WebSocketDisconnect) as raised, self.client.websocket_connect(
            "/api/devices/console/ws/ttyUSB0"
        ):
            pass
        self.assertEqual(raised.exception.code, 4401)


# --- Merged from test_serial_console_access.py ---

def test_serial_write_uses_live_permission_and_never_inherits_machine_elevation():
    user = SimpleNamespace(role="user", has_permission=lambda _: False)
    connection = SimpleNamespace(state=SimpleNamespace(auth_method="session"))
    with patch.object(auth_access, "is_elevated", side_effect=[False, True, False]) as elevated:
        assert not serial_console_api._websocket_can_write(connection, user)
        assert serial_console_api._websocket_can_write(connection, user)
        assert not serial_console_api._websocket_can_write(connection, user)
        assert elevated.call_count == 3
        elevated.assert_called_with(connection, revalidate_session=True)
    with patch.object(auth_access, "is_elevated", return_value=True) as elevated:
        connection.state.auth_method = "agent_token"
        assert not auth_access.has_permission(connection, user, "devices.inventory")
        connection.state.auth_method = "machine_authority"
        assert not auth_access.has_permission(connection, user, "devices.inventory")
        elevated.assert_not_called()


def test_availability_confidence_distinguishes_present_open_and_output():
    worker_id = "ats-worker-controller"
    base = {
        "port_key": "p1",
        "online": True,
        "binding": {"device_id": "D1", "worker_id": worker_id},
    }
    with patch.object(
        serial_console_access, "get_local_worker_id", return_value=worker_id
    ):
        present = serial_console_access.device_serial_availability(
            [base], device_id="D1", worker_id=worker_id
        )
        opened = serial_console_access.device_serial_availability(
            [{**base, "capture_active": True}], device_id="D1", worker_id=worker_id
        )
        output = serial_console_access.device_serial_availability(
            [{**base, "capture_active": True, "last_output_at": "now"}],
            device_id="D1",
            worker_id=worker_id,
        )
    assert present["confidence"] == "explicit_binding"
    assert opened["confidence"] == "open_verified"
    assert output["confidence"] == "output_verified"


def test_writer_claim_fences_the_bound_device():
    user = SimpleNamespace(
        resource_owner_id="owner-1", username="operator", actor_id="user-1"
    )
    port = {
        "port_key": "p1",
        "binding": {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "identity_verified": True,
        },
    }
    record = {"device_key": "ats-worker-controller:D1", "id": "claim-1"}
    with patch.object(
        serial_console_access.device_lock_manager,
        "lock_devices",
        return_value=(True, [record]),
    ) as lock_devices, patch.object(
        serial_console_access, "audit_console_event"
    ), patch.object(
        serial_console_access,
        "get_local_worker_id",
        return_value="ats-worker-controller",
    ):
        claim = serial_console_access.acquire_writer_claim(user, port)
    assert claim.device_id == "D1"
    assert claim.device_key == "ats-worker-controller:D1"
    assert lock_devices.call_args.kwargs["allow_existing_source"] is False


def test_stale_writer_cannot_write_or_release_a_newer_claim(tmp_path, monkeypatch):
    """A lost serial writer must not emit bytes or drop the successor claim."""
    manager = DeviceLockManager(
        tmp_path / "claims.sqlite3", local_worker_id="ats-worker-controller"
    )
    monkeypatch.setattr(serial_console_access, "device_lock_manager", manager)
    monkeypatch.setattr(
        serial_console_access, "get_local_worker_id", lambda: "ats-worker-controller"
    )
    monkeypatch.setattr(serial_console_access, "audit_console_event", lambda *_a, **_k: None)
    service = SerialConsoleService(tmp_path / "console")
    service.store.upsert(
        "p1",
        {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "baudrate": 115200,
            "newline": "lf",
        },
    )
    written: list[bytes] = []

    def _write(payload: bytes) -> int:
        written.append(payload)
        return len(payload)

    service._runtime("p1").handle = SimpleNamespace(write=_write)
    port = {
        "port_key": "p1",
        "binding": {
            "device_id": "D1",
            "worker_id": "ats-worker-controller",
            "identity_verified": True,
        },
    }
    alice = SimpleNamespace(resource_owner_id="alice", username="alice", actor_id="alice")
    bob = SimpleNamespace(resource_owner_id="bob", username="bob", actor_id="bob")
    alice_claim = serial_console_access.acquire_writer_claim(alice, port)
    assert service.write("p1", "a", claim=alice_claim) == 1

    assert manager.force_unlock_device("D1")[0] is True
    bob_claim = serial_console_access.acquire_writer_claim(bob, port)
    with pytest.raises(RuntimeError, match="租约"):
        service.write("p1", "b", claim=alice_claim)
    assert written == [b"a"]

    serial_console_access.release_writer_claim(alice_claim, alice, port)
    active = manager.registry.active_claim(bob_claim.device_key)
    assert active is not None
    assert active["id"] == bob_claim.lease_id
    assert int(active["generation"]) == bob_claim.generation
    assert service.write("p1", "c", claim=bob_claim) == 1
    assert written == [b"a", b"c"]
    serial_console_access.release_writer_claim(bob_claim, bob, port)
    assert manager.registry.active_claim(bob_claim.device_key) is None


def test_writer_claim_rejects_legacy_unverified_binding():
    with patch.object(
        serial_console_access,
        "get_local_worker_id",
        return_value="ats-worker-controller",
    ), pytest.raises(RuntimeError, match="重新绑定"):
        serial_console_access.acquire_writer_claim(
            None,
            {
                "port_key": "p1",
                "binding": {
                    "device_id": "D1",
                    "worker_id": "ats-worker-controller",
                    "identity_verified": False,
                },
            },
        )


# --- Merged from test_serial_console_subscribers.py ---

class _IdleStopService:
    def __init__(self):
        self.desired = False
        self.stopped = []

    def _desired(self, _port_key):
        return self.desired

    def _stop_worker(self, port_key):
        self.stopped.append(port_key)


def test_idle_stop_waits_for_refresh_reconnect():
    service = _IdleStopService()
    schedule_idle_stop(service, "port-1", delay=0.02)
    service.desired = True
    time.sleep(0.05)
    assert service.stopped == []


def test_idle_stop_closes_abandoned_console():
    service = _IdleStopService()
    schedule_idle_stop(service, "port-1", delay=0.02)
    time.sleep(0.05)
    assert service.stopped == ["port-1"]


# --- Merged from test_serial_console_ui_contract.py ---

_CONSOLE_UI_SCRIPT = Path("features/devices/ui/page.js").read_text(
    encoding="utf-8", errors="ignore"
)


def test_port_refresh_rejects_stale_responses_and_deduplicates_background_polling():
    assert "portsRequestGeneration" in _CONSOLE_UI_SCRIPT
    assert "portsRequestsInFlight" in _CONSOLE_UI_SCRIPT
    assert "if (silent && state.portsRequestsInFlight > 0) return;" in _CONSOLE_UI_SCRIPT
    assert "const generation = ++state.portsRequestGeneration;" in _CONSOLE_UI_SCRIPT
    assert "if (generation !== state.portsRequestGeneration) return;" in _CONSOLE_UI_SCRIPT


def test_history_refresh_is_bound_to_the_console_session_generation():
    assert "const portKey = session.portKey;" in _CONSOLE_UI_SCRIPT
    assert "const generation = ++session.historyGeneration;" in _CONSOLE_UI_SCRIPT
    assert (
        "if (generation !== session.historyGeneration || session.closed) return;"
    ) in _CONSOLE_UI_SCRIPT
    assert "session.historyGeneration += 1;" in _CONSOLE_UI_SCRIPT


def test_websocket_disconnect_revokes_write_controls():
    assert "function setWritable(session, writable, elevationRequired = false)" in _CONSOLE_UI_SCRIPT
    assert "socket.onerror = () =>" in _CONSOLE_UI_SCRIPT
    assert "socket.onclose = event =>" in _CONSOLE_UI_SCRIPT
    assert _CONSOLE_UI_SCRIPT.count("setWritable(session, false);") >= 5
    assert (
        "if (message.type === 'backlog') "
        "setWritable(session, Boolean(message.writable), Boolean(message.elevation_required));"
    ) in _CONSOLE_UI_SCRIPT


def test_failed_send_preserves_user_input():
    assert "return false;" in _CONSOLE_UI_SCRIPT
    assert "return true;" in _CONSOLE_UI_SCRIPT
    assert "if (sendInput(session, input.value, true)) input.value = '';" in _CONSOLE_UI_SCRIPT


def test_background_refresh_tracks_embedded_visibility():
    assert "function syncPortAutoRefresh(visible)" in _CONSOLE_UI_SCRIPT
    assert "window.GmsResources.listen(window, 'gms:embedded-visibility'" in _CONSOLE_UI_SCRIPT
    assert "syncPortAutoRefresh(event.detail?.visible !== false);" in _CONSOLE_UI_SCRIPT
    assert "syncPortAutoRefresh(false);" in _CONSOLE_UI_SCRIPT


def test_console_tabs_support_multiple_concurrent_sessions():
    assert "sessions: []," in _CONSOLE_UI_SCRIPT
    assert "function sessionByKey(portKey)" in _CONSOLE_UI_SCRIPT
    assert "function renderConsoleTabs()" in _CONSOLE_UI_SCRIPT
    assert "function buildConsolePane(session, port)" in _CONSOLE_UI_SCRIPT
    assert "function closeConsole(portKey)" in _CONSOLE_UI_SCRIPT
    assert "session.terminal.write(text);" in _CONSOLE_UI_SCRIPT
    assert "session.socket = socket;" in _CONSOLE_UI_SCRIPT
    assert "state.sessions.filter(item => item !== session);" in _CONSOLE_UI_SCRIPT
    assert "session.closed = true;" in _CONSOLE_UI_SCRIPT


def test_console_workspace_survives_a_page_refresh_in_the_same_browser_tab():
    html = Path("features/devices/ui/page.html").read_text(encoding="utf-8")
    assert "gms_serial_console_workspace_v1" in html
    assert "GmsPageRefresh.tabs.writeState(WORKSPACE_STORAGE_KEY" in _CONSOLE_UI_SCRIPT
    shared_tabs = Path("web/static/js/workspace-tabs.js").read_text(encoding="utf-8")
    assert "GmsPageRefresh.tabs.readState(data.collectionStateKey" in shared_tabs
    assert "initialCollection" in _CONSOLE_UI_SCRIPT
    assert "gmsPrivateSessionStorage.setItem(WORKSPACE_STORAGE_KEY" not in _CONSOLE_UI_SCRIPT
    assert "function restoreWorkspace(workspace = readWorkspace())" in _CONSOLE_UI_SCRIPT
    assert "workspace.portKeys.forEach" in _CONSOLE_UI_SCRIPT
    assert "const initialWorkspace = readWorkspace();" in _CONSOLE_UI_SCRIPT
    assert "restoreWorkspace(saved);" in _CONSOLE_UI_SCRIPT
    assert "createSession(port, false)" in _CONSOLE_UI_SCRIPT


def test_serial_management_uses_shared_elevation_instead_of_role_gate():
    assert "requireManagePermission" not in _CONSOLE_UI_SCRIPT
    assert "canManageDevices" not in _CONSOLE_UI_SCRIPT
    assert "window.GmsApi.requestJson(path, request)" in _CONSOLE_UI_SCRIPT
    for label in ("保存串口绑定", "删除串口绑定", "启动串口采集", "停止串口采集", "清空串口日志"):
        assert label in _CONSOLE_UI_SCRIPT
    assert "window.GmsApi.requestElevation('串口交互写入')" in _CONSOLE_UI_SCRIPT
    assert "shouldRetry: () => window.GmsEmbeddedWorkspace.isVisible()" in _CONSOLE_UI_SCRIPT
    assert "&& ModalLifecycle.isCurrentRequest" in _CONSOLE_UI_SCRIPT


def test_binding_persists_structured_identity_and_empty_logs_explain_state():
    assert "device_id: $('binding-label').value" in _CONSOLE_UI_SCRIPT
    assert "worker_id: $('binding-label').selectedOptions[0]?.dataset.workerId" in _CONSOLE_UI_SCRIPT
    assert "data.capture_status?.hint" in _CONSOLE_UI_SCRIPT


def test_binding_device_is_optional_for_unbootable_boards():
    """设备无法开机拿不到 SN 时，串口绑定必须仍然可保存。"""
    html = Path("features/devices/ui/page.html").read_text(
        encoding="utf-8", errors="ignore"
    )
    select = re.search(r'<select\b[^>]*\bid="binding-label"[^>]*>', html)
    assert select is not None
    assert not re.search(r'\brequired\b', select.group())
    assert 'ui-device-select' in select.group()
    assert 'GmsUi.deviceOption(' in _CONSOLE_UI_SCRIPT
    assert 'GmsUi.replaceSelectOptions(' in _CONSOLE_UI_SCRIPT
    assert "设备无法开机" in html
    assert "不关联设备（无法开机/未枚举的板卡）" in _CONSOLE_UI_SCRIPT
    assert "未关联（见备注）" in _CONSOLE_UI_SCRIPT


def test_console_distinguishes_channel_from_port_and_reconnects():
    assert "通道已连接" in _CONSOLE_UI_SCRIPT
    assert "串口已打开" in _CONSOLE_UI_SCRIPT
    assert "connectSocket(session)" in _CONSOLE_UI_SCRIPT
    assert 'window.gmsCancelSocketReconnect(session.reconnectTimer)' in _CONSOLE_UI_SCRIPT
    assert 'session.reconnectTimer = window.gmsScheduleSocketReconnect' in _CONSOLE_UI_SCRIPT
    assert "session.socketGeneration" in _CONSOLE_UI_SCRIPT
    assert 'data-console-action="reconnect"' in Path(
        "features/devices/ui/page.html"
    ).read_text(encoding="utf-8", errors="ignore")


def test_binding_accepts_controller_worker_heartbeat_inventory():
    """Controller 本机 Worker 心跳清单（source=worker-heartbeat）必须允许绑定本机串口。"""
    assert "const LOCAL_MANAGEMENT_SOURCES = new Set(['local', 'worker-heartbeat']);" in _CONSOLE_UI_SCRIPT
    assert "function isLocalManagementInventory(data)" in _CONSOLE_UI_SCRIPT
    assert "if (typeof data?.is_local === 'boolean') return data.is_local;" in _CONSOLE_UI_SCRIPT
    assert "const localInventory = isLocalManagementInventory(data);" in _CONSOLE_UI_SCRIPT
    assert "if (!localInventory && (data.is_local === false || data.source))" in _CONSOLE_UI_SCRIPT


def test_closable_tabs_use_shared_component():
    apk = Path("web/static/js/pages/apk-analysis.js").read_text(encoding="utf-8")
    styles = Path("features/devices/ui/page.css").read_text(encoding="utf-8")
    shared = Path("web/static/js/workspace-tabs.js").read_text(encoding="utf-8")
    assert "GmsWorkspaceTabs.appendClosable" in _CONSOLE_UI_SCRIPT
    assert "GmsWorkspaceTabs.appendClosable" in apk
    assert ".console-tab .tab-close" not in styles
    assert ".console-tab .tab-title" not in styles
    assert "function appendClosable(" in shared
    assert "event.key === 'Delete'" in shared


def test_offline_bound_port_cards_expose_direct_delete_button():
    assert "if (!port.online && port.binding)" in _CONSOLE_UI_SCRIPT
    assert "button('删除', () => removeBinding(port.port_key), 'danger btn-danger')" in _CONSOLE_UI_SCRIPT
    assert "'删除': 'trash'" in _CONSOLE_UI_SCRIPT
