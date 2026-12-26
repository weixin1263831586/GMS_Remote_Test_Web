"""An isolated alias is the claim that blocks a device; the page must show it.

An acquisition fences the device key together with its USB-port row and any
ADB-Proxy source row. A device can therefore read "not occupied" on its own key
while one of those aliases is isolated for review — the reviewer then has to
release exactly that alias claim, not a successor generation.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster.repository import ClusterRepository
from features.devices import management_api
from features.devices.inventory.management import aliased_device_claims, merged_lock_view
from features.devices.operations import api as operations_api
from foundation.devices.locks import DeviceLockManager
from foundation.ports import cluster as cluster_port
from foundation.storage.cache import TTLCache
from tests.support.cluster_doubles import service_double


WORKER = "rk3588gms2"
DEVICE_KEY = f"{WORKER}:ABC"
PORT_KEY = f"{WORKER}:@usb:1-6"


def _repository(tmp_path) -> ClusterRepository:
    repository = ClusterRepository(
        tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3",
    )
    repository.register_worker({"worker_id": WORKER, "name": WORKER, "hostname": WORKER,
                                "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1})
    repository.heartbeat(WORKER, {"devices": [
        {"serial": "ABC", "state": "available", "properties": {"usb": "1-6"}},
    ], "running_jobs": [], "suites": []})
    return repository


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    """Publish one repository through the port with the local Worker configured."""
    repository = _repository(tmp_path)
    service = service_double(repository, config=SimpleNamespace(local_worker_id=WORKER))
    monkeypatch.setattr(cluster_port, "get_cluster_service", lambda: service)
    return repository


@pytest.fixture
def without_cluster(monkeypatch):
    """No cluster service: direct fences must still be reviewable."""
    monkeypatch.setattr(
        cluster_port, "get_cluster_service",
        Mock(side_effect=RuntimeError("cluster unavailable")),
    )


def _isolate_port_only(repository) -> dict:
    """Acquire through the port alias only: the device's own key stays free."""
    acquired, records = repository.claims.acquire(
        [{"device_key": PORT_KEY, "worker_id": WORKER, "serial": "@usb:1-6",
          "generation_floor": 1}],
        owner_id="alice", username="alice", source_type="cluster-device-action",
        source_id="operation:aoa", ttl_seconds=3600,
    )
    assert acquired
    port_claim = records[0]
    repository.claims.mark_review_required(
        "operation:aoa", reason="AOA exit not confirmed",
        device_keys=[PORT_KEY], lease_id=port_claim["id"],
        generation=int(port_claim["generation"]),
    )
    assert repository.claims.active_claim(DEVICE_KEY) is None
    return repository.claims.held_claim(PORT_KEY)


def _config_manager():
    return SimpleNamespace(
        get_ubuntu_host=lambda _config: "127.0.0.1",
        get_ubuntu_user=lambda _config: "lab",
        get_runtime_config=lambda: {},
    )


def test_alias_read_reports_the_isolated_port_for_a_free_device_key(cluster):
    port_claim = _isolate_port_only(cluster)

    claims = aliased_device_claims(["ABC"], WORKER)
    assert claims["ABC"]["status"] == "review_required"
    assert claims["ABC"]["device_key"] == PORT_KEY
    assert claims["ABC"]["id"] == port_claim["id"]
    # A key of another Worker is not this Worker's device.
    assert aliased_device_claims([f"other:{WORKER}"], WORKER) == {}


def test_management_page_reports_an_isolated_alias_as_pending_review(cluster, monkeypatch):
    port_claim = _isolate_port_only(cluster)
    monkeypatch.setattr(management_api.runtime.get_runtime(), "config_manager", _config_manager())
    monkeypatch.setattr(
        management_api.runtime.get_runtime(), "global_state",
        SimpleNamespace(
            usbip_devices_source={},
            usbip_devices_source_lock=threading.RLock(),
            device_cache=TTLCache(ttl_seconds=60),
        ),
    )
    payload = management_api._build_devices_management_payload(
        ["ABC"], {"ABC": {"serial_no": "ABC"}}, {}, client_id="alice",
    )
    device = payload["devices"][0]
    assert device["claim_status"] == "review_required"
    assert device["lease_id"] == port_claim["id"]
    assert int(device["lease_generation"]) == int(port_claim["generation"])


