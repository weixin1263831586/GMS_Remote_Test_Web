"""A job artifact download serves the exact bytes its recorded checksum describes.

The Worker digests an artifact while uploading it, so the stored checksum is the
only thing that can bind a Range/If-Range resume to the delivered bytes. These
tests drive the real route: authorization and containment first, then the shared
evidence delivery copy, then the response that releases that copy.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.cluster import api as cluster_api
from features.cluster.repository import ClusterRepository
from features.cluster.service import ClusterService
from foundation.observability import evidence_delivery
from foundation.storage import files as evidence_files


OWNER_ID = "alice-id"
PAYLOAD = "构建产物\n".encode() + bytes(range(0x80, 0x88)) + b"\xff\xfe\x00end"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


@contextlib.contextmanager
def _pinned_copies():
    """Record every private evidence directory the shared pin creates."""
    created = []
    real_scratch_dir = evidence_delivery.make_runtime_scratch_dir

    def recording_scratch_dir(prefix):
        directory = real_scratch_dir(prefix)
        created.append(Path(directory))
        return directory

    with patch.object(
        evidence_delivery, "make_runtime_scratch_dir", side_effect=recording_scratch_dir
    ):
        yield created


def _released(created):
    """Private evidence directories that are still on disk."""
    return [str(path) for path in created if path.exists()]


@pytest.fixture
def cluster(tmp_path):
    """A cluster app whose artifacts live under this test's own data root."""
    repo = ClusterRepository(tmp_path / "cluster.sqlite3")
    repo.register_worker({
        "worker_id": "worker-246", "name": "remote", "hostname": "ats-246",
        "address": "192.0.2.46", "agent_version": "1", "max_jobs": 1,
        "capabilities": {"adb": True},
    })
    repo.heartbeat("worker-246", {
        "agent_version": "1",
        "running_jobs": [],
        "devices": [{"serial": "ABC", "state": "available"}],
        "suites": [{
            "suite_type": "CTS", "suite_version": "17_r1",
            "suite_key": "CTS:17_r1", "available": True,
            "tools_path": "/srv/GMS-Suite/android-cts/tools",
        }],
    })
    job = repo.create_job_with_leases({
        "worker_id": "worker-246",
        "owner_id": OWNER_ID,
        "owner_username": "alice",
        "actor_id": OWNER_ID,
        "devices": ["ABC"],
        "suite_key": "CTS:17_r1",
    })
    previous_service = cluster_api.cluster_service
    cluster_api.cluster_service = ClusterService(repo)
    app = FastAPI()
    from foundation.web.error_model import register_api_error_handler

    register_api_error_handler(app)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        username = request.headers.get("X-Test-User", "alice")
        if "X-Test-Agent-Scopes" in request.headers:
            request.state.current_user = CurrentUser(
                id="agent:test", username=username, role="agent_service",
                resource_owner_id=OWNER_ID,
                extra_permissions=frozenset(filter(None, request.headers["X-Test-Agent-Scopes"].split(","))),
            )
            request.state.auth_method = "agent_token"
        else:
            # 每个用户名对应自己的账户；alice 是本测试的 job 所有者。
            owner = OWNER_ID if username == "alice" else f"{username}-id"
            request.state.current_user = CurrentUser(
                id=owner, username=username,
                role=request.headers.get("X-Test-Role", "admin"),
                resource_owner_id=owner,
            )
        return await call_next(request)

    app.include_router(cluster_api.router)
    client = TestClient(app)
    try:
        yield repo, job, client
    finally:
        client.close()
        cluster_api.cluster_service = previous_service


def _record_artifact(repo, job, *, payload=PAYLOAD, sha256=DIGEST, filename="result.zip"):
    """Store one artifact the way a Worker upload leaves it."""
    root = repo.db_path.parent / "artifacts"
    path = root / job["id"] / job["current_attempt_id"] / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    artifact = repo.record_artifact({
        "job_id": job["id"],
        "attempt_id": job["current_attempt_id"],
        "worker_id": "worker-246",
        "filename": filename,
        "relative_path": str(path.relative_to(root)),
        "artifact_type": "file",
        "size_bytes": len(payload),
        "sha256": sha256,
    })
    return artifact, path


def _url(job, artifact):
    return f"/api/cluster/jobs/{job['id']}/artifacts/{artifact['id']}/download"


