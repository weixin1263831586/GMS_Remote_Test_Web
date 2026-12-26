"""Background sealing of remote build artifact digests.

SSH builds hash artifacts on the build server itself, so multi-gigabyte
images are not streamed back over SFTP just to record their digests. Local
and non-SSH backends, and server-side hash failures, retain the streaming
path. The completion poll records a ``pending`` marker; the reconciler below
consumes pending jobs in the Controller maintenance channel and records the
durable outcome.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import threading
from typing import Any

from foundation.observability.timestamps import elapsed_seconds, utc_iso

from .provenance import artifact_evidence, sealed_digest


logger = logging.getLogger(__name__)
EVIDENCE_SEAL_MAX_ATTEMPTS = 5

_PENDING = {"state": "pending", "attempts": 0}
_SHA256 = re.compile(r"[a-f0-9]{64}")
# Hash on the build server so multi-gigabyte images are read from its local
# disk instead of being streamed back over SFTP. The before/after stat lines
# make a changing file refuse to produce a digest; the index maps results back
# to the requested paths without putting caller paths into the output.
_SERVER_HASH_SCRIPT = r"""
i=0
for p in "$@"; do
  i=$((i+1))
  before=$(LC_ALL=C stat -c '%s|%y|%i' -- "$p" 2>/dev/null) || continue
  digest=$(sha256sum -- "$p" 2>/dev/null) || continue
  after=$(LC_ALL=C stat -c '%s|%y|%i' -- "$p" 2>/dev/null) || continue
  [ "$before" = "$after" ] || continue
  printf '%s\t%s\t%s\t%s\n' "$i" "${digest%% *}" "$before" "$after"
done
exit 0
"""


def _server_hash_command(paths: list[str]) -> str:
    arguments = " ".join(shlex.quote(path) for path in paths)
    return f"LC_ALL=C sh -c {shlex.quote(_SERVER_HASH_SCRIPT)} sh {arguments}"


def _parse_server_hash_output(
    stdout: str, paths: list[str], artifacts: list[dict[str, Any]],
) -> dict[str, str]:
    """Return path→digest for records the server hashed without a mismatch."""
    digests: dict[str, str] = {}
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        index_text, digest, before, after = parts
        if before != after or not _SHA256.fullmatch(digest):
            continue
        try:
            index = int(index_text)
        except ValueError:
            continue
        if not 1 <= index <= len(paths):
            continue
        path = paths[index - 1]
        record = next(
            (item for item in artifacts if str(item.get("path") or "") == path), None,
        )
        size = (record or {}).get("size")
        recorded_size = str(int(size)) if isinstance(size, int) and not isinstance(size, bool) else ""
        actual_size = before.split("|", 1)[0]
        if recorded_size and actual_size != recorded_size:
            continue
        digests[path] = digest
    return digests


def evidence_seal_update(
    status: str, artifacts: list[dict[str, Any]], previous: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the new ``evidence_seal_json`` value, or None when unchanged."""
    if status != "completed":
        return None
    _sealed, missing = artifact_evidence(artifacts)
    previous_state = str((previous or {}).get("state") or "")
    if not missing and previous_state == "sealed":
        return None
    attempts = int((previous or {}).get("attempts") or 0) + 1
    return {
        "state": "incomplete" if missing else "sealed",
        "attempts": attempts,
        "missing": len(missing),
        "attempted_at": utc_iso(),
    }


