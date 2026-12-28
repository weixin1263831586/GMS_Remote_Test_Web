from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import threading
import unittest
from collections import deque
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

import paramiko
import pytest
from paramiko.message import Message
from paramiko.sftp import CMD_CLOSE, CMD_DATA, CMD_READ

from features.firmware import runtime, shares_api
from features.firmware.shares_api import (
    _RemoteForbiddenError,
    _RemoteTimeoutError,
    _stat_remote,
)


api = shares_api


def test_share_list_requires_elevated_admin_when_auth_required(
    tmp_path: Path, monkeypatch
):
    """GET /api/firmware-shares 与同文件其他路由一致：认证部署下需提权管理员。

    列表暴露内网 host/user/path；普通登录用户读取必须被 403 拒绝，
    开发模式（未启用认证）不受影响。
    """
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from features.auth import CurrentUser

    store = tmp_path / "shares.json"
    monkeypatch.setattr(shares_api, "_store_path", lambda: store)
    monkeypatch.setattr(
        runtime, "firmware_share_store", str(store)
    )

    app = FastAPI()
    app.include_router(shares_api.router)
    client = TestClient(app)

    # 开发模式：未启用认证 → 列表可读。
    monkeypatch.setattr(
        "features.auth.access.authentication_required", lambda: False
    )
    response = client.get("/api/firmware-shares")
    assert response.status_code == 200
    assert response.json()["data"]["records"] == []

    # 认证部署：无登录凭据 → 401；已登录普通用户无提权 → 403。
    monkeypatch.setattr(
        "features.auth.access.authentication_required", lambda: True
    )
    assert client.get("/api/firmware-shares").status_code == 401
    monkeypatch.setattr(
        "features.auth.access.get_authenticated_user",
        lambda _request: CurrentUser(id="u1", username="ordinary", role="user"),
    )
    monkeypatch.setattr(
        "features.auth.access.require_elevated_admin",
        lambda _request: (_ for _ in ()).throw(HTTPException(status_code=403)),
    )
    response = client.get("/api/firmware-shares")
    assert response.status_code == 403

    # 认证部署：提权管理员 → 列表可读。
    monkeypatch.setattr(
        "features.auth.access.require_elevated_admin",
        lambda _request: CurrentUser(id="a1", username="admin", role="admin"),
    )
    response = client.get("/api/firmware-shares")
    assert response.status_code == 200


def test_share_records_use_private_atomic_storage(tmp_path, monkeypatch):
    store = tmp_path / "shares.json"
    monkeypatch.setattr(shares_api, "_store_path", lambda: store)
    original = [{"id": "first", "path": "/home/test/update.img"}]
    shares_api._save_records(original)
    assert shares_api._load_records() == original
    assert store.stat().st_mode & 0o777 == 0o600

    def fail_replace(*_args):
        raise OSError("publication failed")

    with monkeypatch.context() as mp:
        mp.setattr("foundation.config.private.os.replace", fail_replace)
        with pytest.raises(OSError, match="publication failed"):
            shares_api._save_records([{"id": "second"}])
    assert shares_api._load_records() == original
    assert list(tmp_path.iterdir()) == [store]


@pytest.fixture
def share_source(tmp_path, monkeypatch):
    monkeypatch.setattr("foundation.config.settings", SimpleNamespace(data_root=tmp_path))
    monkeypatch.setattr(api, "runtime", SimpleNamespace(config_manager=SimpleNamespace(load_config=lambda: {})))
    monkeypatch.setattr(api, "firmware_share_record_snapshot", lambda share_id: {
        "host": "source", "user": "user", "path": "/firmware/update.img", "expired": False,
    })
    monkeypatch.setattr(api, "_find_record", lambda share_id: ([], {"id": share_id}))
    monkeypatch.setattr(api, "_stat_remote", lambda *args, **kwargs: {"size": 4, "filename": "update.img"})
    source = Mock(side_effect=lambda *args, **kwargs: iter([b"firm"]))
    monkeypatch.setattr(api, "_remote_file_iterator", source)
    return source


