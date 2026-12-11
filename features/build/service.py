from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from features.build.executor import (
    BuildExecutionError,
    LocalBuildBackend,
    SshTmuxBuildBackend,
    build_command_from_template,
    validate_workspace,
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
from features.build.repository import BuildConfigRepository, BuildStore
from features.build.runtime_passwords import RuntimePasswordStore
from foundation.cache import TTLCache
from foundation.process_sync import release_sync_lock, try_acquire_sync_lock
from foundation.timestamps import elapsed_seconds
from foundation.timestamps import utc_iso as utc_now_iso


logger = logging.getLogger(__name__)
# Allow an interrupted SSH launch time to settle before checking its result.
_BUILD_LAUNCH_RECOVERY_SECONDS = 120


class BuildNotFoundError(LookupError):
    pass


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

    def create_job(self, request: dict[str, Any], *, start: bool = True) -> dict[str, Any]:
        req = BuildJobCreateRequest(**(request or {}))
        if not req.owner.strip():
            raise ValueError("Build owner id is required")
        if not req.actor_id.strip():
            raise ValueError("Build job requires an explicit acting principal")
        identity = {
            "owner": req.owner, "actor_id": req.actor_id,
            "automation_run_id": req.automation_run_id, "source_key": req.source_key,
            "server_id": req.server_id, "template_id": req.template_id,
            "parameters_json": json.dumps(req.parameters, ensure_ascii=False, separators=(",", ":")),
        }
        existing = self.store.find_automated_job(identity)
        if existing is not None:
            if existing["status"] == JOB_QUEUED:
                if req.server_password:
                    self._runtime_passwords.set(existing["id"], req.server_password)
                if start:
                    existing = self.start_job(existing["id"], server_password=req.server_password)
            return self._decorate_job(existing)
        server = self._with_runtime_password(self._get_server(req.server_id), req.server_password)
        template = self._get_template(req.template_id)
        if template.get("server_id") and template["server_id"] != server["id"]:
            raise BuildExecutionError("template is not allowed on selected server")

        # 并发控制：非密码认证的服务器才允许排队（密码在重启后丢失）
        start = self._maybe_defer_for_capacity(server, start)

        prepared = build_command_from_template(template, server, req.parameters)
        now = utc_now_iso()
        job = self.store.create_job({
            "id": self.new_job_id(),
            "server_id": server["id"],
            "template_id": template["id"],
            "source_type": req.source_type,
            "source_key": req.source_key,
            "owner": req.owner,
            "actor_id": req.actor_id,
            "automation_run_id": req.automation_run_id,
            "status": JOB_QUEUED,
            "remote_session": "",
            "remote_workspace": prepared.workspace,
            "remote_log_path": "",
            "command": prepared.command,
            "parameters_json": json.dumps(req.parameters, ensure_ascii=False, separators=(",", ":")),
            "artifact_json": "[]",
            "error": "",
            "created_at": now,
            "updated_at": now,
            "started_at": "",
            "finished_at": "",
        })
        if req.server_password:
            self._runtime_passwords.set(job["id"], req.server_password)
        if start:
            job = self.start_job(job["id"], server_password=req.server_password)
        return self._decorate_job(job)

    def _maybe_defer_for_capacity(self, server: dict[str, Any], start: bool) -> bool:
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
        raise BuildExecutionError(
            f"build server {server['id']} is at capacity ({max_concurrent}) and "
            "password-auth servers cannot queue; retry later"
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
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if job["status"] != JOB_QUEUED:
            return job
        effective_password = server_password or self._runtime_passwords.get(job["id"])
        server = self._with_runtime_password(self._get_server(job["server_id"]), effective_password)
        template = self._get_template(job["template_id"])
        prepared = build_command_from_template(
            template,
            server,
            json.loads(job.get("parameters_json") or "{}"),
        )
        backend = self._backend(server)
        with self._launch_lock(job_id) as owns_launch:
            if not owns_launch:
                return self.store.get_job(job_id)
            claimed = self.store.claim_queued_job(
                job_id, server_id=server["id"],
                max_concurrent=int(server.get("max_concurrent_jobs") or 1),
                remote_workspace=prepared.workspace,
            )
            if claimed is None:
                return self.store.get_job(job_id)
            try:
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
                return failed
            return self.store.update_job(
                job_id,
                expected_status=JOB_RUNNING,
                expected_generation=claimed.get("attempt_generation"),
                expected_token=claimed.get("execution_token"),
                remote_session=started["session"],
                remote_log_path=started["log_path"],
            )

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
        result = backend.poll(
            server=server,
            job=job,
            artifact_patterns=list(template.get("artifact_patterns") or server.get("artifact_patterns") or []),
        )
        status = result.get("status")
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
        if not job:
            raise BuildNotFoundError("Build job not found")
        return self._decorate_job(job)

    def tail_log(self, job_id: str, lines: int = 200) -> str:
        job = self.store.get_job(job_id)
        if not job:
            raise BuildNotFoundError("Build job not found")
        if not job.get("remote_log_path"):
            return ""
        server = self._with_runtime_password(self._get_server(job["server_id"]), self._runtime_passwords.get(job_id))
        return self._backend(server).tail_log(server=server, log_path=job["remote_log_path"], lines=lines)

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

        Only paths the job itself reported as artifacts are readable. When
        ``automation_run_id`` is given and the job belongs to another run,
        the artifact is refused.
        """
        job = self.get_job(job_id)
        if job.get("status") != JOB_COMPLETED:
            raise BuildExecutionError("Build job is not completed")
        if automation_run_id is not None:
            owner = str(job.get("automation_run_id") or "")
            if owner and owner != str(automation_run_id):
                raise BuildExecutionError("Build job belongs to another automation run")
        known_paths = {str(item.get("path") or "") for item in job.get("artifacts") or []}
        if str(path) not in known_paths:
            raise BuildExecutionError("Selected artifact is not part of the completed build job")
        server = self._with_runtime_password(
            self._get_server(job["server_id"]),
            self._runtime_passwords.get(job_id),
        )
        with self._backend(server).open_artifact(server=server, path=str(path)) as artifact:
            yield artifact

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
        if isinstance(public.get("auth"), dict):
            public["auth"] = {"type": public["auth"].get("type", "")}
        return public

    @staticmethod
    def _decorate_job(job: dict[str, Any]) -> dict[str, Any]:
        decorated = dict(job)
        try:
            decorated["parameters"] = json.loads(job.get("parameters_json") or "{}")
        except json.JSONDecodeError:
            decorated["parameters"] = {}
        try:
            decorated["artifacts"] = json.loads(job.get("artifact_json") or "[]")
        except json.JSONDecodeError:
            decorated["artifacts"] = []
        return decorated
