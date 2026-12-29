from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from features.auth import (
    AutomationCapabilityError,
    CurrentUser,
    auth_service,
    automation_granted_capabilities,
    require_human_automation_creator,
)
from features.automation.build_inputs import (
    build_parameters,
    firmware_sources,
    patchset_requests,
    resolve_run_patch_identity_sync,
    run_plan_inputs,
)
from features.automation.executors import (
    HttpAutomationExecutor,
    StubAutomationExecutor,
)
from features.automation.models import (
    RUN_STATUS_ANALYSIS_FAILED,
    RUN_STATUS_ANALYZING,
    RUN_STATUS_AOA_FAILED,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_ARTIFACT_MISSING,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FLASH_FAILED,
    RUN_STATUS_FLASHING,
    RUN_STATUS_GSI_FLASHING,
    RUN_STATUS_GSI_VERIFYING,
    RUN_STATUS_JENKINS_FAILED,
    RUN_STATUS_POST_FLASH_VERIFYING,
    RUN_STATUS_REPORT_COLLECTING,
    RUN_STATUS_REPORTING,
    RUN_STATUS_REPORTING_FAILED,
    RUN_STATUS_TEST_FAILED,
    RUN_STATUS_TEST_RUNNING,
    RUN_STATUS_TESTING,
    RUN_STATUS_WAITING_DEVICE,
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_WIFI_FAILED,
    TERMINAL_STATUSES,
    AutomationRunCreateRequest,
)
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.plan_models import validate_persisted_execution_plan, workflow_wifi_ssid
from features.automation.profiles import (
    load_profiles,
    match_profiles,
    normalize_gerrit_event,
    profile_matches_event,
    upsert_profile,
)
from features.automation.repository import AutomationStore
from foundation.config.runtime_env import env_get
from foundation.ports.cluster import worker_devices, worker_suites
from foundation.security.secrets import decrypt_secret, encrypt_secret
from foundation.tradefed.execution_options import matches_device_selector


logger = logging.getLogger(__name__)

# Gerrit webhooks act for a configured owner without a human session.
GERRIT_TRIGGER_ACTOR = "automation:gerrit"

GerritQuery = Callable[[str, str, int], Awaitable[list[dict[str, Any]]]]


class AutomationNotFoundError(LookupError):
    pass


_RESUME_STAGE_ORDER = (
    RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_FLASHING,
    RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_POST_FLASH_VERIFYING,
    RUN_STATUS_GSI_FLASHING,
    RUN_STATUS_GSI_VERIFYING,
    RUN_STATUS_BOOTLOADER_PREPARING,
    RUN_STATUS_BOOTLOADER_VERIFYING,
    RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_TESTING,
    RUN_STATUS_REPORT_COLLECTING,
    RUN_STATUS_ANALYZING,
    RUN_STATUS_REPORTING,
)

_RESUME_STAGE_LABELS = {
    RUN_STATUS_ARTIFACT_FETCHING: "获取固件产物",
    RUN_STATUS_FLASHING: "固件烧写",
    RUN_STATUS_AOA_RECOVERING: "AOA 恢复",
    RUN_STATUS_POST_FLASH_VERIFYING: "刷机后校验",
    RUN_STATUS_GSI_FLASHING: "GSI 烧写",
    RUN_STATUS_GSI_VERIFYING: "GSI 校验",
    RUN_STATUS_BOOTLOADER_PREPARING: "Bootloader 设置",
    RUN_STATUS_BOOTLOADER_VERIFYING: "Bootloader 校验",
    RUN_STATUS_WIFI_CONNECTING: "连接 Wi-Fi",
    RUN_STATUS_TESTING: "执行测试",
    RUN_STATUS_REPORT_COLLECTING: "拉取测试报告",
    RUN_STATUS_ANALYZING: "分析测试报告",
    RUN_STATUS_REPORTING: "归档报告",
}

_STATUS_FALLBACK_STAGE = {
    RUN_STATUS_ARTIFACT_MISSING: RUN_STATUS_ARTIFACT_FETCHING,
    RUN_STATUS_FLASH_FAILED: RUN_STATUS_FLASHING,
    RUN_STATUS_AOA_FAILED: RUN_STATUS_AOA_RECOVERING,
    RUN_STATUS_WIFI_FAILED: RUN_STATUS_WIFI_CONNECTING,
    RUN_STATUS_TEST_FAILED: RUN_STATUS_TESTING,
    RUN_STATUS_ANALYSIS_FAILED: RUN_STATUS_ANALYZING,
    RUN_STATUS_REPORTING_FAILED: RUN_STATUS_REPORTING,
}


def resume_plan_for_run(run: dict[str, Any]) -> dict[str, Any] | None:
    """Compute whether a failed run can resume from its failed stage instead of rerunning all stages."""
    status = str(run.get("status") or "")
    if status not in TERMINAL_STATUSES or status in {
        RUN_STATUS_COMPLETED,
        RUN_STATUS_CANCELLED,
        RUN_STATUS_JENKINS_FAILED,
    }:
        return None
    try:
        old_result = json.loads(run.get("result_json") or "{}")
    except (TypeError, ValueError):
        old_result = {}
    if not isinstance(old_result, dict):
        old_result = {}
    checkpoint = old_result.get("failure_checkpoint") if isinstance(old_result.get("failure_checkpoint"), dict) else {}
    from features.automation.orchestrator import cleanup_state

    cleanup = cleanup_state(run) if run.get("device_reservation_id") else ""
    if checkpoint.get("reconcile_required") and cleanup != "released":
        return None
    if run.get("device_reservation_id") and cleanup in {"pending", "reconcile_required"}:
        return None

    failed_stage = str(checkpoint.get("stage") or "").strip() or _STATUS_FALLBACK_STAGE.get(status, "")
    if failed_stage == RUN_STATUS_TEST_RUNNING:
        failed_stage = RUN_STATUS_TESTING
    if failed_stage not in _RESUME_STAGE_LABELS:
        return None

    try:
        plan_obj = json.loads(run.get("test_plan_json") or "{}")
    except (TypeError, ValueError):
        plan_obj = {}
    if not isinstance(plan_obj, dict):
        plan_obj = {}
    from features.automation.run_history import run_has_build_stage

    has_build = run_has_build_stage(run)
    has_build_ref = bool(
        run.get("jenkins_build_number") or run.get("jenkins_build_url") or run.get("jenkins_queue_url")
    )
    has_artifact = bool(
        run.get("artifact_url") or run.get("artifact_path") or run.get("build_artifact_id")
    )
    flash_mode = str((plan_obj.get("flash") or {}).get("mode") or "").strip().lower()
    has_flash = flash_mode != "skip"

    if failed_stage == RUN_STATUS_ARTIFACT_FETCHING and not has_build_ref:
        return None
    if failed_stage == RUN_STATUS_FLASHING and not (has_build and has_artifact):
        return None
    if failed_stage == RUN_STATUS_REPORT_COLLECTING and not run.get("cluster_job_id"):
        return None
    if failed_stage == RUN_STATUS_ANALYZING and not (run.get("report_timestamp") or run.get("report_id")):
        return None

    stage_index = _RESUME_STAGE_ORDER.index(failed_stage)
    skipped_stages: list[str] = []
    if has_build:
        skipped_stages.append("固件编译")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_FLASHING) and has_flash:
        skipped_stages.append("固件烧写")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_AOA_RECOVERING) and old_result.get("aoa_result"):
        skipped_stages.append("AOA 恢复")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_GSI_VERIFYING) and old_result.get("gsi_verified"):
        skipped_stages.append("GSI 烧写")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_BOOTLOADER_VERIFYING) and old_result.get("bootloader_verified"):
        skipped_stages.append("Bootloader 设置")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_WIFI_CONNECTING) and old_result.get("wifi_connection"):
        skipped_stages.append("连接 Wi-Fi")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_TESTING):
        skipped_stages.append("执行测试")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_REPORT_COLLECTING):
        skipped_stages.append("拉取测试报告")
    if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_ANALYZING):
        skipped_stages.append("分析测试报告")
    if not skipped_stages:
        return None

    needs_device_lock = failed_stage not in {
        RUN_STATUS_ARTIFACT_FETCHING,
        RUN_STATUS_REPORT_COLLECTING,
        RUN_STATUS_ANALYZING,
        RUN_STATUS_REPORTING,
    }
    return {
        "can_resume": True,
        "target_stage": failed_stage,
        "start_status": RUN_STATUS_WAITING_DEVICE if needs_device_lock else failed_stage,
        "needs_device_lock": needs_device_lock,
        "stage_label": _RESUME_STAGE_LABELS[failed_stage],
        "skipped_stages": skipped_stages,
    }