def test_same_named_images_do_not_overwrite_other_runs(tmp_path, share_source):
    first = api.resolve_firmware_share_record("share-1", run_id="ats_one")
    second = api.resolve_firmware_share_record("share-1", run_id="ats_two")
    assert first["ok"] and second["ok"]
    assert first["firmware_path"] != second["firmware_path"]
    assert first["sha256"] == hashlib.sha256(b"firm").hexdigest()
    assert sorted(path.read_bytes() for path in tmp_path.rglob("*.img")) == [b"firm", b"firm"]
    assert list(tmp_path.rglob("*.part")) == []


def test_interrupted_download_preserves_previous_image_and_removes_partial(tmp_path, share_source):
    first = api.resolve_firmware_share_record("share-1", run_id="ats_one")

    def interrupted(*args, **kwargs):
        yield b"fi"
        raise OSError("source disconnected")

    share_source.side_effect = interrupted
    with pytest.raises(OSError, match="source disconnected"):
        api.resolve_firmware_share_record("share-1", run_id="ats_one")
    assert first["ok"]
    assert next(tmp_path.rglob("*.img")).read_bytes() == b"firm"
    assert list(tmp_path.rglob("*.part")) == []


def test_transient_timeout_is_retryable_without_publishing_partial_image(tmp_path, share_source):
    def interrupted(*args, **kwargs):
        yield b"fi"
        raise TimeoutError("source timed out")

    share_source.side_effect = interrupted
    result = api.resolve_firmware_share_record("share-1", run_id="ats_one")
    assert not result["ok"]
    assert result["retry"] is True
    assert list(tmp_path.rglob("*.img")) == []
    assert list(tmp_path.rglob("*.part")) == []


@pytest.mark.parametrize("payload", [b"fi", b"extra"])
def test_invalid_download_length_never_publishes_an_image(tmp_path, share_source, payload):
    share_source.side_effect = lambda *args, **kwargs: iter([payload])
    result = api.resolve_firmware_share_record("share-1", run_id="ats_one", max_bytes=4)
    assert result["ok"] is False
    assert list(tmp_path.rglob("*.img")) == []
    assert list(tmp_path.rglob("*.part")) == []


def test_oversized_share_is_rejected_before_download(share_source):
    result = api.resolve_firmware_share_record("share-1", run_id="ats_one", max_bytes=3)
    assert result["ok"] is False
    share_source.assert_not_called()


def test_stage_identifier_cannot_escape_the_artifact_root(share_source):
    result = api.resolve_firmware_share_record("share-1", run_id="../outside")
    assert result["ok"] is False
    share_source.assert_not_called()


def test_progress_reports_written_bytes_and_completes_without_source_secrets(share_source):
    share_source.side_effect = lambda *args, **kwargs: iter([b"fi", b"rm"])
    progress = []
    result = api.resolve_firmware_share_record("share-1", run_id="ats_one", on_progress=progress.append)
    assert result["ok"]
    assert [item["downloaded_bytes"] for item in progress] == [0, 2, 4]
    assert all(item["total_bytes"] == 4 and item["bytes_per_second"] >= 0 for item in progress)
    assert all(set(item) == {"downloaded_bytes", "total_bytes", "elapsed_seconds", "bytes_per_second"}
               for item in progress)


def test_progress_cancellation_removes_partial_file(tmp_path, share_source):
    def cancel(progress):
        if progress["downloaded_bytes"]:
            raise RuntimeError("run cancelled")

    with pytest.raises(RuntimeError, match="run cancelled"):
        api.resolve_firmware_share_record("share-1", run_id="ats_one", on_progress=cancel)
    assert list(tmp_path.rglob("*.img")) == []
    assert list(tmp_path.rglob("*.part")) == []


