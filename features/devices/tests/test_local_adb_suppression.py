"""AOA 回放期（adb daemon 被抑制）下 Controller 本机扫描的行为。

抑制是主机级事实：AOA 回放正在和 pyusb 抢 accessory 设备，此刻 Controller
再跑一次 ``adb devices`` 会把被压制的 server 拉起来并打断回放。因此扫描必须
沿用最后一次成功观测，而不是返回空列表让整机清单变「待确认」。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from features.devices import manager as manager_module
from features.devices.manager import DeviceManager
from foundation import adb_suppression as shared
from foundation.command_result import CommandResult


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("GMS_WORKER_AOA_SUPPRESSION_DIR", str(tmp_path))
    manager_module.remember_local_adb_serials([])


def _manager():
    return DeviceManager(
        ssh_manager=None,
        config_manager=SimpleNamespace(load_config=lambda: {"ubuntu_host": "localhost"}),
    )


def _patch_local_host(monkeypatch, *, suppressed: bool):
    monkeypatch.setattr(manager_module, "is_local_host", lambda _host: True)
    monkeypatch.setattr(manager_module, "has_blocked_adb_process", lambda: False)
    monkeypatch.setattr(manager_module, "local_adb_suppressed", lambda: suppressed)


def test_suppressed_scan_skips_adb_and_keeps_last_observation(monkeypatch):
    _patch_local_host(monkeypatch, suppressed=True)
    manager_module.remember_local_adb_serials(["DEV-A", "DEV-B"])

    def explode(*_args, **_kwargs):
        raise AssertionError("AOA 回放期间不得调用本机 adb")

    monkeypatch.setattr(manager_module, "run_local_command", explode)

    assert _manager().get_connected_devices(force_refresh=True) == ["DEV-A", "DEV-B"]


def test_normal_scan_records_its_observation(monkeypatch):
    _patch_local_host(monkeypatch, suppressed=False)
    monkeypatch.setattr(
        manager_module, "run_local_command",
        lambda *_a, **_k: CommandResult(stdout="List of devices attached\nDEV-C\tdevice\n"),
    )

    assert _manager().get_connected_devices(force_refresh=True) == ["DEV-C"]
    assert manager_module.remembered_local_adb_serials() == ["DEV-C"]


def test_suppressed_without_history_is_empty_not_stale(monkeypatch):
    _patch_local_host(monkeypatch, suppressed=True)

    def explode(*_args, **_kwargs):
        raise AssertionError("AOA 回放期间不得调用本机 adb")

    monkeypatch.setattr(manager_module, "run_local_command", explode)

    assert _manager().get_connected_devices(force_refresh=True) == []


def test_suppression_state_comes_from_the_shared_flag(monkeypatch, tmp_path):
    assert manager_module.local_adb_suppressed() is False
    shared.mark_suppressed(["DEV-A"])
    try:
        assert manager_module.local_adb_suppressed() is True
        assert shared.active_serials() == {"DEV-A"}
    finally:
        shared.clear_suppressed()
    assert manager_module.local_adb_suppressed() is False
