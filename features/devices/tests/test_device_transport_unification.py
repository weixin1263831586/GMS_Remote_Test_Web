"""Unit tests for unified USB/IP & adb-proxy store, state, service & sources."""

from __future__ import annotations

import time

import pytest

from features.devices.transport import (
    build_source_host_inventory,
    build_transport_records,
    derive_local_usbip_sources,
    normalize_transport_state,
    readiness_for_state,
    validate_adb_proxy_against_usbip,
)
from features.devices.usbip.service import USBIPService
from foundation.web.error_model import ApiError


class _FakeConfigManager:
    def __init__(self, initial: dict | None = None) -> None:
        self._data: dict = dict(initial or {})

    def load_config(self) -> dict:
        return dict(self._data)

    def get_runtime_config(self) -> dict:
        return dict(self._data)

    def update_runtime_config(self, patch: dict) -> bool:
        self._data.update(patch)
        return True


def test_normalize_transport_state_aligns_usbip_and_adb_proxy() -> None:
    assert normalize_transport_state("attached") == "connected"
    assert normalize_transport_state("connected") == "connected"
    assert normalize_transport_state("attaching") == "connecting"
    assert normalize_transport_state("connecting") == "connecting"
    assert normalize_transport_state("recovering") == "connecting"
    assert normalize_transport_state("detaching") == "disconnecting"
    assert normalize_transport_state("cleanup_required") == "degraded"
    assert normalize_transport_state("degraded_source") == "degraded"
    assert normalize_transport_state("host_offline") == "failed"

    assert readiness_for_state("attached", "adb") == "test_ready"
    assert readiness_for_state("connected", "unknown") == "transport_ready"
    assert readiness_for_state("attaching", "unknown") == "transport_pending"
    assert readiness_for_state("cleanup_required", "unknown") == "degraded"


def test_build_transport_records_includes_canonical_state() -> None:
    records = build_transport_records(
        adb_proxy_assignments=[{
            "source_worker_id": "ats-worker-118",
            "target_worker_id": "ats-worker-controller",
            "source_address": "172.16.14.118",
            "devices": ["SER001"],
            "status": "connected",
            "generation": 10,
            "operation_id": "op-1",
            "health": {"target": {"protocol_state": "adb"}},
        }],
        usbip_assignments=[{
            "device_host": "hcq@172.16.14.66",
            "source_host": "172.16.14.66",
            "worker_id": "ats-worker-controller",
            "busid": "1-2",
            "device_serials": ["SER002"],
            "status": "attached",
            "protocol_state": "fastboot",
            "generation": 11,
            "operation_id": "op-2",
        }],
    )
    assert len(records) == 2
    by_id = {item["device_id"]: item for item in records}
    assert by_id["SER001"]["canonical_state"] == "connected"
    assert by_id["SER001"]["readiness"] == "test_ready"
    assert by_id["SER002"]["canonical_state"] == "connected"
    assert by_id["SER002"]["readiness"] == "test_ready"


def test_validate_adb_proxy_against_usbip_blocks_conflicts() -> None:
    with pytest.raises(ApiError) as pending_exc:
        validate_adb_proxy_against_usbip(
            {"h|1-1": {"worker_id": "w1", "status": "cleanup_required"}},
            target_worker_id="w1",
            additions=["SER1"],
        )
    assert "待确认或待清理" in str(pending_exc.value)

    with pytest.raises(ApiError) as attaching_exc:
        validate_adb_proxy_against_usbip(
            {"h|1-1": {"worker_id": "w1", "status": "attaching"}},
            target_worker_id="w1",
            additions=["SER1"],
        )
    assert "正在接入USB/IP设备" in str(attaching_exc.value)

    with pytest.raises(ApiError) as serial_exc:
        validate_adb_proxy_against_usbip(
            {
                "h|1-1": {
                    "worker_id": "w1",
                    "status": "attached",
                    "device_serials": ["SER1"],
                },
            },
            target_worker_id="w1",
            additions=["SER1"],
        )
    assert "SER1" in str(serial_exc.value)