class QueuedSftp:
    def __init__(self, payload, start, length):
        self.payload = payload
        self.remaining = length
        self.end = start + length
        self.pending = deque()
        self.condition = threading.Condition()
        self.request_count = 0
        self.peak_pending = 0
        self.batch_remaining = 0
        self.timeout = None
        self.sock = SimpleNamespace(settimeout=self.settimeout)

    def settimeout(self, timeout):
        self.timeout = timeout

    def normalize(self, path):
        return "/firmware" if path == "." else path

    def open(self, path, mode):
        assert path == "/firmware/update.img"
        return paramiko.SFTPFile(self, b"image", mode)

    def _log(self, *args):
        pass

    def _request(self, command, *args):
        assert command == CMD_CLOSE, "sequential network reads must use the pipeline"
        return None, None

    def _async_request(self, file, command, handle, offset, length):
        assert command == CMD_READ
        assert offset + length <= self.end
        with self.condition:
            self.request_count += 1
            self.pending.append((file, self.request_count, offset, length))
            self.peak_pending = max(self.peak_pending, len(self.pending))
            self.condition.notify_all()
            return self.request_count

    def _read_response(self):
        with self.condition:
            if not self.batch_remaining:
                # A slow peer can hold responses until this window is issued.
                self.batch_remaining = math.ceil(min(self.remaining, 1024**2) / 32768)
                assert self.condition.wait_for(lambda: len(self.pending) == self.batch_remaining, timeout=2)
            file, number, offset, length = self.pending.popleft()
            self.batch_remaining -= 1
            self.remaining -= length
        response = Message()
        response.add_string(self.payload[offset:offset + length])
        file._async_response(CMD_DATA, Message(response.asbytes()), number)


@pytest.mark.parametrize("start,length", [(0, 3 * 1024**2 + 17), (17, 1024**2 + 51), (111, 13)])
def test_pipeline_is_bounded_and_preserves_exact_full_or_range_content(monkeypatch, start, length):
    payload = bytes(range(256)) * (math.ceil((start + length) / 256) + 1)
    sftp = QueuedSftp(payload, start, length)

    @contextmanager
    def client(*args, **kwargs):
        yield sftp, {}

    monkeypatch.setattr(api, "_sftp_client", client)
    chunks = list(api._remote_file_iterator("source", "user", "/firmware/update.img", {}, start, length))
    assert b"".join(chunks) == payload[start:start + length]
    assert max(map(len, chunks)) <= 1024**2
    assert 1 <= sftp.peak_pending <= 32
    if length >= 1024**2:
        assert sftp.peak_pending > 1
    assert sftp.timeout == 30


def test_closing_a_download_early_closes_the_remote_handle(monkeypatch):
    sftp = QueuedSftp(b"f" * 2 * 1024**2, 0, 2 * 1024**2)
    remote = sftp.open("/firmware/update.img", "rb")
    monkeypatch.setattr(sftp, "open", lambda *args: remote)

    @contextmanager
    def client(*args, **kwargs):
        yield sftp, {}

    monkeypatch.setattr(api, "_sftp_client", client)
    stream = api._remote_file_iterator("source", "user", "/firmware/update.img", {}, 0, 2 * 1024**2)
    assert len(next(stream)) == 1024**2
    stream.close()
    assert remote.closed
    assert not sftp.pending


def test_stat_timeout_does_not_echo_the_exception():
    with patch(
        "features.firmware.shares_api._sftp_client",
        side_effect=TimeoutError("secret-banner"),
    ), pytest.raises(_RemoteTimeoutError) as raised:
        _stat_remote("192.0.2.10", "gms", "/home/gms/update.img", {})

    assert "secret-banner" not in str(raised.value)
    assert "超时" in str(raised.value)


def test_stat_permission_error_is_not_a_connection_failure():
    with patch(
        "features.firmware.shares_api._sftp_client",
        side_effect=PermissionError("secret path"),
    ), pytest.raises(_RemoteForbiddenError) as raised:
        _stat_remote("192.0.2.10", "gms", "/home/gms/update.img", {})

    assert "secret" not in str(raised.value)
    assert "权限" in str(raised.value)


