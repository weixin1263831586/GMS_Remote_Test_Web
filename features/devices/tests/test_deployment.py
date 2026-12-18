from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import AuthService, CurrentUser
from features.cluster.repository import ClusterRepository
from features.devices.deployment import api, execution, service
from features.devices.deployment.store import DeploymentStore
from foundation.command_result import CommandResult
from foundation.error_model import ApiError, register_api_error_handler
from tests.support.cluster_doubles import service_double


def apk():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"fixture-manifest")
    return output.getvalue()


@pytest.fixture
def environment(tmp_path, monkeypatch):
    repository = MagicMock()
    repository.db_path = tmp_path / "cluster.sqlite3"
    repository.get_worker.return_value = {"id": "worker", "status": "online"}
    repository.list_devices.return_value = [{"id": "worker:SERIAL", "state": "available"}]
    claims_repository = ClusterRepository(repository.db_path)
    repository.claims = MagicMock()
    repository.claims.list_active.side_effect = claims_repository.claims.list_active
    repository.claims.active_claim.side_effect = claims_repository.claims.active_claim
    repository.claims.release.side_effect = claims_repository.claims.release
    repository.claims.release_operation_if_current.side_effect = (
        claims_repository.claims.release_operation_if_current
    )
    repository.claims.renew_recorded_groups.side_effect = claims_repository.claims.renew_recorded_groups
    repository.claims.release_source_if_current.side_effect = claims_repository.claims.release_source_if_current
    repository.claims.require_exit_confirmation.side_effect = claims_repository.claims.require_exit_confirmation
    repository.claims.isolate_task_anchors.side_effect = claims_repository.claims.isolate_task_anchors
    repository.acquire_device_operation_claim = MagicMock(
        side_effect=claims_repository.acquire_device_operation_claim,
    )
    repository.claim_fencing_tokens = MagicMock(side_effect=claims_repository.claim_fencing_tokens)
    cluster = service_double(
        repository=repository,
        config=SimpleNamespace(local_worker_id="worker"),
        data_root=repository.db_path.parent,
        claims=repository.claims,
    )
    # One seam: the cluster port is what every consumer resolves through.
    monkeypatch.setattr("foundation.cluster_port.get_cluster_service", lambda: cluster)
    auth = AuthService(tmp_path / "auth.sqlite3")
    auth.initialize()
    # The approval store enforces the actual platform-user foreign key.
    # Use stable fixture IDs expected by the ownership assertions.
    for owner in ("owner", "other"):
        account = auth.create_user(owner, "Fixture-password-2026!")
        with auth._connect() as conn:
            conn.execute("UPDATE platform_users SET id=? WHERE id=?", (owner, account.id))
            conn.commit()
    monkeypatch.setattr(service, "auth_service", auth)
    monkeypatch.setattr(service, "ssh_config", lambda _worker: {})
    monkeypatch.setattr(service, "connection", lambda *_args: contextlib.nullcontext(object()))
    monkeypatch.setattr(service, "inspect_apk", lambda *_args: {
        "package": "com.example.app", "signers": ["a" * 64], "version_code": "1", "version_name": "1.0",
    })
    monkeypatch.setattr(service, "installed_identity", lambda *_args: None)
    monkeypatch.setattr(service, "ensure_agent_worker_allowed", lambda *_args: None)
    monkeypatch.setattr(service, "ensure_agent_device_allowed", lambda *_args: None)
    app = FastAPI()
    register_api_error_handler(app)

    @app.middleware("http")
    async def principal(request, call_next):
        method = request.headers.get("x-test-principal", "agent_token")
        owner = request.headers.get("x-test-owner", "owner")
        scopes = frozenset(request.headers.get("x-test-scopes", "devices.read,devices.use_leased").split(","))
        request.state.current_user = CurrentUser(
            id="agent:one" if method != "session" else owner, username=owner,
            role=request.headers.get("x-test-role", "user") if method == "session" else "agent_service",
            extra_permissions=frozenset() if method == "session" else scopes, resource_owner_id=owner,
        )
        request.state.auth_method = method
        return await call_next(request)

    app.include_router(api.router)
    with TestClient(app) as client:
        yield client, repository, auth


def upload(client):
    response = client.post("/api/devices/deployments", data={"worker_id": "worker", "device": "SERIAL"},
                           files={"apk_file": ('unsafe<script>.apk', apk(), "application/octet-stream")})
    assert response.status_code == 200, response.text
    return response.json()["deployment"]


def test_upload_is_pending_and_has_no_device_side_effect(environment):
    client, repository, _auth = environment
    item = upload(client)
    assert item["status"] == "pending"
    assert item["approval_url"].endswith(item["id"] + "/review")
    assert "token" not in item
    repository.acquire_device_operation_claim.assert_not_called()
    assert client.get(item["approval_url"]).status_code == 200


