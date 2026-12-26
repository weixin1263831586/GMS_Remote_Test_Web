"""Lazy, checksum-pinned installation of the JADX CLI runtime."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path

from foundation.config.pinned_runtime import (
    PinnedArchiveError,
    download_pinned_archive,
    exclusive_file_lock,
    replace_directory_atomically,
)
from foundation.net.outbound import open_pinned_outbound_url


JADX_VERSION = "1.5.6"
RELEASE_ARCHIVE_URL = "https://github.com/skylot/jadx/releases/download/v1.5.6/jadx-1.5.6.zip"
RELEASE_ARCHIVE_SIZE = 72646741
RELEASE_ARCHIVE_SHA256 = "545ea2be9c242511bc145755cf4bda2485ade42966e096f8b4d3da2a230e8974"
RUNTIME_ARTIFACTS = (
    "bin/jadx",
    f"lib/jadx-{JADX_VERSION}-all.jar",
)
_DOWNLOAD_TIMEOUT_SECONDS = 90
_CHUNK_SIZE = 1024 * 1024
_MAX_LAUNCHER_SIZE = 2 * 1024 * 1024
_MAX_JAR_SIZE = 128 * 1024 * 1024


class JadxInstallError(RuntimeError):
    """The pinned JADX release could not be safely downloaded or installed."""


def _install_root(cache_root: str | os.PathLike[str]) -> Path:
    return Path(cache_root).expanduser().resolve() / "tools" / "jadx"


def _is_complete_install(target: Path) -> bool:
    marker = target / "install.json"
    launcher = target / "bin" / "jadx"
    jar = target / "lib" / f"jadx-{JADX_VERSION}-all.jar"
    try:
        metadata = json.loads(marker.read_text(encoding="utf-8"))
        return (
            metadata.get("version") == JADX_VERSION
            and metadata.get("archive_sha256") == RELEASE_ARCHIVE_SHA256
            and metadata.get("runtime_artifacts") == list(RUNTIME_ARTIFACTS)
            and launcher.is_file()
            and os.access(launcher, os.X_OK)
            and jar.is_file()
            and jar.stat().st_size > 0
        )
    except (OSError, ValueError, TypeError):
        return False


def _download_archive(destination: Path, opener: Callable = open_pinned_outbound_url) -> None:
    try:
        download_pinned_archive(
            RELEASE_ARCHIVE_URL,
            destination,
            expected_sha256=RELEASE_ARCHIVE_SHA256,
            max_bytes=RELEASE_ARCHIVE_SIZE,
            exact_bytes=RELEASE_ARCHIVE_SIZE,
            timeout=_DOWNLOAD_TIMEOUT_SECONDS,
            opener=opener,
            chunk_size=_CHUNK_SIZE,
        )
    except PinnedArchiveError as exc:
        if exc.code == "size_exceeded":
            raise JadxInstallError("下载文件超过锁定的发行包大小") from exc
        if exc.code == "size_mismatch":
            raise JadxInstallError(f"发行包大小不匹配：期望 {exc.expected}，实际 {exc.actual}") from exc
        if exc.code == "checksum_mismatch":
            raise JadxInstallError(f"发行包 SHA256 校验失败：期望 {exc.expected}，实际 {exc.actual}") from exc
        raise JadxInstallError(f"下载官方发行包失败：{exc}") from exc


def _extract_verified_archive(archive: Path, payload: Path) -> None:
    expected = RUNTIME_ARTIFACTS
    payload.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in expected:
                try:
                    info = bundle.getinfo(member)
                except KeyError as exc:
                    raise JadxInstallError(f"发行包缺少必要文件：{member}") from exc
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or info.is_dir():
                    raise JadxInstallError(f"发行包包含不安全的文件项：{member}")
                destination = payload / member
                destination.parent.mkdir(parents=True, exist_ok=True)
                max_size = _MAX_LAUNCHER_SIZE if member == "bin/jadx" else _MAX_JAR_SIZE
                if info.file_size <= 0 or info.file_size > max_size:
                    raise JadxInstallError(f"发行包中的文件大小异常：{member} ({info.file_size} bytes)")
                with bundle.open(info) as source, destination.open("wb") as output:
                    shutil.copyfileobj(source, output, length=_CHUNK_SIZE)
                if member == "bin/jadx":
                    destination.chmod(0o755)
    except JadxInstallError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise JadxInstallError(f"无法安全解包 JADX 发行包：{exc}") from exc

    metadata = {
        "version": JADX_VERSION,
        "archive_url": RELEASE_ARCHIVE_URL,
        "archive_sha256": RELEASE_ARCHIVE_SHA256,
        "runtime_artifacts": list(RUNTIME_ARTIFACTS),
    }
    (payload / "install.json").write_text(
        json.dumps(metadata, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def ensure_jadx_installed(
    cache_root: str | os.PathLike[str],
    *,
    opener: Callable = open_pinned_outbound_url,
) -> str:
    """Install the pinned CLI on first use; concurrent processes share one download."""
    root = _install_root(cache_root)
    target = root / JADX_VERSION
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".install.lock"

    try:
        with exclusive_file_lock(lock_path):
            backup = root / f".{JADX_VERSION}.previous"
            if backup.exists():
                if not target.exists():
                    os.replace(backup, target)
                elif _is_complete_install(target):
                    shutil.rmtree(backup, ignore_errors=True)
                elif _is_complete_install(backup):
                    shutil.rmtree(target, ignore_errors=True)
                    os.replace(backup, target)
                else:
                    shutil.rmtree(backup, ignore_errors=True)
            if _is_complete_install(target):
                return str(target / "bin" / "jadx")

            with tempfile.TemporaryDirectory(prefix=".jadx-download-", dir=root) as temp:
                temp_root = Path(temp)
                archive = temp_root / "jadx-release.zip"
                payload = temp_root / "payload"
                _download_archive(archive, opener=opener)
                _extract_verified_archive(archive, payload)
                replace_directory_atomically(payload, target, backup=backup)
            return str(target / "bin" / "jadx")
    except JadxInstallError:
        raise
    except Exception as exc:
        raise JadxInstallError(f"JADX {JADX_VERSION} 安装失败：{exc}") from exc