def test_usbip_service_reserve_blocks_adb_proxy_serial_collision() -> None:
    service = USBIPService()
    saved_payloads: list[dict] = []

    reservation, error = service.reserve_remote_attach(
        device_host="hcq@172.16.14.66",
        worker_id="ats-worker-controller",
        busids=["1-3"],
        network_quality={"reachable": True},
        stale_seconds=1800,
        candidate_serials=["SER_CLASH"],
        load_assignments=lambda: {},
        save_assignments=lambda data: saved_payloads.append(data),
        load_adb_proxy_routes=lambda wid: [
            {"target_worker_id": wid, "devices": ["SER_CLASH"]},
        ],
    )
    assert reservation is None
    assert error is not None and "SER_CLASH" in error
    assert not saved_payloads


def test_usbip_service_reserve_persists_attaching_and_prunes_stale() -> None:
    service = USBIPService()
    stored: dict[str, dict] = {
        "hcq@172.16.14.66|1-9": {
            "worker_id": "other-worker",
            "status": "attaching",
            "timestamp": time.time() - 3600,
        },
    }

    def _save(data: dict) -> bool:
        stored.clear()
        stored.update(data)
        return True

    reservation, error = service.reserve_remote_attach(
        device_host="hcq@172.16.14.66",
        worker_id="ats-worker-118",
        busids=["1-9"],
        network_quality={"reachable": True},
        stale_seconds=1800,
        candidate_serials=["SER_OK"],
        load_assignments=lambda: dict(stored),
        save_assignments=_save,
        load_adb_proxy_routes=lambda _wid: [],
    )
    assert error is None
    assert reservation is not None
    assert stored["hcq@172.16.14.66|1-9"]["status"] == "attaching"
    assert stored["hcq@172.16.14.66|1-9"]["worker_id"] == "ats-worker-118"
    assert stored["hcq@172.16.14.66|1-9"]["generation"] == reservation.generation


def test_derive_local_usbip_sources_filters_local_active_records() -> None:
    derived = derive_local_usbip_sources(
        {
            "hcq@172.16.14.66|1-1": {
                "device_host": "hcq@172.16.14.66",
                "worker_id": "ats-worker-controller",
                "status": "attached",
                "source_os": "windows",
                "device_serials": ["SER_A"],
                "timestamp": 100.0,
            },
            "hcq@172.16.14.66|1-2": {
                "device_host": "hcq@172.16.14.66",
                "worker_id": "ats-worker-118",
                "status": "attached",
                "device_serials": ["SER_REMOTE"],
                "timestamp": 101.0,
            },
        },
        local_worker_id="ats-worker-controller",
    )
    assert list(derived.keys()) == ["SER_A"]
    assert derived["SER_A"]["source"] == "hcq@172.16.14.66"
    assert derived["SER_A"]["source_os"] == "windows"


def test_build_source_host_inventory_correlates_worker_and_ssh_host() -> None:
    inventory = build_source_host_inventory(
        workers=[{
            "id": "ats-worker-118",
            "name": "ats-worker-118",
            "address": "172.16.14.118",
            "capabilities": {"adb_proxy": True, "adb_proxy_source_only": True},
        }],
        usbip_hosts=["ubuntu@172.16.14.118", "hcq@172.16.14.66"],
        usbip_source_os={
            "ubuntu@172.16.14.118": {"os": "linux"},
            "hcq@172.16.14.66": {"os": "windows"},
        },
        usbip_assignments={
            "hcq@172.16.14.66|1-1": {
                "device_host": "hcq@172.16.14.66",
                "status": "attached",
            },
        },
        adb_proxy_assignments={
            "ats-worker-118->ats-worker-controller": {
                "source_worker_id": "ats-worker-118",
                "devices": ["SER1", "SER2"],
            },
        },
    )
    assert len(inventory) == 2
    by_id = {item["source_id"]: item for item in inventory}
    merged = by_id["ats-worker-118"]
    assert merged["ssh_host"] == "ubuntu@172.16.14.118"
    assert set(merged["transports"]) == {"adb_proxy", "usbip"}
    assert set(merged["capabilities"]) == {
        "adb_proxy_worker",
        "adb_proxy_source_only",
        "usbip_linux",
    }
    assert merged["active_counts"]["adb_proxy"] == 2

    win_only = by_id["hcq@172.16.14.66"]
    assert win_only["transports"] == ["usbip"]
    assert win_only["capabilities"] == ["usbip_win"]
    assert win_only["active_counts"]["usbip"] == 1