@pytest.mark.parametrize("direct_status", ["active", "review_required"])
def test_direct_lock_outranks_an_active_alias_but_not_an_isolated_one(
    tmp_path, direct_status,
):
    """Both rows come from one acquisition, then only some rows are isolated."""
    repository = ClusterRepository(
        tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3",
    )
    repository.register_worker({"worker_id": WORKER, "name": WORKER, "hostname": WORKER,
                                "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1})
    repository.heartbeat(WORKER, {"devices": [
        {"serial": "ABC", "state": "available", "properties": {"usb": "1-6"}},
    ], "running_jobs": [], "suites": []})
    records = repository.acquire_device_operation_claim(
        WORKER, ["ABC"], owner_id="bob", source_type="cluster-device-action",
        source_id="operation:direct",
    )
    direct = next(row for row in records if row["device_key"] == DEVICE_KEY)
    port = repository.claims.active_claim(PORT_KEY)
    # The USB port row is isolated; the device's own row keeps its own state.
    repository.claims.mark_review_required(
        "operation:direct", reason="exit not confirmed", device_keys=[PORT_KEY],
        lease_id=port["id"], generation=int(port["generation"]),
    )
    if direct_status == "review_required":
        repository.claims.mark_review_required(
            "operation:direct", device_keys=[DEVICE_KEY],
            lease_id=direct["id"], generation=int(direct["generation"]),
        )
    direct_claim = repository.claims.held_claim(DEVICE_KEY)
    alias_claim = repository.claims.held_claim(PORT_KEY)
    assert direct_claim["status"] == direct_status
    assert alias_claim["status"] == "review_required"

    merged = merged_lock_view(
        {"client_id": "bob", "username": "bob", "lease_id": direct_claim["id"],
         "generation": int(direct_claim["generation"]), "status": direct_status},
        alias_claim,
    )
    if direct_status == "review_required":
        assert merged["lease_id"] == direct_claim["id"]
    else:
        # A merely active device row does not hide the isolated alias: that is
        # the state which blocks the next claim and needs the reviewer.
        assert merged["lease_id"] == port["id"]
    assert merged["status"] == "review_required"


def test_merged_view_keeps_the_direct_lock_when_no_alias_is_isolated(tmp_path):
    direct_view = {"client_id": "bob", "username": "bob", "lease_id": "lease-1", "status": "active"}
    assert merged_lock_view(direct_view, {"id": "lease-2", "status": "active"}) is direct_view
    assert merged_lock_view(None, {"id": "lease-2", "status": "active", "device_key": DEVICE_KEY})[
        "lease_id"
    ] == "lease-2"
    assert merged_lock_view(None, None) is None


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.current_user = CurrentUser(
            id="admin", username="admin", role=request.headers.get("X-Test-Role", "admin"),
        )
        request.state.auth_method = "session"
        request.state.is_elevated = request.headers.get("X-Test-Elevated") == "1"
        return await call_next(request)

    app.include_router(operations_api.router)
    monkeypatch.setattr(operations_api, "broadcast_device_lock_update", AsyncMock())
    monkeypatch.setattr(operations_api.security_audit_logger, "log_event", Mock())
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def local_locks(monkeypatch, cluster):
    """Point the review path at the same claim registry the cluster published."""
    locks = DeviceLockManager(cluster.claims.db_path, local_worker_id=WORKER)
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    return locks


def _review_body(claim: dict, **overrides) -> dict:
    return {
        "device_id": "ABC", "acknowledge_unconfirmed": True,
        "reason": "已确认 AOA 序列退出", "claim_id": claim["id"],
        "claim_generation": int(claim["generation"]), **overrides,
    }


def _review_release(client, claim: dict, reason: str = "已确认 AOA 序列退出"):
    """A confirmed release must preview the exact group first, then submit it verbatim."""
    preview = client.post(
        "/api/devices/review-release", json=_review_body(claim, preview_only=True),
        headers={"X-Test-Elevated": "1"},
    )
    assert preview.status_code == 200, preview.json()
    assert preview.json()["ready"] is True
    return client.post(
        "/api/devices/review-release",
        json=_review_body(claim, reason=reason, expected_group=[
            {"id": item["id"], "generation": item["generation"]}
            for item in preview.json()["claims"]
        ]),
        headers={"X-Test-Elevated": "1"},
    )


def test_review_release_releases_only_the_confirmed_alias(cluster, local_locks, client):
    port_claim = _isolate_port_only(cluster)
    released = _review_release(client, port_claim)
    assert released.status_code == 200, released.json()
    assert released.json()["results"][0]["claim_id"] == port_claim["id"]
    assert cluster.claims.held_claim(PORT_KEY) is None
    assert cluster.claims.active_claim(DEVICE_KEY) is None


def test_review_release_rejects_a_superseded_alias_generation(cluster, local_locks, client):
    port_claim = _isolate_port_only(cluster)
    # A submit without the previewed expected_group is refused before anything releases.
    without_preview = client.post(
        "/api/devices/review-release", json=_review_body(port_claim),
        headers={"X-Test-Elevated": "1"},
    )
    assert without_preview.status_code == 400
    assert "请先预览" in without_preview.json()["error"]
    # A superseded generation cannot even pass preview as the current fence.
    preview = client.post(
        "/api/devices/review-release",
        json=_review_body(port_claim, preview_only=True,
                          claim_generation=int(port_claim["generation"]) + 1),
        headers={"X-Test-Elevated": "1"},
    )
    assert preview.status_code == 409
    assert "占用已变化" in preview.json()["error"]
    assert cluster.claims.held_claim(PORT_KEY)["status"] == "review_required"


def test_review_release_rejects_a_claim_that_is_not_an_alias_of_the_device(
    cluster, local_locks, client,
):
    """A claim id from another device never releases through this device id."""
    _isolate_port_only(cluster)
    other = cluster.acquire_device_operation_claim(
        WORKER, ["OTHER"], owner_id="alice", source_type="cluster-device-action",
        source_id="operation:other",
    )[0]
    cluster.claims.mark_review_required(
        "operation:other", device_keys=[other["device_key"]],
        lease_id=other["id"], generation=int(other["generation"]),
    )
    other_claim = cluster.claims.held_claim(other["device_key"])
    response = client.post(
        "/api/devices/review-release", json=_review_body(other_claim, preview_only=True),
        headers={"X-Test-Elevated": "1"},
    )
    assert response.status_code == 409
    assert "占用已变化" in response.json()["error"]
    assert cluster.claims.held_claim(other["device_key"])["status"] == "review_required"
    assert cluster.claims.held_claim(PORT_KEY)["status"] == "review_required"


@pytest.mark.usefixtures("without_cluster")
def test_direct_isolated_lock_reviews_without_a_cluster(local_locks, client):
    """The direct fence path must not depend on the cluster being available."""
    source = "operation:bootloader-lock:fixture"
    assert local_locks.lock_device("ABC", "alice", source_id=source)[0]
    assert local_locks.registry.mark_review_required(source) == 1
    claim = local_locks.registry.held_claim(f"{WORKER}:ABC")
    response = _review_release(client, claim, reason="已确认远端退出")
    assert response.status_code == 200, response.json()
    assert local_locks.get_lock_status("ABC") is None


def test_firmware_review_requires_complete_device_and_aoa_port_group(local_locks, client):
    registry = local_locks.registry
    ok, main = registry.acquire(
        [{"device_key": DEVICE_KEY, "worker_id": WORKER, "serial": "ABC"}],
        owner_id="alice", username="alice", source_type="firmware", source_id="burn", ttl_seconds=60,
    )
    assert ok
    claim = main[0]
    ok, ports = registry.acquire(
        [{"device_key": PORT_KEY, "worker_id": WORKER, "serial": "@usb:1-6"}],
        owner_id="alice", username="alice", source_type="firmware",
        source_id="firmware-aoa:" + claim["id"], parent_claim=claim, ttl_seconds=60,
    )
    assert ok
    registry.mark_review_required("burn", lease_id=claim["id"], generation=claim["generation"])
    preview = client.post(
        "/api/devices/review-release", headers={"X-Test-Elevated": "1"},
        json=_review_body(claim, preview_only=True),
    )
    assert preview.status_code == 200
    assert preview.json()["ready"] is False
    assert registry.isolate_recorded_group(
        [(row["device_key"], row["id"], row["generation"]) for row in main + ports],
        reason="remote exit unconfirmed",
    )
    partial = client.post(
        "/api/devices/review-release", headers={"X-Test-Elevated": "1"},
        json=_review_body(claim, expected_group=[{"id": claim["id"], "generation": claim["generation"]}]),
    )
    assert partial.status_code == 409
    for key in (DEVICE_KEY, PORT_KEY):
        assert registry.held_claim(key)["status"] == "review_required"
    released = _review_release(client, claim)
    assert released.status_code == 200, released.json()
    rows = released.json()["results"][0]["released_claims"]
    assert {row["device_key"] for row in rows} == {DEVICE_KEY, PORT_KEY}
    assert all(row["review_id"] for row in rows)
    assert registry.held_claim(DEVICE_KEY) is None
    assert registry.held_claim(PORT_KEY) is None
