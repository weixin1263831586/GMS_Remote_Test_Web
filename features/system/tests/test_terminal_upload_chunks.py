"""终端文件推送（/api/terminal/push）的参数与统一传输校验回归。

锁定契约：/api/terminal/push 已迁移至统一传输（transfer_id）与单文件直传，
必须拒绝缺参、畸形 transfer_id、未完成/不存在的传输会话以及非法文件名。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser, require_elevated_admin
from features.system.host.terminal import api as terminal_api
from foundation.transfer import TransferStore


@pytest.fixture
def terminal_client(tmp_path: Path, monkeypatch):
    store = TransferStore(tmp_path / "transfers")
    pushed: list[tuple[str, str, str]] = []
    ssh = MagicMock()

    @asynccontextmanager
    async def connect(_config):
        yield ssh

    def fake_push(_ssh, local_path, directory, _username, *, filename: str = ""):
        pushed.append((local_path, directory, filename))
        return f"{directory or '/home/tester/GMS-Suite/tmp'}/{filename or Path(local_path).name}"

    monkeypatch.setattr(terminal_api, "get_active_transfer_store", lambda: store)
    monkeypatch.setattr(
        terminal_api,
        "resolve_authorized_terminal_target",
        lambda worker_id, **_kw: (worker_id or "local", "192.0.2.10", "tester", "synthetic", ""),
    )
    monkeypatch.setattr(terminal_api.config_manager, "load_config", lambda: {})
    monkeypatch.setattr(terminal_api.ssh_manager, "async_optional_connection", connect)
    monkeypatch.setattr(terminal_api, "push_terminal_upload", fake_push)

    app = FastAPI()
    app.dependency_overrides[require_elevated_admin] = lambda: CurrentUser(
        id="u-admin", username="admin", role="admin"
    )
    app.include_router(terminal_api.router)
    with TestClient(app) as client:
        yield client, store, pushed


def test_rejects_missing_file_and_transfer_id(terminal_client):
    client, _, pushed = terminal_client
    response = client.post("/api/terminal/push", data={"worker_id": "local", "path": "/tmp"})
    assert response.status_code == 400
    assert pushed == []


@pytest.mark.parametrize("bad_id", ["../escape", "bad/id", "has space"])
def test_rejects_malformed_transfer_id(terminal_client, bad_id):
    client, _, pushed = terminal_client
    response = client.post("/api/terminal/push", data={"transfer_id": bad_id, "path": "/tmp"})
    assert response.status_code == 400
    assert pushed == []


def test_rejects_missing_or_incomplete_transfer_session(terminal_client):
    client, store, pushed = terminal_client
    missing = client.post("/api/terminal/push", data={"transfer_id": f"tr-{'a' * 32}", "path": "/tmp"})
    assert missing.status_code == 409

    pending = store.create_or_resume(owner_id="owner:u-admin", filename="firmware.img", size_bytes=4)
    incomplete = client.post("/api/terminal/push", data={"transfer_id": pending.transfer_id, "path": "/tmp"})
    assert incomplete.status_code == 409
    assert pushed == []


def test_completed_transfer_validates_filename_and_succeeds(terminal_client):
    client, store, pushed = terminal_client
    session = store.create_or_resume(owner_id="owner:u-admin", filename="firmware.img", size_bytes=4)
    store.write_part(session.transfer_id, 0, b"abcd", owner_id="owner:u-admin")
    store.complete(session.transfer_id, owner_id="owner:u-admin")

    bad_name = client.post(
        "/api/terminal/push",
        data={"transfer_id": session.transfer_id, "file_name": "..", "path": "/tmp"},
    )
    assert bad_name.status_code == 400
    assert pushed == []

    ok = client.post(
        "/api/terminal/push",
        data={"transfer_id": session.transfer_id, "path": "/chosen"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["upload_complete"] is True
    assert ok.json()["remote_path"] == "/chosen/firmware.img"
    assert len(pushed) == 1
