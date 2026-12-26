"""The force-release HTTP contract retains elevation and reports conflicts."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.devices.operations import api as operations_api
from features.devices.operations.api import force_release_device_lock
from foundation.devices.locks import DeviceLockManager
from tests.support.cluster_doubles import service_double


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.current_user = CurrentUser(id="alice", username="alice", role=request.headers.get("X-Test-Role", "admin"))
        request.state.auth_method = "session"
        request.state.is_elevated = request.headers.get("X-Test-Elevated") == "1"
        if request.headers.get("Authorization"):
            request.state.auth_method = "agent_token"
        return await call_next(request)

    app.include_router(operations_api.router)
    monkeypatch.setattr(operations_api, "broadcast_device_lock_update", AsyncMock())
    monkeypatch.setattr(operations_api.security_audit_logger, "log_event", Mock())
    with TestClient(app) as test_client:
        yield test_client


def test_force_release_rejects_unprivileged_user(client, monkeypatch):
    release = Mock(return_value=(True, "已释放"))
    monkeypatch.setattr(operations_api, "force_release_device_lock", release)
    response = client.post("/api/devices/force-release", json={"device_id": "ABC"}, headers={"X-Test-Role": "user"})
    assert response.status_code == 403
    release.assert_not_called()


def test_failed_release_returns_409_and_actionable_message(client, monkeypatch):
    monkeypatch.setattr(operations_api, "force_release_device_lock", Mock(return_value=(False, "请先取消对应任务或预约")))
    response = client.post("/api/devices/force-release", json={"device_id": "ABC"}, headers={"X-Test-Elevated": "1"})
    assert response.status_code == 409
    assert response.json()["code"] == "STATE_CONFLICT"
    assert "请先取消" in response.json()["error"]
    assert response.json()["results"][0]["success"] is False


def test_bearer_cannot_inherit_human_elevation(client, monkeypatch):
    release = Mock(return_value=(True, "已释放"))
    monkeypatch.setattr(operations_api, "force_release_device_lock", release)
    response = client.post("/api/devices/force-release", json={"device_id": "ABC"},
                           headers={"X-Test-Elevated": "1", "Authorization": "Bearer test"})
    assert response.status_code == 403
    release.assert_not_called()


def test_admin_without_second_elevation_returns_existing_result_envelope(client, monkeypatch):
    monkeypatch.setattr(operations_api, "force_release_device_lock", Mock(return_value=(True, "原回放及端口锁已释放")))
    response = client.post("/api/devices/force-release", json={"device_id": "ABC"})
    assert response.status_code == 200 and response.json()["success"] is True
    assert "端口锁" in response.json()["results"][0]["message"]


def test_wrapper_routes_only_local_device_action_to_cluster(monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    locks.lock_device("ABC", "alice", source_type="cluster-device-action", source_id="operation:aoa")
    release = Mock(return_value=(True, "已释放"))
    service = service_double(config=SimpleNamespace(local_worker_id="local"),
                              repository=SimpleNamespace(force_release_local_aoa_operation=release))
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    monkeypatch.setattr(operations_api, "get_cluster_service", lambda: service)
    assert force_release_device_lock("local:ABC")[0]
    release.assert_called_once_with("local:ABC", "local")


def test_wrapper_routes_standalone_firmware_claim_to_cluster(monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    locks.lock_device("ABC", "alice", source_type="cluster-firmware", source_id="operation:fw-123")
    release = Mock(return_value=(False, "已转入待审核释放"))
    service = service_double(config=SimpleNamespace(local_worker_id="local"),
                              repository=SimpleNamespace(force_release_firmware_operation=release))
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    monkeypatch.setattr(operations_api, "get_cluster_service", lambda: service)
    ok, msg = force_release_device_lock("local:ABC")
    assert ok is False and "待审核释放" in (msg or "")
    release.assert_called_once_with("local:ABC")


def test_wrapper_releases_stale_reservation_when_automation_run_is_terminal(monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    locks.lock_device("ABC", "alice", source_type="cluster-reservation", source_id="reservation:res-1")
    release_stale = Mock(return_value=(True, "已释放残留预约占用"))
    service = service_double(
        config=SimpleNamespace(local_worker_id="local"),
        repository=SimpleNamespace(
            get_reservation=lambda res_id: {"id": res_id, "source_id": "ats_failed_1"},
            force_release_stale_reservation=release_stale,
        ),
    )
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    monkeypatch.setattr(operations_api, "get_cluster_service", lambda: service)
    monkeypatch.setattr(operations_api.automation_port, "active_run_ids", lambda: {"ats_other_active"})
    ok, msg = force_release_device_lock("local:ABC")
    assert ok is True and "残留预约" in (msg or "")
    release_stale.assert_called_once_with("local:ABC")


def test_wrapper_blocks_reservation_when_automation_run_is_active(monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    locks.lock_device("ABC", "alice", source_type="cluster-reservation", source_id="reservation:res-1")
    release_stale = Mock(return_value=(True, "已释放残留预约占用"))
    service = service_double(
        config=SimpleNamespace(local_worker_id="local"),
        repository=SimpleNamespace(
            get_reservation=lambda res_id: {"id": res_id, "source_id": "ats_running_1"},
            force_release_stale_reservation=release_stale,
        ),
    )
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    monkeypatch.setattr(operations_api, "get_cluster_service", lambda: service)
    monkeypatch.setattr(operations_api.automation_port, "active_run_ids", lambda: {"ats_running_1"})
    ok, msg = force_release_device_lock("local:ABC")
    assert ok is False and "ats_running_1" in (msg or "")
    release_stale.assert_not_called()


def test_wrapper_never_falls_back_to_force_unlock_when_cluster_is_unavailable(monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    locks.lock_device("ABC", "alice", source_type="cluster-device-action", source_id="operation:aoa")
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    monkeypatch.setattr(operations_api, "get_cluster_service", Mock(side_effect=RuntimeError("not configured")))
    assert not force_release_device_lock("ABC")[0]
    assert locks.get_lock_status("ABC") is not None


def test_review_release_requires_current_isolated_claim(client, monkeypatch):
    locks = DeviceLockManager(local_worker_id="local")
    monkeypatch.setattr(operations_api, "device_lock_manager", locks)
    source = "operation:bootloader-lock:fixture"
    assert locks.lock_device("ABC", "alice", source_id=source)[0]
    assert locks.registry.mark_review_required(source) == 1
    claim = locks.get_lock_status("ABC")
    headers = {"X-Test-Elevated": "1"}
    review = {
        "device_id": "ABC", "acknowledge_unconfirmed": True, "reason": "已确认远端进程退出",
        "claim_id": claim["lease_id"], "claim_generation": claim["generation"],
    }

    assert client.post("/api/devices/force-release", json={"device_id": "ABC"}, headers=headers).status_code == 409
    mismatched = client.post("/api/devices/review-release", json={
        **review, "preview_only": True, "claim_generation": claim["generation"] + 1,
    }, headers=headers)
    assert mismatched.status_code == 409
    assert "占用已变化" in mismatched.json()["error"]
    assert locks.get_lock_status("ABC")["status"] == "review_required"

    preview = client.post("/api/devices/review-release", json={**review, "preview_only": True}, headers=headers)
    assert preview.status_code == 200 and preview.json()["ready"]
    assert client.post("/api/devices/review-release", json=review, headers=headers).status_code == 400
    confirmed = client.post("/api/devices/review-release", json={
        **review, "expected_group": [
            {"id": item["id"], "generation": item["generation"]} for item in preview.json()["claims"]
        ],
    }, headers=headers)
    assert confirmed.status_code == 200, confirmed.json()
    assert confirmed.json()["results"][0]["review_id"]
    assert locks.get_lock_status("ABC") is None
