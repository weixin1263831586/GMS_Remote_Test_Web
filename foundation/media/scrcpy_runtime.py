"""Pinned, lazy scrcpy runtime acquisition shared by Controller and Worker."""

from __future__ import annotations

import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from foundation.config.pinned_runtime import (
    PinnedArchiveError,
    download_pinned_archive,
    exclusive_file_lock,
    replace_directory_atomically,
)
from foundation.net.outbound import open_pinned_outbound_url
from foundation.storage.files import sha256_file


SCRCPY_VERSION = "3.3.4"
SCRCPY_ARCHIVE = f"scrcpy-linux-x86_64-v{SCRCPY_VERSION}.tar.gz"
SCRCPY_URL = f"https://github.com/Genymobile/scrcpy/releases/download/v{SCRCPY_VERSION}/{SCRCPY_ARCHIVE}"
SCRCPY_SHA256 = "0305d98c06178c67e12427bbf340c436d0d58c9e2a39bf9ffbbf8f54d7ef95a5"
SCRCPY_DIR = f"scrcpy-linux-x86_64-v{SCRCPY_VERSION}"
SCRCPY_MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


def _open_release_archive(url: str, *, timeout: float = 90):
    """Stream the pinned release archive via validated, IP-pinned outbound hops."""
    return open_pinned_outbound_url(
        url,
        timeout=timeout,
        user_agent="GMS-Remote-Test-Worker/1.0",
        max_redirects=5,
    )


def ensure_scrcpy_archive(cache_dir: Path) -> Path:
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / SCRCPY_ARCHIVE
    with exclusive_file_lock(cache_dir / (SCRCPY_ARCHIVE + ".lock")):
        if archive.is_file():
            if sha256_file(archive) == SCRCPY_SHA256:
                return archive
            archive.unlink()
        try:
            download_pinned_archive(
                SCRCPY_URL,
                archive,
                expected_sha256=SCRCPY_SHA256,
                max_bytes=SCRCPY_MAX_ARCHIVE_BYTES,
                timeout=90,
                opener=_open_release_archive,
                user_agent="GMS-Remote-Test-Worker/1.0",
            )
        except PinnedArchiveError as exc:
            if exc.code == "size_exceeded":
                raise RuntimeError("scrcpy archive exceeded maximum permitted size") from exc
            if exc.code == "checksum_mismatch":
                raise RuntimeError("scrcpy archive SHA-256 verification failed") from exc
            raise RuntimeError(str(exc)) from exc
        return archive


def _extract_members(archive_path: Path, destination: Path, *, wanted: str) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    extracted = None
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not name.parts:
                raise RuntimeError("unsafe path in pinned scrcpy archive")
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise RuntimeError("unsupported entry in pinned scrcpy archive")
            if wanted.endswith("/"):
                if not member.name.startswith(wanted):
                    continue
            elif member.name != wanted:
                continue
            target = destination.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            source = archive.extractfile(member)
            if source is None:
                raise RuntimeError("scrcpy archive member cannot be read")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)
            if member.name == wanted:
                extracted = target
    return extracted or destination.joinpath(*PurePosixPath(wanted).parts)


def ensure_scrcpy_binary(tools_dir: Path, cache_dir: Path | None = None) -> Path:
    tools_dir = Path(tools_dir)
    tools_dir.mkdir(parents=True, exist_ok=True)
    target_dir = tools_dir / SCRCPY_DIR
    executable = target_dir / "scrcpy"
    if executable.is_file() and os.access(executable, os.X_OK):
        return executable
    archive = ensure_scrcpy_archive(cache_dir or (Path.home() / ".cache" / "gms-worker" / "tools"))
    with exclusive_file_lock(tools_dir / ".scrcpy-install.lock"):
        if executable.is_file() and os.access(executable, os.X_OK):
            return executable
        with tempfile.TemporaryDirectory(prefix=".scrcpy-extract-", dir=tools_dir) as temporary:
            staging = Path(temporary)
            _extract_members(archive, staging, wanted=f"{SCRCPY_DIR}/")
            staged_dir = staging / SCRCPY_DIR
            staged_binary = staged_dir / "scrcpy"
            if not staged_binary.is_file() or not os.access(staged_binary, os.X_OK):
                raise RuntimeError("scrcpy archive does not contain an executable")
            replace_directory_atomically(staged_dir, target_dir)
    return executable


def ensure_scrcpy_server_jar(cache_dir: Path) -> Path:
    cache_dir = Path(cache_dir)
    jar = cache_dir / "scrcpy-server"
    if jar.is_file() and jar.stat().st_size > 0:
        return jar
    with exclusive_file_lock(cache_dir / ".scrcpy-server.lock"):
        if jar.is_file() and jar.stat().st_size > 0:
            return jar
        archive = ensure_scrcpy_archive(cache_dir)
        with tempfile.TemporaryDirectory(prefix=".scrcpy-server-", dir=cache_dir) as temporary:
            staged = _extract_members(archive, Path(temporary), wanted=f"{SCRCPY_DIR}/scrcpy-server")
            if not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("scrcpy archive does not contain scrcpy-server")
            os.replace(staged, jar)
    return jar