@pytest.mark.asyncio
async def test_list_transport_sources_endpoint_returns_unified_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace

    from features.devices.transport import api as transport_api

    fake_cluster = SimpleNamespace(
        effective_enabled=True,
        config=SimpleNamespace(local_worker_id="ats-worker-controller"),
        list_workers=lambda: [{
            "id": "ats-worker-118",
            "name": "ats-worker-118",
            "address": "172.16.14.118",
            "capabilities": {"adb_proxy": True, "adb_proxy_source_only": True},
        }],
    )
    monkeypatch.setattr(
        transport_api.cluster_port, "get_cluster_service", lambda: fake_cluster
    )
    monkeypatch.setattr(
        transport_api.runtime.get_runtime(),
        "config_manager",
        SimpleNamespace(load_config=lambda: {"client_hosts": {"172.16.14.66": "hcq"}}),
    )
    monkeypatch.setattr(
        transport_api,
        "get_usbip_source_os_cache",
        lambda: {
            "hcq@172.16.14.66": {"os": "windows"},
            "ubuntu@172.16.14.118": {"os": "linux"},
        },
    )
    monkeypatch.setattr(
        transport_api.transport_store,
        "load_usbip_assignments",
        lambda _cm: {
            "hcq@172.16.14.66|1-2": {
                "device_host": "hcq@172.16.14.66",
                "status": "attached",
            },
        },
    )
    monkeypatch.setattr(
        transport_api.adb_proxy_service,
        "assignments",
        lambda: {
            "ats-worker-118->ats-worker-controller": {
                "source_worker_id": "ats-worker-118",
                "devices": ["SER001"],
            },
        },
    )

    response = await transport_api.list_transport_sources(
        hosts="ubuntu@172.16.14.118",
        _user=None,
    )
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["success"] is True
    by_id = {item["source_id"]: item for item in payload["sources"]}
    assert set(by_id["ats-worker-118"]["capabilities"]) == {
        "adb_proxy_worker",
        "adb_proxy_source_only",
        "usbip_linux",
    }
    assert by_id["hcq@172.16.14.66"]["capabilities"] == ["usbip_win"]
    assert by_id["hcq@172.16.14.66"]["active_counts"]["usbip"] == 1


def test_reconcilers_implement_protocol_and_reconcile_status() -> None:
    from features.devices.adb.proxy_service import ADBProxyService
    from features.devices.transport.state import TransportReconciler
    from features.devices.usbip.status_reconcile import USBIPTransportReconciler

    usbip_rec = USBIPTransportReconciler()
    adb_svc = ADBProxyService()
    assert isinstance(usbip_rec, TransportReconciler)
    assert isinstance(adb_svc, TransportReconciler)

    usbip_rec.observe_worker(
        "worker-a",
        {"attached_busids": ["1-2"], "usbip_port_checked": True},
    )
    assert (
        usbip_rec.reconcile_status(
            {"worker_id": "worker-a", "busid": "1-2", "status": "attached"}
        )
        == "attached"
    )
    assert (
        usbip_rec.reconcile_status(
            {"worker_id": "worker-a", "busid": "1-9", "status": "attached"}
        )
        == "unknown"
    )
    assert (
        usbip_rec.reconcile_status(
            {"worker_id": "worker-a", "busid": "1-9", "status": "attaching"}
        )
        == "attaching"
    )

    assert adb_svc.reconcile_status({"status": "connecting", "devices": ["S1"]}) == "connecting"
    assert adb_svc.reconcile_status({"status": "connected", "devices": ["S1"]}) == "recovering"


