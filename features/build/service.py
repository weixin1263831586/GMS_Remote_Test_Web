from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import shlex
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from features.build.executor import (
    BuildExecutionError,
    BuildFileMissingError,
    BuildFileVersion,
    BuildLogHandle,
    LocalBuildBackend,
    SshTmuxBuildBackend,
    build_command_from_template,
    build_log_markers,
    validate_workspace,
)
from features.build.gerrit_workspace import (
    gerrit_fetch_base,
    isolated_workspace,
    patch_artifact_patterns,
    patch_identity,
    prepare_patch_build,
)
from features.build.models import (
    JOB_CANCELLED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    TERMINAL_JOB_STATUSES,
    BuildJobCreateRequest,
)
from features.build.provenance import (
    MAX_BUILD_PROP_BYTES,
    BuildEvidenceError,
    artifact_evidence,
    compile_events,
    device_binding_matches,
    fingerprint_artifact,
    parse_build_prop_version,
    sealed_digest,
)
from features.build.repository import BuildConfigRepository, BuildStore
from features.build.runtime_passwords import RuntimePasswordStore
from foundation.cache import TTLCache
from foundation.files import (
    EvidenceFileChangedError,
    evidence_byte_page,
    sha256_stream,
    verified_evidence_file_page,
)
from foundation.process_sync import release_sync_lock, try_acquire_sync_lock
from foundation.timestamps import elapsed_seconds
from foundation.timestamps import utc_iso as utc_now_iso


logger = logging.getLogger(__name__)
# Allow an interrupted SSH launch time to settle before checking its result.
_BUILD_LAUNCH_RECOVERY_SECONDS = 120
# One incremental build-log page never exceeds this many raw bytes (262144).
BUILD_LOG_PAGE_MAX_BYTES = 262144
# A digest request streams the whole log; keep small logs in memory and let
# larger ones roll to a temporary file instead of buffering them entirely.
_LOG_DIGEST_SPOOL_BYTES = 8 * 1024 * 1024
_LOG_DIGEST_CHUNK_BYTES = 1024 * 1024
# Whether the log can still receive bytes: a follower needs this apart from the
# job status, because a terminal job may have no log at all and a log may still
# be flushing after the build itself finished.
LOG_STATE_PENDING = "pending"
LOG_STATE_WRITING = "writing"
LOG_STATE_FINAL = "final"
LOG_STATE_MISSING = "missing"


class BuildNotFoundError(LookupError):
    pass


class BuildLogPageConflictError(BuildExecutionError):
    """A log page request cannot be resumed safely from the caller's cursor.

    Raised when the attempt moved to another execution generation, the stored
    log handle no longer matches, or the file shrank/was replaced under the
    read, so a follower restarts from offset 0 instead of stitching bytes from
    two different attempts together.
    """


class BuildArtifactConflictError(BuildExecutionError):
    """An artifact read outlived the job context that authorized it.

    Raised when the opened file no longer has the size the completed job
    registered for that artifact, or when the job's status, attempt
    generation, run binding or artifact record moved before the reader
    finished, so bytes are never handed on under a context that changed under
    the read.
    """


@dataclass(frozen=True)
class LogPageRead:
    """One verified page plus what the launcher and the file could prove.

    ``closed`` is the launcher's ``.done`` marker (written after the log
    redirect closed); ``absent`` explains why no log content exists at all,
    which is different evidence from an empty log.
    """

    page: dict[str, Any]
    closed: bool = False
    absent: str = ""


def _absent_log_reason(job: dict[str, Any]) -> str:
    """Explain why a job has no log path yet, which is not "empty log"."""
    status = str(job.get("status") or "")
    if status == JOB_QUEUED:
        return "job_not_started"
    if status == JOB_RUNNING:
        return "launch_not_materialized"
    return "no_log_path"


def _log_source_conflict(
    before: BuildFileVersion,
    after: BuildFileVersion,
    *,
    covered_end: int,
    closed: bool = False,
) -> str:
    """Return a resume-conflict message when the read window lost its source.

    Only transport-detectable damage is reported; a growing log is not a
    conflict, because appending is exactly what a running build does. A field
    the transport cannot report is skipped, so an unknown identity never blocks
    a valid page. ``closed`` marks a log whose launcher already closed it: there
    appends are impossible, so an observed rewrite is damage even at equal size
    and beyond the served window (a digest would otherwise label other bytes).
    """
    if before.path_size and not after.path_size:
        return "构建日志读取期间已消失，请从 offset 0 重新读取"
    if before.path_matches_handle is False or after.path_matches_handle is False:
        return "构建日志读取期间被替换或改写，请从 offset 0 重新读取"
    if after.size < covered_end:
        return (
            f"构建日志在本页读取期间被截断（已读至 {covered_end}，当前大小 {after.size}），"
            "请从 offset 0 重新读取"
        )
    if after.size < before.size:
        return (
            f"构建日志在本页读取期间收缩（原大小 {before.size}，当前大小 {after.size}），"
            "请从 offset 0 重新读取"
        )
    if after.path_size > after.size:
        # The handle still reads the old inode while the authorized path now
        # names a longer file, so the path was replaced under this read.
        return "构建日志在本页读取期间被替换，请从 offset 0 重新读取"
    replaced = ("inode", "device") + (("mtime_ns", "ctime_ns") if closed else ())
    for field in replaced:
        first, second = getattr(before, field), getattr(after, field)
        if first and second and first != second:
            return "构建日志在本页读取期间被替换或改写，请从 offset 0 重新读取"
    return ""


@contextmanager
def _digest_spool(source: Any) -> Iterator[tuple[str, Any, int]]:
    """Hash a log while spooling the exact same bytes, then rewind the spool.

    Hashing and serving one page from two separate reads lets a rewrite in
    between return bytes the digest does not describe. Both come from this one
    pass instead, so the page is always a slice of what was hashed — which is
    what makes a digest meaningful on a transport whose metadata cannot prove
    the file stopped changing. Small logs stay in memory; large ones roll to a
    temporary file rather than being held whole.
    """
    digest = hashlib.sha256()
    with tempfile.SpooledTemporaryFile(max_size=_LOG_DIGEST_SPOOL_BYTES) as spool:
        size = 0
        for chunk in iter(lambda: source.read(_LOG_DIGEST_CHUNK_BYTES), b""):
            spool.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        spool.seek(0)
        yield digest.hexdigest(), spool, size


def _apply_page_completeness(page: dict[str, Any], *, complete: bool) -> dict[str, Any]:
    """State whether these bytes are the whole, final log.

    ``foundation.files.evidence_byte_page`` cannot know whether a snapshot is
    final, so the caller that owns the job state (and revalidated it) decides
    here instead of hard-coding completeness into the shared reader.
    """
    coverage = page["coverage"]
    coverage["source_complete"] = complete
    coverage["response_complete"] = (
        complete and coverage["start"] == 0 and coverage["end"] == coverage["total"]
    )
    coverage["next_offset"] = (
        None if coverage["end"] >= coverage["total"] and complete else coverage["end"]
    )
    return page


def _listed_artifact(artifacts: Any, path: str) -> dict[str, Any] | None:
    """Return the job's own record for one artifact path, or ``None``.

    Only records the job itself stored can authorize a path; a malformed
    entry that is not an object cannot name one.
    """
    for item in artifacts or []:
        if isinstance(item, dict) and str(item.get("path") or "") == path:
            return dict(item)
    return None


def _recorded_artifact_size(record: dict[str, Any]) -> int | None:
    """Size the completed job registered for an artifact, when it registered one.

    A record written before sizes were kept carries nothing usable, and such
    an artifact is read at its present size instead of being refused or
    matched against an invented number.
    """
    size = record.get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        return size
    return None