def test_agent_cannot_self_approve_and_other_owner_cannot_read(environment):
    client, repository, _auth = environment
    item = upload(client)
    endpoint = "/api/devices/deployments/" + item["id"]
    assert client.post(endpoint + "/approve").status_code == 403
    assert client.get(endpoint, headers={"x-test-owner": "other"}).status_code == 404
    repository.acquire_device_operation_claim.assert_not_called()


@pytest.mark.parametrize("role", ["user", "device_operator"])
def test_human_operator_can_read_own_review_without_agent_read_scope(environment, role):
    client, repository, _auth = environment
    item = upload(client)
    endpoint = "/api/devices/deployments/" + item["id"]
    human = {"x-test-principal": "session", "x-test-role": role}
    assert client.get(endpoint, headers=human).status_code == 200
    assert client.get(endpoint + "/review", headers=human).status_code == 200
    assert client.get(endpoint, headers={**human, "x-test-owner": "other"}).status_code == 404
    assert client.get(endpoint, headers={**human, "x-test-role": "worker_service"}).status_code == 403
    assert client.get(endpoint, headers={"x-test-scopes": "devices.use_leased"}).status_code == 403
    repository.acquire_device_operation_claim.assert_not_called()


@pytest.mark.parametrize("role", ["user", "device_operator"])
def test_human_approval_runs_exact_artifact_once_and_returns_no_token(environment, role):
    client, repository, _auth = environment
    item = upload(client)
    endpoint = "/api/devices/deployments/" + item["id"]
    with patch.object(service, "execute") as execute:
        result = client.post(endpoint + "/approve", headers={"x-test-principal": "session", "x-test-role": role})
        assert result.status_code == 200, result.text
        assert "token" not in result.text
        payload, source = execute.call_args.args
        assert payload["sha256"] == item["sha256"]
        assert (payload["worker_id"], payload["serial"], payload["replace_existing"]) == ("worker", "SERIAL", True)
        assert source == "operation:apk-deploy:" + item["id"]
        assert client.post(endpoint + "/approve", headers={
            "x-test-principal": "session", "x-test-role": role,
        }).status_code == 409
        assert execute.call_count == 1
    assert repository.acquire_device_operation_claim.call_args.kwargs["owner_id"] == "owner"


def test_background_ssh_config_stays_private_and_uses_approving_owner(environment):
    client, _repository, _auth = environment
    with patch.object(service, "ssh_config", return_value={"password": "example-ssh-password"}):
        item = upload(client)
        endpoint = "/api/devices/deployments/" + item["id"]
        with patch.object(service, "execute") as execute:
            response = client.post(endpoint + "/approve", headers={"x-test-principal": "session"})
            assert response.status_code == 200
            assert execute.call_args.args[0]["_ssh_config"] == {"password": "example-ssh-password"}
            public = client.get(endpoint)
            assert "example-ssh-password" not in public.text
            assert "_ssh_config" not in public.json()["deployment"]


def test_tampered_artifact_rejected_before_approval_consumption(environment):
    client, repository, _auth = environment
    item = upload(client)
    path = service.store().root / item["id"] / "artifact.apk"
    path.chmod(0o600)
    path.write_bytes(b"different artifact")
    response = client.post("/api/devices/deployments/" + item["id"] + "/approve",
                           headers={"x-test-principal": "session"})
    assert response.status_code == 409
    repository.acquire_device_operation_claim.assert_not_called()


def test_scope_and_worker_inventory_fail_closed(environment):
    client, repository, _auth = environment
    response = client.post("/api/devices/deployments", headers={"x-test-scopes": "devices.read"},
                           data={"worker_id": "worker", "device": "SERIAL"}, files={"apk_file": ("app.apk", apk())})
    assert response.status_code == 403
    repository.list_devices.return_value = []
    response = client.post("/api/devices/deployments", data={"worker_id": "worker", "device": "SERIAL"},
                           files={"apk_file": ("app.apk", apk())})
    assert response.status_code == 409


def test_approval_store_is_process_safe_and_single_use(tmp_path):
    store = DeploymentStore(tmp_path)
    store.create({"id": "a" * 32, "owner_id": "owner", "expires_at": time.time() + 300})

    def start(_index):
        try:
            DeploymentStore(tmp_path).start("a" * 32, "owner", "owner")
            return True
        except ApiError:
            return False

    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(start, range(4))) == 1


def test_execution_token_schema_migrates_legacy_store_idempotently(tmp_path):
    db_path = tmp_path / "requests.sqlite3"
    request_id = "f" * 32
    payload = {"id": request_id, "owner_id": "owner", "expires_at": time.time() + 300}
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE deployments (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, status TEXT NOT NULL, "
                     "expires_at REAL NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}')")
        conn.execute("INSERT INTO deployments VALUES (?,?,'queued',?,?, '{}')",
                     (request_id, "owner", payload["expires_at"], json.dumps(payload)))

    with ThreadPoolExecutor(4) as pool:
        stores = list(pool.map(lambda _index: DeploymentStore(tmp_path), range(4)))
    repository = stores[0]
    with repository.connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(deployments)")}
        token = conn.execute("SELECT execution_token FROM deployments WHERE id=?", (request_id,)).fetchone()[0]
    assert "execution_token" in columns and token == ""
    assert repository.begin_execution(request_id, "runner") is True


