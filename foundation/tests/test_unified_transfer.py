"""Tests for the unified bottom-layer transfer core (`foundation.transfer`)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from foundation.transfer import (
    NativeSshUnavailableError,
    SshEndpoint,
    TransferStore,
    configure_transfer_protocol,
    stream_ssh_file_native,
    transfer_router,
)


def test_transfer_store_pwrite_out_of_order_cas_dedup_and_hardlink(tmp_path: Path):
    store = TransferStore(tmp_path / "transfers")
    payload = b"RK3588-FIRMWARE-BLOCK-" * 4096
    digest = hashlib.sha256(payload).hexdigest()
    mid = len(payload) // 2

    session = store.create_or_resume(
        owner_id="user:alice",
        filename="update.img",
        size_bytes=len(payload),
        chunk_size=64 * 1024,
    )
    assert session.status == "uploading"

    # Out-of-order pwrite: second half first, then first half.
    part2 = payload[mid:]
    s2 = store.write_part(
        session.transfer_id,
        mid,
        part2,
        owner_id="user:alice",
        expected_sha256=hashlib.sha256(part2).hexdigest(),
    )
    assert s2.uploaded_bytes == len(part2)

    part1 = payload[:mid]
    s1 = store.write_part(session.transfer_id, 0, part1, owner_id="user:alice")
    assert s1.uploaded_bytes == len(payload)

    done = store.complete(session.transfer_id, owner_id="user:alice", expected_sha256=digest)
    assert done.status == "completed"
    assert done.sha256 == digest
    assert store.has_blob(digest)

    # Cross-account caller cannot instant-dedup without proving byte possession.
    cross_account = store.create_or_resume(
        owner_id="user:bob",
        filename="update-copy.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert cross_account.status == "uploading"

    # Same owner with identical sha256 hits instant CAS dedup (秒传).
    dedup = store.create_or_resume(
        owner_id="user:alice",
        filename="update-copy.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert dedup.status == "completed"
    assert dedup.uploaded_bytes == len(payload)

    # Zero-copy hardlink materialization shares inode on same filesystem.
    out = tmp_path / "materialized" / "update.img"
    store.materialize_to(dedup.transfer_id, out)
    assert out.read_bytes() == payload
    assert out.stat().st_ino == store.blob_path(digest).stat().st_ino

    # Expired completed sessions must not grant instant CAS dedup before sweep_stale().
    for entry in store.sessions_dir.iterdir():
        meta = store._read_meta(entry.name)
        if meta is not None and meta.get("status") == "completed":
            meta["updated_at"] = 1.0
            store._write_meta(entry.name, meta)
    expired_retry = store.create_or_resume(
        owner_id="user:alice",
        filename="update-expired.img",
        size_bytes=len(payload),
        sha256=digest,
    )
    assert expired_retry.status == "uploading"


def test_http_transfer_protocol_four_endpoints_and_range(tmp_path: Path):
    store = TransferStore(tmp_path / "http_transfers")
    app = FastAPI()
    configure_transfer_protocol(auth_resolver=lambda _req: "user:tester", store=store)
    app.include_router(transfer_router)
    client = TestClient(app)

    payload = bytes(range(256)) * 64  # 16 KiB
    digest = hashlib.sha256(payload).hexdigest()

    created = client.post(
        "/api/transfers",
        json={"filename": "boot.img", "size_bytes": len(payload), "chunk_size": 4096},
    )
    assert created.status_code == 200
    tid = created.json()["transfer_id"]

    # Upload 2 parts with per-part SHA-256 verification.
    half = len(payload) // 2
    for offset, chunk in ((half, payload[half:]), (0, payload[:half])):
        resp = client.put(
            f"/api/transfers/{tid}/parts/{offset}",
            content=chunk,
            headers={"X-Part-SHA256": hashlib.sha256(chunk).hexdigest()},
        )
        assert resp.status_code == 200

    completed = client.post(f"/api/transfers/{tid}/complete", json={"sha256": digest})
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"

    # Full download (HTTP 200).
    full = client.get(f"/api/transfers/{tid}")
    assert full.status_code == 200
    assert full.content == payload
    assert full.headers.get("accept-ranges") == "bytes"

    # Partial download (HTTP 206 Range).
    partial = client.get(f"/api/transfers/{tid}", headers={"Range": "bytes=100-199"})
    assert partial.status_code == 206
    assert partial.content == payload[100:200]
    assert partial.headers.get("content-range") == f"bytes 100-199/{len(payload)}"


def test_http_transfer_cross_principal_grant_allows_worker_download(tmp_path: Path):
    store = TransferStore(tmp_path / "grant_transfers")
    app = FastAPI()
    configure_transfer_protocol(
        auth_resolver=lambda req: req.headers.get("X-Test-Principal", "user:alice"),
        store=store,
    )
    app.include_router(transfer_router)
    client = TestClient(app)

    payload = b"CROSS-PRINCIPAL-PAYLOAD" * 128
    digest = hashlib.sha256(payload).hexdigest()

    created = client.post(
        "/api/transfers",
        json={"filename": "update.img", "size_bytes": len(payload), "chunk_size": 4096},
        headers={"X-Test-Principal": "user:alice"},
    )
    tid = created.json()["transfer_id"]
    client.put(
        f"/api/transfers/{tid}/parts/0",
        content=payload,
        headers={"X-Test-Principal": "user:alice"},
    )
    client.post(
        f"/api/transfers/{tid}/complete",
        json={"sha256": digest},
        headers={"X-Test-Principal": "user:alice"},
    )

    # Worker is denied before grant.
    denied = client.get(
        f"/api/transfers/{tid}",
        headers={"X-Test-Principal": "worker:ats-worker-controller"},
    )
    assert denied.status_code == 404

    # Owner grants read access to worker, then worker downloads cleanly.
    granted = client.post(
        f"/api/transfers/{tid}/grants",
        json={"grantee_id": "worker:ats-worker-controller"},
        headers={"X-Test-Principal": "user:alice"},
    )
    assert granted.status_code == 200
    ok = client.get(
        f"/api/transfers/{tid}",
        headers={"X-Test-Principal": "worker:ats-worker-controller"},
    )
    assert ok.status_code == 200
    assert ok.content == payload


def test_native_ssh_stream_rejects_password_endpoint():
    endpoint = SshEndpoint(hostname="10.10.10.206", username="hcq", uses_password=True)
    assert not endpoint.can_use_native_ssh()
    with pytest.raises(NativeSshUnavailableError):
        list(stream_ssh_file_native(endpoint, "/remote/update.img", 0, 1024))