class FirmwareShareHomeTests(unittest.TestCase):
    def test_rejects_path_outside_allowed_prefixes(self):
        config = {"firmware_shares": {"allowed_prefixes": ["/home/hcq/"]}}

        with self.assertRaises(ValueError):
            shares_api._validate_remote_path("/etc/passwd", config)

    def test_parses_suffix_range(self):
        self.assertEqual(
            shares_api._parse_range("bytes=-100", 1000),
            (900, 999, 100),
        )

    def test_credentials_use_password_fallback_for_exact_host(self):
        creds = shares_api._host_credentials(
            "10.10.10.206",
            "hcq",
            {"ubuntu_host": "10.10.10.206", "ubuntu_pswd": "rockchip"},
        )

        self.assertEqual(creds["username"], "hcq")
        self.assertEqual(creds["password"], "rockchip")

    def test_does_not_send_ubuntu_password_to_other_host(self):
        creds = shares_api._host_credentials(
            "attacker.invalid",
            "hcq",
            {"ubuntu_host": "10.10.10.206", "ubuntu_pswd": "rockchip"},
        )

        self.assertIsNone(creds["password"])

    def test_credentials_use_exact_host_scoped_password(self):
        manager = SimpleNamespace(
            find_device_host_password=lambda device_host, _config: (
                "saved-secret"
                if device_host == "hcq@172.16.14.66"
                else None
            ),
        )
        runtime.configure_runtime(config_manager=manager)

        creds = shares_api._host_credentials(
            "172.16.14.66",
            "hcq",
            {"ubuntu_host": "172.16.14.233", "ubuntu_pswd": "legacy"},
        )

        self.assertEqual(creds["username"], "hcq")
        self.assertEqual(creds["password"], "saved-secret")

    def test_firmware_specific_password_precedes_host_scoped_password(self):
        manager = SimpleNamespace(
            find_device_host_password=lambda _device_host, _config: "saved-secret",
        )
        runtime.configure_runtime(config_manager=manager)

        creds = shares_api._host_credentials(
            "172.16.14.66",
            "hcq",
            {
                "firmware_shares": {
                    "hosts": {
                        "172.16.14.66": {"password": "firmware-secret"},
                    },
                },
            },
        )

        self.assertEqual(creds["password"], "firmware-secret")

    def test_host_password_can_come_from_configured_environment(self):
        manager = SimpleNamespace(
            find_device_host_password=lambda _device_host, _config: None,
        )
        runtime.configure_runtime(config_manager=manager)
        config = {
            "firmware_shares": {
                "hosts": {
                    "10.10.10.206": {
                        "password_env": "RK_BUILD_206_PASSWORD",
                    },
                },
            },
        }

        with patch.dict(
            os.environ,
            {"RK_BUILD_206_PASSWORD": "build-secret"},
        ):
            creds = shares_api._host_credentials(
                "10.10.10.206",
                "hcq",
                config,
            )

        self.assertEqual(creds["password"], "build-secret")

    def test_empty_path_uses_sftp_home_and_allows_its_children(self):
        listed_paths = []

        class FakeSftp:
            def normalize(self, path):
                # 真实 SFTP 服务端对 "." 返回 HOME，对其余入参返回
                # realpath 归一化结果（这里用原样返回模拟）。
                if path == ".":
                    self_test.assertEqual(path, ".")
                    return "/C:/Users/hcq"
                return str(PurePosixPath(path))

            def listdir_attr(self, path):
                listed_paths.append(path)
                return [
                    SimpleNamespace(
                        filename="firmware",
                        st_mode=0o040755,
                        st_size=0,
                        st_mtime=100,
                    ),
                ]

        self_test = self

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ):
            home = shares_api._list_remote_dir(
                "172.16.14.66", "hcq", "", {},
            )
            child = shares_api._list_remote_dir(
                "172.16.14.66", "hcq", "/C:/Users/hcq/firmware", {},
            )

        self.assertEqual(home["path"], "/C:/Users/hcq")
        self.assertEqual(home["files"][0]["name"], "firmware")
        self.assertEqual(
            listed_paths,
            ["/C:/Users/hcq", "/C:/Users/hcq/firmware"],
        )
        self.assertEqual(child["path"], "/C:/Users/hcq/firmware")

    def test_sftp_home_does_not_authorize_paths_outside_home(self):
        class FakeSftp:
            def normalize(self, path):
                if path == ".":
                    return "/C:/Users/hcq"
                return str(PurePosixPath(path))

            def listdir_attr(self, _path):
                raise AssertionError("outside path must be rejected before listing")

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ), self.assertRaisesRegex(ValueError, "不在允许范围内"):
            shares_api._list_remote_dir(
                "172.16.14.66", "hcq", "/C:/Windows", {},
            )

    def test_symlink_escaping_allowed_root_is_rejected_on_stat(self):
        # 共享目录里放置指向 allowed root 之外的 symlink：词法校验看到的是
        # 合法路径，但服务端 realpath 会暴露真实目标，必须拒绝。
        class FakeSftp:
            def normalize(self, path):
                if path == ".":
                    return "/home/hcq"
                return {
                    "/home/hcq/payload.bin": "/etc/shadow",
                }.get(str(PurePosixPath(path)), str(PurePosixPath(path)))

            def lstat(self, _path):
                return SimpleNamespace(st_mode=0o120777)

            def stat(self, _path):
                raise AssertionError("symlink escape must be rejected before stat")

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ), self.assertRaisesRegex(ValueError, "不在允许范围内"):
            shares_api._stat_remote(
                "172.16.14.66", "hcq", "/home/hcq/payload.bin", {},
            )

    def test_symlink_leaf_inside_allowed_root_is_rejected(self):
        class FakeSftp:
            def normalize(self, path):
                if path == ".":
                    return "/home/hcq"
                return str(PurePosixPath(path))

            def lstat(self, _path):
                return SimpleNamespace(st_mode=0o120777)

            def stat(self, _path):
                raise AssertionError("symlink leaf must be rejected before stat")

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ), self.assertRaisesRegex(ValueError, "符号链接"):
            shares_api._stat_remote(
                "172.16.14.66", "hcq", "/home/hcq/link.bin", {},
            )

    def test_stat_persists_canonical_resolved_path(self):
        class FakeSftp:
            def normalize(self, path):
                if path == ".":
                    return "/home/hcq"
                return {
                    "/home/hcq/./firmware.bin": "/home/hcq/firmware.bin",
                }.get(str(PurePosixPath(path)), str(PurePosixPath(path)))

            def lstat(self, _path):
                return SimpleNamespace(st_mode=0o100644)

            def stat(self, _path):
                return SimpleNamespace(st_size=4096, st_mtime=123)

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ):
            info = shares_api._stat_remote(
                "172.16.14.66", "hcq", "/home/hcq/./firmware.bin", {},
            )

        self.assertEqual(info["path"], "/home/hcq/firmware.bin")

    def test_download_iterator_revalidates_within_its_own_session(self):
        opened_paths = []

        class FakeFile:
            def seek(self, _offset):
                pass

            def read(self, _size):
                return b""

        class FakeSftp:
            def normalize(self, path):
                if path == ".":
                    return "/home/hcq"
                return {
                    "/home/hcq/payload.bin": "/etc/shadow",
                }.get(str(PurePosixPath(path)), str(PurePosixPath(path)))

            def open(self, path, _mode):
                opened_paths.append(path)
                return FakeFile()

        @contextmanager
        def fake_client(*_args, **_kwargs):
            yield FakeSftp(), {"username": "hcq"}

        with patch(
            "features.firmware.shares_api._sftp_client",
            side_effect=fake_client,
        ), self.assertRaisesRegex(ValueError, "不在允许范围内"):
            list(shares_api._remote_file_iterator(
                "172.16.14.66", "hcq", "/home/hcq/payload.bin", {}, 0, 10,
            ))

        self.assertEqual(opened_paths, [])

    def test_browse_without_configured_path_forwards_empty_path(self):
        captured = {}

        class FakeRequest:
            async def json(self):
                return {"host": "172.16.14.66", "user": "hcq"}

        manager = SimpleNamespace(
            load_config=lambda: {
                "local_server": "hcq@172.16.14.66",
                "ubuntu_user": "hcq",
            },
        )
        runtime.configure_runtime(config_manager=manager)

        def fake_list(host, user, path, _config, password=None):
            captured.update(
                host=host,
                user=user,
                path=path,
                password=password,
            )
            return {
                "host": host,
                "user": user,
                "path": "/C:/Users/hcq",
                "files": [],
            }

        with patch(
            "features.firmware.shares_api._list_remote_dir",
            side_effect=fake_list,
        ):
            response = asyncio.run(
                shares_api.browse_firmware_share_remote(FakeRequest())
            )

        self.assertEqual(captured["path"], "")
        payload = json.loads(response.body)
        self.assertEqual(payload["data"]["path"], "/C:/Users/hcq")

    def test_browse_defaults_never_use_client_return_host_or_username(self):
        base = {
            "local_server": "windows-user@192.0.2.66",
            "ubuntu_host": "192.0.2.233", "ubuntu_user": "worker-user",
        }
        cases = [
            ({}, {}, ("192.0.2.233", "worker-user", "")),
            ({"firmware_shares": {"default_host": "build-user@192.0.2.206", "default_path": "/home/build"}},
             {}, ("192.0.2.206", "build-user", "/home/build")),
            ({"firmware_shares": {
                "default_remote": "remote-user@192.0.2.207:/home/remote",
                "default_host": "other-user@192.0.2.208", "default_user": "other-user", "default_path": "/home/other",
            }}, {}, ("192.0.2.207", "remote-user", "/home/remote")),
            ({"firmware_shares": {
                "default_remote": "192.0.2.207:/home/remote", "default_host": "other-user@192.0.2.208",
            }}, {}, ("192.0.2.207", "worker-user", "/home/remote")),
            ({}, {"host": "192.0.2.209", "user": "chosen-user", "path": "/home/chosen"},
             ("192.0.2.209", "chosen-user", "/home/chosen")),
            ({}, {"remote": "chosen-user@192.0.2.209:/home/chosen"},
             ("192.0.2.209", "chosen-user", "/home/chosen")),
        ]
        for overrides, body, expected in cases:
            with self.subTest(expected=expected):
                config = {**base, **overrides}

                class FakeRequest:
                    async def json(self, response_body=body):
                        return response_body

                with patch.object(runtime, "config_manager", SimpleNamespace(load_config=lambda config=config: config)), patch(
                    "features.firmware.shares_api._list_remote_dir", return_value={"files": []},
                ) as listing:
                    response = asyncio.run(shares_api.browse_firmware_share_remote(FakeRequest()))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(listing.call_args.args[:3], expected)

    def test_client_return_address_alone_does_not_authorize_a_default_host(self):
        class FakeRequest:
            async def json(self):
                return {}

        with patch.object(runtime, "config_manager", SimpleNamespace(load_config=lambda: {
            "local_server": "windows-user@192.0.2.66", "ubuntu_user": "worker-user",
        })), patch("features.firmware.shares_api._list_remote_dir") as listing:
            response = asyncio.run(shares_api.browse_firmware_share_remote(FakeRequest()))
        self.assertEqual(response.status_code, 400)
        listing.assert_not_called()

    def test_default_credentials_do_not_reuse_the_browser_clients_username(self):
        with patch.object(runtime, "config_manager", SimpleNamespace()):
            creds = shares_api._host_credentials("192.0.2.233", None, {
                "local_server": "windows-user@192.0.2.66", "ubuntu_user": "worker-user",
            })
        self.assertEqual(creds["username"], "worker-user")


if __name__ == "__main__":
    unittest.main()
