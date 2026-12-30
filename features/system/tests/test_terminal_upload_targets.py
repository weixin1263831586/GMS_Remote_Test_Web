"""Single and unified-transfer uploads keep the selected host and directory."""

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser, require_elevated_admin
from features.system.host.terminal import api
from foundation.transfer import TransferStore


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    calls = []
    connections = []
    target = {"host": "selected-host"}
    store = TransferStore(tmp_path / "transfers")
    sftp = MagicMock()
    ssh = MagicMock()
    ssh.open_sftp.return_value.__enter__.return_value = sftp

    def resolve(worker_id, **kwargs):
        if worker_id != "selected":
            raise ValueError("unknown Worker")
        return worker_id, target["host"], "selected-user", "synthetic-password", ""

    @asynccontextmanager
    async def connect(config):
        connections.append(config)
        yield ssh

    def fake_upload_via_ssh(_ssh, local, remote):
        calls.append((Path(local).read_bytes(), remote))

    monkeypatch.setattr(api, "upload_temp_root", lambda: str(tmp_path))
    monkeypatch.setattr(api, "get_active_transfer_store", lambda: store)
    monkeypatch.setattr(api, "resolve_authorized_terminal_target", resolve)
    monkeypatch.setattr(api.config_manager, "load_config", lambda: {"ubuntu_host": "wrong-host"})
    monkeypatch.setattr(api.ssh_manager, "async_optional_connection", connect)
    monkeypatch.setattr(api, "open_bulk_sftp_channel", lambda _ssh, timeout=300: ssh.open_sftp())
    monkeypatch.setattr(api, "upload_via_ssh", fake_upload_via_ssh)
    app = FastAPI()

    def admin(request: Request):
        owner = request.headers.get("X-Owner", "owner")
        return CurrentUser(id=owner, username=owner, role="admin")

    app.dependency_overrides[require_elevated_admin] = admin
    app.include_router(api.router)
    with TestClient(app) as client:
        yield client, calls, connections, target, sftp, store


def _create_completed_transfer(store: TransferStore, *, owner: str = "owner", filename: str = "test.bin", payload: bytes = b"ab") -> str:
    principal = f"owner:{owner}"
    session = store.create_or_resume(owner_id=principal, filename=filename, size_bytes=len(payload))
    store.write_part(session.transfer_id, 0, payload, owner_id=principal)
    store.complete(session.transfer_id, owner_id=principal)
    return session.transfer_id


def test_unified_transfer_push_uses_selected_target(uploads):
    client, calls, connections, _, _, store = uploads
    tid = _create_completed_transfer(store)
    response = client.post(
        "/api/terminal/push",
        data={"worker_id": "selected", "path": "/chosen", "transfer_id": tid},
    )
    assert response.status_code == 200, response.text
    assert response.json()["upload_complete"] is True
    assert response.json()["remote_path"] == "/chosen/test.bin"
    assert calls == [(b"ab", "/chosen/test.bin")]
    assert connections[0]["ubuntu_host"] == "selected-host"
    assert connections[0]["username"] == "selected-user"


@pytest.mark.parametrize("extra", [{"worker_id": "missing"}, {"file_name": ".."}])
def test_unified_transfer_push_rejects_invalid_target_or_filename(uploads, extra):
    client, calls, _, _, _, store = uploads
    tid = _create_completed_transfer(store)
    payload = {"worker_id": "selected", "path": "/chosen", "transfer_id": tid, **extra}
    response = client.post("/api/terminal/push", data=payload)
    assert response.status_code == 400
    assert calls == []


def test_other_owner_cannot_push_existing_transfer(uploads):
    client, calls, _, _, _, store = uploads
    tid = _create_completed_transfer(store, owner="owner")
    response = client.post(
        "/api/terminal/push",
        data={"worker_id": "selected", "path": "/chosen", "transfer_id": tid},
        headers={"X-Owner": "other"},
    )
    assert response.status_code == 409
    assert calls == []


def test_single_upload_preserves_selected_target(uploads):
    client, calls, connections, _, _, _ = uploads
    response = client.post(
        "/api/terminal/push",
        data={"worker_id": "selected", "path": "/chosen"},
        files={"file": ("test.bin", b"ab")},
    )
    assert response.status_code == 200, response.text
    assert calls == [(b"ab", "/chosen/test.bin")]
    assert connections[0]["host"] == "selected-host"


def test_explicit_directory_failure_does_not_fall_back_to_home(uploads):
    client, calls, _, _, sftp, _ = uploads
    sftp.stat.side_effect = PermissionError("synthetic directory denial")
    response = client.post(
        "/api/terminal/push",
        data={"worker_id": "selected", "path": "/chosen"},
        files={"file": ("test.bin", b"ab")},
    )
    assert response.status_code == 502
    assert calls == []