def test_expired_request_cannot_be_started(tmp_path):
    store = DeploymentStore(tmp_path)
    store.create({"id": "a" * 32, "owner_id": "owner", "expires_at": time.time() - 1})
    assert store.get("a" * 32, "owner")["status"] == "expired"
    with pytest.raises(ApiError):
        store.start("a" * 32, "owner", "owner")


@pytest.mark.parametrize("field,value", [("table", 'favorites;DELETE'), ("columns", ['x);DROP TABLE a']),
                                        ("database", "../a.db"), ("limit", 501), ("package", "com.app;id")])
def test_database_query_rejects_injection_and_unbounded_input(environment, field, value):
    client, _repository, _auth = environment
    body = {"worker_id": "worker", "device": "SERIAL", "package": "com.example.app", "database": "app.db", **{field: value}}
    with patch.object(api.debug_service, "database_query") as query:
        result = client.post("/api/devices/db/query", json=body)
        assert result.status_code in (400, 422)
        query.assert_not_called()


def test_database_select_uses_readonly_and_reports_pagination():
    body = api.DatabaseQuery(worker_id="worker", device="SERIAL", package="com.example.app",
                             database="app.db", table="favorites", columns=["cellX", "cellY"], limit=1)
    with patch.object(execution.ssh_executor, "run", return_value=CommandResult(stdout="cellX,cellY\n1,2\n3,4\n", stderr="", code=0)) as run:
        result = execution.query_database(object(), "SERIAL", body)
    assert result["rows"] == [{"cellX": "1", "cellY": "2"}]
    assert result["has_more"] is True
    command = run.call_args.args[1]
    assert "-readonly" in command and "run-as" in command and "LIMIT 2" in command


def test_missing_sqlite_is_dependency_failure():
    with patch.object(execution.ssh_executor, "run", return_value=CommandResult(
        stdout="", stderr="sqlite3: not found", code=127,
    )), pytest.raises(ApiError) as result:
        execution.run(object(), ["adb", "shell", "sqlite3"])
    assert result.value.status_code == 503


def test_system_app_query_reuses_existing_access_without_enabling_root():
    body = api.DatabaseQuery(worker_id="worker", device="SERIAL", package="com.android.launcher3",
                             database="launcher.db", table="favorites", columns=["cellX", "cellY"])
    with patch.object(execution, "run", side_effect=[ApiError.forbidden("not debuggable"), "cellX,cellY\n1,2\n"]) as run:
        result = execution.query_database(object(), "SERIAL", body)
    assert result["access_mode"] == "shell"
    assert result["read_only"] and result["user_id"] == 0
    command = run.call_args.args[1][-1]
    assert "sqlite3 -readonly" in command
    assert "/data/user/0/com.android.launcher3/databases/launcher.db" in command
    assert "su " not in command and "root" not in command and "chmod" not in command


def test_database_output_cannot_be_silently_truncated_by_mcp():
    body = api.DatabaseQuery(worker_id="worker", device="SERIAL", package="com.example.app", database="app.db")
    with patch.object(execution, "run", return_value="x" * (512 * 1024 + 1)), pytest.raises(ApiError) as caught:
        execution.query_database(object(), "SERIAL", body)
    assert caught.value.status_code == 422


@pytest.mark.parametrize("owner,source_type", [("owner", "cluster-job"), ("other", "cluster-reservation")])
def test_deployment_never_borrows_a_test_or_another_owner_claim(environment, tmp_path, owner, source_type):
    client, repository, _auth = environment
    real = ClusterRepository(tmp_path / "real-cluster.sqlite3")
    repository.claims = real.claims
    repository.acquire_device_operation_claim = real.acquire_device_operation_claim
    item = upload(client)
    real.acquire_device_operation_claim("worker", ["worker:SERIAL"], owner_id=owner,
                                        source_type=source_type, source_id="held", ttl_seconds=3600)
    with patch.object(service, "execute") as execute:
        response = client.post("/api/devices/deployments/" + item["id"] + "/approve",
                               headers={"x-test-principal": "session"})
        assert response.status_code == 409
        execute.assert_not_called()
    assert real.claims.active_claim("worker:SERIAL")["source_id"] == "held"
    assert service.store().get(item["id"], "owner")["status"] == "pending"