def test_usbip_service_commit_remote_attach_and_native_fallback(monkeypatch) -> None:
    from features.devices.usbip.service import USBIPService

    svc = USBIPService()
    stored: dict[str, dict] = {
        "hcq@172.16.14.66|1-1": {"status": "attaching", "busid": "1-1"},
        "hcq@172.16.14.66|1-2": {"status": "attaching", "busid": "1-2"},
    }
    svc.commit_remote_attach(
        device_host="hcq@172.16.14.66",
        worker_id="worker-1",
        requested_busids=["1-1", "1-2"],
        prepared={"busids": ["1-1"], "source_host": "172.16.14.66", "source_os": "windows"},
        source_devices={"1-1": "SER111"},
        attached_serials=["SER111"],
        operation_generation=7,
        operation_id="op-7",
        load_assignments=lambda: dict(stored),
        save_assignments=lambda data: (stored.clear(), stored.update(data)),
    )
    assert "hcq@172.16.14.66|1-2" not in stored
    committed = stored["hcq@172.16.14.66|1-1"]
    assert committed["status"] == "attached"
    assert committed["device_serials"] == ["SER111"]
    assert committed["generation"] == 7

    monkeypatch.setattr(svc, "native_executor_path", lambda: "")
    assert svc.execute_local_native("status", {}) is None


def test_prune_legacy_usbip_sources_removes_only_stale_entries() -> None:
    from features.devices.transport import prune_legacy_usbip_sources

    cm = _FakeConfigManager(
        {
            "usbip_cluster_assignments": {
                "hcq@172.16.14.66|1-1": {
                    "device_host": "hcq@172.16.14.66",
                    "worker_id": "ats-worker-controller",
                    "status": "attached",
                    "device_serials": ["SER_ACTIVE"],
                    "timestamp": 100.0,
                }
            },
            "usbip_devices_source": {
                "SER_ACTIVE": {"source": "hcq@172.16.14.66", "timestamp": 90.0},
                "SER_STALE": {"source": "hcq@172.16.14.66", "timestamp": 80.0},
            },
        }
    )

    pruned = prune_legacy_usbip_sources(cm, local_worker_id="ats-worker-controller")
    assert pruned == ["SER_STALE"]
    assert list(cm.load_config()["usbip_devices_source"].keys()) == ["SER_ACTIVE"]


def test_reconnect_runtime_usbip_sources_merges_canonical_assignments(monkeypatch) -> None:
    from features.devices import reconnect

    cm = _FakeConfigManager(
        {
            "usbip_cluster_assignments": {
                "hcq@172.16.14.66|1-2": {
                    "device_host": "hcq@172.16.14.66",
                    "worker_id": "local-ctrl",
                    "status": "attached",
                    "source_os": "windows",
                    "device_serials": ["SER_CANONICAL"],
                    "timestamp": 200.0,
                }
            },
            "usbip_devices_source": {
                "SER_LEGACY": {"source": "hcq@172.16.14.99", "timestamp": 50.0},
            },
        }
    )
    monkeypatch.setattr(reconnect.runtime.get_runtime(), "config_manager", cm)
    monkeypatch.setattr(reconnect, "_local_worker_id", lambda: "local-ctrl")

    merged = reconnect._runtime_usbip_sources()
    assert merged["SER_CANONICAL"]["source"] == "hcq@172.16.14.66"
    # Canonical usbip_cluster_assignments is the single source of truth once present.
    assert "SER_LEGACY" not in merged

    # Legacy-only fallback still works before usbip_cluster_assignments is initialized.
    legacy_only_cm = _FakeConfigManager(
        {
            "usbip_devices_source": {
                "SER_LEGACY": {"source": "hcq@172.16.14.99", "timestamp": 50.0},
            },
        }
    )
    monkeypatch.setattr(reconnect.runtime.get_runtime(), "config_manager", legacy_only_cm)
    assert reconnect._runtime_usbip_sources()["SER_LEGACY"]["source"] == "hcq@172.16.14.99"