class BuildService:
    def __init__(self, *, store: BuildStore, config_path: str | Path):
        self.store = store
        self.config = BuildConfigRepository(config_path)
        self.backends = {
            "ssh": SshTmuxBuildBackend(),
            "local": LocalBuildBackend(),
        }
        # Runtime SSH passwords: encrypted on disk with a hard TTL instead
        # of a process-local dict, so any Uvicorn worker (and a Controller
        # restart) can still poll/cancel a password-auth build. Plaintext is
        # never persisted; password-auth servers still cannot QUEUE.
        self._runtime_passwords = RuntimePasswordStore(
            store.db_path.parent / "runtime_passwords.json",
        )
        self._lunch_options_cache = TTLCache(300.0, max_entries=64)

    @staticmethod
    def new_job_id() -> str:
        return f"build_{uuid.uuid4().hex[:12]}"

    def list_servers(self) -> list[dict[str, Any]]:
        return [self._public_server(item) for item in self.config.list_servers()]

    def list_templates(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        return self.config.list_templates(enabled_only=enabled_only)

    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        return self._decorate_job(job)

    def list_jobs(
        self, status: str = "", limit: int = 50, *, owner: str | None = None
    ) -> list[dict[str, Any]]:
        return [
            self._decorate_job(item)
            for item in self.store.list_jobs(status=status, limit=limit, owner=owner)
        ]

    def delete_job(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] not in TERMINAL_JOB_STATUSES:
            raise BuildExecutionError("只能删除已完成、失败或已取消的历史构建任务")
        if not self.store.delete_job(job_id):
            raise BuildNotFoundError("Build job not found")
        self._runtime_passwords.pop(job_id)

    def create_job(
        self, request: dict[str, Any], *, start: bool = True, gerrit_patch: dict | None = None,
    ) -> dict[str, Any]:
        req = BuildJobCreateRequest(**(request or {}))
        if not req.owner.strip():
            raise ValueError("Build owner id is required")
        if not req.actor_id.strip():
            raise ValueError("Build job requires an explicit acting principal")
        patch = patch_identity(gerrit_patch) if gerrit_patch is not None else None
        if patch and not req.automation_run_id:
            raise ValueError("Gerrit patch builds require an authorized ATS run")
        identity = {
            "owner": req.owner, "actor_id": req.actor_id,
            "automation_run_id": req.automation_run_id, "source_key": req.source_key,
            "server_id": req.server_id, "template_id": req.template_id,
            "parameters_json": json.dumps(req.parameters, ensure_ascii=False, separators=(",", ":")),
            "sdk_source_id": req.sdk_source_id, "sdk_revision": req.sdk_revision,
            "manifest_json": json.dumps({"gerrit_patch": patch}) if patch else "",
        }
        existing = self.store.find_automated_job(identity)
        if existing is not None:
            if existing["status"] == JOB_QUEUED:
                if req.server_password:
                    self._runtime_passwords.set(existing["id"], req.server_password)
                if start:
                    existing = self.start_job(existing["id"], server_password=req.server_password)
            return self._decorate_job(existing)
        server, template, prepared = self._prepare_definition(
            req.server_id, req.template_id, req.parameters,
        )
        server = self._with_runtime_password(server, req.server_password)
        if patch:
            self._validate_sdk_definition(server, req.sdk_source_id, prepared, patch_requested=True)

        # 并发控制：非密码认证的服务器才允许排队（密码在重启后丢失）
        start = self._maybe_defer_for_capacity(server, start, owner=req.owner)

        # Workspace provenance is pinned before the job exists: an SDK source
        # that cannot resolve its workspace fails job creation instead of
        # producing a build nothing can be traced back to.
        manifest_pin = self._pin_workspace_manifest(
            req.sdk_source_id, req.sdk_revision, prepared.workspace, server,
        )
        job_id = self.new_job_id()
        workspace = prepared.workspace
        if patch:
            manifest_pin["gerrit_patch"] = patch
            workspace = isolated_workspace(server, job_id)
        now = utc_now_iso()
        job = self.store.create_job({
            "id": job_id,
            "server_id": server["id"],
            "template_id": template["id"],
            "source_type": req.source_type,
            "source_key": req.source_key,
            "owner": req.owner,
            "actor_id": req.actor_id,
            "automation_run_id": req.automation_run_id,
            "status": JOB_QUEUED,
            "remote_session": "",
            "remote_workspace": workspace,
            "remote_log_path": "",
            "command": prepared.command,
            "parameters_json": json.dumps(req.parameters, ensure_ascii=False, separators=(",", ":")),
            "artifact_json": "[]",
            "error": "",
            "created_at": now,
            "updated_at": now,
            "started_at": "",
            "finished_at": "",
            "sdk_source_id": req.sdk_source_id,
            "sdk_revision": req.sdk_revision,
            "manifest_json": (
                json.dumps(manifest_pin, ensure_ascii=False, separators=(",", ":"))
                if manifest_pin else ""
            ),
        })
        if req.server_password:
            self._runtime_passwords.set(job["id"], req.server_password)
        if start:
            job = self.start_job(job["id"], server_password=req.server_password)
        return self._decorate_job(job)

    def _prepare_definition(self, server_id, template_id, parameters):
        server = self._get_server(server_id)
        template = self._get_template(template_id)
        if template.get("server_id") and template["server_id"] != server["id"]:
            raise BuildExecutionError("template is not allowed on selected server")
        return server, template, build_command_from_template(template, server, parameters)

    def validate_definition(
        self, server_id: str, template_id: str, parameters: dict[str, Any],
        *, sdk_source_id: str = "", patch_requested: bool = False,
    ) -> None:
        """Validate configured inputs without opening SSH or creating a job."""
        server, _, prepared = self._prepare_definition(server_id, template_id, parameters)
        self._validate_sdk_definition(server, sdk_source_id, prepared, patch_requested=patch_requested)

    def _validate_sdk_definition(self, server, source_id, prepared, *, patch_requested):
        from features.sdk import SourceProviderError, validate_workspace_source

        if patch_requested:
            self._require_patch_server(server, source_id)
            patch_artifact_patterns(prepared.artifact_patterns)
        if not source_id:
            return
        try:
            validate_workspace_source(
                source_id, prepared.workspace, self._expected_workspace_binding(prepared.workspace, server),
                require_registered_root=patch_requested,
            )
        except SourceProviderError as exc:
            raise BuildExecutionError(str(exc)) from exc

    @staticmethod
    def _require_patch_server(server: dict[str, Any], source_id: str) -> None:
        if (
            not source_id or server.get("backend") != "ssh"
            or not server.get("gerrit_patch_builds") or not server.get("workspace_root")
        ):
            raise BuildExecutionError("补丁编译需要已登记 SDK 和允许 Gerrit 补丁编译的 SSH 服务器")
        gerrit_fetch_base(server)

    def _maybe_defer_for_capacity(self, server: dict[str, Any], start: bool, *, owner: str = "") -> bool:
        """达到并发上限时将任务排队（仅非密码认证服务器支持排队）。"""
        if not start:
            return False
        max_concurrent = int(server.get("max_concurrent_jobs") or 1)
        if max_concurrent <= 0:
            return True
        if self.store.count_running_jobs(server["id"]) < max_concurrent:
            return True
        # 达到容量时，仅无运行时密码的服务器允许排队。
        auth = server.get("auth") if isinstance(server.get("auth"), dict) else {}
        queueable = (auth.get("type") or "") in {"key", "env_password", ""}
        if queueable:
            return False  # leave as JOB_QUEUED; worker promotes it when capacity frees
        running_ids = self.store.list_running_job_ids(server["id"], owner=owner) if owner else []
        running_hint = f"; running: {', '.join(running_ids)}" if running_ids else ""
        raise BuildExecutionError(
            f"build server {server['id']} is at capacity ({max_concurrent}) and "
            f"password-auth servers cannot queue; retry later{running_hint}"
        )

    def start_queued_jobs(self) -> int:
        """Promote queued jobs whose server now has free capacity. Returns count started."""
        started = 0
        for job in self.store.list_queued_jobs():
            try:
                password = self._runtime_passwords.get(job["id"])
                server = self._with_runtime_password(self._get_server(job["server_id"]), password)
                if not self._maybe_defer_for_capacity(server, True):
                    continue
                result = self.start_job(job["id"], server_password=password)
                if result and result.get("status") == JOB_RUNNING:
                    started += 1
            except BuildExecutionError as exc:
                logger.info("Queued build %s remains deferred: %s", job.get("id"), exc)
                continue
            except Exception:
                logger.exception("Failed to start queued build %s", job.get("id"))
        return started

    def start_job(self, job_id: str, server_password: str = "") -> dict[str, Any]:
        """Launch a queued job after re-checking its recorded workspace pin.

        Every return path is the public job view: the internal row keeps the
        host/account/directory binding that authorizes the launch, and callers
        never receive it.
        """
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] != JOB_QUEUED:
            return self._decorate_job(job)
        effective_password = server_password or self._runtime_passwords.get(job["id"])
        server = self._with_runtime_password(self._get_server(job["server_id"]), effective_password)
        template = self._get_template(job["template_id"])
        parameters = json.loads(job.get("parameters_json") or "{}")
        prepared = build_command_from_template(
            template,
            server,
            parameters,
        )
        manifest = json.loads(job.get("manifest_json") or "{}")
        patch = manifest.get("gerrit_patch")
        backend = self._backend(server)
        with self._launch_lock(job_id) as owns_launch:
            if not owns_launch:
                return self._decorate_job(self.store.get_job(job_id))
            claimed = self.store.claim_queued_job(
                job_id, server_id=server["id"],
                max_concurrent=int(server.get("max_concurrent_jobs") or 1),
                remote_workspace=job["remote_workspace"] if patch else prepared.workspace,
            )
            if claimed is None:
                return self._decorate_job(self.store.get_job(job_id))
            try:
                self._recheck_workspace_manifest(claimed, prepared.workspace, server)
                if patch:
                    self._validate_sdk_definition(
                        server, claimed.get("sdk_source_id", ""), prepared, patch_requested=True,
                    )
                    job_root = isolated_workspace(server, job_id)
                    if claimed["remote_workspace"] != job_root:
                        raise BuildExecutionError("Gerrit build workspace changed before launch")
                    prepared = prepare_patch_build(
                        server, template, parameters, prepared, job_root, manifest,
                    )
                started = backend.start(
                    server=server, job_id=job_id, prepared=prepared,
                    init_commands=prepared.init_commands,
                    timeout_sec=int(template.get("timeout_sec") or 21600),
                )
            except Exception as exc:
                failed = self.store.update_job(
                    job_id,
                    expected_status=JOB_RUNNING,
                    expected_generation=claimed.get("attempt_generation"),
                    expected_token=claimed.get("execution_token"),
                    status=JOB_FAILED,
                    error=str(exc), finished_at=utc_now_iso(),
                )
                self._runtime_passwords.pop(job_id)
                return self._decorate_job(failed)
            updated = self.store.update_job(
                job_id,
                expected_status=JOB_RUNNING,
                expected_generation=claimed.get("attempt_generation"),
                expected_token=claimed.get("execution_token"),
                remote_session=started["session"],
                remote_log_path=started["log_path"],
            )
            return self._decorate_job(updated)

    @contextmanager
    def _launch_lock(self, job_id: str) -> Iterator[bool]:
        key = hashlib.sha256(job_id.encode()).hexdigest()
        descriptor = try_acquire_sync_lock(self.store.db_path.parent / "launch-locks" / key)
        try:
            yield descriptor is not None
        finally:
            if descriptor is not None:
                release_sync_lock(descriptor)

    def _recover_launch(self, job: dict[str, Any]) -> dict[str, Any]:
        age = elapsed_seconds(job.get("started_at") or job.get("created_at") or "")
        if age is None or age < _BUILD_LAUNCH_RECOVERY_SECONDS:
            return job
        job_id = job["id"]
        with self._launch_lock(job_id) as owns_launch:
            if not owns_launch:
                return job
            job = self.store.get_job(job_id)
            if not job:
                raise BuildNotFoundError("Build job not found")
            if job["status"] != JOB_RUNNING or (job.get("remote_session") and job.get("remote_log_path")):
                return job
            server = self._with_runtime_password(self._get_server(job["server_id"]), self._runtime_passwords.get(job_id))
            launch = self._backend(server).recover_start(server=server, job=job)
            if launch:
                job = self.store.update_job(
                    job_id,
                    expected_status=JOB_RUNNING,
                    expected_generation=job.get("attempt_generation"),
                    expected_token=job.get("execution_token"),
                    remote_session=launch["session"], remote_log_path=launch["log_path"],
                )
            else:
                job = self.store.update_job(
                    job_id,
                    expected_status=JOB_RUNNING,
                    expected_generation=job.get("attempt_generation"),
                    expected_token=job.get("execution_token"),
                    status=JOB_FAILED,
                    error="构建启动中断，未找到构建会话或完成记录", finished_at=utc_now_iso(),
                )
                self._runtime_passwords.pop(job_id)
            if not job:
                raise BuildNotFoundError("Build job not found")
            return job

    def poll_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] in TERMINAL_JOB_STATUSES:
            self._runtime_passwords.pop(job_id)
            return self._decorate_job(job)
        if job["status"] == JOB_QUEUED:
            return self._decorate_job(self.start_job(job_id))
        if not job.get("remote_session") or not job.get("remote_log_path"):
            job = self._recover_launch(job)
            if job["status"] != JOB_RUNNING or not job.get("remote_session") or not job.get("remote_log_path"):
                return self._decorate_job(job)
        server = self._with_runtime_password(self._get_server(job["server_id"]), self._runtime_passwords.get(job_id))
        template = self._get_template(job["template_id"])
        backend = self._backend(server)
        manifest = json.loads(job.get("manifest_json") or "{}")
        patterns = list(template.get("artifact_patterns") or server.get("artifact_patterns") or [])
        result = backend.poll(
            server=server,
            job=job,
            artifact_patterns=patch_artifact_patterns(patterns) if manifest.get("gerrit_patch") else patterns,
        )
        status = result.get("status")
        if status == "lost":
            # 构建会话已消失且完成标记不存在（取消/断连/OOM）。按现有
            # cancel_requested 通道收敛：取消过 → cancelled，否则 failed。
            result = {**result, "error": "build session lost (tmux session gone without completion marker)"}
            status = JOB_FAILED
        if status == JOB_RUNNING:
            return self.get_job(job_id)
        if status == JOB_FAILED and job.get("cancel_requested"):
            status = JOB_CANCELLED
        updates: dict[str, Any] = {}
        if status == JOB_COMPLETED:
            updates = {
                "status": JOB_COMPLETED,
                "artifact_json": json.dumps(result.get("artifacts") or [], ensure_ascii=False, separators=(",", ":")),
                "finished_at": utc_now_iso(),
            }
            if manifest.get("gerrit_patch"):
                updates["patch_receipt_json"] = json.dumps(
                    result["applied_gerrit_patch"], ensure_ascii=False, separators=(",", ":"),
                )
        elif status == JOB_FAILED:
            updates = {
                "status": JOB_FAILED,
                "error": result.get("error", "build failed"),
                "artifact_json": json.dumps(result.get("artifacts") or [], ensure_ascii=False, separators=(",", ":")),
                "finished_at": utc_now_iso(),
            }
        elif status == JOB_CANCELLED:
            updates = {
                "status": JOB_CANCELLED,
                "error": result.get("error") or "build stop confirmed",
                "artifact_json": json.dumps(result.get("artifacts") or [], ensure_ascii=False, separators=(",", ":")),
                "finished_at": utc_now_iso(),
            }
        if updates:
            job = self.store.update_job(
                job_id,
                expected_status=JOB_RUNNING,
                expected_generation=job.get("attempt_generation"),
                expected_token=job.get("execution_token"),
                **updates,
            )
            if job and job["status"] in TERMINAL_JOB_STATUSES:
                self._runtime_passwords.pop(job_id)
                job = self._seal_terminal_job(job_id, job)
        if not job:
            raise BuildNotFoundError("Build job not found")
        return self._decorate_job(job)

    def _seal_terminal_job(self, job_id: str, job: dict[str, Any]) -> dict[str, Any]:
        """Seal digests for the attempt that just finished; never fail the poll.

        Polling is how a UI or an ATS learns a build ended, so sealing is best
        effort here: a transport error while hashing must not turn a completed
        build into an error response. The seal stays missing and
        :meth:`build_evidence` keeps reporting it as missing.
        """
        try:
            self.seal_job_evidence(job_id)
        except Exception:
            logger.exception("Build evidence sealing failed for job %s", job_id)
        current = self.store.get_job(job_id)
        return current or job

    def tail_log(self, job_id: str, lines: int = 200) -> str:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if not job.get("remote_log_path"):
            return ""
        server = self._with_runtime_password(self._get_server(job["server_id"]), self._runtime_passwords.get(job_id))
        return self._backend(server).tail_log(server=server, log_path=job["remote_log_path"], lines=lines)

    def read_log_page(
        self,
        job_id: str,
        *,
        byte_offset: int = 0,
        byte_limit: int = BUILD_LOG_PAGE_MAX_BYTES,
        expected_generation: int | None = None,
        include_digest: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Read one exact byte page of the job's own build log for incremental follow.

        Only the job's stored ``remote_log_path`` is opened, so callers cannot
        choose a path. Pages are base64 of the stored bytes, and the coverage
        window is the resume contract: a log that may still grow reports
        ``source_complete=false`` with an exact ``next_offset`` even at the
        current EOF, so a follower never mistakes partial output for a complete
        log.

        The attempt is fenced twice: ``expected_generation`` is compared before
        any file access, and the generation, the stored log path and the file
        identity are checked again after the page, so bytes are never returned
        for an attempt that ended or for a log that shrank or was replaced under
        the read (typed conflict, restart from offset 0). ``source_complete``
        requires the launcher's ``.done`` marker, which it writes only after the
        log redirect closed; an idle running log therefore never counts as
        final. ``include_digest`` hashes the whole log only once it closed,
        reusing the verified digest for a stable local descriptor. Remote
        streams without strong identity still serve the page from the hashed pass.

        Identity is only as strong as the transport: a local log is compared by
        inode/device and by the open handle's mtime/ctime, which catches a
        same-size rewrite in place, while SFTP reports no inode and no ctime and
        its mtime has server granularity (commonly one second). A remote log
        rewritten in place within one timestamp tick is therefore not detectable
        by metadata; that is why a digest request never re-reads the file to
        rebuild the page.
        """
        if byte_offset < 0 or not 1 <= byte_limit <= BUILD_LOG_PAGE_MAX_BYTES:
            raise ValueError("invalid build log byte page window")
        if expected_sha256 is not None:
            expected_sha256 = expected_sha256.lower()
            if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
                raise ValueError("invalid build log SHA-256")
            include_digest = True
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        generation = int(job.get("attempt_generation") or 0)
        if expected_generation is not None and int(expected_generation) != generation:
            raise BuildLogPageConflictError(
                f"构建日志执行代次已变化（expected {int(expected_generation)}, current {generation}）"
            )
        terminal = job["status"] in TERMINAL_JOB_STATUSES
        log_path = str(job.get("remote_log_path") or "")
        if not log_path:
            read = LogPageRead(
                page=self._empty_log_page(byte_offset, byte_limit),
                absent=_absent_log_reason(job),
            )
        else:
            server = self._with_runtime_password(
                self._get_server(job["server_id"]),
                self._runtime_passwords.get(job_id),
            )
            done_path = build_log_markers(job_id, log_path)[1]
            try:
                with self._backend(server).open_log(
                    server=server, path=log_path, done_path=done_path,
                ) as handle:
                    read = self._read_log_page(
                        handle,
                        byte_offset=byte_offset,
                        byte_limit=byte_limit,
                        include_digest=include_digest,
                        closed_job=terminal,
                        owner_id=str(job.get("owner") or ""),
                    )
            except BuildFileMissingError:
                if byte_offset:
                    raise BuildLogPageConflictError(
                        f"构建任务的日志文件已消失（offset {byte_offset}），请从 offset 0 重新读取"
                    ) from None
                read = LogPageRead(
                    page=self._empty_log_page(0, byte_limit), absent="log_file_missing",
                )
        current = self._revalidate_attempt(job_id, generation, log_path)
        terminal = str(current.get("status") or "") in TERMINAL_JOB_STATUSES
        if read.absent:
            final = False
            state = LOG_STATE_MISSING if terminal else LOG_STATE_PENDING
            reason = read.absent
        elif read.closed and terminal:
            final, state, reason = True, LOG_STATE_FINAL, ""
        else:
            final = False
            state = LOG_STATE_WRITING
            reason = "log_not_final" if terminal else ""
        if expected_sha256 is not None and (
            not final or read.page.get("sha256") != expected_sha256
        ):
            raise BuildLogPageConflictError(
                "构建日志摘要不匹配或日志未封存，请从 offset 0 重新读取"
            )
        return {
            **_apply_page_completeness(read.page, complete=final),
            "status": str(current.get("status") or ""),
            "attempt_generation": generation,
            "log_state": state,
            "log_reason": reason,
            "digest_requested": bool(include_digest),
        }

    def _read_log_page(
        self,
        handle: BuildLogHandle,
        *,
        byte_offset: int,
        byte_limit: int,
        include_digest: bool,
        closed_job: bool,
        owner_id: str,
    ) -> LogPageRead:
        """Read and verify one page from an already authorized log handle.

        The handle is fingerprinted before and after the read, so damage the
        transport can report becomes a resume conflict instead of bytes a
        follower would stitch onto earlier pages. ``closed`` comes from the
        launcher's marker, never from two equal stats: an idle build can append.
        A closed log therefore rejects any observed size or timestamp change,
        while a running log accepts appends. When a digest is requested for a
        closed log, local descriptors share the verified digest cache, while
        weak remote identities still use a single hashed and spooled pass.
        """
        stream = handle.stream
        before = handle.version
        if before.path_matches_handle is False:
            raise BuildLogPageConflictError("构建日志已被替换，请从 offset 0 重新读取")
        if byte_offset > before.size:
            raise BuildLogPageConflictError(
                f"请求的日志偏移超出当前大小（offset {byte_offset}, size {before.size}）"
            )
        closed = False
        try:
            closed = handle.is_closed() if closed_job else False
            if include_digest and closed and handle.local_identity and owner_id:
                page = verified_evidence_file_page(
                    stream, owner_id=owner_id, offset=byte_offset, limit=byte_limit,
                )
            elif include_digest and closed:
                if handle.revalidate().size != before.size:
                    raise BuildLogPageConflictError(
                        "构建日志在摘要读取前发生变化，请从 offset 0 重新读取"
                    )
                with _digest_spool(stream) as (digest, spool, spooled):
                    if spooled != before.size:
                        raise BuildLogPageConflictError(
                            "构建日志在摘要读取期间发生变化，请从 offset 0 重新读取"
                        )
                    # The page is a slice of the spooled bytes, never a second
                    # read of a file that may have changed since hashing.
                    page = evidence_byte_page(
                        spool, offset=byte_offset, limit=byte_limit,
                        sha256=digest, source_complete=False,
                    )
            else:
                page = evidence_byte_page(
                    stream, offset=byte_offset, limit=byte_limit,
                    sha256=None, source_complete=False,
                )
        except EvidenceFileChangedError as exc:
            raise BuildLogPageConflictError(
                "构建日志在本页读取期间被替换或改写，请从 offset 0 重新读取"
            ) from exc
        except OSError as exc:
            # The window this page was supposed to serve, so a shrunken source
            # is reported as a resume conflict rather than a bare transport error.
            intended_end = min(byte_offset + byte_limit, before.size)
            raise self._page_read_failure(handle, exc, covered_end=intended_end) from exc
        coverage = page["coverage"]
        after = handle.revalidate()
        conflict = _log_source_conflict(
            before, after, covered_end=coverage["end"], closed=closed
        )
        if conflict:
            raise BuildLogPageConflictError(conflict)
        return LogPageRead(page=page, closed=closed)

    @staticmethod
    def _page_read_failure(
        handle: BuildLogHandle, exc: OSError, *, covered_end: int
    ) -> BuildExecutionError:
        """Classify a failed page read as a resume conflict or a transport error."""
        conflict = _log_source_conflict(
            handle.version, handle.revalidate(), covered_end=covered_end
        )
        return BuildLogPageConflictError(conflict) if conflict else BuildExecutionError(
            f"读取构建日志失败：{exc}"
        )

    def _empty_log_page(self, byte_offset: int, byte_limit: int) -> dict[str, Any]:
        """Empty page for a log that has no readable content right now."""
        if byte_offset:
            raise BuildLogPageConflictError(
                f"请求的日志偏移超出当前大小（offset {byte_offset}, size 0）"
            )
        return evidence_byte_page(
            io.BytesIO(b""), offset=0, limit=byte_limit,
            sha256=None, source_complete=False,
        )

    def _revalidate_attempt(
        self, job_id: str, generation: int, log_path: str
    ) -> dict[str, Any]:
        """Re-read the job so no page can describe an attempt that just ended."""
        current = self.store.get_job(job_id)
        if not current:
            raise BuildNotFoundError("Build job not found")
        if (
            int(current.get("attempt_generation") or 0) != generation
            or str(current.get("remote_log_path") or "") != log_path
        ):
            raise BuildLogPageConflictError(
                "构建任务在本页读取期间切换了执行代次或日志文件，请从 offset 0 重新读取"
            )
        return current

    @staticmethod
    def _pin_workspace_manifest(
        source_id: str, revision: str, workspace: str, server: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Pin the checkout the build will compile, with its host and account.

        The pin records the Git objects of the workspace *the job builds in*
        plus the environment they were read from: a local backend reads the
        Controller filesystem, an SSH backend reads the build host over the
        source's own configured connection. The build server and the SDK source
        must name the same connection *before* that read happens, so a
        divergent deployment is refused without contacting either host. The
        read itself keeps the audited SSH transport and its host-key check.
        """
        if not str(source_id or "").strip():
            return None
        from features.sdk import (
            SourceProviderError,
            pin_workspace_manifest,
        )

        try:
            return pin_workspace_manifest(
                source_id.strip(), revision, workspace=workspace,
                expected_binding=BuildService._expected_workspace_binding(workspace, server),
            )
        except SourceProviderError as exc:
            raise BuildExecutionError(f"无法固定 SDK 工作区 manifest 版本：{exc}") from exc

    @staticmethod
    def _expected_workspace_binding(workspace: str, server: dict[str, Any]) -> dict[str, Any]:
        from features.sdk import BINDING_KIND_LOCAL, BINDING_KIND_SSH, workspace_binding

        if server.get("backend") == "local":
            return workspace_binding(kind=BINDING_KIND_LOCAL, workspace=workspace)
        if server.get("backend") == "ssh":
            host, port, username = BuildService._server_connection(server)
            return workspace_binding(
                kind=BINDING_KIND_SSH, workspace=workspace, host=host, port=port, username=username,
            )
        raise BuildExecutionError("构建后端不支持校验 SDK 工作区来源")

    @staticmethod
    def _server_connection(server: dict[str, Any]) -> tuple[str, int, str]:
        """The ``(host, port, username)`` a build server connects with."""
        try:
            return (
                str(server.get("host") or "").strip(),
                int(server.get("port") or 22),
                str(server.get("username") or "").strip(),
            )
        except (TypeError, ValueError) as exc:
            raise BuildExecutionError("构建服务器连接参数无法用于工作区绑定校验") from exc

    def _recheck_workspace_manifest(
        self, claimed: dict[str, Any], workspace: str, server: dict[str, Any],
    ) -> None:
        """Re-check the recorded workspace pin against the environment now.

        A queued job can be promoted long after creation, on a host that changed
        in between. The recorded pin is resolved again in the same host and
        directory before the launch command runs; a manifest that moved or a
        pin taken elsewhere fails the attempt instead of compiling an
        unrecorded tree. Only a job that never named an SDK source is exempt:
        a job that declared one but cannot show its pin must not start.
        """
        source_id = str(claimed.get("sdk_source_id") or "").strip()
        recorded: Any
        try:
            recorded = json.loads(claimed.get("manifest_json") or "{}")
        except json.JSONDecodeError:
            recorded = None
        if not source_id:
            if isinstance(recorded, dict) and recorded:
                raise BuildExecutionError(
                    "构建任务记载了工作区 manifest 却没有声明 SDK 源，"
                    "无法在启动前复核来源"
                )
            return
        if not isinstance(recorded, dict) or not recorded:
            raise BuildExecutionError(
                "构建任务声明了 SDK 源但缺少工作区 manifest 记载，"
                "无法在启动前复核来源；请重建该任务"
            )
        from features.sdk import manifest_conflict, workspace_binding_conflict

        current_pin = self._pin_workspace_manifest(
            source_id, str(claimed.get("sdk_revision") or ""), workspace, server,
        ) or {}
        mismatch = (
            workspace_binding_conflict(recorded, current_pin)
            or manifest_conflict(recorded, current_pin)
        )
        if mismatch:
            raise BuildExecutionError(f"构建前工作区来源复核失败：{mismatch}")

    def _seal_artifacts(self, job_id: str, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record the SHA-256 of every artifact the job reported.

        The digest is taken from the bytes the server serves, in the same
        streamed pass that would be handed to a reader, so the recorded value
        describes the published artifact rather than a later second read. An
        artifact that cannot be read keeps its record without a digest; nothing
        is invented for it.
        """
        sealed: list[dict[str, Any]] = []
        for item in artifacts or []:
            record = dict(item) if isinstance(item, dict) else {}
            path = str(record.get("path") or "")
            if not path or sealed_digest(record):
                sealed.append(record)
                continue
            try:
                with self.open_build_artifact(job_id, path) as (stream, _size):
                    record["sha256"] = sha256_stream(stream)
            except (BuildExecutionError, BuildNotFoundError, OSError):
                logger.info("Build artifact digest unavailable for job %s path %s", job_id, path)
            sealed.append(record)
        return sealed

    def _seal_log(
        self, job_id: str, job: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Seal the final log digest once the attempt reached a terminal state.

        A digest request on a closed log is exactly the follower contract used
        for incremental paging, so the seal reuses it instead of reading the
        log a second way. A log that never closed (or no longer matches the
        attempt) yields no seal, and the job stays without one.
        """
        try:
            page = self.read_log_page(
                job_id,
                byte_offset=0,
                byte_limit=1,
                expected_generation=int(job.get("attempt_generation") or 0),
                include_digest=True,
            )
        except (BuildLogPageConflictError, BuildExecutionError, BuildNotFoundError, ValueError):
            logger.info("Build log seal skipped for job %s", job_id)
            return None
        coverage = page.get("coverage") or {}
        digest = str(page.get("sha256") or "")
        # Only a closed log has a final digest; a page of a log that may still
        # grow would seal bytes that no longer describe the whole log.
        if not coverage.get("source_complete"):
            return None
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            return None
        return {
            "sha256": digest,
            "size": int(coverage.get("total") or 0),
            "sealed_at": str(job.get("finished_at") or utc_now_iso()),
            "attempt_generation": int(job.get("attempt_generation") or 0),
        }

    def seal_job_evidence(self, job_id: str) -> dict[str, Any]:
        """Seal artifact digests and the final log digest for one finished job.

        Only a terminal attempt can be sealed, and each seal is written under
        that attempt's generation fence, so a late caller can never label a
        newer attempt with older evidence.
        """
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] not in TERMINAL_JOB_STATUSES:
            raise BuildExecutionError("Build job has not finished; evidence cannot be sealed yet")
        decorated = self._decorate_job(job)
        artifacts = decorated.get("artifacts") or []
        if job["status"] == JOB_COMPLETED:
            artifacts = self._seal_artifacts(job_id, artifacts)
        # Do not silently replace a previously recorded final log digest on
        # retry. A changed log is not new evidence of this same attempt.
        previous_seal = decorated.get("log_seal") or {}
        seal = None if previous_seal else self._seal_log(job_id, job)
        updates: dict[str, Any] = {}
        if artifacts != decorated.get("artifacts"):
            updates["artifact_json"] = json.dumps(
                artifacts, ensure_ascii=False, separators=(",", ":"),
            )
        if seal is not None:
            updates["log_seal_json"] = json.dumps(
                seal, ensure_ascii=False, separators=(",", ":"),
            )
        if updates:
            updated = self.store.update_job(
                job_id,
                expected_generation=int(job.get("attempt_generation") or 0),
                expected_token=str(job.get("execution_token") or "") or None,
                **updates,
            )
            if updated:
                job = updated
        return self.build_evidence(job_id)

    def build_evidence(self, job_id: str) -> dict[str, Any]:
        """Compile events, sealed digests and the workspace pin of one job.

        This is the read side of the same records: it reports what was sealed
        and what is still missing instead of asserting a provenance verdict.
        """
        job = self._decorate_job(self._require_job(job_id))
        artifacts, missing = artifact_evidence(job.get("artifacts") or [])
        manifest = job.get("manifest") or {}
        log_seal = job.get("log_seal") or {}
        return {
            "job_id": job["id"],
            "status": job.get("status", ""),
            "attempt_generation": int(job.get("attempt_generation") or 0),
            "events": compile_events(job, log_seal=log_seal or None),
            "manifest": manifest,
            "log_seal": log_seal,
            "artifacts": artifacts,
            "missing": list(missing),
            "device_binding": self._device_binding(manifest, artifacts),
        }

    @staticmethod
    def _device_binding(
        manifest: dict[str, Any], artifacts: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """What is needed to bind this build to a device version, and whether it is.

        Matching a device is a separate authorized read of that device, so this
        reports the build side only. A missing pin or digest keeps the binding
        unresolved rather than claiming a fingerprint belongs to this build.
        The published manifest only says that a workspace/environment binding
        was recorded and what shape it has: host, account and directory stay
        internal, and no field here asserts that this build ran, compiled that
        tree, or reached any device.
        """
        fingerprint = str(manifest.get("build_fingerprint") or "")
        missing = []
        if not manifest.get("manifest_commit"):
            missing.append("pinned SDK workspace manifest")
        if not artifacts:
            missing.append("sealed artifact digest")
        missing.append("verified build workspace and authenticated device measurement")
        return {
            "build_fingerprint": fingerprint,
            "binding_ready": False,
            "missing": missing,
        }

    def _require_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        return job

    def bind_device_version(
        self, job_id: str, device_version: dict[str, str]
    ) -> dict[str, Any]:
        """Compare a caller-reported fingerprint against the sealed build output.

        A string match cannot attest which physical device or source checkout
        produced the observed values.
        """
        job = self._decorate_job(self._require_job(job_id))
        if job.get("status") != JOB_COMPLETED:
            raise BuildEvidenceError("Build job is not completed")
        artifacts = job.get("artifacts") or []
        fingerprint_record = fingerprint_artifact(artifacts)
        if fingerprint_record is None:
            raise BuildEvidenceError(
                "构建产物中没有 build.prop/指纹文件，无法与设备版本比对",
                missing=("build fingerprint artifact",),
            )
        digest = sealed_digest(fingerprint_record)
        if not digest:
            raise BuildEvidenceError(
                "构建指纹产物尚未封存摘要，请先封存构建证据",
                missing=("sealed build fingerprint artifact digest",),
            )
        fingerprint_version = self._read_artifact_version(
            job_id, str(fingerprint_record["path"]), expected_sha256=digest,
        )
        build_fingerprint = str(fingerprint_version.get("build_fingerprint") or "")
        matched = device_binding_matches(device_version, build_fingerprint)
        if not matched:
            raise BuildEvidenceError(
                "设备指纹与构建产物指纹不一致（构建 "
                f"{build_fingerprint or 'unknown'}，设备 "
                f"{device_version.get('build_fingerprint') or 'unknown'}）",
                conflict=True,
            )
        return {
            "job_id": job_id,
            "attempt_generation": int(job.get("attempt_generation") or 0),
            "build_fingerprint": build_fingerprint,
            "device_version": device_version,
            "matched": True,
            "artifact_sha256": digest,
            "observation_source": "caller_reported",
            "verdict": "unknown",
        }

    def _read_artifact_version(self, job_id: str, path: str, *, expected_sha256: str) -> dict[str, str]:
        """Read the version fields out of the build's own fingerprint artifact."""
        with self.open_build_artifact(job_id, path) as (stream, size):
            if size > MAX_BUILD_PROP_BYTES:
                raise BuildEvidenceError(
                    "构建指纹产物超出可解析上限", missing=("parseable build fingerprint",)
                )
            body = stream.read(size + 1)
        if len(body) != size or hashlib.sha256(body).hexdigest() != expected_sha256:
            raise BuildEvidenceError("构建指纹产物与封存摘要不一致", conflict=True)
        version = parse_build_prop_version(body.decode("utf-8", errors="replace"))
        if not version.get("build_fingerprint"):
            raise BuildEvidenceError(
                "构建指纹产物未声明 ro.build.fingerprint，无法绑定设备",
                missing=("ro.build.fingerprint in build output",),
            )
        return version

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] in TERMINAL_JOB_STATUSES:
            self._runtime_passwords.pop(job_id)
            return self._decorate_job(job)
        if job["status"] == JOB_QUEUED:
            # A queued job needs no connection, even if its server was removed.
            job = self.store.update_job(
                job_id, expected_status=JOB_QUEUED,
                status=JOB_CANCELLED, finished_at=utc_now_iso(),
            )
            if not job:
                raise BuildNotFoundError("Build job not found")
            if job["status"] in TERMINAL_JOB_STATUSES:
                self._runtime_passwords.pop(job_id)
                return self._decorate_job(job)
        if not job.get("remote_session"):
            job = self._recover_launch(job)
            if job["status"] in TERMINAL_JOB_STATUSES:
                return self._decorate_job(job)
            if not job.get("remote_session"):
                raise BuildExecutionError("构建任务正在启动，远端会话尚未就绪，请稍后重试取消")
        server = self._with_runtime_password(self._get_server(job["server_id"]), self._runtime_passwords.get(job_id))
        self._backend(server).cancel(server=server, session=job["remote_session"])
        current = self.store.get_job(job_id)
        if not current:
            raise BuildNotFoundError("Build job not found")
        if current["status"] in TERMINAL_JOB_STATUSES:
            self._runtime_passwords.pop(job_id)
            return self._decorate_job(current)
        self.store.mark_cancel_requested(job_id)
        return self.poll_job(job_id)

    def set_job_password(self, job_id: str, server_password: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if server_password and job["status"] not in TERMINAL_JOB_STATUSES:
            self._runtime_passwords.set(job_id, server_password)
        return self._decorate_job(job)

    @contextmanager
    def open_build_artifact(
        self,
        job_id: str,
        path: str,
        *,
        automation_run_id: str | None = None,
    ) -> Iterator[tuple[Any, int]]:
        """Stream one artifact of a completed build job as (binary stream, size).

        Only paths the job itself reported as artifacts are readable, and the
        opened file must still have the size that record registered (a record
        without a usable size is read at its present size). ``automation_run_id``
        requires the job to be bound to exactly that run: a build the ATS never
        created, or one another run owns, is refused. ``None`` keeps the
        internal opening that carries no ATS check.

        The job read here is the authorization snapshot. Whenever this context
        exits without an exception — including an early return — the job is read
        again and must still be the same completed attempt: status, attempt
        generation, run binding and artifact record. A reader that publishes
        what it read therefore publishes only after this check, and a reader's
        own exception propagates unchanged.
        """
        job = self.get_job(job_id)
        if job.get("status") != JOB_COMPLETED:
            raise BuildExecutionError("Build job is not completed")
        if automation_run_id is not None:
            owner = str(job.get("automation_run_id") or "")
            if not owner:
                raise BuildExecutionError("Build job is not bound to an automation run")
            if owner != str(automation_run_id):
                raise BuildExecutionError("Build job belongs to another automation run")
        record = _listed_artifact(job.get("artifacts"), str(path))
        if record is None:
            raise BuildExecutionError("Selected artifact is not part of the completed build job")
        registered_size = _recorded_artifact_size(record)
        server = self._with_runtime_password(
            self._get_server(job["server_id"]),
            self._runtime_passwords.get(job_id),
        )
        with self._backend(server).open_artifact(server=server, path=str(path)) as (
            stream,
            size,
        ):
            if registered_size is not None and size != registered_size:
                raise BuildArtifactConflictError(
                    "Build artifact no longer has the size the completed job "
                    f"recorded (recorded {registered_size}, found {size})"
                )
            yield stream, size
        self._revalidate_artifact_source(job_id, job, str(path), record)

    def _revalidate_artifact_source(
        self,
        job_id: str,
        snapshot: dict[str, Any],
        path: str,
        record: dict[str, Any],
    ) -> None:
        """Refuse an artifact read whose authorizing job changed before it ended.

        Every compared value is the one the row actually holds, so a job
        written before attempt generations were recorded compares as absent on
        both reads instead of being matched against a default that was never
        stored. A run binding or artifact record that appeared during the read
        is a change like any other.
        """
        current = self.get_job(job_id)
        if current.get("status") != JOB_COMPLETED:
            raise BuildArtifactConflictError(
                "Build job left the completed state while its artifact was being read"
            )
        if current.get("attempt_generation") != snapshot.get("attempt_generation"):
            raise BuildArtifactConflictError(
                "Build job changed attempt generation while its artifact was being read"
            )
        if str(current.get("automation_run_id") or "") != str(
            snapshot.get("automation_run_id") or ""
        ):
            raise BuildArtifactConflictError(
                "Build job changed its automation run binding while its artifact "
                "was being read"
            )
        if _listed_artifact(current.get("artifacts"), path) != record:
            raise BuildArtifactConflictError(
                "Build job changed its artifact record while the artifact was "
                "being read"
            )

    def discover_workspaces(self, server_id: str, server_password: str = "", base_dir: str = "") -> list[str]:
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        configured_root = str(server.get("workspace_root") or "").strip()
        root = validate_workspace(base_dir.strip() or configured_root, configured_root)
        backend = self._backend(server)
        command = (
            f"find {shlex.quote(root)} -maxdepth 1 -mindepth 1 -type d "
            r"\( -name '*Android*' -o -name '*android*' \) -printf '%f\n' "
        )
        code, out, err = backend._run(server, command, timeout=30)
        if code != 0:
            raise BuildExecutionError(err or out or "failed to discover SDK directories")
        return sorted(line.strip() for line in out.splitlines() if line.strip())

    def discover_lunch_options(
        self,
        server_id: str,
        workspace: str,
        server_password: str = "",
        force_refresh: bool = False,
    ) -> list[str]:
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        workspace = validate_workspace(workspace, str(server.get("workspace_root") or ""))
        cache_key = (server_id, workspace)
        if force_refresh:
            self._lunch_options_cache.invalidate(cache_key)
        else:
            cached = self._lunch_options_cache.get(cache_key)
            if cached is not None:
                return list(cached)

        def remember(options: list[str]) -> list[str]:
            self._lunch_options_cache.set(cache_key, list(options))
            return options

        backend = self._backend(server)
        # Rockchip Android trees register the SDK-specific products below
        # device/rockchip (and occasionally vendor/rockchip). Reading those
        # declarations is much faster and more precise than asking Soong for
        # COMMON_LUNCH_CHOICES, which also includes dozens of generic AOSP
        # products that are not useful firmware targets for this SDK.
        rockchip_products_command = (
            f"cd {shlex.quote(workspace)} && "
            "timeout 12s bash --noprofile --norc -c '"
            "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
            "{ find device/rockchip -type f -name AndroidProducts.mk -exec "
            "grep -hEo \"[A-Za-z0-9_.-]+-(userdebug|user|eng)\" {} + 2>/dev/null; "
            "find vendor/rockchip -type f -name AndroidProducts.mk -exec "
            "grep -hEo \"[A-Za-z0-9_.-]+-(userdebug|user|eng)\" {} + 2>/dev/null; "
            "} 2>/dev/null | sort -u; "
            "printf \"__GMS_LUNCH_END__\\n\"'"
        )
        rockchip_code, rockchip_out, _rockchip_err = backend._run(
            server,
            rockchip_products_command,
            timeout=15,
        )
        if rockchip_code == 0:
            options = self._parse_scoped_lunch_options(rockchip_out)
            if options:
                return remember(options)

        # Rockchip 的 rkbuild_lunch 会在 COMMON_LUNCH_CHOICES 之上再按当前
        # SDK/板级配置生成菜单。优先解析该菜单，避免把源码树中的通用产品
        # 全部展示成可用于当前 SDK 的选项。命令运行在独立 shell 中，即使
        # stdin EOF 触发了默认项，也不会污染后续构建环境。
        rkbuild_command = (
            f"cd {shlex.quote(workspace)} && "
            "timeout 35s bash --noprofile --norc -c '"
            "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
            "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; "
            "else exit 3; fi; "
            "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
            "if declare -F rkbuild_lunch >/dev/null 2>&1; then "
            "rkbuild_lunch </dev/null 2>&1 || true; fi; "
            "printf \"__GMS_LUNCH_END__\\n\""
            "'"
        )
        rkbuild_code, rkbuild_out, _rkbuild_err = backend._run(
            server,
            rkbuild_command,
            timeout=45,
        )
        if rkbuild_code == 0:
            options = self._parse_scoped_lunch_options(rkbuild_out)
            if options:
                return remember(options)

        # 标准 Android 源码没有 rkbuild_lunch，回退到 envsetup 为当前源码树
        # 计算出的 COMMON_LUNCH_CHOICES，并用哨兵隔离 shell/profile 噪声。
        discover_command = (
            f"cd {shlex.quote(workspace)} && "
            "timeout 60s bash --noprofile --norc -c '"
            "unset TARGET_PRODUCT TARGET_RELEASE TARGET_BUILD_VARIANT TARGET_BUILD_APPS; "
            "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
            "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; "
            "else exit 3; fi; "
            "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
            "if command -v get_build_var >/dev/null 2>&1; then "
            "get_build_var COMMON_LUNCH_CHOICES 2>/dev/null | tr \" \" \"\\n\"; fi; "
            "printf \"__GMS_LUNCH_END__\\n\""
            "'"
        )
        code, out, err = backend._run(server, discover_command, timeout=75)
        if code != 0:
            detail = (err or "").strip().splitlines()[-1:] or [""]
            raise BuildExecutionError(f"读取 {workspace} 的 lunch 选项失败{': ' + detail[0][:240] if detail[0] else ''}")
        options = self._parse_scoped_lunch_options(out)
        if options:
            return remember(options)

        fallback_command = (
            f"cd {shlex.quote(workspace)} && "
            "bash --noprofile --norc -c '"
            "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
            "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; fi; "
            "if command -v get_build_var >/dev/null 2>&1; then "
            "TARGET_BUILD_APPS= TARGET_PRODUCT= TARGET_RELEASE= TARGET_BUILD_VARIANT= get_build_var COMMON_LUNCH_CHOICES 2>/dev/null | tr \" \" \"\\n\"; "
            "fi; "
            "grep -R --include=\"AndroidProducts.mk\" -hE \"^[[:space:]]*[A-Za-z0-9_.-]+-(userdebug|user|eng)[[:space:]]*(\\\\\\\\)?$\" device vendor 2>/dev/null || true"
            "'"
        )
        code, fallback_out, fallback_err = backend._run(server, fallback_command, timeout=120)
        if code != 0:
            raise BuildExecutionError(fallback_err or fallback_out or "failed to discover lunch options")
        options = self._parse_lunch_options(fallback_out)
        if not options:
            logger.warning("No lunch options discovered for workspace %s", workspace)
            raise BuildExecutionError(f"源码目录 {workspace} 未发现可用 lunch 选项，请检查 envsetup 和 AndroidProducts.mk")
        return remember(options)

    @classmethod
    def _parse_scoped_lunch_options(cls, output: str) -> list[str]:
        match = re.search(
            r"^__GMS_LUNCH_BEGIN__\s*$([\s\S]*?)^__GMS_LUNCH_END__\s*$",
            output or "",
            flags=re.MULTILINE,
        )
        return cls._parse_lunch_options(match.group(1)) if match else []

    @staticmethod
    def _parse_lunch_options(output: str) -> list[str]:
        options: list[str] = []
        seen: set[str] = set()
        patterns = [
            re.compile(r"^\s*\d+[\).]\s*([A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+)\s*$"),
            re.compile(r"^\s*[-*]\s*([A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+)\s*$"),
            re.compile(r"\b([A-Za-z0-9_.-]+-(?:user|userdebug|eng))\b"),
        ]
        lines = (output or "").splitlines()
        if any("Lunch menu" in line for line in lines):
            scoped: list[str] = []
            in_menu = False
            for line in lines:
                if "Lunch menu" in line:
                    in_menu = True
                    continue
                if in_menu and "Which would you like" in line:
                    break
                if in_menu:
                    scoped.append(line)
            lines = scoped

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            for pattern in patterns:
                match = pattern.search(line)
                if not match:
                    continue
                value = match.group(1).strip()
                if not re.search(r"-(?:userdebug|user|eng)$", value):
                    continue
                if value and value not in seen:
                    seen.add(value)
                    options.append(value)
                break
        return options[:200]

    def _get_server(self, server_id: str) -> dict[str, Any]:
        server = self.config.get_server(server_id)
        if not server:
            raise BuildNotFoundError(f"Build server not found: {server_id}")
        return server

    def _get_template(self, template_id: str) -> dict[str, Any]:
        template = self.config.get_template(template_id)
        if not template:
            raise BuildNotFoundError(f"Build template not found: {template_id}")
        if not template.get("enabled", True):
            raise BuildExecutionError("Build template is disabled")
        return template

    def _backend(self, server: dict[str, Any]):
        return self.backends.get(str(server.get("backend") or "ssh")) or self.backends["ssh"]

    @staticmethod
    def _with_runtime_password(server: dict[str, Any], password: str = "") -> dict[str, Any]:
        if not password:
            return server
        updated = dict(server)
        updated["auth"] = {"type": "runtime_password", "password": password}
        return updated

    @staticmethod
    def _public_server(server: dict[str, Any]) -> dict[str, Any]:
        public = dict(server)
        public.pop("gerrit_fetch_base", None)
        if isinstance(public.get("auth"), dict):
            public["auth"] = {"type": public["auth"].get("type", "")}
        return public

    @staticmethod
    def _public_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
        """Publish the manifest pin without its internal host/path binding.

        The stored row keeps the host, account and directory digest needed to
        re-check the workspace before a launch; callers of the job/evidence API
        only learn that a binding was recorded and what shape it has. Nothing
        here says the build compiled, ran, or matched a device.
        """
        from features.sdk import public_workspace_binding

        published = dict(manifest or {})
        binding = published.get("workspace_binding")
        if isinstance(binding, dict) and "recorded" in binding:
            # Already the public shape (an inner caller decorated first): keep
            # it instead of degrading it a second time.
            return published
        published["workspace_binding"] = public_workspace_binding(binding)
        return published

    @staticmethod
    def _decorate_job(job: dict[str, Any]) -> dict[str, Any]:
        """Job row as returned to callers: parsed fields, public manifest."""
        decorated = dict(job)
        try:
            decorated["parameters"] = json.loads(job.get("parameters_json") or "{}")
        except json.JSONDecodeError:
            decorated["parameters"] = {}
        try:
            decorated["artifacts"] = json.loads(job.get("artifact_json") or "[]")
        except json.JSONDecodeError:
            decorated["artifacts"] = []
        for field, default in (("manifest", "{}"), ("log_seal", "{}")):
            try:
                value = json.loads(job.get(f"{field}_json") or default)
            except json.JSONDecodeError:
                value = {}
            decorated[field] = value if isinstance(value, dict) else {}
        if decorated["manifest"]:
            decorated["manifest"] = BuildService._public_manifest(decorated["manifest"])
        raw_patch_receipt = decorated.pop("patch_receipt_json", "")
        if raw_patch_receipt:
            decorated["manifest"]["applied_gerrit_patch"] = json.loads(raw_patch_receipt)
        # The raw column keeps the internal host/account/directory binding and
        # is not part of the published job; ``manifest`` above is the public
        # view of the same record.
        decorated.pop("manifest_json", None)
        return decorated