@pytest.mark.parametrize("transfer_at", ["unchanged", "before_execute", "after_push"])
def test_borrowed_reservation_is_fenced_until_install(environment, tmp_path, transfer_at):
    client, repository, _auth = environment
    real = ClusterRepository(tmp_path / "real-cluster.sqlite3")
    repository.claims = real.claims
    repository.claim_fencing_tokens = real.claim_fencing_tokens
    real.acquire_device_operation_claim("worker", ["worker:SERIAL"], owner_id="owner",
                                        source_type="cluster-reservation", source_id="reserved", ttl_seconds=3600)
    item = upload(client)
    with patch.object(service, "execute") as queued:
        response = client.post("/api/devices/deployments/" + item["id"] + "/approve",
                               headers={"x-test-principal": "session"})
        assert response.status_code == 200
        payload, source = queued.call_args.args
    assert source == ""

    def transfer():
        before = real.claims.active_claim("worker:SERIAL")
        assert real.claims.transfer("reserved", "job:next", source_type="cluster-job", ttl_seconds=3600) == 1
        after = real.claims.active_claim("worker:SERIAL")
        assert (after["id"], after["generation"]) == (before["id"], before["generation"])

    def command(_ssh, args, *_rest, on_confirmed_exit=None):
        if on_confirmed_exit:
            on_confirmed_exit()
        if args[:4] == ["adb", "-s", "SERIAL", "push"] and transfer_at == "after_push":
            transfer()
        if "sha256sum" in " ".join(args):
            return item["sha256"]
        return "Success\n" if "pm install" in " ".join(args) else ""

    if transfer_at == "before_execute":
        transfer()
    with patch.object(service, "connection", return_value=contextlib.nullcontext(MagicMock())), patch.object(
        execution, "run", side_effect=command,
    ) as run:
        service.execute(payload, source)
    result = service.store().get(item["id"], "owner")
    installed = any("pm install" in " ".join(call.args[1]) for call in run.call_args_list)
    assert installed is (transfer_at == "unchanged")
    assert result["status"] == ("completed" if installed else "failed")
    if not installed:
        assert result["result"]["code"] == "STATE_CONFLICT"
    assert real.claims.active_claim("worker:SERIAL")["source_id"] == ("reserved" if installed else "job:next")


def test_transmission_checksum_failure_prevents_install(tmp_path):
    artifact = tmp_path / "artifact.apk"
    artifact.write_bytes(apk())
    payload = {"id": "a" * 32, "serial": "SERIAL", "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
               "replace_existing": True}
    ssh = MagicMock()
    with patch.object(execution, "run", side_effect=lambda _ssh, args, *rest: "0" * 64 if args[0] == "sha256sum" else "") as run, pytest.raises(ApiError):
        execution.install(ssh, payload, artifact)
    commands = [call.args[1] for call in run.call_args_list]
    assert not any("push" in command for command in commands)
    assert not any("pm install" in " ".join(command) for command in commands)


def test_install_failure_even_with_exit_zero_is_not_success(tmp_path):
    artifact = tmp_path / "artifact.apk"
    artifact.write_bytes(apk())
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    payload = {"id": "a" * 32, "serial": "SERIAL", "sha256": digest, "replace_existing": True}

    def command(_ssh, args, *rest):
        if args[0] == "sha256sum" or "sha256sum" in " ".join(args):
            return digest
        if "pm install" in " ".join(args):
            return "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]"
        return ""

    with patch.object(execution, "run", side_effect=command), pytest.raises(ApiError) as caught:
        execution.install(MagicMock(), payload, artifact)
    assert caught.value.status_code == 502


def test_interrupted_deployment_eventually_has_actionable_terminal_status(tmp_path):
    store = DeploymentStore(tmp_path)
    store.create({"id": "a" * 32, "owner_id": "owner", "expires_at": time.time() + 300})
    store.start("a" * 32, "owner", "owner")
    with store.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=?", (time.time() - 1,))
    result = store.get("a" * 32, "owner")
    assert result["status"] == "interrupted"
    assert result["result"]["code"] == "DEPENDENCY_TIMEOUT"


