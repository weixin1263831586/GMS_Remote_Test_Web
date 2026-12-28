"""Regression tests for Wave 1 / Wave 2 / Wave 3 dual-track convergence."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from features.assistant import native_runtime
from features.devices import reconnect
from features.devices.operations import claims as device_claims
from features.devices.transport import state as transport_state
from features.devices.transport import store as transport_store
from features.devices.usbip import assignments as usbip_assignments
from foundation.config.runtime_store import partition_runtime


class _FakeConfigManager:
    def __init__(self, initial: dict | None = None):
        self._data = dict(initial or {})

    def get_runtime_config(self) -> dict:
        return dict(self._data)

    def update_runtime_config(self, updates: dict) -> bool:
        self._data.update(updates)
        return True


def test_dt06_borrowable_requires_explicit_source_type():
    assert device_claims._borrowable({"source_type": "cluster-reservation", "source_id": "reservation:1"}) is True
    assert device_claims._borrowable({"source_type": "manual", "source_id": "local:u1"}) is True
    assert device_claims._borrowable({"source_type": "", "source_id": "reservation:legacy"}) is False
    assert device_claims._borrowable({"source_type": "cluster-job", "source_id": "reservation:spoof"}) is False


def test_dt02_save_usbip_assignments_atomically_prunes_stale_legacy_keys():
    cm = _FakeConfigManager({
        "usbip_devices_source": {
            "SER_KEEP": {"source": "hcq@10.0.0.1"},
            "SER_STALE": {"source": "hcq@10.0.0.1"},
        },
    })
    transport_store.save_usbip_assignments(
        cm,
        {
            "hcq@10.0.0.1|1-1": {
                "device_host": "hcq@10.0.0.1",
                "worker_id": "ats-worker-controller",
                "status": "attached",
                "device_serials": ["SER_KEEP"],
            },
        },
    )
    assert list(cm.get_runtime_config()["usbip_devices_source"].keys()) == ["SER_KEEP"]


def test_dt01_colocated_local_busid_not_blocked_by_remote_sibling(monkeypatch):
    cm = _FakeConfigManager({
        "usbip_cluster_assignments": {
            "hcq@10.0.0.1|1-1": {
                "device_host": "hcq@10.0.0.1",
                "worker_id": "local-ctrl",
                "status": "attached",
                "device_serials": ["LOCAL_SER"],
            },
            "hcq@10.0.0.1|1-2": {
                "device_host": "hcq@10.0.0.1",
                "worker_id": "remote-w2",
                "status": "attached",
                "device_serials": ["REMOTE_SER"],
            },
        },
    })
    monkeypatch.setattr(reconnect.runtime.get_runtime(), "config_manager", cm)
    monkeypatch.setattr(reconnect, "_local_worker_id", lambda: "local-ctrl")

    assert reconnect._device_host_has_remote_assignment(
        "hcq@10.0.0.1", expected_devices={"LOCAL_SER"},
    ) is False
    assert reconnect._device_host_has_remote_assignment(
        "hcq@10.0.0.1", expected_devices={"REMOTE_SER"},
    ) is True
    assert reconnect._device_host_has_remote_assignment("hcq@10.0.0.1") is True


def test_dt01_trigger_remote_usbip_reconnect_dispatches_cluster_command(monkeypatch):
    cluster = MagicMock()
    cluster.effective_enabled = True
    cluster.has_command_agent.return_value = True
    cluster.dispatch_command.return_value = {"success": True, "attached": ["1-2"]}
    monkeypatch.setattr(reconnect, "_local_worker_id", lambda: "local-ctrl")
    with patch("foundation.ports.cluster.get_cluster_service", return_value=cluster):
        result = reconnect.trigger_remote_usbip_reconnect(
            "hcq@10.0.0.1", "remote-w2", ["1-2"], reason="device rebooted",
        )
    assert result["success"] is True
    cluster.dispatch_command.assert_called_once()
    args, _kwargs = cluster.dispatch_command.call_args
    assert args[0] == "remote-w2"
    assert args[1] == "usbip_attach"
    assert args[2]["busids"] == ["1-2"]
    assert args[2]["reconnect"] is True


def test_dt07_native_runtime_enabled_by_default_and_respects_opt_out(monkeypatch):
    monkeypatch.setattr(native_runtime, "provider_catalog", lambda: (["local_llm"], {}))
    monkeypatch.delenv("GMS_ASSISTANT_NATIVE_FALLBACK", raising=False)
    assert native_runtime.native_available() is True

    monkeypatch.setenv("GMS_ASSISTANT_NATIVE_FALLBACK", "0")
    assert native_runtime.native_available() is False


def test_dt10_unified_transport_status_labels():
    assert transport_state.transport_status_label("attached") == "已接入"
    assert transport_state.transport_status_label("connected") == "已接入"
    assert transport_state.transport_status_label("detaching") == "正在断开"
    assert transport_state.transport_status_label("disconnecting") == "正在断开"
    assert transport_state.transport_status_label("cleanup_required") == "需断开清理"
    assert transport_state.transport_status_label("degraded_source") == "来源端异常"


def test_dt11_partition_runtime_retires_empty_legacy_usbip_sources():
    parts = partition_runtime({
        "usbip_devices_source": {},
        "usbip_cluster_assignments": {"h|1-1": {"status": "attached"}},
    })
    assert "usbip_devices_source" not in parts["devices"]
    assert "usbip_cluster_assignments" in parts["devices"]


def test_dt12_save_usbip_assignments_invalidates_host_inventory_cache(monkeypatch):
    cm = _FakeConfigManager({})
    monkeypatch.setattr(usbip_assignments.runtime.get_runtime(), "config_manager", cm)
    inv_mock = MagicMock()
    with patch("features.devices.inventory.host.invalidate_host_inventory_cache", inv_mock):
        usbip_assignments.save_usbip_assignments({
            "hcq@10.0.0.1|1-1": {
                "device_host": "hcq@10.0.0.1",
                "worker_id": "local-ctrl",
                "status": "attached",
            },
        })
    inv_mock.assert_called_once_with("hcq@10.0.0.1")