def test_prune_stale_unknown_assignments_auto_prunes_legacy_sources(monkeypatch) -> None:
    import threading
    from types import SimpleNamespace

    from features.devices.usbip import assignments as usbip_assignments

    cm = _FakeConfigManager(
        {
            "usbip_cluster_assignments": {
                "hcq@172.16.14.66|1-1": {
                    "device_host": "hcq@172.16.14.66",
                    "worker_id": "local-ctrl",
                    "busid": "1-1",
                    "status": "attached",
                    "device_serials": ["SER_KEEP"],
                    "timestamp": 100.0,
                },
                "hcq@172.16.14.66|1-9": {
                    "device_host": "hcq@172.16.14.66",
                    "worker_id": "local-ctrl",
                    "busid": "1-9",
                    "status": "unknown",
                    "device_serials": ["SER_GONE"],
                    "timestamp": 90.0,
                },
            },
            "usbip_devices_source": {
                "SER_KEEP": {"source": "hcq@172.16.14.66", "timestamp": 100.0},
                "SER_GONE": {"source": "hcq@172.16.14.66", "timestamp": 90.0},
            },
        }
    )
    fake_state = SimpleNamespace(
        usbip_devices_source_lock=threading.RLock(),
        usbip_devices_source={
            "SER_KEEP": {"source": "hcq@172.16.14.66", "timestamp": 100.0},
            "SER_GONE": {"source": "hcq@172.16.14.66", "timestamp": 90.0},
        },
    )
    dev_rt = usbip_assignments.runtime.get_runtime()
    monkeypatch.setattr(dev_rt, "config_manager", cm)
    monkeypatch.setattr(dev_rt, "global_state", fake_state)
    monkeypatch.setattr(usbip_assignments, "get_local_worker_id", lambda: "local-ctrl")

    removed = usbip_assignments.prune_stale_unknown_usbip_assignments(
        "hcq@172.16.14.66",
        {"1-1"},
    )
    assert removed == ["hcq@172.16.14.66|1-9"]
    assert list(cm.get_runtime_config()["usbip_devices_source"].keys()) == ["SER_KEEP"]
    assert "SER_GONE" not in fake_state.usbip_devices_source


def test_verify_local_usbip_transport_feeds_usbip_reconciler(monkeypatch) -> None:
    from types import SimpleNamespace

    from features.devices.usbip import status_api
    from features.devices.usbip.status_reconcile import usbip_reconciler

    dev_rt = status_api.runtime.get_runtime()
    monkeypatch.setattr(status_api, "_local_worker_id", lambda: "local-ctrl")
    monkeypatch.setattr(
        dev_rt,
        "config_manager",
        SimpleNamespace(load_config=lambda: {}),
    )
    monkeypatch.setattr(
        dev_rt,
        "ssh_manager",
        SimpleNamespace(
            get_connection=lambda _cfg: object(),
            execute_command=lambda _ssh, _cmd, timeout=10: SimpleNamespace(
                ok=True,
                stdout=(
                    "Port 00: <Port in Use> at High Speed(480Mbps)\n"
                    "       1-1 -> usbip://172.16.14.66:3240/1-2\n"
                ),
            ),
            return_connection=lambda _ssh: None,
        ),
    )

    assignments = {
        "hcq@172.16.14.66|1-2": {
            "device_host": "hcq@172.16.14.66",
            "source_host": "172.16.14.66",
            "worker_id": "local-ctrl",
            "busid": "1-2",
            "status": "attached",
        },
        "hcq@172.16.14.66|1-8": {
            "device_host": "hcq@172.16.14.66",
            "source_host": "172.16.14.66",
            "worker_id": "local-ctrl",
            "busid": "1-8",
            "status": "attached",
        },
    }
    verified = status_api._verify_local_usbip_transport(assignments)
    assert verified["hcq@172.16.14.66|1-2"]["transport_state"] == "attached"
    assert verified["hcq@172.16.14.66|1-2"]["reconciled_status"] == "attached"
    assert verified["hcq@172.16.14.66|1-8"]["transport_state"] == "detached"
    assert verified["hcq@172.16.14.66|1-8"]["reconciled_status"] == "unknown"

    obs = usbip_reconciler.observation("local-ctrl")
    assert obs.get("usbip_port_checked") is True
    assert obs.get("attached_busids") == ["1-2"]
