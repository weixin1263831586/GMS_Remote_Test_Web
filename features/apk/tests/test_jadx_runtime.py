from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from features.apk import jadx_runtime


def _archive_bytes() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bin/jadx", "#!/bin/sh\nexit 0\n")
        archive.writestr("lib/jadx-1.5.6-all.jar", b"test-jadx-jar")
    return output.getvalue()


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _configure_test_release(monkeypatch, payload: bytes) -> None:
    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SIZE", len(payload))
    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SHA256", hashlib.sha256(payload).hexdigest())


def test_lazy_install_verifies_archive_and_extracted_files(tmp_path, monkeypatch):
    payload = _archive_bytes()
    _configure_test_release(monkeypatch, payload)
    calls = []

    def opener(url, timeout):
        calls.append((url, timeout))
        return _Response(payload)

    launcher = Path(jadx_runtime.ensure_jadx_installed(tmp_path, opener=opener))
    assert launcher.is_file()
    assert launcher.stat().st_mode & 0o111
    assert (launcher.parent.parent / "lib" / "jadx-1.5.6-all.jar").read_bytes() == b"test-jadx-jar"
    marker = json.loads((launcher.parent.parent / "install.json").read_text())
    assert marker["archive_sha256"] == hashlib.sha256(payload).hexdigest()
    assert len(calls) == 1


def test_valid_cached_install_does_not_download_again(tmp_path, monkeypatch):
    payload = _archive_bytes()
    _configure_test_release(monkeypatch, payload)
    launcher = jadx_runtime.ensure_jadx_installed(tmp_path, opener=lambda *_args, **_kwargs: _Response(payload))

    def unexpected_download(*_args, **_kwargs):
        raise AssertionError("cached JADX must not be downloaded again")

    assert jadx_runtime.ensure_jadx_installed(tmp_path, opener=unexpected_download) == launcher


def test_bad_archive_checksum_never_publishes_install(tmp_path, monkeypatch):
    payload = _archive_bytes()
    _configure_test_release(monkeypatch, payload)
    monkeypatch.setattr(jadx_runtime, "RELEASE_ARCHIVE_SHA256", "0" * 64)

    with pytest.raises(jadx_runtime.JadxInstallError, match="SHA256"):
        jadx_runtime.ensure_jadx_installed(tmp_path, opener=lambda *_args, **_kwargs: _Response(payload))

    assert not (tmp_path / "tools" / "jadx" / jadx_runtime.JADX_VERSION).exists()


def test_extraction_is_limited_to_required_runtime_files(tmp_path, monkeypatch):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bin/jadx", "#!/bin/sh\nexit 0\n")
        archive.writestr("lib/jadx-1.5.6-all.jar", b"test-jadx-jar")
        archive.writestr("../escaped.txt", b"must not be extracted")
    payload = output.getvalue()
    _configure_test_release(monkeypatch, payload)

    launcher = Path(jadx_runtime.ensure_jadx_installed(
        tmp_path, opener=lambda *_args, **_kwargs: _Response(payload)
    ))
    assert launcher.is_file()
    assert not (tmp_path / "escaped.txt").exists()
    assert sorted(p.relative_to(launcher.parent.parent).as_posix()
                  for p in launcher.parent.parent.rglob("*") if p.is_file()) == [
        "bin/jadx", "install.json", "lib/jadx-1.5.6-all.jar"
    ]


def test_service_auto_installs_only_the_managed_default(tmp_path, monkeypatch):
    from features.apk import service

    cache_root = tmp_path / "jadx-cache"
    monkeypatch.setattr(service, "env_get", lambda _name, _default="": str(cache_root))
    default_path = str(
        Path(service.__file__).resolve().parents[2] / "tools" / "jadx" / "bin" / "jadx"
    )
    calls = []

    def install(data_root):
        calls.append(data_root)
        return str(tmp_path / "cache" / "jadx" / "bin" / "jadx")

    monkeypatch.setattr(service, "ensure_jadx_installed", install)
    assert service._ensure_jadx_runtime_path(default_path).endswith("/cache/jadx/bin/jadx")
    assert calls == [str(cache_root)]

    assert service._ensure_jadx_runtime_path("/opt/custom-jadx/bin/jadx") == "/opt/custom-jadx/bin/jadx"
    assert calls == [str(cache_root)]