class BuildEvidenceReconciler:
    """Seal pending remote artifact digests outside the build poll path."""

    def __init__(self, service: Any):
        self.service = service
        self._worker_lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def seal_artifacts(self, job_id: str, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record the SHA-256 of every artifact the job reported.

        SSH jobs are hashed on the build server, avoiding a full SFTP read of
        every image. Other backends and server-side hash failures fall back to
        the streaming path, which verifies the authorized artifact record as
        before. An artifact that cannot be read keeps its record without a
        digest; nothing is invented for it.
        """
        remote = self._server_digests(job_id, artifacts)
        if remote is not None:
            sealed: list[dict[str, Any]] = []
            for item in artifacts or []:
                record = dict(item) if isinstance(item, dict) else {}
                path = str(record.get("path") or "")
                if not path or sealed_digest(record):
                    sealed.append(record)
                    continue
                digest = remote.get(path, "")
                if digest:
                    record["sha256"] = digest
                else:
                    logger.info("Build artifact digest unavailable for job %s path %s", job_id, path)
                sealed.append(record)
            return sealed
        return self._stream_artifacts(job_id, artifacts)

    def _server_digests(
        self, job_id: str, artifacts: list[dict[str, Any]],
    ) -> dict[str, str] | None:
        """Hash pending artifacts on an SSH build server; None means fall back."""
        pending = [
            str(item.get("path") or "")
            for item in artifacts or []
            if isinstance(item, dict) and item.get("path") and not sealed_digest(item)
        ]
        if not pending:
            return {}
        try:
            job = self.service.store.get_job(job_id)
            if not job:
                return None
            server = self.service._with_runtime_password(
                self.service._get_server(job["server_id"]),
                self.service._runtime_passwords.get(job_id),
            )
            if str(server.get("backend") or "") != "ssh":
                return None
            backend = self.service._backend(server)
            run = getattr(backend, "_run", None)
            if not callable(run):
                return None
        except Exception:
            logger.debug("Server-side artifact hashing unavailable for job %s", job_id, exc_info=True)
            return None
        digests: dict[str, str] = {}
        for offset in range(0, len(pending), 100):
            chunk = pending[offset:offset + 100]
            timeout = min(3600, max(60, 120 + sum(
                int(item.get("size") or 0) for item in artifacts
                if isinstance(item, dict) and item.get("path") in chunk
            ) // (10 * 1024 * 1024)))
            try:
                code, stdout, _stderr = run(
                    server, _server_hash_command(chunk), timeout=timeout,
                )
            except Exception:
                logger.debug("Server-side artifact hashing failed for job %s", job_id, exc_info=True)
                return None
            if code != 0:
                return None
            digests.update(_parse_server_hash_output(stdout, chunk, artifacts))
        return digests

    def _stream_artifacts(
        self, job_id: str, artifacts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        from features.build.executor import BuildExecutionError
        from foundation.storage.files import sha256_stream

        sealed: list[dict[str, Any]] = []
        for item in artifacts or []:
            record = dict(item) if isinstance(item, dict) else {}
            path = str(record.get("path") or "")
            if not path or sealed_digest(record):
                sealed.append(record)
                continue
            try:
                with self.service.open_build_artifact(job_id, path) as (stream, _size):
                    record["sha256"] = sha256_stream(stream)
            except (BuildExecutionError, LookupError, OSError):
                logger.info("Build artifact digest unavailable for job %s path %s", job_id, path)
            sealed.append(record)
        return sealed

    def mark_pending(self, job_id: str, job: dict[str, Any]) -> None:
        """Record that a completed remote build still needs artifact hashing."""
        if job.get("status") != "completed":
            return
        try:
            artifacts = json.loads(job.get("artifact_json") or "[]")
        except json.JSONDecodeError:
            artifacts = []
        if not artifacts:
            return
        try:
            existing = json.loads(job.get("evidence_seal_json") or "{}")
        except json.JSONDecodeError:
            existing = {}
        if isinstance(existing, dict) and existing.get("state") in {"sealed", "incomplete"}:
            return
        self.service.store.update_job(
            job_id,
            evidence_seal_json=json.dumps(_PENDING, separators=(",", ":")),
        )

    def reconcile(
        self,
        *,
        retry_seconds: int = 60,
        scan_limit: int = 25,
        max_attempts: int = EVIDENCE_SEAL_MAX_ATTEMPTS,
    ) -> int:
        """Seal one completed job whose artifact digests are still pending.

        One candidate is sealed per call so a multi-gigabyte image hash never
        monopolises the caller. Unreadable attempts stay ``incomplete`` and are
        retried with a growing delay until ``max_attempts``. Jobs already
        sealed or waiting for their retry window are skipped in the same scan.
        """
        store = self.service.store
        for job_id in store.list_pending_evidence_seals(limit=scan_limit):
            job = store.get_job(job_id)
            if not job or job["status"] != "completed":
                continue
            try:
                state = json.loads(job.get("evidence_seal_json") or "{}")
            except json.JSONDecodeError:
                state = {}
            if isinstance(state, dict) and state.get("state") == "incomplete":
                attempts = int(state.get("attempts") or 0)
                if attempts >= max_attempts:
                    continue
                age = elapsed_seconds(state.get("attempted_at") or "")
                if age is not None and age < retry_seconds * attempts:
                    continue
            try:
                evidence = self.service.seal_job_evidence(
                    job_id, include_log=False, include_artifacts=True,
                )
            except Exception:
                logger.exception("Build artifact evidence sealing failed for job %s", job_id)
                continue
            return 0 if evidence.get("missing") else 1
        return 0

    def start(self) -> bool:
        """Kick one background sealing pass if none is running.

        Hashing is read-only and idempotent, so the worker is a daemon thread:
        a Controller shutdown must never wait on a multi-gigabyte SFTP stream,
        and the pending marker in the database retries on the next start.
        """
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return False

            def run() -> None:
                try:
                    self.reconcile()
                except Exception:
                    logger.exception("Build evidence reconciliation pass failed")
                finally:
                    with self._worker_lock:
                        if self._worker is threading.current_thread():
                            self._worker = None

            worker = threading.Thread(
                target=run, name="BuildEvidenceReconcile", daemon=True,
            )
            self._worker = worker
            worker.start()
            return True
