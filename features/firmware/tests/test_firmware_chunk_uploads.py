"""Tests for unified `/api/transfers`-backed firmware staging and ATS publication."""

from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.firmware import browser_uploads, firmware_api
from foundation.transfer import TransferStore, configure_transfer_protocol


def _make_request(username: str = "alice", client_id: str = "client-1"):
    return SimpleNamespace(
        state=SimpleNamespace(
            current_user=SimpleNamespace(username=username, resource_owner_id=username) if username else None
        ),
        headers={},
        cookies={},
        query_params={},
        client=SimpleNamespace(host="127.0.0.1"),
    )


def test_retired_chunk_uploads_module_raises_import_error():
    with pytest.raises(ModuleNotFoundError):
        __import__("features.firmware.chunk_uploads")


def test_resolve_unified_firmware_transfer_enforces_owner_and_completion():
    from features.auth import access as auth_access

    with (
        TemporaryDirectory() as tmp,
        patch.object(
            auth_access,
            "get_authenticated_user",
            side_effect=lambda req: req.state.current_user,
        ),
    ):
        store = TransferStore(Path(tmp))
        configure_transfer_protocol(store=store)
        payload = b"rockchip-firmware-bytes"
        sha = hashlib.sha256(payload).hexdigest()

        session = store.create_or_resume(
            owner_id="owner:alice",
            filename="update.img",
            size_bytes=len(payload),
            chunk_size=16,
        )
        # Incomplete session must be rejected
        staged, err = firmware_api._resolve_unified_firmware_transfer(
            _make_request("alice"), session.transfer_id
        )
        assert staged is None
        assert err == "Firmware transfer is not complete"

        store.write_part(session.transfer_id, 0, payload, owner_id="owner:alice")
        store.complete(session.transfer_id, owner_id="owner:alice", expected_sha256=sha)

        # Other user cannot read alice's transfer
        other_staged, other_err = firmware_api._resolve_unified_firmware_transfer(
            _make_request("bob"), session.transfer_id
        )
        assert other_staged is None
        assert other_err == "Firmware transfer session not found"

        # Owner gets the immutable CAS blob path and metadata
        ok_staged, ok_err = firmware_api._resolve_unified_firmware_transfer(
            _make_request("alice"), session.transfer_id
        )
        assert ok_err is None
        assert ok_staged is not None
        assert ok_staged["name"] == "update.img"
        assert ok_staged["size"] == len(payload)
        assert ok_staged["sha256"] == sha
        assert Path(ok_staged["path"]).read_bytes() == payload


def test_publish_browser_firmware_links_from_cas_blob_without_img_suffix():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = TransferStore(root / "transfers")
        payload = b"12345678"
        sha = hashlib.sha256(payload).hexdigest()
        session = store.ingest_bytes_stream(
            iter([payload]),
            owner_id="owner:alice",
            filename="update.img",
            size_bytes=len(payload),
            expected_sha256=sha,
        )
        blob_path = store.resolve_blob_path(session.transfer_id)
        # CAS blob has no .img suffix; publish_browser_firmware must validate staged["name"]
        assert blob_path.suffix == ""
        staged = {
            "path": str(blob_path),
            "name": session.filename,
            "size": session.size_bytes,
            "sha256": session.sha256,
        }
        with patch.object(
            browser_uploads,
            "browser_firmware_upload_root",
            return_value=root / "browser-uploads",
        ):
            published = browser_uploads.publish_browser_firmware(staged, "alice", "firmware")

        dest = Path(published["artifact_path"])
        assert dest.is_file()
        assert dest.name == "update.img"
        assert published["sha256"] == sha
        assert dest.read_bytes() == payload
        # Zero-copy hardlink shares the same inode as the CAS blob
        assert dest.stat().st_ino == blob_path.stat().st_ino