class AutomationService:
    def __init__(
        self,
        *,
        store: AutomationStore,
        profiles_path: Path,
        gerrit_query: GerritQuery | None = None,
        device_manager: Any = None,
        cluster_provider: Callable[[], Any] | None = None,
        account_resolver: Callable[[str], CurrentUser | None] | None = None,
    ):
        self.store = store
        self.profiles_path = profiles_path
        self.gerrit_query = gerrit_query
        self._device_manager = device_manager
        self._cluster_provider = cluster_provider
        self._account_resolver = account_resolver or auth_service.get_enabled_account

    @staticmethod
    def new_run_id() -> str:
        return f'ats_{uuid.uuid4().hex[:12]}'

    def orchestrator(self, executor_name: str = 'stub') -> AutomationOrchestrator:
        executor = (
            HttpAutomationExecutor(
                build_password_provider=self.get_build_password,
                device_manager=self._device_manager,
                authority_provider=self.run_authority,
                automation_store=self.store,
            )
            if executor_name == 'http'
            else StubAutomationExecutor()
        )
        return AutomationOrchestrator(self.store, executor)

    def run_authority(self, run: dict[str, Any]) -> Any:
        """Build the machine principal that executes this run (ADR 0012)."""

        from features.auth import automation_authority

        granted = [
            part.strip()
            for part in str(run.get('granted_capabilities', '') or '').split(',')
            if part.strip()
        ]
        return automation_authority(
            str(run.get('id') or ''),
            self._require_owner_id(run.get('created_by', '')),
            granted,
        )

    def get_build_password(self, run_id: str) -> str:
        encrypted = self.store.get_run_secret(run_id, "build_server_password")
        return decrypt_secret(encrypted) if encrypted else ""

    def list_profiles(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        return load_profiles(self.profiles_path, enabled_only=enabled_only)

    def save_profile(self, request: dict[str, Any]) -> dict[str, Any]:
        return upsert_profile(self.profiles_path, request or {})

    def dry_run_profile(
        self,
        profile_id: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        return dry_run_profile(
            self,
            profile_id,
            request,
            not_found_error=AutomationNotFoundError,
        )

    def create_run(
        self,
        request: dict[str, Any],
        *,
        created_by: str = "",
        principal: CurrentUser | None = None,
        elevated: bool = False,
        actor_id: str = "",
        patch_resolution: dict | None = None,
    ) -> dict[str, Any]:
        """Queue one run; ``actor_id`` names a machine trigger that has no session.

        A Gerrit-triggered run has no authenticated principal, so its acting
        identity is declared by the trigger instead of being inferred from the
        run's owner.
        """
        run_data, encrypted_secrets = self.prepare_run(
            request, created_by=created_by, principal=principal, elevated=elevated,
            actor_id=actor_id, patch_resolution=patch_resolution,
        )
        run = self.store.create_run(run_data, encrypted_secrets=encrypted_secrets)
        self.store.append_event(
            run['id'], run['status'], 'info', 'Automation run queued',
            {'profile_id': run['profile_id']},
            event_type='run.created', operation_id=f"{run['id']}:create",
            from_status='', to_status=run['status'],
        )
        return run

    def prepare_run(
        self, request: dict[str, Any], *, created_by: str = '', principal: CurrentUser | None = None,
        elevated: bool = False, actor_id: str = '', patch_resolution: dict | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Validate and seal a run without scheduling or reserving any resources."""
        # 深拷贝后再移除密码，避免修改调用方请求。
        # API bodies are usually disposable, but programmatic callers reuse
        # these dictionaries after validation errors and for audit logging.
        body = copy.deepcopy(request or {})
        build_password = str(body.pop('build_server_password', '') or '')
        plan, build_plan = run_plan_inputs(body.get('test_plan', {}))
        nested_password = build_plan.pop('server_password', '')
        build_password = build_password or str(nested_password or '')
        # ADR 0012 human-only creation boundary, enforced at the shared
        # service choke point (route checks alone do not cover the
        # conversational Agent path, which calls the service directly).
        require_human_automation_creator(principal)
        owner_id = self._require_owner_id(created_by or (principal.resource_owner_id if principal else ''))
        if principal is not None and owner_id != principal.resource_owner_id:
            raise ValueError('Automation creator does not match authenticated owner')
        retry_policy = validate_persisted_execution_plan(plan)
        # A client or saved template cannot supply its own repository proof.
        build_plan.pop('patch_resolution', None)
        flash_plan = plan.get('flash') if isinstance(plan.get('flash'), dict) else {}
        firmware_sources(body, build_plan, flash_plan)
        self._require_patch_authority(build_plan, principal, elevated=elevated)
        self._require_partition_authority(plan, principal, elevated=elevated)
        if 'gerrit_keep_patch' in build_plan and not isinstance(build_plan['gerrit_keep_patch'], bool):
            raise ValueError('gerrit_keep_patch must be a boolean')
        if 'gerrit_patch' in build_plan:
            patches = patchset_requests(build_plan['gerrit_patch'])
            if patch_resolution is not None:
                if patchset_requests(patch_resolution.get('patches')) != patches:
                    raise ValueError('Gerrit 补丁身份与任务配置不一致')
                build_plan['patch_resolution'] = copy.deepcopy(patch_resolution)
            if actor_id == GERRIT_TRIGGER_ACTOR and len(patches) != 1:
                raise ValueError('Gerrit 自动触发只允许事件对应的单个补丁')
            build_plan['gerrit_keep_patch'] = bool(build_plan.get('gerrit_keep_patch', True))
            if len(patches) == 1:
                build_plan['gerrit_patch'] = patches[0]
                body['gerrit_change_id'] = patches[0]['change_id']
                body['gerrit_patchset'] = patches[0]['patchset']
            else:
                # Multi-patch builds must not be attributed to a single change
                # or vote on a single Gerrit event.
                build_plan['gerrit_patch'] = patches
                body['gerrit_change_id'] = ''
                body['gerrit_patchset'] = ''
        else:
            build_plan.pop('gerrit_keep_patch', None)
        # test_mode=skip 表示纯烧写/纯 AOA 工作流（私人助理 的 flash_only
        # 草案），测试阶段显式跳过，因此不要求 test_type；其余情况仍必填，
        # 避免把漏填静默降级成纯烧写。
        if (
            str(plan.get('test_mode') or '').strip().lower() != 'skip'
            and not str(plan.get('test_type') or '').strip()
        ):
            raise ValueError('test_plan.test_type is required')
        # ADR 0012: snapshot the capability union the pipeline will need and
        # verify the creator already holds every requested capability. The
        # run later executes with exactly this snapshot — never more. An
        # elevated human session (admin re-verification) counts as consent
        # for the full union, mirroring the firmware workbench's gate.
        granted_capabilities = automation_granted_capabilities(
            principal, plan, elevated=elevated
        )
        from .recovery_executor import freeze_recovery

        freeze_recovery(plan, owner_id)
        self._prepare_cluster_plan(body, plan, owner_id=owner_id)
        if "gerrit_patch" in build_plan and patch_resolution is None:
            resolution = resolve_run_patch_identity_sync(
                {**body, "build_server_password": build_password}, owner_id,
            )
            if not resolution or patchset_requests(resolution["patches"]) != patchset_requests(build_plan["gerrit_patch"]):
                raise ValueError("Gerrit 补丁身份未完成可信解析")
            build_plan["patch_resolution"] = resolution
        create_request = AutomationRunCreateRequest(**body)
        run_data = create_request.to_run_dict(self.new_run_id())
        run_data["created_by"] = owner_id
        run_data["actor_id"] = self._require_actor(principal, actor_id)
        run_data['created_by_username'] = principal.username if principal else ''
        run_data["granted_capabilities"] = ",".join(granted_capabilities)
        run_data['retry_limit'] = str(retry_policy.max_retries)
        encrypted_secrets = {}
        if build_password:
            encrypted_secrets["build_server_password"] = encrypt_secret(build_password)
        return run_data, encrypted_secrets

    def preflight(
        self, request: dict[str, Any], *, principal: CurrentUser | None = None,
        elevated: bool = False,
        report_stage: Callable[..., None] | None = None,
        check_execution: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Validate a proposed run without creating it (ADR 0012: same capability compiler as create)."""
        body = copy.deepcopy(request or {})
        body.pop('build_server_password', None)
        plan, build = run_plan_inputs(body.get('test_plan', {}))
        # 与 create 同一 human-only 边界：预检结果不能比实际创建更宽松。
        require_human_automation_creator(principal)
        validate_persisted_execution_plan(plan)
        # test_mode=skip（纯烧写/纯 AOA）时不要求 test_type，语义同 create。
        if (
            str(plan.get('test_mode') or '').strip().lower() != 'skip'
            and not str(plan.get('test_type') or '').strip()
        ):
            raise ValueError('test_plan.test_type is required')
        flash = plan.get('flash') if isinstance(plan.get('flash'), dict) else {}
        has_build, has_artifact = firmware_sources(body, build, flash)
        self._require_patch_authority(build, principal, elevated=elevated)
        self._require_partition_authority(plan, principal, elevated=elevated)
        # ADR 0012: 与 create 同一 compiler；不可持有→ValueError→路由 409。
        granted_capabilities = automation_granted_capabilities(
            principal, plan, elevated=elevated
        )
        from .recovery_executor import freeze_recovery

        if report_stage:
            report_stage("recovery")
        freeze_recovery(plan, principal.resource_owner_id if principal else "")
        cluster = self._prepare_cluster_plan(
            body, plan, owner_id=principal.resource_owner_id if principal else "",
            report_stage=report_stage, check_execution=check_execution,
        )
        return {
            'ready': True,
            'worker_id': plan.get('worker_id', ''),
            'test_suite': plan.get('test_suite', ''),
            'test_type': plan.get('test_type', ''),
            'devices': body.get('devices') or [],
            'flash_mode': flash.get('mode') or 'firmware',
            'build_configured': has_build,
            'artifact_configured': has_artifact,
            'granted_capabilities': granted_capabilities,
            **cluster,
        }

    def _prepare_cluster_plan(
        self, body: dict[str, Any], plan: dict[str, Any], *, owner_id: str = "",
        report_stage: Callable[..., None] | None = None,
        check_execution: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        artifact_path = str(body.get('artifact_path') or '').strip()
        if artifact_path:
            from features.firmware import assert_uploaded_firmware_owner

            assert_uploaded_firmware_owner(Path(artifact_path).expanduser().resolve(), owner_id)
        if plan.get("gsi") or plan.get("bootloader", "keep") != "keep":
            selector = plan.get("device_selector") or {}
            if len(body.get("devices") or []) > 1 or int(selector.get("min_count") or 1) != 1:
                raise ValueError("Partition and Bootloader operations require exactly one device")
        if plan.get("gsi"):
            from features.automation.artifacts import (
                hash_stream_and_rewind,
                validated_controller_artifact,
            )
            from features.firmware import assert_uploaded_firmware_owner

            gsi = plan["gsi"]
            hashes = {}
            for kind in ("system", "vendor"):
                value = gsi.get(kind + "_path")
                if value:
                    path = validated_controller_artifact(value)
                    assert_uploaded_firmware_owner(path, owner_id, kind)
                    with path.open("rb") as image:
                        hashes[kind] = hash_stream_and_rewind(image, check=check_execution)
            if gsi.get("sha256") is not None and gsi["sha256"] != hashes:
                raise ValueError("GSI images changed since the plan was sealed")
            gsi["sha256"] = hashes
            from .recovery_executor import freeze_gsi_recovery

            freeze_gsi_recovery(plan, owner_id)
        wifi_ssid = workflow_wifi_ssid(plan)
        if wifi_ssid:
            from foundation.config import config_manager

            config_manager.get_wifi_defaults(strict_ssid=wifi_ssid)
            selector = plan.get('device_selector') or {}
            if len(body.get('devices') or []) > 1 or int(selector.get('min_count') or 1) != 1:
                raise ValueError('Verified Wi-Fi workflow currently requires one device')
        if report_stage:
            report_stage("build", skipped=self._cluster_provider is None)
        if self._cluster_provider is None:
            if report_stage:
                for stage in ("artifact", "worker_suite", "device", "target_recovery"):
                    report_stage(stage, skipped=True)
            return {'runtime_checked': False}
        try:
            cluster = self._cluster_provider()
        except Exception:
            # ValueError 文案会经 API/Agent 回显给调用方：内部异常细节
            # （DB 路径、驱动错误等）只进日志，不拼进面向用户的文案。
            logger.warning("[ATS] cluster provider unavailable during prepare", exc_info=True)
            raise ValueError('Cluster service is unavailable') from None
        if not cluster.effective_enabled:
            raise ValueError('Cluster mode must be enabled for durable ATS execution')

        build = plan.get('build') if isinstance(plan.get('build'), dict) else {}
        jenkins = plan.get('jenkins') if isinstance(plan.get('jenkins'), dict) else {}
        if build.get('provider') == 'ssh' or build.get('server_id'):
            from features.build import BuildExecutionError, BuildNotFoundError, get_build_service

            try:
                validate_kwargs = {
                    'sdk_source_id': str(build.get('sdk_source_id') or '').strip(),
                    'patch_requested': 'gerrit_patch' in build,
                }
                if owner_id:
                    validate_kwargs['owner_id'] = owner_id
                get_build_service().validate_definition(
                    str(build.get('server_id') or ''),
                    str(build.get('template_id') or 'rk-android-build'),
                    build_parameters(build),
                    **validate_kwargs,
                )
            except (BuildExecutionError, BuildNotFoundError) as exc:
                raise ValueError(str(exc)) from exc
        if body.get('jenkins_job') and not str(jenkins.get('base_url') or '').strip():
            raise ValueError('test_plan.jenkins.base_url is required for a Jenkins build')

        artifact_url = str(body.get('artifact_url') or '').strip()
        if report_stage:
            flash_source = plan.get("flash") or {}
            report_stage("artifact", skipped=not (
                artifact_url or artifact_path or flash_source.get("firmware_share_id")
            ))
        if artifact_url:
            artifact_origin = urlparse(artifact_url)
            jenkins_origin = urlparse(str(jenkins.get('base_url') or ''))
            if (
                artifact_origin.scheme not in {'http', 'https'}
                or artifact_origin.scheme != jenkins_origin.scheme
                or artifact_origin.netloc != jenkins_origin.netloc
            ):
                raise ValueError('Artifact URL must use the configured Jenkins origin')
        # 受控固件来源（firmware_share）：创建前只做轻量校验（存在且未
        # 过期）；真实取文件在烧写阶段由 executor 完成，避免计划期长阻塞。
        flash_plan = plan.get('flash') if isinstance(plan.get('flash'), dict) else {}
        if str(flash_plan.get('firmware_share_id') or '').strip():
            from features.firmware import firmware_share_record_snapshot

            share_id = str(flash_plan['firmware_share_id']).strip()
            snapshot = firmware_share_record_snapshot(share_id)
            if not snapshot:
                raise ValueError(f'Firmware share not found: {share_id}')
            if snapshot.get('expired'):
                raise ValueError(f'Firmware share expired: {share_id}')
        if artifact_path:
            from features.automation.artifacts import controller_artifact_roots

            path = Path(artifact_path).expanduser().resolve()
            if not path.is_file() or not any(
                path == root or path.is_relative_to(root)
                for root in controller_artifact_roots()
            ):
                raise ValueError('Firmware artifact is missing or outside the configured firmware roots')
            if path.stat().st_size <= 0:
                raise ValueError('Firmware artifact is empty')

        if report_stage:
            report_stage("worker_suite")
        test_type = str(plan.get('test_type') or '').strip().upper()
        test_mode_skip = str(plan.get('test_mode') or '').strip().lower() == 'skip'
        # 与主测试界面保持一致：CTS-ON-GSI（兼容历史 GSI）运行 CTS 套件，GTS-ROOT/GTS-INTERACTIVE 运行 GTS 套件。
        suite_test_type = {
            'CTS-ON-GSI': 'CTS',
            'GSI': 'CTS',
            'GTS-ROOT': 'GTS',
            'GTS-INTERACTIVE': 'GTS',
        }.get(test_type, test_type)
        worker_id = str(
            plan.get('worker_id') or cluster.config.local_worker_id
        ).strip()
        auto_selected = worker_id == 'auto'
        suite_path = str(plan.get('test_suite') or '').strip()
        selector = plan.get('device_selector') if isinstance(
            plan.get('device_selector'), dict
        ) else {}
        minimum = max(1, int(selector.get('min_count') or 1))
        if plan.get('shard_count', 0) > (len(body.get('devices') or []) or minimum):
            raise ValueError('Shard count exceeds the selected or requested device count')
        flash = plan.get('flash') if isinstance(plan.get('flash'), dict) else {}
        aoa_enabled = (plan.get('aoa') or {}).get('mode') == 'user_build_recovery'
        bootloader_change = plan.get('bootloader', 'keep') != 'keep'
        requires_local_usb = flash.get('mode') != 'skip' or aoa_enabled or bootloader_change
        full_suite = not (
            plan.get('retry_dir') or plan.get('test_module')
            or plan.get('test_case') or plan.get('modules')
        )
        required_memory = (
            float(env_get('GMS_CTS_FULL_MEMORY_GB', '28'))
            if full_suite and suite_test_type == 'CTS' else 0
        )
        if requires_local_usb and minimum != 1:
            raise ValueError('Firmware flashing and AOA require device_selector.min_count = 1')

        all_suites = [
            suite for suite in worker_suites(cluster)
            if suite.get('available')
            and (
                not suite_test_type
                or str(suite.get('suite_type') or '').upper() == suite_test_type
            )
            and (not suite_path or suite.get('tools_path') == suite_path)
        ]
        # The Cluster directory includes heartbeat freshness and admission
        # state, unlike a raw inventory record. Read it once for this preflight.
        worker_directory = {item['id']: item for item in cluster.list_workers() if item.get('id')}
        if test_mode_skip:
            # 纯烧写/纯 AOA run：不要求测试套件，只校验 Worker 可执行性。
            worker = worker_directory.get(worker_id)
            if not worker:
                raise ValueError(f'Worker {worker_id} is not online')
            if not cluster.has_command_agent(worker_id):
                raise ValueError(f'Worker {worker_id} has no durable command Agent')
            selected = None
        elif auto_selected:
            selected = None
            last_error = ''
            for suite in sorted(
                all_suites,
                key=lambda item: (
                    str(item.get('suite_version') or ''),
                    str(item.get('last_scanned_at') or ''),
                ),
                reverse=True,
            ):
                constrained = any(selector.get(key) for key in ('product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix'))
                advanced = bool(plan.get('preparations') or plan.get('shard_count'))
                if advanced:
                    suite_worker = worker_directory.get(suite.get('worker_id'), {})
                    if not (suite_worker.get('capabilities') or {}).get('execution_options_v1'):
                        last_error = 'No matching Worker supports preparations or explicit sharding; update the Worker Agent'
                        continue
                if constrained:
                    matches = [device for device in worker_devices(cluster, suite.get('worker_id', ''))
                               if device.get('state') == 'available' and matches_device_selector(device, selector)]
                    if len(matches) < minimum:
                        continue
                try:
                    candidate, _ = cluster.select_worker(
                        suite.get('suite_key', ''),
                        minimum,
                        require_agent=True,
                        excluded_transports={'adb_proxy'} if requires_local_usb else None,
                        **({'worker_id': suite.get('worker_id', '')} if constrained or advanced else {}),
                    )
                except ValueError as exc:
                    last_error = str(exc)
                    continue
                selected = next(
                    (
                        item for item in all_suites
                        if item.get('worker_id') == candidate
                        and item.get('suite_key') == suite.get('suite_key')
                    ),
                    None,
                )
                if selected:
                    worker_id = candidate
                    break
            if not selected:
                raise ValueError(last_error or 'No Worker has the requested suite and idle devices')
        else:
            worker = worker_directory.get(worker_id)
            if not worker:
                raise ValueError(f'Worker {worker_id} is not online')
            if (plan.get('preparations') or plan.get('shard_count')) and not (worker.get('capabilities') or {}).get('execution_options_v1'):
                raise ValueError('Update the Worker Agent before using preparations or explicit sharding')
            if not cluster.has_command_agent(worker_id):
                raise ValueError(f'Worker {worker_id} has no durable command Agent')
            # Same admission source as the cluster UI and scheduler
            # (features/cluster/admission.py) — manual Worker selection must
            # not re-interpret disk/memory/capacity thresholds on its own.
            from features.cluster import worker_admission_state

            admission = worker_admission_state(worker, required_memory_gb=required_memory)
            if admission['blocked']:
                detail = ', '.join(admission['reasons'])
                raise ValueError(f'Worker {worker_id} is not admissible ({detail})')
            selected = next(
                (suite for suite in all_suites if suite.get('worker_id') == worker_id),
                None,
            )
            if not selected:
                requested = suite_path or test_type
                raise ValueError(f'Test suite {requested} is not available on Worker {worker_id}')

        if required_memory and auto_selected:
            auto_worker = worker_directory.get(worker_id, {})
            available_memory = float(auto_worker.get('memory_available_gb') or 0)
            if available_memory and available_memory < required_memory:
                raise ValueError(
                    f'Worker {worker_id} has {available_memory:.1f} GB memory; '
                    f'{required_memory:.1f} GB is required for full CTS'
                )

        if wifi_ssid and worker_id != cluster.config.local_worker_id:
            wifi_worker = worker_directory.get(worker_id, {})
            if (wifi_worker.get('capabilities') or {}).get('wifi_verification_v1') is not True:
                raise ValueError('Selected Worker does not support verified Wi-Fi; update Worker Agent')
        suite_path = str((selected or {}).get('tools_path') or '')
        plan['worker_id'] = worker_id
        plan['test_suite'] = suite_path
        if not test_mode_skip:
            from features.automation.plan_models import validate_test_execution_spec

            validate_test_execution_spec(plan, require_suite_path=True)
        body['test_plan'] = plan

        if report_stage:
            report_stage("device")
        requested_devices = []
        for item in body.get('devices') or []:
            value = str(
                item.get('serial') or item.get('id') or ''
                if isinstance(item, dict)
                else item
            ).strip()
            if not value:
                continue
            if ':' in value and not value.startswith(f'{worker_id}:'):
                raise ValueError(f'Device {value} belongs to another Worker')
            device_id = value if value.startswith(f'{worker_id}:') else f'{worker_id}:{value}'
            if device_id not in requested_devices:
                requested_devices.append(device_id)
        inventory = {
            item['id']: item for item in worker_devices(cluster, worker_id)
        }
        mismatched = [device_id for device_id in requested_devices if device_id in inventory
                      and not matches_device_selector(inventory[device_id], selector)]
        if mismatched:
            raise ValueError('Selected devices do not match the device conditions: ' + ', '.join(mismatched))
        matching_count = sum(item.get('state') == 'available' and matches_device_selector(item, selector)
                             for item in inventory.values())
        if not requested_devices and matching_count < minimum:
            raise ValueError(f'Only {matching_count} idle devices match the conditions; {minimum} required')
        if requested_devices:
            unavailable = [
                device_id for device_id in requested_devices
                if device_id not in inventory or inventory[device_id].get('state') != 'available'
            ]
            if unavailable:
                raise ValueError(f'Devices are unavailable on {worker_id}: {", ".join(unavailable)}')
            unsupported = [
                device_id for device_id in requested_devices
                if (
                    requires_local_usb
                    and str(inventory[device_id].get('transport') or '').lower()
                    == 'adb_proxy'
                )
            ]
            if unsupported:
                raise ValueError(
                    'ADB Proxy devices cannot be used for ATS firmware flashing or AOA '
                    f'because they have no USB/Fastboot channel: {", ".join(unsupported)}'
                )
            if len(requested_devices) < minimum:
                raise ValueError(f'At least {minimum} devices are required')
        else:
            prefix = str(selector.get('serial_prefix') or '')
            board = str(selector.get('board') or '').lower()
            available = [
                item for item in inventory.values()
                if item.get('state') == 'available'
                and (
                    not requires_local_usb
                    or str(item.get('transport') or '').lower() != 'adb_proxy'
                )
                and (
                    not prefix
                    or str(item.get('serial') or '').startswith(prefix)
                )
                and (
                    not board
                    or board in str(
                        (item.get('properties') or {}).get('board')
                        or (item.get('properties') or {}).get('product')
                        or ''
                    ).lower()
                )
            ]
            if len(available) < minimum:
                raise ValueError(
                    f'Worker {worker_id} has {len(available)} idle devices; {minimum} required'
                )
        if requires_local_usb and requested_devices and len(requested_devices) != 1:
            raise ValueError('Firmware flashing and AOA require exactly one device')
        check_target_recovery = bool(requested_devices and aoa_enabled)
        if report_stage:
            report_stage("target_recovery", skipped=not check_target_recovery)
        if requested_devices and (aoa_enabled or bootloader_change):
            from .recovery_executor import RecoveryExecutorMixin

            device_check = RecoveryExecutorMixin()
            readiness = {'test_plan_json': json.dumps(plan), 'created_by': owner_id}
            snapshots = device_check.snapshot_devices(
                lambda _: list(inventory.values()), worker_id,
                [{'id': device_id} for device_id in requested_devices], readiness,
            )
            readiness['devices_json'] = json.dumps(snapshots)
            error = device_check.recovery_preflash_error(cluster, worker_id, readiness)
            if error:
                raise ValueError(error)
        body['devices'] = requested_devices
        return {
            'runtime_checked': True,
            'suite_key': (selected or {}).get('suite_key', ''),
            'available_device_count': sum(
                item.get('state') == 'available'
                and (
                    not requires_local_usb
                    or str(item.get('transport') or '').lower() != 'adb_proxy'
                )
                and matches_device_selector(item, selector)
                for item in inventory.values()
            ),
        }

    def list_runs(
        self, *, status: str = '', limit: int = 50, created_by: str = ''
    ):
        return self.store.list_runs(
            status=status, limit=limit, created_by=created_by
        )

    def list_active_runs(
        self,
        *,
        statuses: tuple[str, ...] | list[str] | None = None,
        limit: int = 500,
    ):
        return self.store.list_active_runs(statuses=statuses, limit=limit)

    def active_run_ids(self) -> list[str]:
        return self.store.active_run_ids()

    def list_run_summaries(
        self, *, status: str = '', limit: int = 50, created_by: str = ''
    ):
        return self.store.list_run_summaries(
            status=status, limit=limit, created_by=created_by
        )

    def get_run(self, run_id: str):
        run = self.store.get_run(run_id)
        if run is None:
            raise AutomationNotFoundError('Automation run not found')
        return run

    def get_owned_run_by_source_key(
        self, source_key: str, *, owner_id: str,
    ) -> dict[str, Any] | None:
        """Resolve a previously committed Agent submission without a second run.

        Used solely after an idempotency-key collision: owner and source type
        must match before the caller can attach a recovered conversation.
        """
        if not source_key or not owner_id:
            return None
        run = self.store.get_run_by_source_key(source_key)
        if not run or (
            run.get("created_by") != owner_id
            or run.get("source_type") != "assistant_chat"
        ):
            return None
        return run

    def get_retry_successor(self, parent_run_id: str) -> dict[str, Any] | None:
        """Resolve one committed ATS retry child without exposing its repository.

        Follow-up decision and child creation commit in one transaction. The
        owner, exact parent and retry index must all match; a source key alone
        is not sufficient evidence for Agent correlation.
        """
        parent = self.get_run(parent_run_id)
        if parent.get("followup_state") != "retried":
            return None
        root = parent.get("retry_root_run_id") or parent_run_id
        index = int(parent.get("retry_index") or 0) + 1
        child = self.store.get_run_by_source_key(f"retry:{root}:{index}")
        if not child or (
            child.get("retry_of_run_id") != parent_run_id
            or child.get("created_by") != parent.get("created_by")
        ):
            raise AutomationNotFoundError("ATS retry successor not found")
        return child

    def list_run_page(self, *, limit: int = 50, **filters: Any):
        return self.store.list_run_page(limit=limit, **filters)

    def list_events(self, run_id: str):
        self.get_run(run_id)
        return self.store.list_events(run_id)

    def first_stage_event_times(self, run_ids: list[str], stage: str) -> dict[str, str]:
        return self.store.first_stage_event_times(run_ids, stage)

    def list_system_events(
        self, run_id: str, *, level: str = '', query: str = '',
        limit: int = 100, offset: int = 0,
    ):
        """Return one bounded page of run-scoped system events."""
        self.get_run(run_id)
        return self.store.list_system_events(
            run_id, level=level, query=query, limit=limit, offset=offset,
        )

    def record_system_event(self, **event):
        return self.store.record_system_event(**event)

    def cancel_run(self, run_id: str, executor_name: str = 'http'):
        try:
            return self.orchestrator(executor_name).cancel_run(run_id)
        except ValueError as exc:
            raise AutomationNotFoundError('Automation run not found') from exc

    def release_completed_resources(
        self, run_id: str, executor_name: str = 'http', *,
        operator_reviewed: bool = False, reviewer_id: str = '', reason: str = '',
    ):
        self.get_run(run_id)
        return self.orchestrator(executor_name).release_completed_resources(
            run_id, operator_reviewed=operator_reviewed, reviewer_id=reviewer_id, reason=reason,
        )

    def retry_run(
        self,
        run_id: str,
        principal: CurrentUser | None = None,
        *,
        elevated: bool = False,
    ):
        old = self.get_run(run_id)
        if old.get('status') not in TERMINAL_STATUSES:
            raise ValueError('Only terminal automation runs can be retried')
        # 与 create_run 同一人类身份约束（ADR 0012）：Service 公共方法是
        # 统一卡点，不依赖每个调用方自行记得 Web 路由已检查——否则持有
        # 机器主体的内部调用者可绕过 Web 限制直接 Retry。
        require_human_automation_creator(principal)
        # ADR 0012: Retry 是一次新的执行授权。按**当前**主体与提权状态重新
        # 计算能力集合并校验，旧 Run 的能力快照仅作审计参考，不自动成为新
        # Run 的授权依据——否则提权过期或权限收回后仍可通过 Retry 复用
        # 历史高权限快照。
        try:
            old_result = json.loads(old.get('result_json') or '{}')
        except (TypeError, ValueError):
            old_result = {}
        checkpoint = (old_result.get('failure_checkpoint') if isinstance(old_result, dict) else None) or {}
        from features.automation.orchestrator import cleanup_state

        cleanup = cleanup_state(old) if old.get('device_reservation_id') else ''
        # 设备侧的不确定已经过自动确认或人工核对释放后，不再阻止重新执行；
        # 其他阶段的未确认（例如构建调度回执缺失）仍需先完成对账。
        if checkpoint.get('reconcile_required') and cleanup != 'released':
            raise ValueError('Previous run execution is not confirmed; reconcile before rerunning')
        if old.get('device_reservation_id') and cleanup in {'pending', 'reconcile_required'}:
            raise ValueError('Previous run device cleanup is not confirmed; reconcile before rerunning')
        retry_plan, retry_build = run_plan_inputs(json.loads(old['test_plan_json']))
        retry_policy = validate_persisted_execution_plan(retry_plan)
        self._require_patch_authority(retry_build, principal, elevated=elevated)
        self._require_partition_authority(retry_plan, principal, elevated=elevated)
        granted_capabilities = automation_granted_capabilities(
            principal, retry_plan, elevated=elevated
        )
        create_request = AutomationRunCreateRequest(
            profile_id=old['profile_id'],
            source_type=old['source_type'],
            project=old['project'],
            branch=old['branch'],
            gerrit_change_id=old['gerrit_change_id'],
            gerrit_patchset=old['gerrit_patchset'],
            gerrit_subject=old['gerrit_subject'],
            owner=old['owner'],
            jenkins_job=old.get('jenkins_job', ''),
            artifact_url=old['artifact_url'],
            artifact_path=old['artifact_path'],
            devices=[],
            test_plan={},
        )
        run_data = create_request.to_run_dict(self.new_run_id())
        run_data['devices_json'] = old['devices_json']
        # Credentials are inherited only from the encrypted run secret.
        if 'server_password' in retry_build:
            retry_build.pop('server_password')
            run_data['test_plan_json'] = json.dumps(retry_plan, ensure_ascii=False, separators=(',', ':'))
        else:
            run_data['test_plan_json'] = old['test_plan_json']
        run_data['created_by'] = self._require_owner_id(old.get('created_by', ''))
        # A retry inherits the acting principal of the run it repeats when no
        # session is present; an unattributed original stays unattributed.
        run_data['actor_id'] = str(
            principal.actor_id if principal else old.get('actor_id') or ''
        ).strip()
        run_data['created_by_username'] = old.get('created_by_username', '')
        # 审计：资源归属保留原创建者（created_by 不变），但单独记录本次
        # 实际发起 Retry 的人类操作者（管理员代重试场景）。
        run_data['requested_by'] = str(
            getattr(principal, 'username', '') or getattr(principal, 'id', '') or ''
        )
        run_data['worker_id'] = old.get('worker_id', '')
        run_data['retry_of_run_id'] = old['id']
        run_data['retry_limit'] = str(retry_policy.max_retries)
        run_data['granted_capabilities'] = ",".join(granted_capabilities)
        retry_password = self.get_build_password(run_id)
        encrypted_secrets = {}
        if retry_password:
            encrypted_secrets["build_server_password"] = encrypt_secret(retry_password)
        run = self.store.create_run(run_data, encrypted_secrets=encrypted_secrets)
        self.store.append_event(
            run['id'],
            run['status'],
            'info',
            f'Retry created from {run_id}',
            {'source_run_id': run_id, 'requested_by': run_data.get('requested_by', '')},
        )
        return run

    def resume_run(
        self,
        run_id: str,
        principal: CurrentUser | None = None,
        *,
        elevated: bool = False,
    ):
        old = self.get_run(run_id)
        if old.get('status') not in TERMINAL_STATUSES:
            raise ValueError('Only failed terminal automation runs can be resumed')
        require_human_automation_creator(principal)
        try:
            old_result = json.loads(old.get('result_json') or '{}')
        except (TypeError, ValueError):
            old_result = {}
        if not isinstance(old_result, dict):
            old_result = {}
        checkpoint = (old_result.get('failure_checkpoint') if isinstance(old_result, dict) else None) or {}
        from features.automation.orchestrator import cleanup_state

        cleanup = cleanup_state(old) if old.get('device_reservation_id') else ''
        if checkpoint.get('reconcile_required') and cleanup != 'released':
            raise ValueError('Previous run execution is not confirmed; reconcile before resuming')
        if old.get('device_reservation_id') and cleanup in {'pending', 'reconcile_required'}:
            raise ValueError('Previous run device cleanup is not confirmed; reconcile before resuming')
        resume_plan = resume_plan_for_run(old)
        if not resume_plan:
            raise ValueError('Current run state cannot resume from a mid-pipeline stage; use retry instead')

        target_stage = resume_plan['target_stage']
        stage_index = _RESUME_STAGE_ORDER.index(target_stage)
        retry_plan, retry_build = run_plan_inputs(json.loads(old['test_plan_json']))
        retry_policy = validate_persisted_execution_plan(retry_plan)
        effective_plan = copy.deepcopy(retry_plan)
        effective_plan.pop('build', None)
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_FLASHING):
            flash_cfg = effective_plan.get('flash')
            if isinstance(flash_cfg, dict):
                flash_cfg['mode'] = 'skip'
            else:
                effective_plan['flash'] = {'mode': 'skip'}
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_GSI_VERIFYING):
            effective_plan.pop('gsi', None)
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_BOOTLOADER_VERIFYING):
            effective_plan['bootloader'] = 'keep'
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_TESTING):
            effective_plan['test_mode'] = 'skip'
        # 仅校验剩余阶段所需权限：已完成阶段（如构建/GSI）不再要求高权限；
        # 缺失权限时统一抛 AutomationCapabilityError (403 + elevation_required) 以触发前端自动提权。
        granted_capabilities = automation_granted_capabilities(
            principal, effective_plan, elevated=elevated
        )
        self._require_partition_authority(effective_plan, principal, elevated=elevated)
        create_request = AutomationRunCreateRequest(
            profile_id=old['profile_id'],
            source_type=old['source_type'],
            project=old['project'],
            branch=old['branch'],
            gerrit_change_id=old['gerrit_change_id'],
            gerrit_patchset=old['gerrit_patchset'],
            gerrit_subject=old['gerrit_subject'],
            owner=old['owner'],
            jenkins_job=old.get('jenkins_job', ''),
            artifact_url=old['artifact_url'],
            artifact_path=old['artifact_path'],
            devices=[],
            test_plan={},
        )
        run_data = create_request.to_run_dict(self.new_run_id())
        run_data['devices_json'] = old['devices_json']
        if 'server_password' in retry_build:
            retry_build.pop('server_password')
            run_data['test_plan_json'] = json.dumps(retry_plan, ensure_ascii=False, separators=(',', ':'))
        else:
            run_data['test_plan_json'] = old['test_plan_json']
        run_data['created_by'] = self._require_owner_id(old.get('created_by', ''))
        run_data['actor_id'] = str(
            principal.actor_id if principal else old.get('actor_id') or ''
        ).strip()
        run_data['created_by_username'] = old.get('created_by_username', '')
        run_data['requested_by'] = str(
            getattr(principal, 'username', '') or getattr(principal, 'id', '') or ''
        )
        run_data['worker_id'] = old.get('worker_id', '')
        run_data['retry_of_run_id'] = old['id']
        run_data['retry_limit'] = str(retry_policy.max_retries)
        run_data['granted_capabilities'] = ','.join(granted_capabilities)

        run_data['status'] = resume_plan['start_status']
        run_data['current_stage'] = resume_plan['start_status']
        run_data['jenkins_queue_url'] = old.get('jenkins_queue_url', '')
        run_data['jenkins_build_number'] = old.get('jenkins_build_number', '')
        run_data['jenkins_build_url'] = old.get('jenkins_build_url', '')
        run_data['build_artifact_id'] = old.get('build_artifact_id', '')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_FLASHING):
            run_data['flash_stage_id'] = old.get('flash_stage_id', '')
            run_data['flash_command_id'] = old.get('flash_command_id', '')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_AOA_RECOVERING):
            run_data['aoa_command_id'] = old.get('aoa_command_id', '')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_TESTING):
            run_data['cluster_job_id'] = old.get('cluster_job_id', '')
            run_data['attempt_id'] = old.get('attempt_id', '')
            run_data['report_timestamp'] = old.get('report_timestamp', '')
            run_data['report_id'] = old.get('report_id', '')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_REPORT_COLLECTING):
            run_data['test_summary_json'] = old.get('test_summary_json', '{}')

        preserved_keys = ['build_receipt', 'retry_origin']
        if stage_index == _RESUME_STAGE_ORDER.index(RUN_STATUS_FLASHING):
            preserved_keys.append('controller_staged_artifact')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_FLASHING):
            preserved_keys.extend(['flash_receipt', 'flash_staging'])
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_AOA_RECOVERING):
            preserved_keys.append('aoa_result')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_POST_FLASH_VERIFYING):
            preserved_keys.append('post_flash')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_GSI_FLASHING):
            preserved_keys.append('gsi_receipt')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_GSI_VERIFYING):
            preserved_keys.extend(['gsi_recovery', 'gsi_verified'])
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_BOOTLOADER_PREPARING):
            preserved_keys.append('bootloader_receipt')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_BOOTLOADER_VERIFYING):
            preserved_keys.extend(['bootloader_recovery', 'bootloader_verified'])
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_WIFI_CONNECTING):
            preserved_keys.append('wifi_connection')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_TESTING):
            preserved_keys.extend(['test_start', '_pending_report'])
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_REPORT_COLLECTING):
            preserved_keys.append('report_receipt')
        if stage_index > _RESUME_STAGE_ORDER.index(RUN_STATUS_ANALYZING):
            preserved_keys.append('analysis')

        resumed_result = {k: old_result[k] for k in preserved_keys if k in old_result}
        prior_origin = old_result.get('resume_origin') if isinstance(old_result.get('resume_origin'), dict) else {}
        build_run_id = str(prior_origin.get('build_run_id') or old['id'])
        resumed_result['resume_origin'] = {
            'source_run_id': old['id'],
            'build_run_id': build_run_id,
            'target_stage': target_stage,
            'stage_label': resume_plan['stage_label'],
            'skipped_stages': resume_plan['skipped_stages'],
        }
        if resume_plan['needs_device_lock'] and target_stage != RUN_STATUS_FLASHING:
            resumed_result['resume_target_stage'] = target_stage
        run_data['result_json'] = json.dumps(resumed_result, ensure_ascii=False, separators=(',', ':'))

        retry_password = self.get_build_password(run_id)
        encrypted_secrets = {}
        if retry_password:
            encrypted_secrets['build_server_password'] = encrypt_secret(retry_password)
        run = self.store.create_run(run_data, encrypted_secrets=encrypted_secrets)
        self.store.append_event(
            run['id'],
            run['status'],
            'info',
            f'Resumed from {run_id} at stage {target_stage}',
            {
                'source_run_id': run_id,
                'target_stage': target_stage,
                'skipped_stages': resume_plan['skipped_stages'],
                'requested_by': run_data.get('requested_by', ''),
            },
        )
        return run

    @property
    def _last_worker_tick_transitioned(self) -> bool | None:
        local = self.__dict__.get("_worker_tick_local")
        return getattr(local, "transitioned", None) if local is not None else None

    @_last_worker_tick_transitioned.setter
    def _last_worker_tick_transitioned(self, value: bool | None) -> None:
        local = self.__dict__.get("_worker_tick_local")
        if local is None:
            local = threading.local()
            self.__dict__["_worker_tick_local"] = local
        local.transitioned = value

    def worker_tick(
        self,
        executor_name: str = 'stub',
        *,
        exclude_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        chain_instant: bool = False,
    ):
        orch = self.orchestrator(executor_name)
        kwargs: dict[str, Any] = {}
        if exclude_ids:
            kwargs['exclude_ids'] = exclude_ids
        if chain_instant:
            kwargs['chain_instant'] = True
        result = orch.advance_next(**kwargs)
        self._last_worker_tick_transitioned = getattr(orch, 'last_advance_transitioned', None)
        return result

    def schedule_tick(self):
        from .planning import AutomationPlanner

        return AutomationPlanner(self).tick()

    @staticmethod
    def _require_owner_id(owner_id: str) -> str:
        owner = str(owner_id or "").strip()
        if not owner:
            raise ValueError("Automation owner id is required")
        return owner

    @staticmethod
    def _require_actor(principal: CurrentUser | None, declared: str) -> str:
        """Return the acting principal, refusing to borrow the owner's identity."""
        actor = str(declared or (principal.actor_id if principal else "")).strip()
        if not actor:
            raise ValueError("Automation run requires an explicit acting principal")
        return actor

    @staticmethod
    def _require_partition_authority(plan, principal, *, elevated: bool = False):
        if (plan.get("gsi") or plan.get("bootloader", "keep") != "keep") and not (
                elevated or (principal is not None and principal.role == "admin")):
            missing: list[str] = []
            if plan.get("gsi"):
                missing.append("firmware.gsi")
            if plan.get("bootloader") in ("lock", "unlock"):
                missing.append("firmware.bootloader_" + plan["bootloader"])
            raise AutomationCapabilityError(missing or ["firmware.gsi"])

    @staticmethod
    def _require_patch_authority(build: dict[str, Any], principal: CurrentUser | None, *, elevated: bool = False) -> None:
        if 'gerrit_patch' not in build:
            return
        patchset_requests(build['gerrit_patch'])
        if not (elevated or (principal is not None and principal.role == 'admin')):
            raise AutomationCapabilityError(['build.execute'])
        if not build.get('server_id') or not build.get('sdk_source_id'):
            raise ValueError('Gerrit 补丁编译需要 SSH 编译服务器和已登记 SDK')

    def handle_gerrit_webhook(
        self,
        payload: dict[str, Any],
        *,
        created_by: str,
    ):
        owner_id = self._require_owner_id(created_by)
        event = normalize_gerrit_event(payload or {})
        result = self._create_runs_for_event(
            event,
            self.list_profiles(enabled_only=True),
            created_by=owner_id,
        )
        return {'event': event, **result}

    async def poll_gerrit_changes(
        self,
        limit: int = 100,
        *,
        created_by: str,
    ):
        owner_id = self._require_owner_id(created_by)
        if self.gerrit_query is None:
            raise RuntimeError('Gerrit query provider is not configured')
        created = []
        existing = []
        rejected = []
        events = []
        for profile in self.list_profiles(enabled_only=True):
            gerrit = (
                profile.get('gerrit')
                if isinstance(profile.get('gerrit'), dict)
                else {}
            )
            query = str(gerrit.get('query') or '').strip()
            if not query:
                continue
            for change in await self.gerrit_query(owner_id, query, limit):
                event = self._gerrit_change_to_event(change)
                events.append(event)
                result = await asyncio.to_thread(
                    self._create_runs_for_event, event, [profile], created_by=owner_id,
                )
                created.extend(result['created'])
                existing.extend(result['existing'])
                rejected.extend(result['rejected'])
        return {
            'events': events,
            'created': created,
            'existing': existing,
            'rejected': rejected,
            'created_count': len(created),
            'existing_count': len(existing),
            'rejected_count': len(rejected),
        }

    @staticmethod
    def _format_template_map(
        raw: dict[str, Any],
        event: dict[str, Any],
    ) -> dict[str, Any]:
        formatted = {}
        for key, value in (raw or {}).items():
            if not isinstance(value, str):
                formatted[key] = value
                continue
            try:
                formatted[key] = value.format(
                    gerrit_change_id=event.get('change_id', ''),
                    gerrit_patchset=event.get('patchset', ''),
                    project=event.get('project', ''),
                    branch=event.get('branch', ''),
                    revision=event.get('revision', ''),
                )
            except (IndexError, KeyError, ValueError):
                formatted[key] = value
        return formatted

    def _run_request_from_gerrit_event(
        self,
        event: dict[str, Any],
        profile: dict[str, Any],
    ) -> AutomationRunCreateRequest:
        jenkins = profile.get('jenkins') if isinstance(
            profile.get('jenkins'),
            dict,
        ) else {}
        build = profile.get('build') if isinstance(
            profile.get('build'),
            dict,
        ) else {}
        test_plan = profile.get('test_plan') if isinstance(
            profile.get('test_plan'),
            dict,
        ) else {}
        flash = profile.get('flash') if isinstance(
            profile.get('flash'),
            dict,
        ) else {}
        device_selector = profile.get('device_selector') if isinstance(
            profile.get('device_selector'),
            dict,
        ) else {}
        reporting = profile.get('reporting') if isinstance(
            profile.get('reporting'),
            dict,
        ) else {}
        gerrit = profile.get('gerrit') or {}
        patch_input = {}
        if gerrit.get('apply_patchset') is True:
            patch_input['gerrit_patch'] = {
                'change_id': event.get('change_id', ''),
                'patchset': event.get('patchset', ''),
            }
        return AutomationRunCreateRequest(
            profile_id=profile.get('id', ''),
            source_type=event.get('source_type', 'gerrit_webhook'),
            source_key=f"{event.get('source_key', '')}:{profile.get('id', '')}",
            project=event.get('project', ''),
            branch=event.get('branch', ''),
            gerrit_change_id=event.get('change_id', ''),
            gerrit_patchset=event.get('patchset', ''),
            gerrit_subject=event.get('subject', ''),
            owner=event.get('owner', ''),
            test_plan={
                **test_plan,
                'flash': flash,
                'device_selector': device_selector,
                'reporting': reporting,
                'build': {
                    **build,
                    **patch_input,
                    'parameters': self._format_template_map(
                        build.get('parameters') or {},
                        event,
                    ),
                },
                'jenkins': {
                    **jenkins,
                    'parameters': self._format_template_map(
                        jenkins.get('parameters') or {},
                        event,
                    ),
                    'artifact_pattern': jenkins.get(
                        'artifact_pattern',
                        '',
                    ),
                },
            },
        )

    @staticmethod
    def _gerrit_change_to_event(change: dict[str, Any]) -> dict[str, Any]:
        revision = str(
            change.get('current_revision') or change.get('revision') or ''
        )
        revisions = (
            change.get('revisions')
            if isinstance(change.get('revisions'), dict)
            else {}
        )
        revision_info = revisions.get(revision) if revision else {}
        patchset = str(
            change.get('patchset')
            or change.get('patch_set')
            or (revision_info or {}).get('_number')
            or (revision_info or {}).get('number')
            or ''
        )
        return normalize_gerrit_event(
            {
                'type': 'poll',
                'change': {
                    'project': change.get('project', ''),
                    'branch': change.get('branch', ''),
                    'number': (
                        change.get('number')
                        or change.get('_number')
                        or change.get('id')
                        or ''
                    ),
                    'subject': change.get('subject', ''),
                    'owner': change.get('owner') or {},
                },
                'patchSet': {'number': patchset, 'revision': revision},
            }
        )

    def _create_runs_for_event(
        self,
        event: dict[str, Any],
        profiles: list[dict[str, Any]],
        *,
        created_by: str,
    ) -> dict[str, Any]:
        owner_id = self._require_owner_id(created_by)
        matches = match_profiles(event, profiles)
        created = []
        existing = []
        rejected = []
        principal = self._account_resolver(owner_id) if matches else None
        for profile in matches:
            create_request = self._run_request_from_gerrit_event(
                event,
                profile,
            )
            old_run = self.store.get_run_by_source_key(
                create_request.source_key
            )
            if old_run:
                if old_run.get('created_by') == owner_id:
                    existing.append(old_run)
                else:
                    rejected.append({
                        'profile_id': profile.get('id', ''),
                        'error': 'Gerrit event was already assigned to another account',
                    })
                continue
            jenkins = (
                profile.get('jenkins')
                if isinstance(profile.get('jenkins'), dict)
                else {}
            )
            request_data = create_request.model_dump()
            request_data['jenkins_job'] = str(jenkins.get('job') or '')
            try:
                if principal is None or principal.role not in {'admin', 'device_operator', 'user'}:
                    raise ValueError('Gerrit trigger owner must be an enabled platform account')
                run = self.create_run(
                    request_data,
                    created_by=owner_id,
                    principal=principal,
                    actor_id=GERRIT_TRIGGER_ACTOR,
                )
            except ValueError as exc:
                rejected.append({
                    'profile_id': profile.get('id', ''),
                    'error': str(exc),
                })
                continue
            self.store.append_event(
                run['id'],
                run['status'],
                'info',
                'Gerrit event matched automation profile',
                {'event': event, 'profile_id': profile.get('id', '')},
            )
            created.append(run)
        return {
            'matched_profiles': [
                profile.get('id', '') for profile in matches
            ],
            'created': created,
            'existing': existing,
            'rejected': rejected,
        }


def dry_run_profile(
    service: Any,
    profile_id: str,
    request: dict[str, Any],
    *,
    not_found_error: type[Exception],
) -> dict[str, Any]:
    profile = next(
        (
            item
            for item in service.list_profiles()
            if item.get("id") == profile_id
        ),
        None,
    )
    if profile is None:
        raise not_found_error("Automation profile not found")
    event = normalize_gerrit_event(
        {
            "type": "dry-run",
            "change": {
                "project": request.get("project", ""),
                "branch": request.get("branch", ""),
                "number": request.get("change_id")
                or request.get("number")
                or "",
                "subject": request.get("subject", ""),
                "owner": {"email": request.get("owner", "")},
            },
            "patchSet": {
                "number": request.get("patchset", ""),
                "revision": request.get("revision", ""),
            },
        }
    )
    matched = profile_matches_event(profile, event)
    run_request = (
        service._run_request_from_gerrit_event(event, profile).model_dump()
        if matched
        else {}
    )
    return {
        "matched": matched,
        "event": event,
        "profile": profile,
        "run_request": run_request,
    }