def test_stale_or_omitted_token_cannot_renew_or_finish_a_claimed_deployment(tmp_path):
    repository = DeploymentStore(tmp_path)
    request_id = "a" * 32
    repository.create({"id": request_id, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start(request_id, "owner", "human")
    assert repository.begin_execution(request_id, "live-token") is True
    with pytest.raises(ApiError):
        repository.heartbeat(request_id)
    with pytest.raises(ApiError):
        repository.heartbeat(request_id, "stale-token")
    repository.finish(request_id, "completed", {"installed": True})
    repository.finish(request_id, "completed", {"installed": True}, "stale-token")
    assert repository.get(request_id, "owner")["status"] == "running"
    repository.heartbeat(request_id, "live-token")
    repository.finish(request_id, "completed", {"installed": True}, "live-token")
    assert repository.get(request_id, "owner")["status"] == "completed"


def test_empty_execution_token_cannot_claim_or_finish_a_deployment(tmp_path):
    repository = DeploymentStore(tmp_path)
    request_id = "a" * 32
    repository.create({"id": request_id, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start(request_id, "owner", "human")
    repository.finish(request_id, "completed", {"installed": True})
    repository.finish(request_id, "completed", {"installed": True}, "")
    assert repository.get(request_id, "owner")["status"] == "queued"
    with pytest.raises(ApiError):
        repository.begin_execution(request_id)
    with pytest.raises(ApiError):
        repository.begin_execution(request_id, "")
    assert repository.fail_start(request_id, "", {"error": "unfenced"}) is False
    assert repository.get(request_id, "owner")["status"] == "queued"
    assert repository.begin_execution(request_id, "live-token") is True
    with pytest.raises(ApiError):
        repository.heartbeat(request_id, "")
    repository.finish(request_id, "completed", {"installed": True}, "")
    assert repository.get(request_id, "owner")["status"] == "running"


def test_heartbeat_preserves_live_deployment_beyond_original_deadline(tmp_path):
    repository = DeploymentStore(tmp_path)
    start = time.time()
    repository.create({"id": "a" * 32, "owner_id": "owner", "expires_at": start + 300})
    repository.start("a" * 32, "owner", "human")
    repository.begin_execution("a" * 32, "lease")
    for elapsed in range(60, 1801, 60):
        with patch("features.devices.deployment.store.time.time", return_value=start + elapsed):
            repository.heartbeat("a" * 32, "lease")
            assert DeploymentStore(tmp_path).get("a" * 32, "owner")["status"] == "running"
    with pytest.raises(ApiError):
        repository.begin_execution("a" * 32, "other")
    repository.finish("a" * 32, "completed", {"installed": True}, "lease")
    assert repository.get("a" * 32, "owner")["status"] == "completed"


def test_expired_queued_task_is_marked_interrupted_by_its_start_attempt(tmp_path):
    repository = DeploymentStore(tmp_path)
    repository.create({"id": "b" * 32, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start("b" * 32, "owner", "human")
    with repository.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, "b" * 32))
    assert repository.begin_execution("b" * 32, "expired-runner") is False
    assert repository.get("b" * 32, "owner")["status"] == "interrupted"


def test_failed_start_cleanup_never_releases_another_runner_claim(environment, monkeypatch):
    _client, cluster_repository, _auth = environment
    repository = service.store()
    repository.create({"id": "c" * 32, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start("c" * 32, "owner", "human")
    repository.begin_execution("c" * 32, "winning-runner")
    payload = {"id": "c" * 32, "owner_id": "owner", "worker_id": "worker", "serial": "SERIAL",
               "package": "com.example.app", "_ssh_config": {}}
    with patch.object(service, "store", return_value=repository), \
            patch.object(cluster_repository.claims, "release") as release, \
            patch.object(service.execution, "install") as install, \
            patch.object(service.shutil, "rmtree") as remove:
        service.execute(payload, "operation:apk-deploy:" + payload["id"])
    assert repository.get(payload["id"], "owner")["status"] == "running"
    release.assert_not_called()
    remove.assert_not_called()
    install.assert_not_called()


def test_begin_execution_exception_fails_task_and_releases_owned_resources(environment, monkeypatch):
    _client, cluster_repository, _auth = environment
    repository = service.store()
    request_id = "d" * 32
    source = "operation:apk-deploy:" + request_id
    repository.create({"id": request_id, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start(request_id, "owner", "human")
    record = ClusterRepository(cluster_repository.db_path).acquire_device_operation_claim(
        "worker", ["worker:SERIAL"], owner_id="owner", source_type="apk-deploy",
        source_id=source, ttl_seconds=1200, username="owner",
    )[0]
    artifact_directory = repository.root / request_id
    artifact_directory.mkdir()
    payload = {"id": request_id, "owner_id": "owner", "worker_id": "worker", "serial": "SERIAL",
               "package": "com.example.app", "_ssh_config": {},
               "_lease_tokens": [_deployment_lease(record, source)]}
    repository.record_claim_receipt(request_id, "owner", source, payload["_lease_tokens"])
    with patch.object(service, "store", return_value=repository), \
            patch.object(repository, "begin_execution", side_effect=RuntimeError("injected startup failure")), \
            patch.object(service.execution, "install") as install:
        service.execute(payload, source)
    assert repository.get(request_id, "owner")["status"] == "failed"
    assert ClusterRepository(cluster_repository.db_path).claims.active_claim("worker:SERIAL") is None
    assert not artifact_directory.exists()
    install.assert_not_called()


def test_expired_queued_execution_releases_its_claim_without_replaying(environment):
    _client, cluster_repository, _auth = environment
    repository = service.store()
    request_id = "e" * 32
    source = "operation:apk-deploy:" + request_id
    repository.create({"id": request_id, "owner_id": "owner", "expires_at": time.time() + 300})
    repository.start(request_id, "owner", "human")
    record = ClusterRepository(cluster_repository.db_path).acquire_device_operation_claim(
        "worker", ["worker:SERIAL"], owner_id="owner", source_type="apk-deploy",
        source_id=source, ttl_seconds=1200, username="owner",
    )[0]
    with repository.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, request_id))
    payload = {"id": request_id, "owner_id": "owner", "worker_id": "worker", "serial": "SERIAL",
               "package": "com.example.app", "_ssh_config": {},
               "_lease_tokens": [_deployment_lease(record, source)]}
    repository.record_claim_receipt(request_id, "owner", source, payload["_lease_tokens"])
    with patch.object(service, "store", return_value=repository), patch.object(service.execution, "install") as install:
        service.execute(payload, source)
    assert repository.get(request_id, "owner")["status"] == "interrupted"
    assert ClusterRepository(cluster_repository.db_path).claims.active_claim("worker:SERIAL") is None
    install.assert_not_called()


def test_status_reaps_expired_queued_request_before_delayed_worker_can_start(environment):
    client, cluster_repository, _auth = environment
    item = upload(client)
    with patch.object(service, "execute") as queued:
        assert client.post("/api/devices/deployments/" + item["id"] + "/approve",
                           headers={"x-test-principal": "session"}).status_code == 200
    payload, source = queued.call_args.args
    artifact_directory = service.store().root / item["id"]
    with service.store().connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, item["id"]))

    response = client.get("/api/devices/deployments/" + item["id"])
    assert response.status_code == 200, response.text
    assert response.json()["deployment"]["status"] == "interrupted"
    assert response.json()["deployment"]["result"]["execution_phase"] == "queued"
    assert not artifact_directory.exists()
    assert cluster_repository.claims.active_claim("worker:SERIAL") is None

    with patch.object(service.execution, "install") as install:
        service.execute(payload, source)
    install.assert_not_called()


def test_expired_queue_cleanup_keeps_a_reused_deployment_source(environment):
    """A claim reused under the same source must survive queue cleanup."""
    client, cluster_repository, _auth = environment
    item = upload(client)
    with patch.object(service, "execute"):
        assert client.post("/api/devices/deployments/" + item["id"] + "/approve",
                           headers={"x-test-principal": "session"}).status_code == 200
    with service.store().connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, item["id"]))
    registry = ClusterRepository(cluster_repository.db_path).claims
    _old, successor = _replace_deployment_claim(
        cluster_repository.db_path, "operation:apk-deploy:" + item["id"],
    )
    response = client.get("/api/devices/deployments/" + item["id"])
    assert response.status_code == 200, response.text
    assert response.json()["deployment"]["status"] == "interrupted"
    assert not (service.store().root / item["id"]).exists()
    active = registry.active_claim("worker:SERIAL")
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert active["source_id"] == "operation:apk-deploy:" + item["id"]


def _deployment_lease(record, source):
    return {
        "lease_id": record["id"], "device_id": record["device_key"],
        "generation": record["generation"], "source_id": source, "source_type": "apk-deploy",
    }


def _replace_deployment_claim(db_path, source):
    registry = ClusterRepository(db_path).claims
    current = registry.active_claim("worker:SERIAL")
    assert current["source_id"] == source
    assert registry.release_operation_if_current(
        current["device_key"], current["id"], int(current["generation"]), source, status="released",
    )
    successor = ClusterRepository(db_path).acquire_device_operation_claim(
        "worker", ["worker:SERIAL"], owner_id=current["owner_id"], source_type="apk-deploy",
        source_id=source, ttl_seconds=1200, username="owner",
    )[0]
    return current, successor


def test_execution_release_keeps_a_reused_deployment_source(environment):
    _client, cluster_repository, _auth = environment
    repository = service.store()
    request_id = "f" * 32
    source = "operation:apk-deploy:" + request_id
    repository.create({"id": request_id, "owner_id": "owner", "worker_id": "worker", "serial": "SERIAL",
                       "package": "com.example.app", "expires_at": time.time() + 300})
    repository.start(request_id, "owner", "human")
    with repository.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, request_id))
    original = ClusterRepository(cluster_repository.db_path).acquire_device_operation_claim(
        "worker", ["worker:SERIAL"], owner_id="owner", source_type="apk-deploy",
        source_id=source, ttl_seconds=1200, username="owner",
    )[0]
    _previous, successor = _replace_deployment_claim(cluster_repository.db_path, source)
    payload = {"id": request_id, "owner_id": "owner", "worker_id": "worker", "serial": "SERIAL",
               "package": "com.example.app", "_ssh_config": {},
               "_lease_tokens": [_deployment_lease(original, source)]}
    with patch.object(service, "store", return_value=repository), patch.object(service.execution, "install") as install:
        service.execute(payload, source)
    install.assert_not_called()
    active = ClusterRepository(cluster_repository.db_path).claims.active_claim("worker:SERIAL")
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])


