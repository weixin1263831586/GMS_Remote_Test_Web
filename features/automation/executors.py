"""Execution adapters for automation stages."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from features.automation.artifacts import hash_stream_and_rewind, open_jenkins_artifact, validate_jenkins_artifact_url
from features.automation.build_inputs import build_parameters, resolve_build_patchset
from features.automation.executor_contract import (
    AutomationExecutor as AutomationExecutor,
)
from features.automation.executor_contract import (
    StubAutomationExecutor as StubAutomationExecutor,
)
from features.automation.jenkins_client import JenkinsClient
from features.automation.recovery_executor import RecoveryExecutorMixin

# 活跃态清单唯一事实源（与 cluster state_machine 同源设计）；内联副本已收口。
from foundation import cluster_port
from foundation.cluster_port import ACTIVE_JOB_STATUSES, worker_devices, worker_suites
from foundation.diagnosis_version import device_version_from_properties
from foundation.outbound import create_http_session
from foundation.private_config import atomic_binary_output
from foundation.remote_execution import device_result_unconfirmed
from foundation.runtime_env import env_get
from foundation.test_execution_options import matches_device_selector, validate_execution_options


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


def _run_jenkins_plan(run: dict[str, Any]) -> dict[str, Any]:
    plan = _run_test_plan(run)
    jenkins = plan.get("jenkins") if isinstance(plan.get("jenkins"), dict) else {}
    return jenkins


def _run_build_plan(run: dict[str, Any]) -> dict[str, Any]:
    plan = _run_test_plan(run)
    build = plan.get("build") if isinstance(plan.get("build"), dict) else {}
    return build


def _artifact_stage_target(run_id: str, filename: str) -> Path:
    """Return the Controller-local destination for a staged firmware artifact."""
    from foundation.config import settings

    safe_run_id = re.sub(r"[^A-Za-z0-9._-]", "_", run_id or "ats")[:128]
    safe_filename = re.sub(
        r"[^A-Za-z0-9._+-]", "_", Path(filename or "firmware.img").name
    )[:255]
    if safe_run_id in {'.', '..'} or safe_filename in {'', '.', '..'}:
        raise ValueError('Invalid build artifact staging path')
    return settings.data_root / 'automation' / 'artifact-stage' / safe_run_id / safe_filename


def _artifact_limit_bytes() -> int:
    return max(
        1,
        int(env_get("GMS_AUTOMATION_ARTIFACT_MAX_BYTES", str(20 * 1024**3))),
    )


class _ArtifactStageRejectedError(Exception):
    """A validated staging rejection whose text is the whole envelope.

    Raised inside the staging contexts so an abort discards the private
    temporary file instead of publishing it, and so the caller sees the
    rejection itself rather than a transport-failure wrapper.
    """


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


def _controller_artifact_roots() -> list[Path]:
    """Controller-local roots a firmware artifact may be served from.

    Fail-closed: without ``firmware_shares.allowed_prefixes`` configured,
    only the Controller's artifact staging area is
    accepted — no broad filesystem defaults.
    """
    from foundation.config import config_manager, settings

    config = config_manager.load_config()
    configured = (
        (config.get("firmware_shares") or {}).get("allowed_prefixes")
        or config.get("firmware_share_allowed_prefixes")
        or []
    )
    roots = [(settings.data_root / "automation" / "artifact-stage").resolve()]
    roots.extend(
        Path(str(root)).expanduser().resolve()
        for root in configured
        if str(root).strip()
    )
    return roots


def _validated_controller_artifact(value: str) -> Path:
    """Resolve a firmware file only from configured Controller-side roots."""
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not any(
        path == root or path.is_relative_to(root) for root in _controller_artifact_roots()
    ):
        raise ValueError(
            "Firmware artifact is missing or outside the configured Controller roots"
        )
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("Firmware artifact is empty")
    if size > _artifact_limit_bytes():
        raise ValueError("Firmware artifact exceeds the ATS size limit")
    return path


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


def _jenkins_config_from_run(run: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    from foundation.outbound import same_http_origin

    jenkins = _run_jenkins_plan(run)
    config = dict(fallback or {})
    target_changed = 'base_url' in jenkins and (
        not same_http_origin(str(jenkins['base_url']), str(config.get('base_url') or ''))
        or urlparse(str(jenkins['base_url'])).path.rstrip('/')
        != urlparse(str(config.get('base_url') or '')).path.rstrip('/'))
    account_changed = 'username' in jenkins and jenkins['username'] != config.get('username')
    if target_changed or account_changed:
        for key in ('username', 'api_token', 'token'):
            config.pop(key, None)
    if 'api_token' in jenkins or 'token' in jenkins:
        config.pop('api_token', None)
        config.pop('token', None)
    for key in ("base_url", "username", "api_token", "token", "verify_ssl", "crumb"):
        if key in jenkins:
            config[key] = jenkins[key]
    return config


class HttpAutomationExecutor(RecoveryExecutorMixin):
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

                    patch = run_async(resolve_build_patchset(run["created_by"], build_plan["gerrit_patch"]))
                    if run.get("actor_id") == "automation:gerrit" and any(
                        run.get(key) != patch[field] for key, field in (
                            ("project", "project"), ("branch", "branch"),
                            ("gerrit_change_id", "change_id"), ("gerrit_patchset", "patchset"),
                        )
                    ):
                        return {"success": False, "error": "Gerrit Patchset 与触发事件不一致"}
                    patch_options["gerrit_patch"] = patch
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
                        "parameters": build_parameters(build_plan),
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
                    **patch_options,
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
            requires_local_usb = flash_plan.get("mode") != "skip" or aoa_enabled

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
                if aoa_enabled:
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

            if aoa_enabled:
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
    def release_resources(run: dict[str, Any]) -> dict[str, Any]:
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
        for command_id in {run.get("flash_command_id"), run.get("aoa_command_id"), wifi_id} - {None, ""}:
            command = cluster_port.command_record(cluster, command_id)
            if not command or command.get("status") not in {"completed", "failed", "cancelled"}:
                return {"success": False, "error": "关联设备命令尚未确认结束，已保留预约"}
            if device_result_unconfirmed(command.get("result")):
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
        if is_ssh_build and not share_id:
            staged = self._stage_ssh_build_artifact(run, str(firmware_path))
            if not staged.get("success"):
                return staged
            firmware_path = staged["firmware_path"]
            cleanup_path = staged.get("cleanup_path", "")
        elif not share_id and str(firmware_path).startswith(("http://", "https://")):
            staged = self._stage_http_artifact(run, str(firmware_path))
            if not staged.get("success"):
                return staged
            firmware_path = staged["firmware_path"]
            cleanup_path = staged.get("cleanup_path", "")
        try:
            path = _validated_controller_artifact(str(firmware_path))
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        dispatch_started = False
        try:
            from requests_toolbelt.multipart.encoder import MultipartEncoder

            with path.open("rb") as source:
                # Bind each flash to the exact Controller file handle, even
                # when a source or old build receipt omitted its digest.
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
                encoder = MultipartEncoder(fields={
                    "worker_id": worker_id,
                    "devices": ",".join(devices),
                    "reservation_id": reservation_id,
                    "automation_run_id": run["id"],
                    **({"expected_sha256": expected_sha256} if expected_sha256 else {}),
                    **({"aoa_firmware_sha256": declaration["sha256"]} if declaration else {}),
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

    def _stage_ssh_build_artifact(self, run: dict[str, Any], artifact_path: str) -> dict[str, Any]:
        """Stream an approved SSH build artifact onto the Controller.

        ``atomic_binary_output`` is the outermost context, so the staged file
        is published only after ``open_build_artifact`` revalidated on exit the
        job that authorized the read. A rejected or late-failing read therefore
        publishes nothing and an earlier staged file keeps its bytes; the size
        guards raise for the same reason, because returning beside an entered
        atomic output would publish the empty temporary file.
        """
        from features.build import open_build_artifact

        try:
            job_id = str(run.get("jenkins_build_number") or "")
            if not job_id:
                return {"success": False, "error": "SSH build job id is missing"}
            limit = _artifact_limit_bytes()
            target = _artifact_stage_target(
                str(run.get("id") or "ats"), Path(artifact_path).name
            )
            transferred = 0  # bytes actually read, not the job's record
            # The atomic output is entered first and therefore exits last: the
            # rebuild context inside it validates the job on exit, and only then
            # is the staged file published.
            with atomic_binary_output(target) as output, open_build_artifact(
                job_id,
                artifact_path,
                automation_run_id=str(run.get("id") or ""),
            ) as (source, size):
                if size <= 0:
                    raise _ArtifactStageRejectedError("SSH build artifact is empty")
                if size > limit:
                    raise _ArtifactStageRejectedError(
                        "SSH build artifact exceeds the ATS size limit"
                    )
                while chunk := source.read(4 * 1024 * 1024):
                    transferred += len(chunk)
                    if transferred > limit:
                        raise _ArtifactStageRejectedError(
                            "SSH build artifact exceeds the ATS size limit"
                        )
                    output.write(chunk)
                if transferred != size:
                    raise ValueError(
                        "SSH build artifact size changed during transfer: "
                        f"expected {size}, got {transferred}"
                    )
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": transferred,
            }
        except _ArtifactStageRejectedError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage build artifact on Controller: {exc}"}

    def _stage_http_artifact(self, run: dict[str, Any], artifact_url: str) -> dict[str, Any]:
        """Stream a Jenkins artifact to the Controller without buffering it."""
        response = None
        try:
            jenkins = _jenkins_config_from_run(run, self.jenkins_config)
            configured_url = str(jenkins.get("base_url") or "").strip()
            requested = validate_jenkins_artifact_url(artifact_url, configured_url)
            auth = None
            if jenkins.get("username") and (jenkins.get("api_token") or jenkins.get("token")):
                auth = (jenkins["username"], jenkins.get("api_token") or jenkins.get("token"))
            response = open_jenkins_artifact(
                artifact_url,
                configured_url=configured_url,
                auth=auth,
                verify=bool(jenkins.get("verify_ssl", True)),
            )
            response.raise_for_status()
            declared_size = int(response.headers.get("Content-Length") or 0)
            limit = _artifact_limit_bytes()
            if declared_size > limit:
                return {"success": False, "error": "HTTP artifact exceeds the ATS size limit"}
            filename = Path(requested.path.rstrip("/")).name or "update.img"
            target = _artifact_stage_target(str(run.get("id") or "ats"), filename)
            total = 0
            with atomic_binary_output(target) as output:
                for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("HTTP artifact exceeds the ATS size limit")
                    output.write(chunk)
                if not total:
                    raise ValueError('HTTP artifact is empty')
                if declared_size and total != declared_size:
                    raise ValueError(f'HTTP artifact is incomplete: expected {declared_size}, got {total}')
            return {
                "success": True,
                "firmware_path": str(target),
                "cleanup_path": str(target),
                "size_bytes": total,
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to stage HTTP artifact on Controller: {exc}"}
        finally:
            if response is not None:
                response.close()

    def _verify_cluster_post_flash(
        self, run: dict[str, Any], worker_id: str, devices: list[str], verify: dict[str, Any]
    ) -> dict[str, Any]:
        """Probe the exact reserved Worker device and validate its flashed build."""
        try:
            response = self.session.post(
                self._url("/api/cluster/devices/actions"),
                json={"worker_id": worker_id, "devices": devices, "action": "props",
                      "usb_port_path": str((json.loads(run.get("devices_json") or "[]")[0]).get("usb_port_path") or "")},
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
                return {"success": verified, "verified": verified, "command_id": command_id,
                        "reconcile_required": bool(unconfirmed),
                        **({} if verified else {"error": "Wi-Fi association or network validation failed"})}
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
        if not worker_id:

            try:
                worker_id = cluster_port.get_cluster_service().config.local_worker_id
            except (AttributeError, RuntimeError):
                return {"success": False, "error": "Local Worker is not configured"}
        redmine = plan.get("redmine") if isinstance(plan.get("redmine"), dict) else {}
        payload = {
            "worker_id": worker_id,
            "test_type": plan.get("test_type", ""),
            "test_module": plan.get("test_module") or (plan.get("modules") or [""])[0],
            "test_case": plan.get("test_case", ""),
            "retry_dir": plan.get("retry_dir", ""),
            "test_suite": plan.get("test_suite", ""),
            **validate_execution_options(plan),
            "local_server": plan.get("local_server", ""),
            "devices": _run_devices(run),
            "automation_run_id": run.get("id", ""),
            "device_reservation_id": run.get("device_reservation_id", ""),
            "build_id": run.get("jenkins_build_number", ""),
            "build_artifact_id": run.get("build_artifact_id", ""),
            "gerrit_change_id": run.get("gerrit_change_id", ""),
            "gerrit_patchset": run.get("gerrit_patchset", ""),
            "redmine_issue_id": str(
                plan.get("redmine_issue_id") or redmine.get("issue_id", "")
            ),
        }
        response = self.session.post(
            self._url("/api/test/start"), json=payload,
            headers=self._auth_headers(run), timeout=30,
        )
        result = self._json_response(response)
        if result.get("success"):
            if not result.get("cluster_job_id"):
                return {
                    "success": False,
                    "error": "ATS requires a durable Cluster Job but the test API started a local transient test",
                }
            result["running"] = True
        return result

    def poll_test(self, run: dict[str, Any]) -> dict[str, Any]:
        cluster_job_id = str(
            run.get("cluster_job_id") or _run_result(run).get("cluster_job_id") or ""
        )
        if cluster_job_id:
            response = self.session.get(
                self._url(f"/api/cluster/jobs/{cluster_job_id}"),
                headers=self._auth_headers(run), timeout=30,
            )
            result = self._json_response(response)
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
            }
        return {
            "success": False,
            "running": False,
            "error": "ATS test correlation is missing its durable Cluster Job id",
        }

    def cancel(self, run: dict[str, Any]) -> dict[str, Any]:
        status = str(run.get("status") or "")
        if status in {"flashing", "aoa_recovering", "wifi_connecting"}:
            return {
                "success": False,
                "error": "Device recovery cannot be interrupted safely; wait for the active command to finish",
            }
        if status in {"testing", "test_running"}:
            cluster_job_id = str(
                run.get("cluster_job_id") or _run_result(run).get("cluster_job_id") or ""
            )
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
                    get_build_service().cancel_job(build_job_id)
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
        params = {
            "cluster_job_id": cluster_job_id,
            "attempt_id": run.get("attempt_id", ""),
            "automation_run_id": run.get("id", ""),
            "report_timestamp": report_timestamp,
        }
        response = self.session.get(
            self._url("/api/reports/list"), params=params,
            headers=self._auth_headers(run), timeout=30,
        )
        data = self._json_response(response)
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
        timestamp = report.get("timestamp") or report.get("report_timestamp") or ""
        return {
            "success": True,
            "report_timestamp": timestamp,
            "report_id": report.get("report_id") or timestamp,
            "report": report,
        }

    def analyze_report(self, run: dict[str, Any]) -> dict[str, Any]:
        report_timestamp = run.get("report_timestamp", "")
        if not report_timestamp:
            return {"success": False, "error": "No report timestamp"}
        response = self.session.post(
            self._url("/api/reports/analyze"),
            data={"mode": "saved", "report_timestamp": report_timestamp},
            headers=self._auth_headers(run),
            timeout=300,
        )
        return self._json_response(response)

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
            "result": json.loads(run.get("result_json") or "{}"),
            "notifications": notifications,
        }
