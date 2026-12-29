from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from features.build.convergence_patch import (
    normalize_convergence_patches,
    prepare_convergence_patch_build,
)
from features.build.discovery import (
    discover_lunch_options as _discover_lunch_options,
)
from features.build.discovery import (
    discover_workspaces as _discover_workspaces,
)
from features.build.discovery import (
    parse_lunch_options as _parse_lunch_options_impl,
)
from features.build.discovery import (
    parse_scoped_lunch_options as _parse_scoped_lunch_options_impl,
)
from features.build.evidence_reconcile import (
    EVIDENCE_SEAL_MAX_ATTEMPTS,
    BuildEvidenceReconciler,
    evidence_seal_update,
)
from features.build.executor import (
    BuildExecutionError,
    BuildFileMissingError,
    BuildLogHandle,
    LocalBuildBackend,
    SshTmuxBuildBackend,
    build_command_from_template,
    build_log_markers,
    validate_workspace,
)
from features.build.gerrit_workspace import (
    PREFLIGHT_SSH_TIMEOUT_SECONDS,
    compatibility_receipt,
    gerrit_fetch_base,
    isolated_workspace,
    patch_artifact_patterns,
    patch_compatibility_command,
    patch_identities,
    patch_project_requests,
    prepare_inplace_patch_build,
    prepare_patch_build,
)
from features.build.log_archive import BuildLogArchive
from features.build.models import (
    JOB_CANCELLED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    TERMINAL_JOB_STATUSES,
    BuildJobCreateRequest,
    build_environment_policy,
)
from features.build.projection import (
    BuildArtifactConflictError,
    BuildLogPageConflictError,
    BuildNotFoundError,
    LogPageRead,
)
from features.build.projection import (
    absent_log_reason as _absent_log_reason,
)
from features.build.projection import (
    apply_page_completeness as _apply_page_completeness,
)
from features.build.projection import (
    decorate_job as _decorate_job_impl,
)
from features.build.projection import (
    digest_spool as _digest_spool,
)
from features.build.projection import (
    listed_artifact as _listed_artifact,
)
from features.build.projection import (
    log_source_conflict as _log_source_conflict,
)
from features.build.projection import (
    public_manifest as _public_manifest_impl,
)
from features.build.projection import (
    public_server as _public_server_impl,
)
from features.build.projection import (
    recorded_artifact_size as _recorded_artifact_size,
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
from foundation.observability.timestamps import elapsed_seconds
from foundation.observability.timestamps import utc_iso as utc_now_iso
from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.storage.cache import TTLCache
from foundation.storage.files import (
    EvidenceFileChangedError,
    evidence_byte_page,
    sha256_file,
    verified_evidence_file_page,
)


logger = logging.getLogger(__name__)
# Allow an interrupted SSH launch time to settle before checking its result.
_BUILD_LAUNCH_RECOVERY_SECONDS = 120
# One incremental build-log page never exceeds this many raw bytes (262144).
BUILD_LOG_PAGE_MAX_BYTES = 262144
# Whether the log can still receive bytes: a follower needs this apart from the
# job status, because a terminal job may have no log at all and a log may still
# be flushing after the build itself finished.
LOG_STATE_PENDING = "pending"
LOG_STATE_WRITING = "writing"
LOG_STATE_FINAL = "final"
LOG_STATE_MISSING = "missing"


def _artifact_record_compatible(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Allow monotonic SHA-256 sealing during a read; reject any other change."""
    if before == after:
        return True
    if before.get("sha256"):
        return False
    sealed = str(after.get("sha256") or "")
    if not re.fullmatch(r"[a-f0-9]{64}", sealed):
        return False
    return {k: v for k, v in before.items() if k != "sha256"} == {
        k: v for k, v in after.items() if k != "sha256"
    }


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
        self._log_archive = BuildLogArchive(store.db_path.parent / "logs")
        self._evidence_reconciler = BuildEvidenceReconciler(self)

    @staticmethod
    def new_job_id() -> str:
        return f"build_{uuid.uuid4().hex[:12]}"

    def list_servers(self) -> list[dict[str, Any]]:
        return [self._public_server(item) for item in self.config.list_servers()]

    def list_templates(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        return [
            {**template, "environment_policy": build_environment_policy(template)}
            for template in self.config.list_templates(enabled_only=enabled_only)
        ]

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
        with self._launch_lock(job_id) as owns_lock:
            if not owns_lock:
                raise BuildExecutionError("构建日志归档正在进行，请稍后重试")
            job = self._require_job(job_id)
            if job["status"] not in TERMINAL_JOB_STATUSES:
                raise BuildExecutionError("只能删除已完成、失败或已取消的历史构建任务")
            receipt = json.loads(job.get("log_archive_json") or "{}")
            if (self._log_archive.owns_path(job)
                    and receipt.get("state") not in {"cleaned", "local", "unsupported"}
                    and self._get_server(job["server_id"]).get("backend") == "ssh"):
                raise BuildExecutionError("远端构建日志尚未归档并清理，暂不能删除任务记录")
            if not self.store.delete_job(job_id):
                raise BuildNotFoundError("Build job not found")
            self._runtime_passwords.pop(job_id)

    def create_job(
        self, request: dict[str, Any], *, start: bool = True, gerrit_patch: dict | list[dict] | None = None,
        expected_project_identity: dict | None = None,
        expected_patch_compatibility: dict | None = None,
        require_vendor_boot: bool = False,
        gerrit_keep_patch: bool | None = None,
        convergence_patches: list[dict[str, Any]] | None = None,
        convergence_keep_patch: bool = False,
    ) -> dict[str, Any]:
        req = BuildJobCreateRequest(**(request or {}))
        if not req.owner.strip():
            raise ValueError("Build owner id is required")
        if not req.actor_id.strip():
            raise ValueError("Build job requires an explicit acting principal")
        if gerrit_keep_patch is not None and not isinstance(gerrit_keep_patch, bool):
            raise ValueError("gerrit_keep_patch must be a boolean")
        conv_patches = normalize_convergence_patches(convergence_patches)
        if conv_patches and not req.automation_run_id:
            raise ValueError("Convergence patches require an authorized ATS run")
        patches = patch_identities(gerrit_patch) if gerrit_patch is not None else []
        # Preserve the old one-object storage identity for already queued jobs.
        # All execution and receipt validation use the ordered list.
        patch = patches[0] if len(patches) == 1 else patches or None
        if patch and not req.automation_run_id:
            raise ValueError("Gerrit patch builds require an authorized ATS run")
        if require_vendor_boot and not req.automation_run_id:
            raise ValueError("Automatic Vendor Boot requires an authorized ATS run")
        use_in_place = bool(patch) and (gerrit_keep_patch is not None)
        identity = {
            "owner": req.owner, "actor_id": req.actor_id,
            "automation_run_id": req.automation_run_id, "source_key": req.source_key,
            "server_id": req.server_id, "template_id": req.template_id,
            "parameters_json": json.dumps(req.parameters, ensure_ascii=False, separators=(",", ":")),
            "sdk_source_id": req.sdk_source_id, "sdk_revision": req.sdk_revision,
            "manifest_json": json.dumps({
                **({"gerrit_patch": patch} if patch else {}),
                **({"gerrit_workspace_mode": "in_place", "gerrit_keep_patch": gerrit_keep_patch} if use_in_place else {}),
                **({"require_vendor_boot": True} if require_vendor_boot else {}),
                **({"convergence_patches": conv_patches, "convergence_keep_patch": bool(convergence_keep_patch)} if conv_patches else {}),
            }) if patch or require_vendor_boot or conv_patches else "",
        }
        existing = self.store.find_automated_job(identity)
        if existing is not None:
            recorded = json.loads(existing.get("manifest_json") or "{}")
            if (patch and existing["status"] == JOB_QUEUED and expected_project_identity is not None
                    and not recorded.get("project_identity")):
                server, _, prepared = self._prepare_definition(req.server_id, req.template_id, req.parameters)
                server = self._with_runtime_password(server, req.server_password)
                self._validate_sdk_definition(
                    server, req.sdk_source_id, prepared, patch_requested=True,
                    owner_id=req.owner,
                )
                self._recheck_workspace_manifest(existing, prepared.workspace, server)
                fresh = self._resolve_patch_projects(
                    server, prepared.workspace, req.sdk_source_id, patches,
                    owner_id=req.owner,
                )
                if fresh != expected_project_identity:
                    raise BuildExecutionError("旧构建任务的 SDK 基线无法证明一致，拒绝迁移")
                compatibility = self._check_patch_compatibility(
                    server, prepared.workspace, patches, fresh, source_id=req.sdk_source_id,
                )
                if expected_patch_compatibility is not None and compatibility != expected_patch_compatibility:
                    raise BuildExecutionError("旧构建任务补丁结果与原预检不一致，拒绝迁移")
                existing = self.store.migrate_queued_patch_evidence(existing, fresh, compatibility)
                recorded = json.loads(existing["manifest_json"])
            if expected_project_identity is not None and recorded.get("project_identity") != expected_project_identity:
                raise BuildExecutionError("已有构建任务与 ATS 仓库身份不一致")
            if (expected_patch_compatibility is not None and recorded.get("patch_compatibility") is not None
                    and recorded["patch_compatibility"] != expected_patch_compatibility):
                raise BuildExecutionError("已有构建任务与 ATS 补丁预检证据不一致")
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
            self._validate_sdk_definition(
                server, req.sdk_source_id, prepared, patch_requested=True,
                owner_id=req.owner,
            )

        # 并发控制：非密码认证的服务器才允许排队（密码在重启后丢失）
        start = self._maybe_defer_for_capacity(
            server,
            start,
            owner=req.owner,
            workspace=prepared.workspace if (not patch or use_in_place or conv_patches) else "",
            exclusive_workspace=use_in_place or bool(conv_patches),
        )

        # Workspace provenance is pinned before the job exists: an SDK source
        # that cannot resolve its workspace fails job creation instead of
        # producing a build nothing can be traced back to.
        manifest_pin = self._pin_workspace_manifest(
            req.sdk_source_id, req.sdk_revision, prepared.workspace, server,
            owner_id=req.owner,
        )
        if require_vendor_boot:
            manifest_pin["require_vendor_boot"] = True
        if conv_patches:
            manifest_pin["convergence_patches"] = conv_patches
            manifest_pin["convergence_keep_patch"] = bool(convergence_keep_patch)
        job_id = self.new_job_id()
        workspace = prepared.workspace
        if patch:
            manifest_pin["project_identity"] = self._resolve_patch_projects(
                server, prepared.workspace, req.sdk_source_id, patches,
                owner_id=req.owner,
            )
            if expected_project_identity is not None and manifest_pin["project_identity"] != expected_project_identity:
                raise BuildExecutionError("SDK 仓库身份自 ATS 创建后已变化，请重新创建任务")
            manifest_pin["gerrit_patch"] = patch
            if use_in_place:
                manifest_pin["gerrit_workspace_mode"] = "in_place"
                manifest_pin["gerrit_keep_patch"] = gerrit_keep_patch
            if expected_patch_compatibility is not None:
                manifest_pin["patch_compatibility"] = expected_patch_compatibility
            workspace = prepared.workspace if use_in_place else isolated_workspace(server, job_id)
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
        owner_id: str | None = None,
    ) -> None:
        """Validate configured inputs without opening SSH or creating a job."""
        server, _, prepared = self._prepare_definition(server_id, template_id, parameters)
        self._validate_sdk_definition(
            server, sdk_source_id, prepared, patch_requested=patch_requested,
            owner_id=owner_id,
        )

    def preview_definition(
        self, server_id: str, template_id: str, parameters: dict[str, Any],
    ) -> dict[str, Any]:
        """Render the build command and workspace without opening SSH or creating a job."""
        _, _, prepared = self._prepare_definition(server_id, template_id, parameters)
        return {
            "command": prepared.command,
            "workspace": prepared.workspace,
            "init_commands": list(prepared.init_commands),
            "artifact_patterns": list(prepared.artifact_patterns),
        }

    def _resolve_patch_projects(
        self,
        server,
        workspace,
        source_id,
        patches,
        *,
        discover=False,
        owner_id: str = "",
        refresh: bool = False,
    ):
        from features.sdk import SourceProviderError, resolve_workspace_projects

        started = time.monotonic()
        success = False
        try:
            result = resolve_workspace_projects(
                source_id, workspace=workspace,
                expected_binding=self._expected_workspace_binding(workspace, server),
                requests=patch_project_requests(server, patches, source_id, discover=discover),
                owner_id=owner_id,
                refresh=refresh,
            )
            success = True
            return result
        except SourceProviderError as exc:
            raise BuildExecutionError(str(exc)) from exc
        finally:
            logger.info("sdk_project_probe success=%s discovery=%s elapsed_ms=%d patch_count=%d",
                        success, discover, int((time.monotonic() - started) * 1000), len(patches))

    def resolve_patch_projects(
        self, server_id, workspace, *, sdk_source_id, patches, discover=False,
        owner_id: str = "", refresh: bool = False,
    ):
        """Read-only lookup needs SDK identity, not a completed compile configuration."""
        server = self._get_server(server_id)
        self._require_patch_server(server, sdk_source_id)
        workspace = validate_workspace(workspace, server["workspace_root"])
        identities = patch_identities(patches)
        if discover:
            if len(identities) != 1:
                raise BuildExecutionError("候选仓库查询仅支持一个 Gerrit 项目")
            return self._resolve_patch_projects(
                server, workspace, sdk_source_id, identities, discover=True,
                owner_id=owner_id, refresh=refresh,
            )
        return self._resolve_patch_projects(
            server, workspace, sdk_source_id, identities,
            owner_id=owner_id, refresh=refresh,
        )

    def _check_patch_compatibility(self, server, workspace, patches, identity, *, source_id=""):
        command = patch_compatibility_command(
            server, workspace, patches, identity, source_id=source_id, allow_ahead_base=True,
        )
        started = time.monotonic()
        success = False
        try:
            code, output, error = self._backend(server)._run(
                server, command, timeout=PREFLIGHT_SSH_TIMEOUT_SECONDS,
            )
            if code != 0:
                message = next((line.removeprefix("GMS_PATCH_ERROR: ") for line in reversed(error.splitlines())
                                if line.startswith("GMS_PATCH_ERROR: ")), "")
                raise BuildExecutionError(message or "补丁隔离兼容性检查失败或超时")
            receipt = compatibility_receipt(output, patches, identity)
            success = True
            return receipt
        finally:
            logger.info("gerrit_compatibility_probe success=%s elapsed_ms=%d patch_count=%d",
                        success, int((time.monotonic() - started) * 1000), len(patches))

    def resolve_patch_compatibility(
        self,
        server_id,
        workspace,
        *,
        sdk_source_id,
        patches,
        server_password="",
        owner_id: str = "",
        refresh: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ):
        """Shared preflight: fresh workspace identity and real isolated cherry-picks."""
        from features.build.gerrit_preflight import cached_patch_compatibility

        if cancel_check is not None and cancel_check():
            raise BuildExecutionError("预检任务已取消")
        patches = patch_identities(patches)
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        self._require_patch_server(server, sdk_source_id)
        workspace = validate_workspace(workspace, server["workspace_root"])
        identity = self._resolve_patch_projects(
            server, workspace, sdk_source_id, patches, owner_id=owner_id, refresh=refresh,
        )
        return cached_patch_compatibility(
            server=server,
            server_id=server_id,
            workspace=workspace,
            sdk_source_id=sdk_source_id,
            patches=patches,
            identity=identity,
            owner_id=owner_id,
            refresh=refresh,
            has_runtime_password=bool(server_password),
            cancel_check=cancel_check,
            runner=lambda: self._check_patch_compatibility(
                server, workspace, patches, identity, source_id=sdk_source_id,
            ),
        )

    def _validate_sdk_definition(
        self, server, source_id, prepared, *, patch_requested,
        owner_id: str | None = None,
    ):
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
                owner_id=owner_id or None,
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

    def _maybe_defer_for_capacity(
        self,
        server: dict[str, Any],
        start: bool,
        *,
        owner: str = "",
        workspace: str = "",
        exclusive_workspace: bool = False,
    ) -> bool:
        """达到并发上限或工作目录冲突时将任务排队（仅非密码认证服务器支持排队）。"""
        if not start:
            return False
        max_concurrent = int(server.get("max_concurrent_jobs") or 1)
        capacity_ok = max_concurrent <= 0 or self.store.count_running_jobs(server["id"]) < max_concurrent
        workspace_busy = bool(workspace) and self.store.has_running_workspace_job(
            server["id"], workspace, exclusive_workspace=exclusive_workspace,
        )
        if capacity_ok and not workspace_busy:
            return True
        # 达到容量时，仅无运行时密码的服务器允许排队。
        auth = server.get("auth") if isinstance(server.get("auth"), dict) else {}
        queueable = (auth.get("type") or "") in {"key", "env_password", ""}
        if queueable:
            return False  # leave as JOB_QUEUED; worker promotes it when capacity frees
        running_ids = self.store.list_running_job_ids(server["id"], owner=owner) if owner else []
        running_hint = f"; running: {', '.join(running_ids)}" if running_ids else ""
        if workspace_busy:
            raise BuildExecutionError(
                f"build server {server['id']} workspace is busy with an active build and "
                f"password-auth servers cannot queue; retry later{running_hint}"
            )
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
                manifest = json.loads(job.get("manifest_json") or "{}")
                if not self._maybe_defer_for_capacity(
                    server,
                    True,
                    workspace=job.get("remote_workspace", ""),
                    exclusive_workspace=(manifest.get("gerrit_workspace_mode") == "in_place"),
                ):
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
        in_place_patch = manifest.get("gerrit_workspace_mode") == "in_place"
        conv_patches = manifest.get("convergence_patches") or []
        backend = self._backend(server)
        with self._launch_lock(job_id) as owns_launch:
            if not owns_launch:
                return self._decorate_job(self.store.get_job(job_id))
            claimed = self.store.claim_queued_job(
                job_id, server_id=server["id"],
                max_concurrent=int(server.get("max_concurrent_jobs") or 1),
                remote_workspace=job["remote_workspace"] if patch else prepared.workspace,
                exclusive_workspace=in_place_patch or bool(conv_patches),
            )
            if claimed is None:
                return self._decorate_job(self.store.get_job(job_id))
            try:
                manifest = json.loads(claimed.get("manifest_json") or "{}")
                patch = manifest.get("gerrit_patch")
                in_place_patch = manifest.get("gerrit_workspace_mode") == "in_place"
                self._recheck_workspace_manifest(claimed, prepared.workspace, server)
                if patch:
                    claimed_owner = str(claimed.get("owner") or "").strip()
                    self._validate_sdk_definition(
                        server, claimed.get("sdk_source_id", ""), prepared, patch_requested=True,
                        owner_id=claimed_owner or None,
                    )
                    recorded_identity = manifest.get("project_identity")
                    if not recorded_identity:
                        raise BuildExecutionError("Gerrit 构建缺少 SDK 仓库身份凭据，请重新创建任务")
                    current_identity = self._resolve_patch_projects(
                        server, prepared.workspace, claimed.get("sdk_source_id", ""), patch_identities(patch),
                        owner_id=claimed_owner,
                    )
                    if current_identity != recorded_identity:
                        raise BuildExecutionError("SDK 仓库路径、Remote 或实际基线已变化，请重新创建任务")
                    # All launch paths check compatibility before applying patches.
                    compatibility = self._check_patch_compatibility(
                        server, prepared.workspace, patch_identities(patch), current_identity,
                        source_id=claimed.get("sdk_source_id", ""),
                    )
                    if manifest.get("patch_compatibility") is not None and manifest["patch_compatibility"] != compatibility:
                        raise BuildExecutionError("补丁结果树与原预检不一致")
                    manifest["patch_compatibility"] = compatibility
                    if in_place_patch:
                        if claimed["remote_workspace"] != prepared.workspace:
                            raise BuildExecutionError("Gerrit build workspace changed before launch")
                        prepared = prepare_inplace_patch_build(
                            server, template, parameters, prepared, manifest,
                            job_id=job_id,
                            keep_patch=manifest.get("gerrit_keep_patch", True),
                        )
                    else:
                        job_root = isolated_workspace(server, job_id)
                        if claimed["remote_workspace"] != job_root:
                            raise BuildExecutionError("Gerrit build workspace changed before launch")
                        prepared = prepare_patch_build(
                            server, template, parameters, prepared, job_root, manifest,
                        )
                conv_patches = manifest.get("convergence_patches") or []
                if conv_patches:
                    prepared = prepare_convergence_patch_build(
                        prepared,
                        conv_patches,
                        job_id=job_id,
                        keep_patch=bool(manifest.get("convergence_keep_patch", False)),
                    )
                bound = self.store.update_job(
                    job_id, expected_status=JOB_RUNNING,
                    expected_generation=claimed.get("attempt_generation"),
                    expected_token=claimed.get("execution_token"),
                    remote_log_binding_json=json.dumps(self._log_archive._binding(server)),
                )
                if (not bound or bound["status"] != JOB_RUNNING
                        or bound.get("execution_token") != claimed.get("execution_token")):
                    raise BuildExecutionError("Build launch ownership changed")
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
            binding = json.loads(job.get("remote_log_binding_json") or "null")
            if binding is not None and binding != self._log_archive._binding(server):
                raise BuildExecutionError("Build server identity changed since launch")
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
        isolated_patch = bool(manifest.get("gerrit_patch")) and manifest.get("gerrit_workspace_mode") != "in_place"
        result = backend.poll(
            server=server,
            job=job,
            artifact_patterns=patch_artifact_patterns(patterns) if isolated_patch else patterns,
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
                    result["applied_gerrit_patches"] if isinstance(manifest["gerrit_patch"], list)
                    else result["applied_gerrit_patch"], ensure_ascii=False, separators=(",", ":"),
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
            # Keep artifact publication fenced against background log cleanup.
            # The terminal row itself is the durable archive work item.
            with self._launch_lock(job_id) as owns_lock:
                if not owns_lock:
                    return self.get_job(job_id)
                job = self.store.update_job(
                    job_id,
                    expected_status=JOB_RUNNING,
                    expected_generation=job.get("attempt_generation"),
                    expected_token=job.get("execution_token"),
                    **updates,
                )
                if job and job["status"] in TERMINAL_JOB_STATUSES:
                    job = self._seal_terminal_job(job_id, job)
                    if not job.get("remote_log_path"):
                        self._runtime_passwords.pop(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        return self._decorate_job(job)

    def _seal_terminal_job(self, job_id: str, job: dict[str, Any]) -> dict[str, Any]:
        """Seal local evidence at completion; defer remote artifact hashing.

        Streaming every artifact back from an SSH build server takes minutes
        on multi-gigabyte firmware images, and this runs on the poll path. Only
        local builds (test/fixture backends) hash inline; remote builds record a
        pending marker and ``reconcile_build_evidence`` seals them off the
        worker tick. A transport error while hashing an artifact must not
        change the build result: missing digests remain visible in evidence.
        """
        try:
            server = self._get_server(job["server_id"])
            if server.get("backend") == "local":
                self.seal_job_evidence(job_id, include_log=True, include_artifacts=True)
            else:
                self._evidence_reconciler.mark_pending(job_id, job)
        except Exception:
            logger.exception("Build evidence sealing failed for job %s", job_id)
        current = self.store.get_job(job_id)
        return current or job

    def reconcile_build_evidence(
        self,
        *,
        retry_seconds: int = 60,
        scan_limit: int = 25,
        max_attempts: int = EVIDENCE_SEAL_MAX_ATTEMPTS,
    ) -> int:
        """Seal remote artifact digests outside the build poll path."""
        return self._evidence_reconciler.reconcile(
            retry_seconds=retry_seconds,
            scan_limit=scan_limit,
            max_attempts=max_attempts,
        )

    def start_build_evidence_sealing(self) -> bool:
        """Kick background artifact digest sealing; never blocks the caller."""
        return self._evidence_reconciler.start()

    def sweep_log_archive_storage(self) -> dict[str, int]:
        return self._log_archive.sweep_storage(
            self.store.list_archive_attempts(), self.store.db_path.parent / "launch-locks",
        )

    def reconcile_log_archives(self, limit: int = 5) -> int:
        """Resume durable terminal log work outside the build polling path."""
        reconciled = 0
        for job_id in self.store.list_pending_log_archives(limit):
            try:
                job = self._reconcile_log_archive(job_id)
                if json.loads(job.get("log_archive_json") or "{}").get("state") == "cleaned":
                    reconciled += 1
            except BuildNotFoundError:
                continue
        return reconciled

    def _reconcile_log_archive(self, job_id: str) -> dict[str, Any]:
        with self._launch_lock(job_id) as owns_lock:
            job = self._require_job(job_id)
            if not owns_lock or job["status"] not in TERMINAL_JOB_STATUSES:
                return job
            receipt = json.loads(job.get("log_archive_json") or "{}")
            if receipt.get("state") in {"cleaned", "local", "unsupported"} or not job.get("remote_log_path"):
                self._runtime_passwords.pop(job_id)
                return job
            if receipt.get("retry_at"):
                age = elapsed_seconds(receipt["retry_at"])
                if age is not None and age < 30:
                    return job
            fence = {
                "expected_status": job["status"],
                "expected_generation": int(job.get("attempt_generation") or 0),
                "expected_token": str(job.get("execution_token") or ""),
            }
            def persist(value, *, log_seal=None):
                updates = {"log_archive_json": json.dumps(value, separators=(",", ":"))}
                if log_seal is not None:
                    updates["log_seal_json"] = json.dumps(log_seal, separators=(",", ":"))
                if value.get("state") == "archived" and not job.get("log_seal_json"):
                    updates["log_seal_json"] = json.dumps({
                        **value["files"]["log"], "attempt_generation": value["generation"],
                        "sealed_at": value["archived_at"],
                    }, separators=(",", ":"))
                current = self.store.update_job(job_id, **fence, **updates)
                if not current or json.loads(current.get("log_archive_json") or "{}") != value:
                    raise BuildExecutionError("Build archive attempt changed")
                return current
            try:
                server = self._with_runtime_password(
                    self._get_server(job["server_id"]), self._runtime_passwords.get(job_id),
                )
                if receipt.get("state") == "archived" and server.get("backend") != "ssh":
                    raise BuildExecutionError("Archived build server backend changed")
                binding = json.loads(job.get("remote_log_binding_json") or "null")
                if binding is not None and binding != self._log_archive._binding(server):
                    raise BuildExecutionError("Build server identity changed")
                if server.get("backend") != "ssh":
                    seal = None if job.get("log_seal_json") else self._seal_log(job_id, job)
                    if seal is None and not job.get("log_seal_json"):
                        raise BuildExecutionError("Local build log is not yet sealed")
                    job = persist({"state": "local"}, log_seal=seal)
                elif not self._log_archive.owns_path(job) or (
                    receipt.get("state") != "archived" and not job.get("remote_log_binding_json")
                ):
                    # Do not infer historical ownership from today's server configuration.
                    job = persist({"state": "unsupported"})
                else:
                    backend = self._backend(server)
                    if receipt.get("state") != "archived":
                        receipt = self._log_archive.archive(backend, server, job)
                        # Publish the receipt and switch reads before any remote removal.
                        job = persist(receipt)
                    self._log_archive.cleanup(backend, server, job, receipt)
                    job = persist({**receipt, "state": "cleaned"})
                self._runtime_passwords.pop(job_id)
            except Exception:
                # Preserve the source on uncertain completion, transfer failure,
                # local ENOSPC, digest conflict or changed execution context.
                logger.exception("Build log archive pending for %s", job_id)
                current = self.store.get_job(job_id)
                if current and current.get("attempt_generation") == job.get("attempt_generation"):
                    value = json.loads(current.get("log_archive_json") or "{}")
                    if value.get("state") not in {"cleaned", "local", "unsupported"}:
                        try:
                            job = persist({**value, "state": value.get("state") or "pending",
                                           "retry_at": utc_now_iso()})
                        except BuildExecutionError:
                            pass
            return self._require_job(job_id)

    def _log_read_source(self, job: dict[str, Any]):
        receipt = json.loads(job.get("log_archive_json") or "{}")
        if receipt.get("state") in {"archived", "cleaned"}:
            path, done = self._log_archive.local_source(job, receipt)
            return self.backends["local"], {}, str(path), str(done)
        server = self._with_runtime_password(
            self._get_server(job["server_id"]), self._runtime_passwords.get(job["id"]),
        )
        path = job["remote_log_path"]
        return self._backend(server), server, path, build_log_markers(job["id"], path)[1]

    def archived_log_download(self, job_id: str) -> tuple[Path, str]:
        job = self._require_job(job_id)
        receipt = json.loads(job.get("log_archive_json") or "{}")
        if job["status"] not in TERMINAL_JOB_STATUSES or receipt.get("state") not in {"archived", "cleaned"}:
            raise BuildExecutionError("完整构建日志尚未归档至 Controller")
        path, _done = self._log_archive.local_source(job, receipt)
        digest = receipt["files"]["log"]["sha256"]
        if sha256_file(path) != digest:
            raise BuildExecutionError("Controller 构建日志摘要不一致")
        return path, digest

    def tail_log(self, job_id: str, lines: int = 200) -> str:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if not job.get("remote_log_path"):
            return ""
        backend, server, path, _done = self._log_read_source(job)
        text = backend.tail_log(server=server, log_path=path, lines=lines)
        current = self._revalidate_attempt(job_id, int(job.get("attempt_generation") or 0), job["remote_log_path"])
        if path == job["remote_log_path"] and json.loads(current.get("log_archive_json") or "{}").get("state") in {"archived", "cleaned"}:
            backend, server, path, _done = self._log_read_source(current)
            text = backend.tail_log(server=server, log_path=path, lines=lines)
        return text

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
            backend, server, source_path, done_path = self._log_read_source(job)
            try:
                with backend.open_log(
                    server=server, path=source_path, done_path=done_path,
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
                latest = self._revalidate_attempt(job_id, generation, log_path)
                if source_path == log_path and json.loads(latest.get("log_archive_json") or "{}").get("state") in {"archived", "cleaned"}:
                    return self.read_log_page(
                        job_id, byte_offset=byte_offset, byte_limit=byte_limit,
                        expected_generation=generation, include_digest=include_digest,
                        expected_sha256=expected_sha256,
                    )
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
        *, owner_id: str | None = None,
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
                owner_id=owner_id or None,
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
            owner_id=str(claimed.get("owner") or "").strip() or None,
        ) or {}
        mismatch = (
            workspace_binding_conflict(recorded, current_pin)
            or manifest_conflict(recorded, current_pin)
        )
        if mismatch:
            raise BuildExecutionError(f"构建前工作区来源复核失败：{mismatch}")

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

    def seal_job_evidence(
        self,
        job_id: str,
        *,
        include_log: bool = True,
        include_artifacts: bool = True,
    ) -> dict[str, Any]:
        """Seal artifact digests and the final log digest for one finished job.

        Only a terminal attempt can be sealed, and each seal is written under
        that attempt's generation fence, so a late caller can never label a
        newer attempt with older evidence. ``include_artifacts=False`` lets the
        completion poll defer multi-gigabyte remote artifact hashing without
        sealing a partial digest set.
        """
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] not in TERMINAL_JOB_STATUSES:
            raise BuildExecutionError("Build job has not finished; evidence cannot be sealed yet")
        decorated = self._decorate_job(job)
        artifacts = decorated.get("artifacts") or []
        if job["status"] == JOB_COMPLETED and include_artifacts:
            artifacts = self._evidence_reconciler.seal_artifacts(job_id, artifacts)
        # Do not silently replace a previously recorded final log digest on
        # retry. A changed log is not new evidence of this same attempt.
        previous_seal = decorated.get("log_seal") or {}
        seal = None if previous_seal or not include_log else self._seal_log(job_id, job)
        updates: dict[str, Any] = {}
        if artifacts != decorated.get("artifacts"):
            updates["artifact_json"] = json.dumps(
                artifacts, ensure_ascii=False, separators=(",", ":"),
            )
        if seal is not None:
            updates["log_seal_json"] = json.dumps(
                seal, ensure_ascii=False, separators=(",", ":"),
            )
        if include_artifacts:
            state = evidence_seal_update(
                job["status"], artifacts, decorated.get("evidence_seal") or {},
            )
            if state is not None:
                updates["evidence_seal_json"] = json.dumps(
                    state, ensure_ascii=False, separators=(",", ":"),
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
            "log_archive": job.get("log_archive") or {},
            "environment": (job.get("parameters") or {}).get("environment") or {},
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
            return self._decorate_job(current)
        self.store.mark_cancel_requested(job_id)
        return self.poll_job(job_id)

    def set_job_password(self, job_id: str, server_password: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        receipt = json.loads(job.get("log_archive_json") or "{}")
        pending = bool(job.get("remote_log_path")) and receipt.get("state") not in {"cleaned", "local", "unsupported"}
        if server_password and (job["status"] not in TERMINAL_JOB_STATUSES or pending):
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
        current_record = _listed_artifact(current.get("artifacts"), path)
        if current_record is None or not _artifact_record_compatible(record, current_record):
            raise BuildArtifactConflictError(
                "Build job changed its artifact record while the artifact was "
                "being read"
            )

    def discover_workspaces(
        self, server_id: str, server_password: str = "", base_dir: str = "",
        *, browse_directories: bool = False,
    ) -> list[str]:
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        return _discover_workspaces(
            server, self._backend(server), base_dir, browse_directories=browse_directories,
        )

    def discover_lunch_options(
        self,
        server_id: str,
        workspace: str,
        server_password: str = "",
        force_refresh: bool = False,
    ) -> list[str]:
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        return _discover_lunch_options(
            server,
            self._backend(server),
            workspace,
            cache=self._lunch_options_cache,
            cache_key=(server_id, validate_workspace(workspace, str(server.get("workspace_root") or ""))),
            force_refresh=force_refresh,
        )

    @classmethod
    def _parse_scoped_lunch_options(cls, output: str) -> list[str]:
        return _parse_scoped_lunch_options_impl(output)

    @staticmethod
    def _parse_lunch_options(output: str) -> list[str]:
        return _parse_lunch_options_impl(output)

    def read_build_server_file(
        self,
        server_id: str,
        workspace_root: str,
        rel_path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
        server_password: str = "",
        timeout: int = 20,
    ) -> dict[str, Any]:
        """Public facade: read a bounded line slice from a build server workspace."""
        server = self._with_runtime_password(self._get_server(server_id), server_password)
        result = self._backend(server).read_file_lines(
            server,
            workspace_root,
            rel_path,
            start_line=start_line,
            end_line=end_line,
            timeout=timeout,
        )
        result["build_server_id"] = server_id
        return result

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
        return _public_server_impl(server)

    @staticmethod
    def _public_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
        return _public_manifest_impl(manifest)

    @staticmethod
    def _decorate_job(job: dict[str, Any]) -> dict[str, Any]:
        return _decorate_job_impl(job)