def test_failed_approval_keeps_a_reused_deployment_source(environment):
    client, cluster_repository, _auth = environment
    item = upload(client)
    source = "operation:apk-deploy:" + item["id"]
    successor: dict = {}

    def reuse_then_fail(*_args, **_kwargs):
        _previous, acquired = _replace_deployment_claim(cluster_repository.db_path, source)
        successor.update(acquired)
        raise RuntimeError("approval token store failed")

    with patch.object(service.auth_service, "create_approval_token", side_effect=reuse_then_fail), \
            pytest.raises(RuntimeError, match="approval token store failed"):
        client.post("/api/devices/deployments/" + item["id"] + "/approve",
                    headers={"x-test-principal": "session"})
    active = ClusterRepository(cluster_repository.db_path).claims.active_claim("worker:SERIAL")
    assert active is not None
    assert active["id"] == successor["id"]
    assert int(active["generation"]) == int(successor["generation"])
    assert service.store().get(item["id"], "owner")["status"] == "pending"


def test_failed_approval_releases_the_claim_it_still_holds(environment):
    client, cluster_repository, _auth = environment
    item = upload(client)
    with patch.object(service.auth_service, "create_approval_token", side_effect=RuntimeError("approval token store failed")), \
            pytest.raises(RuntimeError, match="approval token store failed"):
        client.post("/api/devices/deployments/" + item["id"] + "/approve",
                    headers={"x-test-principal": "session"})
    assert ClusterRepository(cluster_repository.db_path).claims.active_claim("worker:SERIAL") is None
    assert service.store().get(item["id"], "owner")["status"] == "pending"