def test_download_serves_the_artifact_bytes_bound_to_its_checksum(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(repo, job)

    with _pinned_copies() as created:
        response = client.get(_url(job, artifact))

    assert response.status_code == 200
    assert response.content == PAYLOAD
    assert response.headers["etag"] == f'"{DIGEST}"'
    assert response.headers["x-evidence-sha256"] == DIGEST
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-disposition"] == 'attachment; filename="result.zip"'
    # 副本在响应结束后释放。
    assert _released(created) == []


def test_download_binds_range_and_if_range_to_the_recorded_bytes(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(repo, job)

    ranged = client.get(
        _url(job, artifact), headers={"Range": "bytes=6-15", "If-Range": f'"{DIGEST}"'}
    )
    stale = client.get(
        _url(job, artifact), headers={"Range": "bytes=0-3", "If-Range": '"stale-digest"'}
    )
    past_eof = client.get(_url(job, artifact), headers={"Range": f"bytes={len(PAYLOAD) + 5}-"})

    assert (ranged.status_code, ranged.content) == (206, PAYLOAD[6:16])
    assert ranged.headers["content-range"] == f"bytes 6-15/{len(PAYLOAD)}"
    assert ranged.headers["etag"] == f'"{DIGEST}"'
    # 陈旧校验值不得沿用 Range：退回完整字节，不拼接。
    assert (stale.status_code, stale.content) == (200, PAYLOAD)
    assert "content-range" not in stale.headers
    assert past_eof.status_code == 416
    assert past_eof.headers["content-range"] == f"bytes */{len(PAYLOAD)}"


def test_download_refuses_bytes_that_disagree_with_the_upload_checksum(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(
        repo, job, sha256=hashlib.sha256(b"uploaded earlier").hexdigest()
    )

    with _pinned_copies() as created:
        response = client.get(_url(job, artifact), headers={"Range": "bytes=0-3"})

    body = response.json()
    assert response.status_code == 409
    assert body["code"] == "STATE_CONFLICT"
    assert body["details"] == {
        "expected_sha256": hashlib.sha256(b"uploaded earlier").hexdigest(),
        "actual_sha256": DIGEST,
    }
    # 摘要不符先于 Range 处理：不交付字节，也不声明 ETag。
    for header in ("etag", "content-range", "x-evidence-sha256"):
        assert header not in response.headers
    assert PAYLOAD[:4] not in response.content
    assert _released(created) == []


def test_download_reports_a_file_rewritten_during_the_copy_as_conflict(cluster):
    repo, job, client = cluster
    artifact, path = _record_artifact(repo, job)
    original = evidence_files.evidence_file_version
    seen = []

    def grow_after_first_version(handle):
        version = original(handle)
        seen.append(version)
        if len(seen) == 1:
            with path.open("ab") as extra:
                extra.write(b"grew while copying")
        return version

    with patch.object(
        evidence_files, "evidence_file_version", side_effect=grow_after_first_version
    ), _pinned_copies() as created:
        response = client.get(_url(job, artifact))

    body = response.json()
    assert response.status_code == 409
    assert body["code"] == "STATE_CONFLICT"
    # 版本变化不是摘要判定：不伪造 expected/actual 摘要。
    assert "details" not in body
    assert PAYLOAD[:4] not in response.content
    assert _released(created) == []


def test_download_reports_a_missing_artifact_file_as_typed_404(cluster):
    repo, job, client = cluster
    artifact, path = _record_artifact(repo, job)
    path.unlink()

    with _pinned_copies() as created:
        response = client.get(_url(job, artifact))

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert str(path.parent) not in response.text
    assert created == []


def test_download_checks_scope_and_ownership_before_pinning(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(repo, job)
    url = _url(job, artifact)

    with _pinned_copies() as created:
        # Agent 缺少 jobs.read：403。
        denied_scope = client.get(url, headers={"X-Test-Agent-Scopes": "tests.execute"})
        # 其他账户：404，且不泄漏工件存在性。
        other = client.get(url, headers={"X-Test-User": "bob", "X-Test-Role": "user"})

    assert denied_scope.status_code == 403
    assert other.status_code == 404
    for response in (denied_scope, other):
        assert PAYLOAD[:4] not in response.content
        assert "etag" not in response.headers and "content-range" not in response.headers
    # 被拒的请求不复制原件，也不产生需要清理的副本。
    assert created == []


def test_download_keeps_jobs_read_scope_for_agent_tokens(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(repo, job)

    permitted = client.get(_url(job, artifact), headers={"X-Test-Agent-Scopes": "jobs.read"})

    assert permitted.status_code == 200
    assert permitted.content == PAYLOAD
    assert permitted.headers["etag"] == f'"{DIGEST}"'


def test_download_reports_unknown_job_and_artifact(cluster):
    repo, job, client = cluster
    artifact, _path = _record_artifact(repo, job)

    missing_job = client.get(f"/api/cluster/jobs/job-unknown/artifacts/{artifact['id']}/download")
    missing_artifact = client.get(f"/api/cluster/jobs/{job['id']}/artifacts/artifact-unknown/download")

    assert missing_job.status_code == 404
    assert missing_artifact.status_code == 404
    assert json.loads(missing_artifact.text)["code"] == "NOT_FOUND"


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        # 未指定 media_type 时保持文件名推断；.log 无映射，仍回落到八位字节流。
        ("stdout.log", "application/octet-stream"),
        ("result.txt", "text/plain"),
        ("result.zip", "application/zip"),
    ],
)
def test_download_keeps_the_filename_based_transport_media_type(cluster, filename, media_type):
    repo, job, client = cluster
    payload = b"hello\n"
    artifact, _path = _record_artifact(
        repo, job, payload=payload, sha256=hashlib.sha256(payload).hexdigest(),
        filename=filename,
    )

    response = client.get(_url(job, artifact))

    assert response.status_code == 200
    assert response.content == payload
    # Starlette 会给 text/* 追加 charset，因此按前缀核对推断结果。
    assert response.headers["content-type"].startswith(media_type)
    assert response.headers["content-disposition"] == f'attachment; filename="{filename}"'
