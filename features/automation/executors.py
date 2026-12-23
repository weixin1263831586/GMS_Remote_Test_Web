"""Execution adapters for automation stages."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from features.automation.artifacts import (
    controller_artifact_roots as _controller_artifact_roots,  # noqa: F401
)
from features.automation.artifacts import (
    flash_staging_progress_callback,
    hash_stream_and_rewind,
)
from features.automation.artifacts import (
    validated_controller_artifact as _validated_controller_artifact,
)
from features.automation.build_artifact_transfer import (
    BuildArtifactTransferMixin,
    _artifact_limit_bytes,
    _jenkins_config_from_run,
    _run_jenkins_plan,
)
from features.automation.build_inputs import (
    apply_incremental_build_strategy,
    build_parameters,
    effective_build_command,
    resolve_build_patchsets,
)
from features.automation.executor_contract import (
    AutomationExecutor as AutomationExecutor,
)
from features.automation.executor_contract import (
    StubAutomationExecutor as StubAutomationExecutor,
)
from features.automation.jenkins_client import JenkinsClient
from features.automation.plan_models import partition_expected_hashes, validate_staged_flash_plan
from features.automation.recovery_executor import RecoveryExecutorMixin

# 活跃态清单唯一事实源（与 cluster state_machine 同源设计）；内联副本已收口。
from foundation import cluster_port
from foundation.aoa_recovery_policy import (
    POST_MUTATION_RECOVERY_STAGES,
    confirmed_bootloader_application,
    recovery_correlation,
)
from foundation.cluster_port import ACTIVE_JOB_STATUSES, worker_devices, worker_suites
from foundation.diagnosis_version import device_version_from_properties
from foundation.outbound import create_http_session
from foundation.remote_execution import device_result_unconfirmed
from foundation.runtime_env import env_get
from foundation.test_execution_options import matches_device_selector, validate_execution_options
from foundation.timestamps import parse_utc, utc_iso, utc_now


def _pending_mutation_receipt(checkpoint: dict, *, reason: str) -> dict:
    """Poll durable command identity after an ambiguous response; never resend."""
    since = checkpoint.get("dispatch_pending_since") or utc_iso(utc_now())
    try:
        expired = (utc_now() - parse_utc(since)).total_seconds() >= 300
    except (TypeError, ValueError):
        expired = True
    if expired:
        return {"success": False, "reconcile_required": True,
                "dispatch_pending_since": since,
                "error": "Mutation receipt still unconfirmed; retain reservation for reconciliation"}
    return {"success": True, "running": True, "dispatch_pending_since": since,
            "dispatch_pending": True, "error": reason}


def _run_devices(run: dict[str, Any]) -> list[str]:
    devices = json.loads(run.get("devices_json") or "[]")
    serials = []
    for item in devices:
        if isinstance(item, dict) and item.get("serial"):
            serials.append(str(item["serial"]))
    return serials


def _run_test_plan(run: dict[str, Any]) -> dict[str, Any]:
    return json.loads(run.get("test_plan_json") or "{}")


def _run_result(run: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(run.get("result_json") or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _run_build_plan(run: dict[str, Any]) -> dict[str, Any]:
    plan = _run_test_plan(run)
    build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    return build


def _cluster_tls_profile() -> tuple[str, str]:
    """(controller_url, controller_ca) the local Worker itself is configured with.

    回环 Feature API 调用必须打到 Worker 实际可达的同一端点：部署
    （restart_services.sh）以 TLS 启动服务，executor 若落到旧的明文
    http://127.0.0.1 默认值，TLS 监听端会在返回任何 HTTP 响应前直接
    断开连接（客户端表现为 RemoteDisconnected）。解析方式与
    worker 一致：GMS_CONTROLLER_CA / 集群配置里的 controller_url
    与 controller_ca，配置路径同样支持 GMS_CLUSTER_CONFIG 覆盖。
    """
    from foundation.config_paths import cluster_config_path

    root = Path(__file__).resolve().parents[2]
    default_path = cluster_config_path(root)
    if not default_path.is_file() and env_get("GMS_CLUSTER_CONFIG") is None:
        from foundation.config_paths import example_config_path

        default_path = example_config_path(root, "cluster.json")
    path = Path(env_get("GMS_CLUSTER_CONFIG", default_path))
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
    controller_url = str(raw.get("controller_url") or "").strip()
    controller_ca = env_get(
        "GMS_CONTROLLER_CA", str(raw.get("controller_ca") or "")
    ).strip()
    return controller_url, controller_ca


def _local_tls_certificate() -> str:
    """Loopback TLS 的兜底信任源：签发服务端证书的本机 CA。

    gms-local.crt 是 CA 签发的叶子证书，不能代替信任锚。
    缺少本机 CA 时保留系统信任链校验，不降级为跳过校验。
    """
    from foundation.config_paths import certificates_path

    override = env_get("GMS_CONTROLLER_CA_FILE", "").strip()
    if override:
        return str(Path(override).expanduser())
    certificate = certificates_path(Path(__file__).resolve().parents[2]) / "gms-local-ca.crt"
    return str(certificate) if certificate.is_file() else ""


def _aoa_port_binding_error(
    inventory: dict[str, dict[str, Any]], device_ids: list[str],
) -> str:
    """Explicit configuration error for missing permanent USB port bindings.

    AOA 恢复依赖设备的永久物理 USB 端口绑定。清单中已登记但缺少 usb 属性
    属于持久配置缺口，给出明确错误（fail-fast，不占用预约重试）；设备忙/
    离线（不在清单中）不在此判定，保留既有的有限重试语义。
    """
    missing = []
    for device_id in device_ids:
        item = inventory.get(device_id) or {}
        if item and not str((item.get("properties") or {}).get("usb") or "").strip():
            missing.append(device_id)
    if not missing:
        return ""
    return (
        "Devices have no persistent USB port binding for AOA recovery: "
        f"{', '.join(missing)}; bind physical USB ports in the Worker device "
        "inventory before flashing"
    )


def device_claim_conflict(item: dict[str, Any]) -> str:
    """Return why a Worker device is busy, or ``''`` when it is free.

    The shared claim registry is the one ownership record: a firmware burn, a
    device operation and an ATS reservation all appear there before physical
    work starts, and the inventory annotates each device with the active
    claim. ATS reads that projection so a device already being flashed is
    refused while planning, with a reason, instead of failing later inside
    ``reserve_devices``.
    """
    if not item.get("claimed"):
        return ""
    source_type = str(item.get("claim_source_type") or "").strip()
    label = {
        "firmware": "firmware burn",
        "cluster-reservation": "ATS device reservation",
        "cluster-job": "cluster test job",
    }.get(source_type, "device operation")
    status = str(item.get("claim_status") or "").strip()
    return f"is held by an ongoing {label}" + (
        " awaiting review" if status == "review_required" else ""
    )


class HttpAutomationExecutor(BuildArtifactTransferMixin, RecoveryExecutorMixin):
    """Executor that reuses this service's existing HTTP APIs.

    This is intentionally opt-in from the worker API because it can flash devices
    and launch real GMS tests.
    """

    def __init__(
        self,
        base_url: str = "",
        session: Any = None,
        jenkins_config: dict[str, Any] | None = None,
        build_password_provider: Any = None,
        device_manager: Any = None,
        authority_provider: Any = None,
        automation_store: Any = None,
    ):
        port = env_get("GMS_PORT", "5001")
        controller_url, controller_ca = _cluster_tls_profile()
        self.base_url = (
            base_url
            or env_get("GMS_AUTOMATION_BASE_URL")
            or controller_url
            or f"http://127.0.0.1:{port}"
        ).rstrip("/")
        injected = session is not None
        self.session = session or create_http_session()
        # TLS 端点必须有匹配的信任源；只设置在自建 session 上，
        # 测试注入的 session 保持原样。
        if not injected and self.base_url.startswith("https://"):
            trust = controller_ca or _local_tls_certificate()
            # controller_ca 来自配置/env，统一 expanduser，与本地兜底证书一致。
            self.session.verify = str(Path(trust).expanduser()) if trust else True
        self.jenkins_config = jenkins_config or {}
        self.build_password_provider = build_password_provider
        self.device_manager = device_manager
        # ADR 0012: callable(run) -> machine principal for this run. Loopback
        # Feature API calls authenticate with its short-TTL signed capability
        # token instead of cookies or long-lived admin credentials.
        self.authority_provider = authority_provider
        self.automation_store = automation_store

    def _staging_progress_callback(self, run: dict[str, Any]):
        store = self.automation_store
        run_id = str(run.get("id") or "")
        lease_owner = str(run.get("lease_owner") or "")
        if store is None or not run_id or not lease_owner:
            return None
        return flash_staging_progress_callback(store, run_id, lease_owner)

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _auth_headers(self, run: dict[str, Any]) -> dict[str, str]:
        """Authorization header carrying this run's machine capability."""

        if self.authority_provider is None:
            return {}
        try:
            principal = self.authority_provider(run)
            if principal is None:
                return {}
            from features.auth import mint_capability_token

            token = mint_capability_token(principal)
        except Exception:
            return {}
        return {"Authorization": f"Bearer {token}"}

    def _json_response(self, response: Any) -> dict[str, Any]:
        status_code = int(getattr(response, "status_code", 200) or 200)
        if 400 <= status_code < 500:
            try:
                data = response.json()
            except Exception:
                response.raise_for_status()
                return {"success": False, "error": f"HTTP {status_code}", "status_code": status_code}
            if isinstance(data, dict):
                error = data.get("error") or data.get("message") or data.get("detail") or f"HTTP {status_code}"
                return {"success": False, "error": str(error), "status_code": status_code, "response": data}
        response.raise_for_status()
        data = response.json()
        if data.get("success") is False:
            return {"success": False, "error": data.get("error") or data.get("message") or "request failed", "response": data}
        return {"success": True, "response": data, **(data.get("data") if isinstance(data.get("data"), dict) else {})}

    def trigger_build(self, run: dict[str, Any]) -> dict[str, Any]:
        build_plan = _run_build_plan(run)
        if build_plan.get("provider") == "ssh" or build_plan.get("server_id"):
            try:
                from features.build import get_build_service

                patch_options = {}
                if "gerrit_patch" in build_plan:
                    from asyncio import run as run_async

                    patches = run_async(resolve_build_patchsets(run["created_by"], build_plan["gerrit_patch"]))
                    if run.get("actor_id") == "automation:gerrit" and (
                        len(patches) != 1 or any(
                            run.get(key) != patches[0][field] for key, field in (
                                ("project", "project"), ("branch", "branch"),
                                ("gerrit_change_id", "change_id"), ("gerrit_patchset", "patchset"),
                            )
                        )
                    ):
                        return {"success": False, "error": "Gerrit Patchset 与触发事件不一致"}
                    resolution = build_plan.get("patch_resolution")
                    if resolution is not None:
                        from features.build import patch_identities

                        if patch_identities(resolution.get("patches")) != patch_identities(patches):
                            return {"success": False, "error": "Gerrit Patchset 身份已变化，请重新创建任务"}
                        patch_options["expected_project_identity"] = resolution["project_identity"]
                        if resolution.get("compatibility") is not None:
                            patch_options["expected_patch_compatibility"] = resolution["compatibility"]
                    patch_options["gerrit_patch"] = patches[0] if len(patches) == 1 else patches
                    patch_options["gerrit_keep_patch"] = bool(build_plan.get("gerrit_keep_patch", True))
                build_params = build_parameters(build_plan)
                if build_params.get("clean_mode") == "make_clean" and build_params.get("build_command"):
                    build_params["build_command"] = effective_build_command(build_params)
                incremental_strategy = _run_test_plan(run).get("convergence_incremental_strategy")
                if isinstance(incremental_strategy, dict):
                    build_params = apply_incremental_build_strategy(build_params, incremental_strategy)
                conv_patches = build_plan.get("convergence_patches")
                conv_options = (
                    {
                        "convergence_patches": conv_patches,
                        "convergence_keep_patch": bool(build_plan.get("convergence_keep_patch", False)),
                    }
                    if isinstance(conv_patches, list) and conv_patches
                    else {}
                )
                job = get_build_service().create_job(
                    {
                        "server_id": build_plan.get("server_id", ""),
                        "template_id": build_plan.get("template_id", "rk-android-build"),
                        # SDK 绑定随 profile build 段透传：build 服务在创建期
                        # pin 工作区 manifest（fail-closed），启动前再 recheck。
                        "sdk_source_id": str(build_plan.get("sdk_source_id", "") or ""),
                        "sdk_revision": str(build_plan.get("sdk_revision", "") or ""),
                        "server_password": (
                            self.build_password_provider(run.get("id", ""))
                            if self.build_password_provider
                            else build_plan.get("server_password", "")
                        ),
                        "parameters": build_params,
                        "source_type": run.get("source_type", "automation"),
                        "source_key": f"automation-build:{run.get('id', '')}",
                        # ADR 0010/0012: the build belongs to the creating
                        # ACCOUNT (created_by stores the platform account id),
                        # so the account keeps owning it across token rotation.
                        "owner": str(run.get("created_by") or ""),
                        "actor_id": f"automation:{run['id']}",
                        "automation_run_id": run.get("id", ""),
                    },
                    start=True,
                    **({"require_vendor_boot": True}
                       if (_run_test_plan(run).get("gsi") or {}).get("vendor_from_build") else {}),
                    **patch_options,
                    **conv_options,
                )
                return {
                    "success": True,
                    "jenkins_queue_url": f"build://{job['id']}",
                    "jenkins_build_number": job["id"],
                    "jenkins_build_url": f"/api/build/jobs/{job['id']}",
                    "build_job_id": job["id"],
                    "build_status": job["status"],
                }
            except Exception as exc:
                return {"success": False, "error": str(exc)}

        config = _jenkins_config_from_run(run, self.jenkins_config)
        if not config.get("base_url"):
            return {"success": False, "error": "Jenkins config missing"}
        jenkins_plan = _run_jenkins_plan(run)
        with JenkinsClient(config) as client:
            result = client.trigger_build(run.get('jenkins_job', ''), jenkins_plan.get('parameters') or {})
        return {
            **result,
            "jenkins_queue_url": result.get("queue_url", ""),
        }

    def poll_build(self, run: dict[str, Any]) -> dict[str, Any]:
        build_plan = _run_build_plan(run)
        if build_plan.get("provider") == "ssh" or build_plan.get("server_id"):
            try:
                from features.build import get_build_service

                job_id = run.get("jenkins_build_number") or ""
                if not job_id and str(run.get("jenkins_queue_url") or "").startswith("build://"):
                    job_id = str(run["jenkins_queue_url"])[len("build://"):]
                if not job_id:
                    return {"success": False, "error": "Build job id missing"}
                job = get_build_service().poll_job(job_id)
                artifacts = job.get("artifacts") or []
                result = {
                    "success": True,
                    "building": job.get("status") in {"queued", "running"},
                    "result": "SUCCESS" if job.get("status") == "completed" else ("FAILURE" if job.get("status") == "failed" else ""),
                    "jenkins_build_number": job_id,
                    "jenkins_build_url": f"/api/build/jobs/{job_id}",
                    "build_job_id": job_id,
                    "build": job,
                }
                if job.get("status") == "completed":
                    flash_plan = _run_test_plan(run).get("flash") or {}
                    if flash_plan.get("mode") == "skip":
                        candidates = artifacts[:1]
                    else:
                        # Build templates may also collect partition images,
                        # logs and version metadata. Only a unique update.img
                        # is firmware; partition images are never inferred as
                        # firmware, and non-standard complete images go through
                        # the explicit artifact/share selection instead.
                        candidates = [item for item in artifacts
                                      if Path(str(item.get("path") or "")).name.lower() == "update.img"]
                        if len(candidates) != 1:
                            return {**result, "artifact_path": "", "artifact_url": "",
                                    "artifact_error": ("Build must produce exactly one complete update.img; "
                                                       "partition images are never inferred as firmware")}
                    if candidates:
                        artifact = candidates[0]
                        result["artifact_path"] = artifact.get("path", "")
                        result["artifact_url"] = artifact.get("path", "")
                        result["artifact"] = artifact
                        if (_run_test_plan(run).get("gsi") or {}).get("vendor_from_build"):
                            from features.build import EVIDENCE_SEAL_MAX_ATTEMPTS

                            seal = job.get("evidence_seal")
                            seal = seal if isinstance(seal, dict) else {}
                            attempts = int(seal.get("attempts") or 0)
                            if (str(seal.get("state") or "") != "sealed"
                                    and attempts < EVIDENCE_SEAL_MAX_ATTEMPTS):
                                # Remote artifact digests are sealed in the
                                # background; keep polling instead of failing
                                # the same-build identity check too early.
                                return {**result, "building": True, "evidence_pending": True}
                            from foundation.firmware_flash_policy import debug_boot_image_name

                            gsi_plan = _run_test_plan(run).get("gsi") or {}
                            expected_debug_name = debug_boot_image_name(gsi_plan.get("gki", True))
                            vendor_path = Path(artifact["path"]).with_name(expected_debug_name)
                            vendor = [item for item in artifacts if Path(str(item.get("path") or "")) == vendor_path]
                            if (len(vendor) != 1 or artifact.get("fresh_for_attempt") is not True
                                    or vendor[0].get("fresh_for_attempt") is not True
                                    or any(not re.fullmatch(r"[a-f0-9]{64}", str(item.get("sha256") or ""))
                                           for item in (artifact, vendor[0]))):
                                return {**result, "artifact_error":
                                        f"Build must produce fresh, sealed update.img and {expected_debug_name} in the same directory"}
                            result["vendor_artifact"] = {"path": vendor[0]["path"], "sha256": vendor[0]["sha256"]}
                if job.get("status") not in {"queued", "running", "completed"}:
                    fallback = (
                        "Build failed"
                        if job.get("status") == "failed"
                        else "Build cancelled"
                    )
                    return {
                        **result,
                        "success": False,
                        "building": False,
                        "error": job.get("error") or fallback,
                    }
                return result
            except Exception as exc:
                return {"success": False, "error": str(exc)}

        config = _jenkins_config_from_run(run, self.jenkins_config)
        if not config.get("base_url"):
            return {"success": False, "error": "Jenkins config missing"}
        jenkins_plan = _run_jenkins_plan(run)
        with JenkinsClient(config) as client:
            build_number = run.get("jenkins_build_number", "")
            if not build_number and run.get("jenkins_queue_url"):
                queue = client.get_queue_item(run["jenkins_queue_url"])
                if not queue.get("success"):
                    return {**queue, **({} if queue.get("retry") is True else {"reconcile_required": True})}
                if queue.get("cancelled"):
                    return {"success": False, "error": "Jenkins queue item was cancelled"}
                build_number = queue.get("build_number", "")
                if not build_number:
                    return {"success": True, "building": True, "jenkins_queue_url": run["jenkins_queue_url"]}
            if not build_number:
                return {"success": False, "error": "Jenkins build number missing"}
            result = client.get_build(run.get("jenkins_job", ""), build_number)
        result["jenkins_build_number"] = build_number
        if not result.get("success") and result.get("retry") is not True:
            result["reconcile_required"] = True
        if result.get("success") and not result.get("building") and result.get("result") == "SUCCESS":
            artifact = JenkinsClient.select_artifact(result, str(jenkins_plan.get("artifact_pattern") or ""))
            if artifact.get("success"):
                result["artifact_url"] = artifact.get("url", "")
                result["artifact_path"] = artifact.get("relative_path", "")
                result["artifact"] = artifact.get("artifact")
        return result

    def select_artifact(self, run: dict[str, Any]) -> dict[str, Any]:
        receipt = _run_result(run).get("build_receipt") or {}
        if receipt.get("artifact_error"):
            return {"success": False, "error": receipt["artifact_error"]}
        if run.get("artifact_url") or run.get("artifact_path"):
            return {"success": True, "artifact_url": run.get("artifact_url", ""), "artifact_path": run.get("artifact_path", "")}
        return {"success": False, "error": "No artifact selected"}

    def needs_controller_artifact_staging(self, run: dict[str, Any]) -> bool:
        """Return True when an SSH build artifact should stage on Controller before device lock."""
        plan = _run_test_plan(run)
        flash_plan = plan.get("flash") if isinstance(plan.get("flash"), dict) else {}
        if flash_plan.get("mode") == "skip" or str(flash_plan.get("firmware_share_id") or "").strip():
            return False
        build_plan = _run_build_plan(run)
        is_ssh_build = bool(build_plan.get("provider") == "ssh" or build_plan.get("server_id"))
        artifact_path = str(run.get("artifact_path") or "").strip()
        if not is_ssh_build or not artifact_path or not str(run.get("jenkins_build_number") or "").strip():
            return False
        staged = _run_result(run).get("controller_staged_artifact")
        if isinstance(staged, dict) and staged.get("source_artifact_path") == artifact_path:
            local_path = Path(str(staged.get("firmware_path") or ""))
            expected_size = staged.get("size_bytes")
            if local_path.is_file() and (not expected_size or local_path.stat().st_size == int(expected_size)):
                return False
        return True

    def stage_build_artifact(
        self, run: dict[str, Any], *, on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Stage an SSH build artifact onto the Controller prior to locking physical devices."""
        artifact_path = str(run.get("artifact_path") or "").strip()
        if not artifact_path:
            return {"success": False, "error": "No SSH build artifact path to stage"}
        staged = self._stage_ssh_build_artifact(run, artifact_path, on_progress=on_progress)
        if not staged.get("success"):
            return staged
        return {
            "success": True,
            "controller_staged_artifact": {
                "firmware_path": staged["firmware_path"],
                "size_bytes": int(staged.get("size_bytes") or 0),
                "sha256": str(staged.get("sha256") or ""),
                "source_artifact_path": artifact_path,
            },
        }

    def resolve_firmware_share(
        self, run: dict[str, Any], *, on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """受控固件来源（firmware_share）：烧写前把分享文件暂存到 Controller。

        只凭 flash.firmware_share_id 对应的分享记录取远端文件（存在性、
        过期、远端路径边界与大小上限在 firmware 模块内校验），暂存产物
        落在 Controller 的 artifact-stage 根下，按既有 artifact_path 链路
        烧写；不放宽任意 HTTP URL。
        """
        if run.get("artifact_path") or run.get("artifact_url"):
            return {"success": True, "artifact_url": run.get("artifact_url", ""), "artifact_path": run.get("artifact_path", "")}
        plan = _run_test_plan(run)
        flash = plan.get("flash") if isinstance(plan.get("flash"), dict) else {}
        share_id = str(flash.get("firmware_share_id") or "").strip()
        if not share_id:
            return {"success": False, "error": "flash.firmware_share_id is empty"}
        from features.firmware import resolve_firmware_share_record
        from foundation.redaction import redact_sensitive_text

        try:
            result = resolve_firmware_share_record(
                share_id, run_id=str(run.get("id") or ""), max_bytes=_artifact_limit_bytes(),
                on_progress=on_progress,
            )
        except Exception as exc:
            return {"success": False, "error": f"固件分享暂存失败：{redact_sensitive_text(str(exc))}"}
        if not result.get("ok"):
            return {
                "success": False, "error": str(result.get("reason") or "firmware share unavailable"),
                **({"retry": True} if result.get("retry") is True else {}),
            }
        path = str(result.get("firmware_path") or "")
        try:
            _validated_controller_artifact(path)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "artifact_url": "",
            "artifact_path": path,
            "firmware_share_id": share_id,
            "firmware_sha256": str(result.get("sha256") or ""),
        }

    def select_devices(self, run: dict[str, Any]) -> dict[str, Any]:
        try:

            cluster = cluster_port.get_cluster_service()
            plan = _run_test_plan(run)
            worker_id = str(
                plan.get("worker_id") or run.get("worker_id")
                or cluster.config.local_worker_id
            )
            selector = plan.get("device_selector") if isinstance(
                plan.get("device_selector"), dict
            ) else {}
            minimum = max(1, int(selector.get("min_count") or 1))
            flash_plan = plan.get("flash") if isinstance(
                plan.get("flash"), dict
            ) else {}
            aoa_enabled = self.aoa_enabled(run)
            bootloader_change = plan.get("bootloader", "keep") != "keep"
            requires_local_usb = flash_plan.get("mode") != "skip" or aoa_enabled or bootloader_change

            existing = cluster_port.reservation_by_source(cluster, run["id"])
            if existing:
                inventory = {
                    item["id"]: item
                    for item in worker_devices(cluster, existing["worker_id"])
                }
                unsupported = [
                    item["id"] for item in existing["devices"]
                    if (
                        requires_local_usb
                        and str(
                            (inventory.get(item["id"]) or {}).get("transport") or ""
                        ).lower() == "adb_proxy"
                    )
                ]
                if unsupported:
                    return {
                        "success": False,
                        "error": (
                            "ADB Proxy devices cannot be used for ATS firmware "
                            "flashing or AOA because they have no USB/Fastboot channel: "
                            f"{', '.join(unsupported)}"
                        ),
                    }
                if aoa_enabled or bootloader_change:
                    port_error = _aoa_port_binding_error(
                        inventory, [item["id"] for item in existing["devices"]])
                    if port_error:
                        return {"success": False, "error": port_error}
                if not cluster_port.renew_reservation(cluster, existing["id"]):
                    return {"success": False, "reconcile_required": True,
                            "error": "Existing device reservation lost its execution authority"}
                return {
                    "success": True,
                    "worker_id": existing["worker_id"],
                    "reservation_id": existing["id"],
                    "devices": self.snapshot_devices(
                        lambda worker_id: worker_devices(cluster, worker_id),
                        existing["worker_id"], existing["devices"], run,
                    ),
                    "recovered": True,
                }

            devices = _run_devices(run)
            if worker_id == "auto":
                suite_path = str(plan.get("test_suite") or "")
                suite = next(
                    (item for item in worker_suites(cluster)
                     if item.get("tools_path") == suite_path and item.get("available")),
                    None,
                )
                worker_id, auto_devices = cluster.select_worker(
                    (suite or {}).get("suite_key", ""),
                    minimum,
                    require_agent=True,
                    excluded_transports={"adb_proxy"} if requires_local_usb else None,
                )
                if not devices:
                    devices = auto_devices
            if not cluster.has_command_agent(worker_id):
                return {
                    "success": False,
                    "error": f"Worker {worker_id} has no durable Agent for ATS flash/test",
                }

            if devices:
                normalized = [
                    value if value.startswith(f"{worker_id}:") else f"{worker_id}:{value}"
                    for value in devices
                ]
                inventory = {
                    item["id"]: item
                    for item in worker_devices(cluster, worker_id)
                }
                unsupported = [
                    device_id for device_id in normalized
                    if (
                        requires_local_usb
                        and str(
                            (inventory.get(device_id) or {}).get("transport") or ""
                        ).lower() == "adb_proxy"
                    )
                ]
                if unsupported:
                    return {
                        "success": False,
                        "error": (
                            "ADB Proxy devices cannot be used for ATS firmware "
                            "flashing or AOA because they have no USB/Fastboot channel: "
                            f"{', '.join(unsupported)}"
                        ),
                    }
                busy = [
                    f"{device_id} {device_claim_conflict(inventory[device_id])}"
                    for device_id in normalized
                    if device_claim_conflict(inventory.get(device_id) or {})
                ]
                if busy:
                    return {
                        "success": False,
                        "error": "Devices are busy: " + ", ".join(busy),
                    }
            else:
                inventory = {
                    item["id"]: item
                    for item in worker_devices(cluster, worker_id)
                }
                prefix = str(selector.get("serial_prefix") or "")
                board = str(selector.get("board") or "").lower()
                candidates = []
                for item in inventory.values():
                    properties = item.get("properties") or {}
                    product_board = str(
                        properties.get("board") or properties.get("product") or ""
                    ).lower()
                    if item.get("state") != "available":
                        continue
                    # A device being flashed keeps reporting its protocol state;
                    # only the shared claim says it is already taken.
                    if device_claim_conflict(item):
                        continue
                    if (
                        requires_local_usb
                        and str(item.get("transport") or "").lower() == "adb_proxy"
                    ):
                        continue
                    if prefix and not str(item.get("serial") or "").startswith(prefix):
                        continue
                    if board and board not in product_board:
                        continue
                    if not matches_device_selector(item, selector):
                        continue
                    candidates.append(item["id"])
                if len(candidates) < minimum:
                    return {
                        "success": False,
                        "retry": True,
                        "error": f"not enough idle devices on {worker_id}: have {len(candidates)}, need {minimum}",
                    }
                normalized = candidates[:minimum]

            if aoa_enabled or bootloader_change:
                # 已登记设备缺永久 USB 端口绑定是配置错误：预约前明确失败；
                # 忙/离线设备不在清单中，由下方 reserve 的既有有限重试兜底。
                # 复用当前一次清单查询，不再重复 worker inventory。
                port_error = _aoa_port_binding_error(inventory, normalized)
                if port_error:
                    return {"success": False, "error": port_error}

            snapshots = self.snapshot_devices(
                lambda owner_worker_id: worker_devices(cluster, owner_worker_id),
                worker_id, [{"id": device_id} for device_id in dict.fromkeys(normalized)], run)
            reservation = cluster_port.reserve_devices(
                cluster,
                worker_id,
                normalized,
                # ADR 0010: reservation owner is the creating ACCOUNT, not a
                # synthetic actor id, so it survives token rotation.
                owner_id=str(run.get("created_by") or run.get("owner") or "automation"),
                source_id=run["id"],
            )
            return {
                "success": True,
                "worker_id": worker_id,
                "reservation_id": reservation["id"],
                "devices": snapshots,
            }
        except ValueError as exc:
            return {"success": False, "retry": True, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    @staticmethod
    def release_resources(run: dict[str, Any], *, operator_reviewed: bool = False) -> dict[str, Any]:
        """Release the run's reservation and device claim.

        ``operator_reviewed`` marks an explicit human reconciliation: the
        operator confirmed the device state and that remote work stopped, so
        an uncertain receipt from an already-terminal command no longer pins
        the reservation. Commands that are still active always refuse.
        """
        reservation_id = str(run.get("device_reservation_id") or "")
        if not reservation_id:
            return {"success": True, "released": False}

        cluster = cluster_port.get_cluster_service()
        run_id = str(run.get("id") or "")
        reservation = cluster_port.reservation_record(cluster, reservation_id)
        if not run_id or not reservation or reservation.get("source_id") != run_id:
            return {"success": False, "error": "无法确认设备预约属于当前 Run，已保留占用"}
        wifi_id = str((_run_result(run).get("wifi_connection") or {}).get("command_id") or "")
        if _run_test_plan(run).get("wifi"):
            correlated = cluster_port.correlated_command(cluster, str(run.get("worker_id") or ""),
                                                         "device_action", "wifi_run_id", run_id)
            wifi_id = str((correlated or {}).get("id") or wifi_id)
        partition_id = str((_run_result(run).get("gsi_receipt") or {}).get("command_id") or "")
        if _run_test_plan(run).get("gsi"):
            correlated = cluster_port.correlated_command(cluster, str(run.get("worker_id") or ""),
                                                         "flash_gsi", "automation_run_id", run_id)
            partition_id = str((correlated or {}).get("id") or partition_id)
        bootloader_id = str((_run_result(run).get("bootloader_receipt") or {}).get("command_id") or "")
        if _run_test_plan(run).get("bootloader", "keep") != "keep":
            correlated = cluster_port.correlated_command(cluster, str(run.get("worker_id") or ""),
                                                         "device_action", "automation_run_id", run_id)
            bootloader_id = str((correlated or {}).get("id") or bootloader_id)
        recovery_ids = set()
        plan = _run_test_plan(run)
        for stage in POST_MUTATION_RECOVERY_STAGES:
            if ((stage == "gsi_recovery" and not plan.get("gsi"))
                    or (stage == "bootloader_recovery" and plan.get("bootloader", "keep") == "keep")):
                continue
            checkpoint = _run_result(run).get(stage) or {}
            correlated = cluster_port.correlated_command(cluster, str(run.get("worker_id") or ""),
                "device_action", "automation_recovery_id", recovery_correlation(run_id, stage))
            recovery_ids.update({checkpoint.get("command_id"), (correlated or {}).get("id")})
        for command_id in ({run.get("flash_command_id"), run.get("aoa_command_id"), wifi_id,
                            partition_id, bootloader_id} | recovery_ids) - {None, ""}:
            command = cluster_port.command_record(cluster, command_id)
            if not command or command.get("status") not in {"completed", "failed", "cancelled"}:
                return {"success": False, "error": "关联设备命令尚未确认结束，已保留预约"}
            if device_result_unconfirmed(command.get("result")) and not operator_reviewed:
                return {"success": False, "error": "关联远端操作尚未确认退出，已保留设备锁与预约"}
        target_status = "released" if run.get("status") == "completed" else "cancelled"
        try:
            released = cluster_port.release_reservation(
                cluster, reservation_id, target_status, expected_source_id=run_id
            )
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        return {"success": True, "released": released}

    def flash(self, run: dict[str, Any]) -> dict[str, Any]:
        plan = _run_test_plan(run)
        flash_plan = plan.get("flash") if isinstance(plan.get("flash"), dict) else {}
        try:
            validate_staged_flash_plan(plan)
        except ValueError as exc:
            # A legacy persisted run may already have acquired a reservation
            # or dispatched a correlated command. Preserve its evidence and
            # require reconciliation instead of releasing an uncertain device.
            return {"success": False, "error": str(exc),
                    "reconcile_required": bool(run.get("device_reservation_id") or run.get("flash_command_id"))}
        if flash_plan.get("mode") == "skip":
            return {"success": True, "skipped": True}
        devices = _run_devices(run)
        if len(devices) != 1:
            return {"success": False, "error": "ATS firmware flash requires exactly one reserved device"}
        reservation_id = str(run.get("device_reservation_id") or "")
        if not reservation_id:
            return {"success": False, "error": "ATS device reservation is missing"}
        try:

            cluster = cluster_port.get_cluster_service()
            if not cluster_port.renew_reservation(cluster, reservation_id):
                return {"success": False, "error": "ATS device reservation expired before flash"}
        except Exception as exc:
            return {"success": False, "error": f"failed to renew device reservation: {exc}"}

        worker_id = str(
            run.get("worker_id") or plan.get("worker_id")
            or cluster.config.local_worker_id
        )
        checkpoint = _run_result(run)
        build_receipt = checkpoint.get("build_receipt") or {}
        share_id = str(flash_plan.get("firmware_share_id") or "").strip()
        expected_sha256 = str(
            (checkpoint.get("firmware_sha256") if share_id else build_receipt.get("artifact_sha256")) or ""
        ).strip().lower()
        staging = checkpoint.get("flash_staging") or {}
        staged_sha256 = str(staging.get("firmware_sha256") or "").strip().lower()
        command_id = str(run.get("flash_command_id") or "")
        recovered_stage_id = str(run.get("flash_stage_id") or "")
        if not command_id:
            existing = cluster_port.correlated_command(
                cluster, worker_id, "flash_firmware", "automation_run_id", str(run.get("id") or "")
            )
            if existing:
                command_id = str(existing.get("id") or "")
                recovered_stage_id = str(
                    (existing.get("payload") or {}).get("stage_id") or ""
                )
        digest_conflict = (
            any(value and not re.fullmatch(r"[a-f0-9]{64}", value)
                for value in (expected_sha256, staged_sha256))
            or (expected_sha256 and staged_sha256 and expected_sha256 != staged_sha256)
            or (staged_sha256 and (not command_id or staging.get("command_id") != command_id))
        )
        if digest_conflict:
            return {"success": False, "command_id": command_id, "stage_id": recovered_stage_id,
                    "reconcile_required": bool(command_id or recovered_stage_id or staged_sha256),
                    "error": "Recorded firmware artifact and staging receipt do not agree"}
        expected_sha256 = expected_sha256 or staged_sha256
        if command_id:
            try:
                polled = self._json_response(self.session.get(
                    self._url(f"/api/cluster/commands/{command_id}"),
                    headers=self._auth_headers(run), timeout=30
                ))
            except Exception as exc:
                return {"success": True, "running": True, "command_id": command_id,
                        "stage_id": recovered_stage_id, "poll_error": str(exc)}
            command = polled.get("response", {}).get("command") or polled.get("command") or {}
            status = str(command.get("status") or "")
            actual_sha256 = str((command.get("payload") or {}).get("sha256") or "")
            if status in {"queued", "delivered", "accepted", "running"} and not actual_sha256:
                # Older command responses may omit the payload until terminal.
                return {"success": True, "running": True, "command_id": command_id,
                        "stage_id": recovered_stage_id, "command_status": status}
            if (
                not expected_sha256
                or not re.fullmatch(r"[a-f0-9]{64}", actual_sha256)
                or actual_sha256 != expected_sha256
            ):
                return {"success": False, "command_id": command_id, "stage_id": recovered_stage_id,
                        "reconcile_required": True,
                        "error": "Flash receipt lacks a verifiable match to the staged artifact SHA256"}
            if status in {"queued", "delivered", "accepted", "running"}:
                return {"success": True, "running": True, "command_id": command_id,
                        "stage_id": recovered_stage_id, "command_status": status,
                        "firmware_sha256": actual_sha256}
            flash_result = command.get("result") or {}
            uncertain = status not in {"completed", "failed", "cancelled"} or device_result_unconfirmed(flash_result)
            if status != "completed" or flash_result.get("success") is False or uncertain:
                return {"success": False, "command_id": command_id,
                        "stage_id": recovered_stage_id, "reconcile_required": bool(uncertain),
                        "error": command.get("error") or flash_result.get("error") or f"cluster flash {status or 'unknown'}"}
            return {"success": True, "running": False, "command_id": command_id,
                    "stage_id": recovered_stage_id, "flash_result": flash_result,
                    "firmware_sha256": actual_sha256}

        recovery_error = self.recovery_preflash_error(cluster, worker_id, run)
        if recovery_error:
            return {"success": False, "error": recovery_error}

        build_plan = _run_build_plan(run)
        is_ssh_build = bool(build_plan.get("provider") == "ssh" or build_plan.get("server_id"))
        cleanup_path = ""
        if share_id:
            staged = self.resolve_firmware_share(run)
            if not staged.get("success"):
                return staged
            firmware_path = str(staged.get("artifact_path") or staged.get("artifact_url") or "")
            expected_sha256 = expected_sha256 or str(staged.get("firmware_sha256") or "").strip().lower()
            # 排队阶段已持久化的暂存文件由 retention 管理；旧版在途 Run
            # 的兜底解析没有持久引用，上传完成后即可清理。
            if not (run.get("artifact_path") or run.get("artifact_url")):
                cleanup_path = firmware_path
        elif is_ssh_build:
            firmware_path = run.get("artifact_path") or run.get("artifact_url")
        else:
            firmware_path = run.get("artifact_url") or run.get("artifact_path")
        if not firmware_path:
            return {"success": False, "error": "No firmware artifact path/url"}
        staging_progress = self._staging_progress_callback(run)
        staged_inline_sha256 = ""
        prestaged = checkpoint.get("controller_staged_artifact")
        if (
            is_ssh_build
            and not share_id
            and isinstance(prestaged, dict)
            and prestaged.get("source_artifact_path") == str(firmware_path)
            and Path(str(prestaged.get("firmware_path") or "")).is_file()
            and (
                not prestaged.get("size_bytes")
                or Path(str(prestaged["firmware_path"])).stat().st_size == int(prestaged["size_bytes"])
            )
        ):
            firmware_path = str(prestaged["firmware_path"])
            cleanup_path = firmware_path
            staged_inline_sha256 = str(prestaged.get("sha256") or "").strip().lower()
        elif is_ssh_build and not share_id:
            staged = self._stage_ssh_build_artifact(
                run, str(firmware_path), on_progress=staging_progress,
            )
            if not staged.get("success"):
                return staged
            firmware_path = staged["firmware_path"]
            cleanup_path = staged.get("cleanup_path", "")
            staged_inline_sha256 = str(staged.get("sha256") or "").strip().lower()
        elif not share_id and str(firmware_path).startswith(("http://", "https://")):
            staged = self._stage_http_artifact(
                run, str(firmware_path), on_progress=staging_progress,
            )
            if not staged.get("success"):
                return staged
            firmware_path = staged["firmware_path"]
            cleanup_path = staged.get("cleanup_path", "")
            staged_inline_sha256 = str(staged.get("sha256") or "").strip().lower()
        try:
            path = _validated_controller_artifact(str(firmware_path))
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        dispatch_started = False
        try:
            from requests_toolbelt.multipart.encoder import MultipartEncoder

            with path.open("rb") as source:
                # Reuse the inline SHA-256 from this run's private Controller
                # staging pass when verified; otherwise hash the exact handle.
                if re.fullmatch(r"[a-f0-9]{64}", staged_inline_sha256):
                    controller_sha256 = staged_inline_sha256
                else:
                    controller_sha256 = hash_stream_and_rewind(source)
                if expected_sha256 and controller_sha256 != expected_sha256:
                    return {
                        "success": False,
                        "error": "Controller artifact SHA256 conflicts with the approved build/share receipt",
                    }
                expected_sha256 = controller_sha256
                from foundation.aoa_recovery_policy import firmware_compatibility

                declaration = (firmware_compatibility((plan.get("aoa") or {}).get("metadata") or {},
                    plan["aoa"]["commands"]) if self.aoa_enabled(run) else None)
                conv_partitions = [
                    str(p).strip()
                    for p in (flash_plan.get("convergence_partitions") or [])
                    if str(p).strip() and str(p).strip() != "full"
                ]
                stage_fields = {
                    "worker_id": worker_id,
                    "devices": ",".join(devices),
                    "reservation_id": reservation_id,
                    "automation_run_id": run["id"],
                    **({"expected_sha256": expected_sha256} if expected_sha256 else {}),
                    **({"aoa_firmware_sha256": declaration["sha256"]} if declaration else {}),
                    **({"convergence_partitions": ",".join(conv_partitions)} if conv_partitions else {}),
                }
                # Same-host local Worker fast-path: let Cluster link/stage the
                # verified Controller file directly without streaming multi-GB
                # Multipart bytes over HTTP loopback.
                if worker_id == cluster_port.get_local_worker_id():
                    dispatch_started = True
                    response = self.session.post(
                        self._url("/api/cluster/firmware/stage"),
                        data={**stage_fields, "controller_source_path": str(path)},
                        headers=self._auth_headers(run),
                        timeout=3600,
                    )
                else:
                    encoder = MultipartEncoder(fields={
                        **stage_fields,
                        "firmware_file": (path.name, source, "application/octet-stream"),
                    })
                    # Once dispatch starts, a lost HTTP response does not prove that
                    # the Worker did not begin flashing. Preserve the reservation.
                    dispatch_started = True
                    response = self.session.post(
                        self._url("/api/cluster/firmware/stage"),
                        data=encoder,
                        headers={
                            "Content-Type": encoder.content_type,
                            **self._auth_headers(run),
                        },
                        timeout=3600,
                    )
            result = self._json_response(response)
        except Exception as exc:
            hint = ""
            if "RemoteDisconnected" in str(exc) or "Connection aborted" in str(exc):
                hint = ("；端点未返回任何响应即断开连接，请核对 controller_url/"
                        "GMS_AUTOMATION_BASE_URL 的协议是否与服务的 TLS 监听一致")
            return {"success": False, "reconcile_required": dispatch_started,
                    "error": f"failed to stage firmware for Worker: {exc}{hint}"}
        finally:
            if cleanup_path:
                try:
                    Path(cleanup_path).unlink(missing_ok=True)
                except OSError:
                    pass
        command_id = str(
            result.get("response", {}).get("command_id") or result.get("command_id") or ""
        )
        stage_id = str(result.get("response", {}).get("stage_id") or result.get("stage_id") or "")
        if not result.get("success") or not command_id:
            # Without a durable receipt we cannot establish that the remote
            # side effect never started. Do not release or replay it.
            return {**result, "success": False, "reconcile_required": True,
                    "command_id": command_id, "stage_id": stage_id,
                    "error": result.get("error") or "firmware stage did not return a command id"}
        actual_sha256 = str((result.get("response") or {}).get("sha256") or result.get("sha256") or "")
        if expected_sha256 and actual_sha256 != expected_sha256:
            return {"success": False, "command_id": command_id, "stage_id": stage_id,
                    "reconcile_required": True, "error": "Firmware staging receipt does not match the expected artifact SHA256"}
        return {"success": True, "running": True, "command_id": command_id,
                "stage_id": stage_id, "firmware_sha256": actual_sha256, "deduplicated": bool(
                    result.get("response", {}).get("deduplicated")
                )}

    def flash_partitions(self, run: dict[str, Any]) -> dict[str, Any]:
        """Dispatch or recover the existing Cluster GSI command under the same lease."""
        plan = _run_test_plan(run)
        gsi = plan.get("gsi") or {}
        state = _run_result(run)
        try:
            expected = partition_expected_hashes(plan, state)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        if gsi.get("vendor_from_build"):
            receipt = state.get("build_receipt") or {}
            vendor = receipt.get("vendor_artifact") or {}
            base_path = Path(str(run.get("artifact_path") or "."))
            from foundation.firmware_flash_policy import debug_boot_image_name

            expected_debug_name = debug_boot_image_name(gsi.get("gki", True))
            vendor_path = str(vendor.get("path") or "").strip()
            if (str(receipt.get("job_id")) != str(run.get("jenkins_build_number"))
                    or base_path.name != "update.img"
                    or not vendor_path
                    or base_path.with_name(expected_debug_name) != Path(vendor_path)
                    or receipt.get("artifact_sha256") != (state.get("flash_receipt") or {}).get("firmware_sha256")):
                return {"success": False, "reconcile_required": True,
                        "error": "Vendor Boot receipt does not match the flashed build"}
        if (not expected or state.get("post_flash", {}).get("verified") is not True
                or (state.get("aoa_result") or {}).get("adb_recovered") is not True
                or (state.get("aoa_result") or {}).get("adb_state") != "device"
                or len(_run_devices(run)) != 1 or not run.get("device_reservation_id")):
            return {"success": False, "reconcile_required": True,
                    "error": "GSI requires verified update.img and AOA USB debugging recovery"}
        cluster = cluster_port.get_cluster_service()
        worker = str(run.get("worker_id") or "")
        if not cluster_port.renew_reservation(cluster, run["device_reservation_id"]):
            return {"success": False, "reconcile_required": True, "error": "Device reservation expired"}
        identities = json.loads(run.get("devices_json") or "[]")
        identity = identities[0] if isinstance(identities, list) and identities else {}
        expected_port = str(identity.get("usb_port_path") or "")
        command = cluster_port.correlated_command(cluster, worker, "flash_gsi", "automation_run_id", run["id"])
        recorded = (state.get("gsi_receipt") or {}).get("command_id")
        if command:
            payload = command.get("payload") or {}
            command_id = command["id"]
            hashes = {item["kind"]: item["sha256"] for item in payload.get("files") or []}
            if (hashes != expected or payload.get("reservation_id") != run["device_reservation_id"]
                    or payload.get("automation_run_id") != run["id"]
                    or (expected_port and payload.get("usb_port_path") != expected_port)
                    or payload.get("gki") != gsi.get("gki", True)
                    or payload.get("devices") != _run_devices(run)
                    or (recorded and recorded != command_id)):
                return {"success": False, "reconcile_required": True, "command_id": command_id,
                        "error": "GSI command identity does not match the sealed plan"}
            receipt = {"command_id": command_id, "sha256": hashes,
                       "gki": payload["gki"], "stage_id": payload["stage_id"]}
            status = command.get("status")
            if status in {"queued", "delivered", "accepted", "running"}:
                return {"success": True, "running": True, **receipt}
            result = command.get("result") or {}
            if status != "completed" or result.get("success") is not True or device_result_unconfirmed(result):
                return {"success": False, "reconcile_required": True, **receipt,
                        "error": command.get("error") or result.get("error") or "GSI completion not confirmed"}
            from foundation.firmware_flash_policy import validate_gsi_execution_receipt

            try:
                identity = json.loads(run.get("devices_json") or "[]")[0]
                validate_gsi_execution_receipt(result, expected, gsi.get("gki", True),
                                               _run_devices(run)[0], identity.get("usb_port_path", ""))
            except (ValueError, TypeError, IndexError) as exc:
                return {"success": False, "reconcile_required": True, **receipt, "error": str(exc)}
            return {"success": True, **receipt, "operation_result": result}
        if recorded:
            return {"success": False, "reconcile_required": True, "error": "Recorded GSI command is missing"}
        if (state.get("gsi_receipt") or {}).get("dispatch_pending_since"):
            return _pending_mutation_receipt(state["gsi_receipt"], reason="Waiting for correlated GSI command")
        recovery_error = self.recovery_preflash_error(cluster, worker, run)
        if recovery_error:
            return {"success": False, "reconcile_required": True, "error": recovery_error}
        if gsi.get("recovery_profile"):
            from .recovery_executor import validate_gsi_recovery_for_run

            try:
                validate_gsi_recovery_for_run(run)
            except ValueError as exc:
                return {"success": False, "error": str(exc), "reconcile_required": True}
        identity = json.loads(run.get("devices_json") or "[]")[0]
        inventory = {item["id"]: item for item in worker_devices(cluster, worker)}
        device = inventory.get(_run_devices(run)[0]) or {}
        if (not identity.get("usb_port_path") or
                (device.get("properties") or {}).get("usb") != identity["usb_port_path"]):
            return {"success": False, "reconcile_required": True, "error": "GSI physical USB identity changed"}
        dispatch_attempted = False
        try:
            from requests_toolbelt.multipart.encoder import MultipartEncoder

            from features.firmware import assert_uploaded_firmware_owner

            with ExitStack() as files:
                fields = {"worker_id": worker, "devices": ",".join(_run_devices(run)),
                          "reservation_id": run["device_reservation_id"], "automation_run_id": run["id"],
                          "gki": str(gsi.get("gki", True)).lower(), "usb_port_path": identity["usb_port_path"]}
                for kind, digest in expected.items():
                    if kind == "vendor" and gsi.get("vendor_from_build"):
                        staged = self._stage_ssh_build_artifact(run, vendor["path"])
                        if not staged.get("success"):
                            return staged
                        if staged.get("cleanup_path"):
                            files.callback(Path(staged["cleanup_path"]).unlink, missing_ok=True)
                        path = _validated_controller_artifact(staged["firmware_path"])
                    else:
                        path = _validated_controller_artifact(gsi[kind + "_path"])
                        assert_uploaded_firmware_owner(path, str(run.get("created_by") or ""), kind)
                    source = files.enter_context(path.open("rb"))
                    if hash_stream_and_rewind(source) != digest:
                        return {"success": False, "error": "GSI image changed after plan creation"}
                    fields[kind + "_sha256"] = digest
                    fields[kind + "_file"] = (path.name, source, "application/octet-stream")
                encoder = MultipartEncoder(fields=fields)
                dispatch_attempted = True
                response = self._json_response(self.session.post(
                    self._url("/api/cluster/gsi/stage"), data=encoder,
                    headers={"Content-Type": encoder.content_type, **self._auth_headers(run)}, timeout=3600))
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
            if dispatch_attempted and not 400 <= status < 500:
                return _pending_mutation_receipt({}, reason="GSI dispatch response lost")
            return {"success": False, "reconcile_required": True, "error": f"GSI staging not confirmed: {exc}"}
        data = response.get("response") or response
        if not response.get("success"):
            return {"success": False, "reconcile_required": True, "error": "GSI staging rejected"}
        if not data.get("command_id"):
            return _pending_mutation_receipt({}, reason="GSI dispatch receipt missing")
        if data.get("sha256") != expected:
            return {"success": False, "reconcile_required": True, "command_id": data["command_id"],
                    "error": "GSI staging receipt digest mismatch"}
        return {"success": True, "running": True, "command_id": data["command_id"],
                "stage_id": data.get("stage_id"), "sha256": expected, "gki": gsi.get("gki", True)}

    def prepare_bootloader(self, run: dict[str, Any]) -> dict[str, Any]:
        """Use the public lease-protected action; never issue raw fastboot here."""
        policy = _run_test_plan(run).get("bootloader", "keep")
        if policy not in {"lock", "unlock"}:
            return {"success": False, "error": "Invalid Bootloader preparation policy"}
        worker = str(run.get("worker_id") or "")
        devices = _run_devices(run)
        cluster = cluster_port.get_cluster_service()
        if len(devices) != 1 or not cluster_port.renew_reservation(cluster, run["device_reservation_id"]):
            return {"success": False, "reconcile_required": True, "error": "Bootloader reservation lost"}
        identities = json.loads(run.get("devices_json") or "[]")
        identity = identities[0] if isinstance(identities, list) and identities else {}
        expected_port = str(identity.get("usb_port_path") or "")
        command = cluster_port.correlated_command(cluster, worker, "device_action", "automation_run_id", run["id"])
        recorded = (_run_result(run).get("bootloader_receipt") or {}).get("command_id")
        if command:
            command_id = command["id"]
            payload = command.get("payload") or {}
            claim_source = str(payload.get("claim_source_id") or "")
            expected_claim = f"reservation:{run['device_reservation_id']}"
            if (payload.get("action") != "bootloader_" + policy
                    or payload.get("automation_run_id") != run["id"]
                    or payload.get("devices") != devices
                    or (expected_port and payload.get("usb_port_path") != expected_port)
                    or (claim_source and claim_source != expected_claim)
                    or (recorded and recorded != command_id)):
                return {"success": False, "reconcile_required": True, "error": "Bootloader command identity mismatch"}
            if command.get("status") in {"queued", "delivered", "accepted", "running"}:
                return {"success": True, "running": True, "command_id": command_id}
            result = command.get("result") or {}
            if not confirmed_bootloader_application(command, devices[0]):
                return {"success": False, "reconcile_required": True, "command_id": command_id,
                        "error": command.get("error") or "Bootloader action not confirmed"}
            return {"success": True, "command_id": command_id, "operation_result": result,
                    "applied_pending_boot": any(item.get("applied_pending_boot") is True
                        for item in result.get("results") or [] if isinstance(item, dict))}
        if recorded:
            return {"success": False, "reconcile_required": True, "error": "Recorded Bootloader command is missing"}
        checkpoint = _run_result(run).get("bootloader_receipt") or {}
        if checkpoint.get("dispatch_pending_since"):
            return _pending_mutation_receipt(checkpoint, reason="Waiting for correlated Bootloader command")
        # A successful property observation can avoid a redundant destructive operation.
        observed = self._verify_cluster_post_flash(run, worker, devices, {})
        target = "1" if policy == "lock" else "0"
        if observed.get("success") and observed.get("bootloader_locked") == target:
            return {"success": True, "verified": True, "skipped": True, "bootloader_locked": target}
        if not observed.get("success") or observed.get("bootloader_locked") not in {"0", "1"}:
            return {"success": False, "reconcile_required": True, "error": "Bootloader source state is not verified"}
        if not self.aoa_enabled(run):
            return {"success": False, "reconcile_required": True,
                    "error": "Configure AOA recovery before changing the Bootloader state"}
        recovery_error = self.recovery_preflash_error(cluster, worker, run)
        if recovery_error:
            return {"success": False, "reconcile_required": True, "error": recovery_error}
        identity = json.loads(run.get("devices_json") or "[]")[0]
        if not identity.get("usb_port_path"):
            return {"success": False, "reconcile_required": True, "error": "Bootloader physical USB identity is missing"}
        try:
            response = self._json_response(self.session.post(
                self._url("/api/cluster/devices/actions"),
                json={"worker_id": worker, "devices": devices, "action": "bootloader_" + policy,
                      "automation_run_id": run["id"], "usb_port_path": identity["usb_port_path"]},
                headers=self._auth_headers(run), timeout=180))
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
            if not 400 <= status < 500:
                return _pending_mutation_receipt({}, reason="Bootloader dispatch response lost")
            return {"success": False, "reconcile_required": True,
                    "error": f"Bootloader operation not confirmed: {exc}"}
        data = response.get("response") or response
        if not response.get("success"):
            return {"success": False, "reconcile_required": True, "error": "Bootloader action failed"}
        if not data.get("command_id"):
            return _pending_mutation_receipt({}, reason="Bootloader dispatch receipt missing")
        return {"success": True, "running": True, "command_id": data["command_id"]}

    def verify_partition_environment(self, run: dict[str, Any]) -> dict[str, Any]:
        """Verify the booted System/Vendor pair without reusing the base receipt."""
        plan = _run_test_plan(run)
        state = _run_result(run)
        base = state.get("post_flash") or {}
        gsi = plan.get("gsi") or {}
        checked = self._verify_cluster_post_flash(run, str(run.get("worker_id") or ""), _run_devices(run), {})
        if not checked.get("success"):
            return checked
        if gsi:
            expected_system = gsi.get("system_fingerprint") if gsi.get("system_path") else base.get("system_fingerprint")
            system_ok = (
                bool(checked.get("system_fingerprint"))
                if gsi.get("system_path") and not expected_system
                else bool(expected_system and checked.get("system_fingerprint") == expected_system)
            )
            if (not system_ok
                    or not base.get("vendor_fingerprint")
                    or checked.get("vendor_fingerprint") != base["vendor_fingerprint"]
                    or checked.get("bootloader_locked") != "0"):
                return {"success": False, "error": "GSI System/Vendor identity or unlock state does not match"}
        policy = plan.get("bootloader", "keep")
        if policy != "keep" and not gsi:
            keys = ("system_fingerprint", "vendor_fingerprint")
            if any(not base.get(key) or checked.get(key) != base[key] for key in keys):
                return {"success": False, "error": "Bootloader operation changed the verified System/Vendor identity"}
        if policy != "keep" and checked.get("bootloader_locked") != ("1" if policy == "lock" else "0"):
            return {"success": False, "error": "Bootloader state does not match the requested policy"}
        return checked

    def _verify_cluster_post_flash(
        self, run: dict[str, Any], worker_id: str, devices: list[str], verify: dict[str, Any]
    ) -> dict[str, Any]:
        """Probe the exact reserved Worker device and validate its flashed build."""
        identities = json.loads(run.get("devices_json") or "[]")
        expected_port = str(
            (identities[0] if isinstance(identities, list) and identities else {}).get("usb_port_path")
            or ""
        )
        try:
            response = self.session.post(
                self._url("/api/cluster/devices/actions"),
                json={"worker_id": worker_id, "devices": devices, "action": "props",
                      "usb_port_path": expected_port},
                headers=self._auth_headers(run),
                timeout=45,
            )
            result = self._json_response(response)
        except Exception as exc:
            return {
                "success": False,
                "retry": True,
                "error": f"post-flash device is not reachable: {exc}",
            }
        if not result.get("success"):
            return {
                "success": False,
                "retry": True,
                "error": result.get("error") or "post-flash property probe failed",
            }
        payload = result.get("response") or result
        property_pairs = [
            (str(item.get("name") or ""), str(item.get("value") or ""))
            for item in payload.get("rows") or []
            if isinstance(item, dict) and item.get("name")
        ]
        properties = dict(property_pairs)
        boot_completed = properties.get("sys.boot_completed", "")
        fingerprint = device_version_from_properties(property_pairs).get("build_fingerprint", "")
        if boot_completed != "1" or not fingerprint:
            return {
                "success": False,
                "retry": True,
                "error": "device boot or unambiguous build fingerprint not confirmed after flashing",
                "boot_completed": boot_completed,
            }
        identities = {
            key: properties.get(key, "")
            for key in (
                "ro.product.device",
                "ro.product.name",
                "ro.product.model",
                "ro.product.board",
            )
        }
        expected_product = str(verify.get("product") or "").strip()
        identity_text = " ".join(identities.values())
        if expected_product and expected_product.lower() not in identity_text.lower():
            return {
                "success": False,
                "retry": False,
                "error": f"post-flash product mismatch: expected '{expected_product}', got '{identity_text.strip()}'",
                "identities": identities,
                "fingerprint": fingerprint,
            }
        exact_fingerprint = str(verify.get("fingerprint") or "").strip()
        contains = str(verify.get("fingerprint_contains") or "").strip()
        if exact_fingerprint and fingerprint != exact_fingerprint:
            return {
                "success": False,
                "retry": False,
                "error": "post-flash fingerprint does not match the expected build",
                "fingerprint": fingerprint,
            }
        if contains and contains.lower() not in fingerprint.lower():
            return {
                "success": False,
                "retry": False,
                "error": f"post-flash fingerprint is missing '{contains}'",
                "fingerprint": fingerprint,
            }
        return {
            "success": True,
            "verified": True,
            "worker_id": worker_id,
            "devices": devices,
            "boot_completed": boot_completed,
            "fingerprint": fingerprint,
            "identities": identities,
            "system_fingerprint": properties.get("ro.system.build.fingerprint", ""),
            "vendor_fingerprint": properties.get("ro.vendor.build.fingerprint", ""),
            "bootloader_locked": properties.get("ro.boot.flash.locked", ""),
        }

    def connect_wifi(self, run: dict[str, Any]) -> dict[str, Any]:
        """Resume the existing lease-protected device action, never launch an independent ADB path."""
        from features.automation.plan_models import workflow_wifi_ssid
        from foundation.timestamps import try_parse_utc, utc_now

        ssid = workflow_wifi_ssid(_run_test_plan(run))
        worker_id = str(run.get("worker_id") or "")
        devices = _run_devices(run)
        if not ssid or not worker_id or len(devices) != 1:
            return {"success": False, "error": "Verified Wi-Fi requires a configured SSID and one reserved device"}
        cluster = cluster_port.get_cluster_service()
        run_id = str(run["id"])
        checkpoint = _run_result(run)
        command_id = str((checkpoint.get("wifi_connection") or {}).get("command_id") or "")
        command = cluster_port.command_record(cluster, command_id) if command_id else None
        if not command:
            command = cluster_port.correlated_command(cluster, worker_id, "device_action", "wifi_run_id", run_id)
        if command:
            command_id = str(command["id"])
            status = command.get("status")
            if status in {"completed", "failed", "cancelled"}:
                result = command.get("result") or {}
                unconfirmed = device_result_unconfirmed(result)
                results = result.get("results") or []
                verified = (status == "completed" and not unconfirmed and len(results) == 1
                            and results[0].get("device") == devices[0].removeprefix(worker_id + ":")
                            and results[0].get("ssid") == ssid and results[0].get("verified") is True)
                reason = str((results[0].get("reason") if results else "") or "").strip()
                error_msg = (
                    f"Wi-Fi association or network validation failed ({reason})"
                    if reason
                    else "Wi-Fi association or network validation failed"
                )
                return {"success": verified, "verified": verified, "command_id": command_id,
                        "reconcile_required": bool(unconfirmed),
                        **({} if verified else {"error": error_msg})}
        started = try_parse_utc(str(checkpoint.get("stage_started_at") or run.get("updated_at") or ""))
        if started is None or (utc_now() - started).total_seconds() > 180:
            return {"success": False, "reconcile_required": True, "command_id": command_id,
                    "error": "Wi-Fi operation exceeded its budget; reconcile before releasing the device"}
        if command_id:
            return {"success": True, "running": True, "command_id": command_id}
        response = None
        try:
            response = self.session.post(
                self._url("/api/cluster/devices/actions"),
                json={"worker_id": worker_id, "devices": devices, "action": "wifi",
                      "ssid": ssid, "verify_wifi": True, "automation_run_id": run_id},
                headers=self._auth_headers(run), timeout=30)
            result = self._json_response(response)
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", 0) or getattr(response, "status_code", 0)
            if 400 <= code < 500:
                return {"success": False, "reconcile_required": True,
                        "error": f"Verified Wi-Fi request rejected (HTTP {code})"}
            # Cluster deduplicates this operation by run and action. The
            # next attempt first resolves the durable command by correlation.
            return {"success": True, "running": True, "retry": True,
                    "error": "Wi-Fi dispatch receipt unavailable; retry correlation"}
        command_id = str((result.get("response") or {}).get("command_id") or result.get("command_id") or "")
        if not result.get("success") or not command_id:
            return {"success": False, "reconcile_required": True,
                    "error": "Verified Wi-Fi did not return a durable command receipt"}
        return {"success": True, "running": True, "command_id": command_id}

    def start_test(self, run: dict[str, Any]) -> dict[str, Any]:
        plan = _run_test_plan(run)
        worker_id = str(run.get("worker_id") or plan.get("worker_id") or "")
        if plan.get("gsi") or plan.get("bootloader", "keep") != "keep":
            from features.automation.provenance import device_preparation_evidence

            try:
                device_preparation_evidence(run)
            except (ValueError, TypeError, IndexError) as exc:
                return {"success": False, "reconcile_required": True, "error": str(exc)}
        if not worker_id:

            try:
                worker_id = cluster_port.get_cluster_service().config.local_worker_id
            except (AttributeError, RuntimeError):
                return {"success": False, "error": "Local Worker is not configured"}
        reservation_id = str(run.get("device_reservation_id") or "")
        if reservation_id:
            try:
                cluster = cluster_port.get_cluster_service()
            except (AttributeError, RuntimeError):
                cluster = None
            if cluster is not None:
                try:
                    if not cluster_port.renew_reservation(cluster, reservation_id):
                        return {"success": False, "error": "Device reservation is missing or expired"}
                except Exception as exc:
                    return {"success": False, "retry": True, "error": f"Failed to renew device reservation: {exc}"}
        redmine = plan.get("redmine") if isinstance(plan.get("redmine"), dict) else {}
        include_filters: list[str] = []
        raw_target_cases = plan.get("convergence_target_cases") or []
        raw_modules = plan.get("modules") or []
        if isinstance(raw_target_cases, list) and len(raw_target_cases) > 1:
            for item in raw_target_cases:
                text = str(item or "").strip()
                if not text:
                    continue
                if "::" in text:
                    mod_part, case_part = text.split("::", 1)
                    flt = f"{mod_part.strip()} {case_part.strip()}".strip()
                else:
                    flt = text
                if flt and flt not in include_filters:
                    include_filters.append(flt)
        elif isinstance(raw_modules, list) and len(raw_modules) > 1:
            for mod in raw_modules:
                mod_name = str(mod or "").strip()
                if mod_name and mod_name not in include_filters:
                    include_filters.append(mod_name)

        test_module = "" if include_filters else (plan.get("test_module") or (raw_modules or [""])[0])
        raw_test_case = "" if include_filters else str(plan.get("test_case") or "").strip()
        test_case = raw_test_case.split("::", 1)[1].strip() if "::" in raw_test_case else raw_test_case
        payload = {
            "worker_id": worker_id,
            "test_type": plan.get("test_type", ""),
            "test_module": test_module,
            "test_case": test_case,
            **({"include_filters": include_filters} if include_filters else {}),
            "retry_dir": plan.get("retry_dir", ""),
            "test_suite": plan.get("test_suite", ""),
            **validate_execution_options(plan),
            "local_server": plan.get("local_server", ""),
            "devices": _run_devices(run),
            "automation_run_id": run.get("id", ""),
            "idempotency_key": run.get("id", ""),
            "device_reservation_id": reservation_id,
            "build_id": run.get("jenkins_build_number", ""),
            "build_artifact_id": run.get("build_artifact_id", ""),
            "gerrit_change_id": run.get("gerrit_change_id", ""),
            "gerrit_patchset": run.get("gerrit_patchset", ""),
            "redmine_issue_id": str(
                plan.get("redmine_issue_id") or redmine.get("issue_id", "")
            ),
        }
        try:
            response = self.session.post(
                self._url("/api/test/start"), json=payload,
                headers=self._auth_headers(run), timeout=30,
            )
            result = self._json_response(response)
        except Exception as exc:
            return {"success": False, "retry": True, "error": f"Failed to start cluster test: {exc}"}
        if result.get("success"):
            if not result.get("cluster_job_id"):
                return {
                    "success": False,
                    "error": "Automation requires a durable Cluster Job but the test API started a local transient test",
                }
            result["running"] = True
        return result

    def poll_test(self, run: dict[str, Any]) -> dict[str, Any]:
        cluster_job_id = str(
            run.get("cluster_job_id") or _run_result(run).get("cluster_job_id") or ""
        )
        if cluster_job_id:
            try:
                response = self.session.get(
                    self._url(f"/api/cluster/jobs/{cluster_job_id}"),
                    headers=self._auth_headers(run), timeout=30,
                )
                result = self._json_response(response)
            except Exception as exc:
                return {"success": False, "retry": True, "error": f"Cluster job status poll unavailable: {exc}"}
            if not result.get("success"):
                return result
            job = result.get("response", {}).get("job") or result.get("job") or {}
            status = str(job.get("status") or "")
            if status in ACTIVE_JOB_STATUSES:
                return {
                    "success": True,
                    "running": True,
                    "cluster_job_id": cluster_job_id,
                    "attempt_id": job.get("current_attempt_id", ""),
                    "job_status": status,
                }
            if status != "completed":
                return {"success": False, "running": False,
                        "error": job.get("error") or f"cluster test {status}"}
            try:
                reports = self.session.get(
                    self._url("/api/reports/list"),
                    params={
                        "worker_id": job.get("assigned_worker_id", ""),
                        "cluster_job_id": cluster_job_id,
                        "attempt_id": job.get("current_attempt_id", ""),
                        "automation_run_id": run.get("id", ""),
                    },
                    headers=self._auth_headers(run),
                    timeout=30,
                )
                report_data = self._json_response(reports).get("response", {})
            except Exception:
                return {
                    "success": True,
                    "running": True,
                    "cluster_job_id": cluster_job_id,
                    "attempt_id": job.get("current_attempt_id", ""),
                    "report_pending": True,
                }
            matched = next((report for report in report_data.get("reports", [])
                            if report.get("cluster_job_id") == cluster_job_id
                            and report.get("attempt_id") == job.get("current_attempt_id")
                            and report.get("automation_run_id") == run.get("id")), None)
            if not matched:
                return {
                    "success": True,
                    "running": True,
                    "cluster_job_id": cluster_job_id,
                    "attempt_id": job.get("current_attempt_id", ""),
                    "report_pending": True,
                }
            return {
                "success": True,
                "running": False,
                "cluster_job_id": cluster_job_id,
                "attempt_id": job.get("current_attempt_id", ""),
                "report_timestamp": matched.get("timestamp", ""),
                "report_id": matched.get("report_id") or matched.get("timestamp", ""),
                "report": matched,
            }
        return {
            "success": False,
            "running": False,
            "error": "ATS test correlation is missing its durable Cluster Job id",
        }

    def cancel(self, run: dict[str, Any]) -> dict[str, Any]:
        status = str(run.get("status") or "")
        if status in {"flashing", "aoa_recovering", "wifi_connecting", "gsi_flashing", "gsi_verifying", "bootloader_preparing", "bootloader_verifying"}:
            return {
                "success": False,
                "error": "Device recovery cannot be interrupted safely; wait for the active command to finish",
            }
        if status in {"testing", "test_running"}:
            cluster_job_id = str(
                run.get("cluster_job_id") or _run_result(run).get("cluster_job_id") or ""
            )
            if not cluster_job_id and status == "testing":
                # A run stuck in `testing` before start_test() succeeded has no
                # cluster_job_id yet. Check Cluster DB by idempotency key first
                # so we never miss a job created right before a crash; if none
                # exists and the run holds a reservation, release it cleanly.
                try:
                    cluster = cluster_port.get_cluster_service()
                except (AttributeError, RuntimeError):
                    cluster = None
                if cluster is not None and run.get("id"):
                    existing_job = cluster.repository.get_job_by_request_key(str(run["id"]))
                    if existing_job and existing_job.get("id"):
                        cluster_job_id = str(existing_job["id"])
                    elif run.get("device_reservation_id"):
                        cleanup = self.release_resources(run)
                        if not cleanup["success"]:
                            return cleanup
                        return {"success": True, "cancelled": True}
            if not cluster_job_id:
                return {"success": False, "error": "Automation run has no correlated Cluster Job to cancel"}
            response = self.session.post(
                self._url(f"/api/cluster/jobs/{cluster_job_id}/cancel"), headers=self._auth_headers(run), timeout=30
            )
            result = self._json_response(response)
            if result.get("success"):
                payload = result.get("response") or result
                job_info = payload.get("job") or {}
                job_status = str(job_info.get("status") or "")
                already_terminal = bool(payload.get("already_terminal")) or (
                    job_status in {"completed", "failed", "cancelled"}
                )
                if already_terminal:
                    cleanup = self.release_resources(run)
                    if not cleanup["success"]:
                        return cleanup
                else:
                    return {
                        **result,
                        "stop_requested": True,
                        "remote_confirmation": "unconfirmed",
                    }
            return result
        if status in {"jenkins_queued", "jenkins_building"}:
            try:
                build_plan = _run_build_plan(run)
                if build_plan.get("provider") == "ssh" or build_plan.get("server_id"):
                    from features.build import get_build_service

                    build_job_id = str(run.get("jenkins_build_number") or "")
                    if not build_job_id and str(run.get("jenkins_queue_url") or "").startswith("build://"):
                        build_job_id = str(run["jenkins_queue_url"])[len("build://"):]
                    if not build_job_id:
                        return {"success": False, "error": "Build job id missing"}
                    cancelled_job = get_build_service().cancel_job(build_job_id)
                    cancelled_status = str((cancelled_job or {}).get("status") or "")
                    if cancelled_status not in {"completed", "failed", "cancelled"}:
                        return {
                            "success": True,
                            "stop_requested": True,
                            "remote_confirmation": "unconfirmed",
                        }
                else:
                    config = _jenkins_config_from_run(run, self.jenkins_config)
                    if not config.get("base_url"):
                        return {"success": False, "error": "Jenkins config missing"}
                    build_number = str(run.get("jenkins_build_number") or "")
                    queue_url = str(run.get("jenkins_queue_url") or "")
                    if not build_number and not queue_url:
                        return {"success": False, "error": "Jenkins build correlation missing"}
                    with JenkinsClient(config) as client:
                        if build_number:
                            result = client.cancel_build(run.get('jenkins_job', ''), build_number)
                        else:
                            result = client.cancel_queue_item(queue_url)
                    if not result.get("success"):
                        return result
            except Exception as exc:
                return {"success": False, "error": f"failed to cancel build: {exc}"}
        cleanup = self.release_resources(run)
        if not cleanup["success"]:
            return cleanup
        return {"success": True, "cancelled": True}

    def collect_report(self, run: dict[str, Any]) -> dict[str, Any]:
        cluster_job_id = str(run.get("cluster_job_id") or "")
        report_timestamp = str(run.get("report_timestamp") or "")
        if not cluster_job_id and not report_timestamp:
            return {"success": False, "error": "Automation run has no exact report correlation"}
        cached = _run_result(run).get("_pending_report")
        report: dict[str, Any] | None = None
        if (
            isinstance(cached, dict)
            and cached.get("cluster_job_id") == cluster_job_id
            and cached.get("attempt_id") == run.get("attempt_id")
            and cached.get("automation_run_id") == run.get("id")
        ):
            report = cached
        if report is None:
            params = {
                "cluster_job_id": cluster_job_id,
                "attempt_id": run.get("attempt_id", ""),
                "automation_run_id": run.get("id", ""),
                "report_timestamp": report_timestamp,
            }
            try:
                response = self.session.get(
                    self._url("/api/reports/list"), params=params,
                    headers=self._auth_headers(run), timeout=30,
                )
                data = self._json_response(response)
            except Exception as exc:
                return {"success": False, "retry": True, "error": f"Report index query unavailable: {exc}"}
            if not data.get("success"):
                return data
            reports = data.get("response", {}).get("reports") or data.get("response", {}).get("data", {}).get("reports") or []
            if not reports:
                return {
                    "success": False,
                    "retry": True,
                    "error": "The exact Cluster Job report has not been indexed yet",
                }
            report = next((item for item in reports
                           if item.get("cluster_job_id") == cluster_job_id
                           and item.get("attempt_id") == run.get("attempt_id")
                           and item.get("automation_run_id") == run.get("id")), None)
            if report is None:
                return {"success": False, "error": "Report does not match the run, job and attempt"}
        # The Cluster index copies these identities from the authorized job
        # request. A matching attempt cannot override contradictory provenance.
        for field, expected in (
            ("build_id", run.get("jenkins_build_number")),
            ("build_artifact_id", run.get("build_artifact_id")),
            ("worker_id", run.get("worker_id")),
            ("gerrit_change_id", run.get("gerrit_change_id")),
            ("gerrit_patchset", run.get("gerrit_patchset")),
        ):
            # A missing expected field is not a match. Reports tied to the
            # right job but missing build/worker provenance are not trusted.
            if expected and str(report.get(field) or "") != str(expected):
                return {"success": False, "error": f"Report provenance missing or conflicting: {field}"}
        # The ATS report capsule binds the exact job and physical device
        # attestation; Cluster does not need a new business-specific Port.
        from features.automation.provenance import report_provenance

        try:
            evidence = report_provenance(run, report)
        except (TypeError, ValueError) as exc:
            return {"success": False, "reconcile_required": True,
                    "error": f"ATS report provenance not verified: {exc}"}
        timestamp = report.get("timestamp") or report.get("report_timestamp") or ""
        return {
            "success": True,
            "provenance": evidence,
            "report_timestamp": timestamp,
            "report_id": report.get("report_id") or timestamp,
            "report": report,
        }

    def analyze_report(self, run: dict[str, Any]) -> dict[str, Any]:
        report_timestamp = run.get("report_timestamp", "")
        if not report_timestamp:
            return {"success": False, "error": "No report timestamp"}
        try:
            response = self.session.post(
                self._url("/api/reports/analyze"),
                data={"mode": "saved", "report_timestamp": report_timestamp},
                headers=self._auth_headers(run),
                timeout=300,
            )
            return self._json_response(response)
        except Exception as exc:
            return {"success": False, "retry": True, "error": f"Report analysis request failed: {exc}"}

    def report_result(self, run: dict[str, Any]) -> dict[str, Any]:
        # 按配置发送完成通知；通知失败不阻断任务完成。
        notifications = {"sent": [], "reason": "no reporting config"}
        try:
            from features.automation.notifier import notify_run_completion

            notification_status = (
                "completed" if run.get("status") == "reporting" else run.get("status", "")
            )
            notifications = notify_run_completion({**run, "status": notification_status})
        except Exception:
            logging.getLogger(__name__).exception("completion notification dispatch failed")
        if notifications.get("ok") is False:
            return {
                "success": False,
                "error": "required completion notifications failed: "
                + ", ".join(notifications.get("failed_required") or []),
                "notifications": notifications,
            }
        return {
            "success": True,
            "report_timestamp": run.get("report_timestamp", ""),
            "result": _run_result(run),
            "notifications": notifications,
        }