@pytest.mark.parametrize("fault,expected_code", [("worker_disconnect", "UPSTREAM_FAILURE"),
                                                  ("install_timeout", "DEPENDENCY_TIMEOUT"),
                                                  ("lease_expiry", "STATE_CONFLICT")])
def test_background_install_faults_finish_once_and_never_replay(environment, fault, expected_code):
    client, cluster_repository, _auth = environment
    item = upload(client)
    with patch.object(service, "execute") as queued:
        response = client.post("/api/devices/deployments/" + item["id"] + "/approve",
                               headers={"x-test-principal": "session"})
    assert response.status_code == 200
    payload, source = queued.call_args.args
    if fault == "lease_expiry":
        cluster_repository.claims.release(source)
        failure = None
    elif fault == "worker_disconnect":
        failure = OSError("injected worker disconnect")
    else:
        failure = ApiError.dependency_timeout("injected installation timeout")
    with patch.object(service.execution, "install", side_effect=failure) as install:
        service.execute(payload, source)
    result = service.store().get(item["id"], item["owner_id"])
    assert "status" in result, result
    assert result["status"] == "failed"
    assert result["result"]["code"] == expected_code
    assert result["status"] != "queued"
    if fault == "lease_expiry":
        install.assert_not_called()
    else:
        install.assert_called_once()


@pytest.mark.parametrize("match", [True, False])
def test_restart_reconciles_installed_artifact_without_replaying(environment, match):
    client, repository, *_ = environment
    item = upload(client)
    with patch.object(service, "execute"):
        assert client.post("/api/devices/deployments/" + item["id"] + "/approve",
                           headers={"x-test-principal": "session"}).status_code == 200
    service.store().begin_execution(item["id"], "crashed-controller-runner")
    with service.store().connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, item["id"]))
    repository.claims.active_claim.return_value = None
    identity = {"package": item["package"], "signers": item["signers"],
                "sha256": item["sha256"] if match else "0" * 64}
    with patch.object(service, "installed_identity", return_value=identity), patch.object(execution, "install") as install:
        response = client.get("/api/devices/deployments/" + item["id"])
    assert response.status_code == 200, response.text
    assert response.json()["deployment"]["status"] == ("completed" if match else "interrupted")
    assert response.json()["deployment"]["result"]["artifact_matches"] is match
    install.assert_not_called()
    with pytest.raises(ApiError):
        service.store().begin_execution(item["id"])


def test_upload_reports_verified_identity_and_installed_signer_mismatch(environment):
    client, *_ = environment
    with patch.object(service, "installed_identity") as installed_identity:
        item = upload(client)
    installed_identity.assert_not_called()
    assert item["package"] == "com.example.app" and item["version_name"] == "1.0"
    assert item["signers"] == ["a" * 64]
    assert item["installed_identity"] is None and item["installed_signers_match"] is None
    assert item["installed_identity_precheck"] == "deferred_until_approval"


