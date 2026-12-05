"""Interrupted knowledge uploads leave staged files that startup and periodic cleanup reclaim."""
import os
import time

from features.knowledge import api


def test_purge_removes_only_stale_files_staged_by_this_service(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ATTACHMENT_DIR", tmp_path)
    now = time.time()
    stale = now - api.STAGED_UPLOAD_COOLDOWN_SECONDS - 60
    removed = tmp_path / "_tmp" / "owner-a" / "0123456789ab_guide.pdf"
    fresh = tmp_path / "_tmp" / "owner-a" / "ba9876543210_manual.pdf"
    foreign = tmp_path / "_tmp" / "owner-a" / "notes.txt"
    nested = tmp_path / "_tmp" / "owner-a" / "fedcba987654_bundle"
    other = tmp_path / "_tmp" / "owner-b" / "0123456789ab_guide.pdf"
    for path in (removed, fresh, foreign, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"staged")
    nested.mkdir()
    (nested / "index.html").write_text("bundle", encoding="utf-8")
    for path in (removed, foreign, nested, other):
        os.utime(path, (stale, stale))

    purged = api.purge_staged_uploads(now=now)

    assert sorted(purged) == sorted([str(removed), str(other)])
    assert not removed.exists() and not other.exists()
    assert not other.parent.exists(), "an emptied account directory is removed"
    assert fresh.exists() and foreign.exists()
    assert (nested / "index.html").exists(), "directories are never touched"


def test_purge_tolerates_a_missing_staging_root(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "ATTACHMENT_DIR", tmp_path / "absent")

    assert api.purge_staged_uploads() == []
