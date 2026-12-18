"""HTTP contract of the build evidence endpoints.

The service tests prove the sealing logic; these drive the real router: the
owner partition, the permission gates, the JSON envelopes and the semantic
status codes an agent branches on (409 for a disagreeing device, 4xx for a
build that cannot answer, 404 for another owner's job).
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.build import api as build_api
from features.build.repository import BuildStore
from features.build.service import BuildService


BUILD_PROP = "\n".join([
    "ro.build.id=RKQ1.240101.001",
    "ro.build.fingerprint=rockchip/rk3566:16/RKQ1.240101.001/eng:userdebug/test-keys",
    "",
])


def _service(tmp_path: Path, command: str) -> BuildService:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps({
            "servers": [{"id": "local", "backend": "local", "workspace_root": str(tmp_path)}],
            "templates": [{
                "id": "demo",
                "server_id": "local",
                "workspace": str(workspace),
                "command": command,
                "timeout_sec": 30,
                "artifact_patterns": ["out/*.img", "out/build.prop"],
                "parameters_schema": {},
                "enabled": True,
            }],
        }),
        encoding="utf-8",
    )
    return BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"), config_path=config_path,
    )


def _prop_writer() -> str:
    encoded = base64.b64encode(BUILD_PROP.encode()).decode()
    return f"printf %s {encoded} | base64 -d > out/build.prop"


def _client() -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def test_identity(request: Request, call_next):
        username = request.headers.get("X-Test-User", "alice")
        scopes = [
            item for item in request.headers.get("X-Test-Scopes", "").split(",")
            if item.strip()
        ]
        request.state.current_user = CurrentUser(
            id=f"id-{username}",
            username=username,
            role="agent_service",
            extra_permissions=frozenset(scopes),
            resource_owner_id=f"id-{username}",
        )
        request.state.auth_method = "agent_service"
        return await call_next(request)

    app.include_router(build_api.router)
    return TestClient(app)


def _run(service: BuildService, owner: str = "id-alice") -> dict:
    job = service.create_job({
        "server_id": "local", "template_id": "demo", "owner": owner, "actor_id": owner,
    })
    for _ in range(40):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.1)
    service.reconcile_log_archives()
    return service.get_job(job["id"])


@pytest.fixture()
def evidence_api(tmp_path: Path):
    service = _service(
        tmp_path,
        f"mkdir -p out && echo firmware > out/update.img && {_prop_writer()}",
    )
    job = _run(service)
    assert job["status"] == "completed"
    with patch.object(build_api, "build_service", service):
        yield _client(), service, job


def test_evidence_route_serves_events_and_digests(evidence_api):
    client, _service_under_test, job = evidence_api

    response = client.get(
        f"/api/build/jobs/{job['id']}/evidence", headers={"X-Test-Scopes": "build.read"},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["job_id"] == job["id"]
    assert data["log_seal"]["sha256"]
    assert {item["path"].rsplit("/", 1)[-1] for item in data["artifacts"]} == {
        "update.img", "build.prop",
    }
    assert "pinned SDK workspace manifest" in data["device_binding"]["missing"]


def test_evidence_route_hides_another_owners_job(evidence_api):
    client, _service_under_test, job = evidence_api

    response = client.get(
        f"/api/build/jobs/{job['id']}/evidence",
        headers={"X-Test-User": "bob", "X-Test-Scopes": "build.read"},
    )

    assert response.status_code == 404


def test_evidence_route_requires_the_read_scope(evidence_api):
    client, _service_under_test, job = evidence_api

    response = client.get(f"/api/build/jobs/{job['id']}/evidence")

    # No scope and no session permission: the gate answers before any file read.
    assert response.status_code in (401, 403)
    assert response.json()["detail"] == "Permission denied"


def test_seal_route_is_idempotent_and_fenced(evidence_api):
    client, _service_under_test, job = evidence_api
    headers = {"X-Test-Scopes": "build.read,build.execute"}

    first = client.post(f"/api/build/jobs/{job['id']}/evidence/seal", headers=headers)
    second = client.post(f"/api/build/jobs/{job['id']}/evidence/seal", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["data"]["log_seal"]["sha256"] == second.json()["data"]["log_seal"]["sha256"]


def test_device_binding_route_confirms_and_conflicts(evidence_api):
    client, _service_under_test, job = evidence_api
    headers = {"X-Test-Scopes": "build.read"}
    fingerprint = "rockchip/rk3566:16/RKQ1.240101.001/eng:userdebug/test-keys"

    matched = client.post(
        f"/api/build/jobs/{job['id']}/device-binding",
        json={"device_version": {"build_fingerprint": fingerprint, "ro.serialno": "XYZ"}},
        headers=headers,
    )
    assert matched.status_code == 200
    data = matched.json()["data"]
    assert data["matched"] is True
    assert data["observation_source"] == "caller_reported"
    assert data["verdict"] == "unknown"
    # The serial number the caller sent is not echoed back.
    assert "ro.serialno" not in data["device_version"]

    conflict = client.post(
        f"/api/build/jobs/{job['id']}/device-binding",
        json={"device_version": {"build_fingerprint": "other/rk3588:16/eng"}},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "STATE_CONFLICT"


def test_device_binding_route_rejects_a_payload_without_version_fields(evidence_api):
    client, _service_under_test, job = evidence_api

    response = client.post(
        f"/api/build/jobs/{job['id']}/device-binding",
        json={"device_version": {"ro.serialno": "XYZ"}},
        headers={"X-Test-Scopes": "build.read"},
    )

    assert response.status_code == 422
    assert response.json()["code"]


def test_evidence_route_reports_a_missing_job(evidence_api):
    client, _service_under_test, _job = evidence_api

    response = client.get(
        "/api/build/jobs/build_missing/evidence", headers={"X-Test-Scopes": "build.read"},
    )

    assert response.status_code == 404