@pytest.mark.parametrize("existing", [True, False])
def test_review_shell_explains_missing_or_other_owner_without_exposing_artifact(environment, existing):
    client, *_ = environment
    item = upload(client)
    request_id = item["id"] if existing else "0" * 32
    endpoint = "/api/devices/deployments/" + request_id
    headers = {"x-test-owner": "other", "x-test-principal": "session"}
    page = client.get(endpoint + "/review", headers=headers)
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "Agent 所属平台账号" in page.text
    assert item["sha256"] not in page.text and item["filename"] not in page.text
    assert client.get(endpoint, headers=headers).status_code == 404
    assert client.post(endpoint + "/approve", headers=headers).status_code == 404
    assert client.get(endpoint + "/review", headers={**headers, "x-test-role": "worker_service"}).status_code == 200


def test_calibration_app_deploy_endpoint(environment, monkeypatch):
    """一键部署端点：从 dist/ 固定路径取 APK 走既有审批流；缺产物报 404。"""
    from pathlib import Path

    from features.devices.aoa import api as aoa_api
    from features.devices.deployment import service

    client, _repository, _auth = environment
    client.app.include_router(aoa_api.router)
    # dist 产物缺失：404 且提示构建命令（在权限检查之前拦截）。fixture
    # 已把 service.ensure_agent_device_allowed 打成 no-op，但 404 必须先于
    # 权限/设备检查发生——显式 patch check_acl 保证纯端点行为。
    monkeypatch.setattr(service, "check_acl", lambda *_args: None)
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    # 部署通道仅限人工主体（审批流）；agent token 先于 404 被拒。
    agent = client.post("/api/devices/aoa/calibration-app/deploy",
                        json={"worker_id": "worker", "device": "SERIAL"},
                        headers={"x-test-principal": "agent_token"})
    assert agent.status_code == 403
    assert agent.json()["detail"]["message"] == "Agent tokens cannot call this endpoint"
    client.headers.update({"x-test-principal": "session", "x-test-role": "user"})
    response = client.post("/api/devices/aoa/calibration-app/deploy",
                           json={"worker_id": "worker", "device": "SERIAL"})
    assert response.status_code == 404, response.text[:200]
    assert "build_aoa_calibration" in response.json()["error"]


def test_remote_exit_unconfirmed_receipt_survives_reopen(environment):
    client, cluster_repository, _auth = environment
    item = upload(client)
    with patch.object(service, "execute"):
        assert client.post("/api/devices/deployments/" + item["id"] + "/approve",
                           headers={"x-test-principal": "session"}).status_code == 200
    repository = service.store()
    receipt, pending = repository.claim_receipt(item["id"], "owner")
    assert receipt["tokens"] and not pending
    repository.begin_execution(item["id"], "crashed-runner")
    repository.set_remote_pending(item["id"], "crashed-runner", True)
    with repository.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (time.time() - 1, item["id"]))
    reopened = DeploymentStore(repository.root)
    assert reopened.claim_receipt(item["id"], "owner") == (receipt, True)
    with patch.object(execution, "install") as install:
        response = client.get("/api/devices/deployments/" + item["id"])
    assert response.status_code == 200
    assert response.json()["deployment"]["status"] == "interrupted"
    assert "claim_receipt" not in response.json()["deployment"]
    install.assert_not_called()
    real = ClusterRepository(cluster_repository.db_path)
    assert real.claims.held_claim("worker:SERIAL")["status"] == "review_required"


def test_legacy_running_deployment_migration_never_assumes_exit(tmp_path):
    db_path = tmp_path / "requests.sqlite3"
    payload = {"id": "legacy", "owner_id": "owner", "expires_at": time.time() - 1}
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE deployments (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
                     "status TEXT NOT NULL, expires_at REAL NOT NULL, payload TEXT NOT NULL, "
                     "result TEXT NOT NULL DEFAULT '{}')")
        conn.execute("INSERT INTO deployments VALUES (?,?,'running',?,?, '{}')",
                     ("legacy", "owner", payload["expires_at"], json.dumps(payload)))
    repository = DeploymentStore(tmp_path)
    assert repository.claim_receipt("legacy", "owner") == ({}, True)
    assert repository.get("legacy", "owner")["status"] == "interrupted"
    assert DeploymentStore(tmp_path).claim_receipt("legacy", "owner") == ({}, True)


@pytest.mark.parametrize("result,confirmed", [
    (CommandResult(code=1, stdout="Failure [INSTALL_FAILED_INVALID_APK]"), True),
    (CommandResult(code=1, stderr="device offline"), False),
    (CommandResult(code=0, remote_exit_confirmed=False), False),
    (CommandResult(code=0, timed_out=True), False),
])
def test_install_failure_exit_receipt_distinguishes_transport_loss(result, confirmed):
    calls = []
    with patch.object(execution.ssh_executor, "run", return_value=result), pytest.raises(ApiError):
        execution.run(object(), ["adb", "-s", "SERIAL", "shell", "pm install /data/local/tmp/a.apk"],
                      on_confirmed_exit=lambda: calls.append(True))
    assert bool(calls) is confirmed
