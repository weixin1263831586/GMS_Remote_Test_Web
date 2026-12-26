"""Unit tests for the shared foundation.config.pinned_runtime download/swap helper."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest

from foundation.config.pinned_runtime import (
    PinnedArchiveError,
    download_pinned_archive,
    replace_directory_atomically,
)


class _Stream(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def test_download_pinned_archive_verifies_size_and_sha256(tmp_path: Path):
    payload = b"pinned-archive-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "tool.tar.gz"

    written = download_pinned_archive(
        "https://example.test/tool.tar.gz",
        dest,
        expected_sha256=digest,
        max_bytes=len(payload),
        exact_bytes=len(payload),
        opener=lambda _url, timeout=90: _Stream(payload),
    )
    assert written == len(payload)
    assert dest.read_bytes() == payload


def test_download_pinned_archive_rejects_bad_checksum_and_size(tmp_path: Path):
    payload = b"1234567890"
    dest = tmp_path / "tool.tar.gz"

    with pytest.raises(PinnedArchiveError) as exc_size:
        download_pinned_archive(
            "https://example.test/tool.tar.gz",
            dest,
            expected_sha256="0" * 64,
            max_bytes=4,
            opener=lambda _url, timeout=90: _Stream(payload),
        )
    assert exc_size.value.code == "size_exceeded"
    assert not dest.exists()

    with pytest.raises(PinnedArchiveError) as exc_sha:
        download_pinned_archive(
            "https://example.test/tool.tar.gz",
            dest,
            expected_sha256="0" * 64,
            max_bytes=len(payload),
            opener=lambda _url, timeout=90: _Stream(payload),
        )
    assert exc_sha.value.code == "checksum_mismatch"
    assert not dest.exists()


def test_replace_directory_atomically_swaps_and_cleans_backup(tmp_path: Path):
    target = tmp_path / "runtime"
    target.mkdir()
    (target / "version").write_text("old", encoding="utf-8")
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "version").write_text("new", encoding="utf-8")
    backup = tmp_path / ".runtime.previous"

    replace_directory_atomically(staged, target, backup=backup)
    assert (target / "version").read_text(encoding="utf-8") == "new"
    assert not backup.exists()
    assert not staged.exists()
