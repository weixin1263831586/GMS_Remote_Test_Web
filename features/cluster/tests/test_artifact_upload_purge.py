"""Regression tests for orphan cluster artifact upload purging."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from unittest.mock import patch

from features.cluster import artifacts_api
from features.cluster.repository import ClusterRepository


def _insert_upload(repo: ClusterRepository, upload_id: str, updated_at: str) -> None:
    with repo.connect() as conn:
        conn.execute(
            """INSERT INTO cluster_artifact_uploads
               (id, job_id, attempt_id, worker_id, filename, artifact_type,
                size_bytes, sha256, chunk_size, chunk_count, status,
                created_at, updated_at, completed_at)
               VALUES (?, 'job-1', ?, 'worker-1', ?, 'log', 10, 'abc', 10, 1,
                       'uploading', ?, ?, '')""",
            (upload_id, f"att-{upload_id}", f"{upload_id}.bin", updated_at, updated_at),
        )


def test_purge_keeps_db_row_when_rmtree_fails_and_cleans_db_only_orphans(tmp_path) -> None:
    repo = ClusterRepository(tmp_path / "cluster.sqlite3")
    upload_root = tmp_path / "artifact-uploads"
    upload_root.mkdir(parents=True, exist_ok=True)

    # 1. Stale dir that fails to remove -> DB row must NOT be deleted.
    stuck_dir = upload_root / "up-stuck"
    stuck_dir.mkdir()
    old_ts = time.time() - 7200
    os.utime(stuck_dir, (old_ts, old_ts))
    _insert_upload(repo, "up-stuck", "2020-01-01T00:00:00+00:00")

    # 2. Stale dir that removes cleanly -> both dir and DB row removed.
    gone_dir = upload_root / "up-gone"
    gone_dir.mkdir()
    os.utime(gone_dir, (old_ts, old_ts))
    _insert_upload(repo, "up-gone", "2020-01-01T00:00:00+00:00")

    # 3. DB-only stale orphan (directory already missing) -> DB row removed.
    _insert_upload(repo, "up-db-only", "2020-01-01T00:00:00+00:00")

    real_rmtree = artifacts_api.shutil.rmtree

    def flaky_rmtree(path, *args, **kwargs):
        if str(path).endswith("up-stuck"):
            return None  # simulate failed removal leaving directory behind
        return real_rmtree(path, *args, **kwargs)

    fake_service = SimpleNamespace(repository=repo)
    with (
        patch.object(artifacts_api, "service", return_value=fake_service),
        patch.object(artifacts_api.shutil, "rmtree", side_effect=flaky_rmtree),
    ):
        stats = artifacts_api.purge_orphan_artifact_uploads(max_age_seconds=3600)

    assert stats["removed_dirs"] == 1
    assert stats["removed_rows"] == 2
    assert stuck_dir.exists()
    assert not gone_dir.exists()
    with repo.connect() as conn:
        remaining = {
            row["id"]
            for row in conn.execute("SELECT id FROM cluster_artifact_uploads").fetchall()
        }
    assert remaining == {"up-stuck"}
