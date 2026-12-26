"""Remote Worker deployment endpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import stat
import subprocess
import tarfile
import tempfile
import threading
import uuid
from pathlib import Path

import paramiko
from fastapi import APIRouter, Depends, HTTPException

from features.auth import (
    CurrentUser,
    require_elevated_admin_when_auth_required,
)
from foundation.config import config_manager
from foundation.config.paths import certificates_path
from foundation.config.runtime_env import env_get
from foundation.media.native_tools import compiled_worker_members
from foundation.net.networking import split_host_port
from foundation.proc.command_result import CommandResult
from foundation.proc.processes import run_checked_command, run_local_command
from foundation.ssh_runtime.connection import open_bulk_sftp_channel
from foundation.ssh_runtime.pool import close_ssh
from foundation.ssh_runtime.security import (
    scan_ssh_host_keys,
    trust_scanned_ssh_host_keys,
)
from foundation.task_runtime.tasks import start_daemon_thread
from foundation.transfer import upload_via_ssh
from foundation.web.error_model import ApiError, record_internal_error

from ..api import service
from ..config import ClusterConfig
from ..repository import utc_now
from ..worker_auth import persist_worker_token, restore_worker_token


def _controller_cert_for_bundle(project_root: Path) -> Path:
    """Worker bundle 信任锚: 必须是正规 CA, fail-closed（绝不回退叶子证书）。

    叶子证书当 CA 会重新触发 leaf-as-CA 验证失败; GMS_CERT_CRT 覆盖路径必须存在。
    """
    env_path = env_get("GMS_CERT_CRT", "").strip()
    if env_path:
        override = Path(env_path).expanduser()
        if not override.is_file():
            raise RuntimeError(f"GMS_CERT_CRT points to a missing certificate: {override}")
        return override
    ca_file = certificates_path(project_root) / "gms-local-ca.crt"
    if not ca_file.is_file():
        raise RuntimeError(
            "Controller CA certificate is missing; do not use gms-local.crt as a CA trust anchor"
        )
    return ca_file


router = APIRouter()
logger = logging.getLogger(__name__)
_LOCAL_SOFTWARE_LOCK = threading.Lock()
_LOCAL_SOFTWARE_TASKS: dict[str, dict] = {}
_LOCAL_SOFTWARE_ACTIVE_TASK = ""
_ADBPROXY_PACKAGE_RELATIVE = Path(
    "tools/adbproxy-rs/dist/adbproxy-rs-linux-x86_64-musl.tar.gz"
)


# Resource contract for automatic and manual Worker deployment archives.
WORKER_DEPLOY_FILES = (
    "scripts/deployment/worker/install_cluster_worker.sh",
    "scripts/deployment/worker/configure_worker_software.sh",
    "scripts/deployment/worker/prepare_gms_host_tools.sh",
    "scripts/native/install_adbproxy_rs.sh",
    "scripts/execution/gms_worker_usbip.sh",
    "scripts/deployment/worker/configure_gms_host_tools.py",
    "scripts/deployment/worker/extract_zip_preserve_mode.py",
    "scripts/execution/run_GSI_Burn.sh",
    "scripts/execution/fastboot_common.sh",
    "scripts/execution/run_GMS_Test_Auto.sh",
    "tools/upgrade_tool",
    "tools/misc.img",
)
WORKER_HOST_TOOL_FILES = (
    "platform-tools-gms-linux.zip", "env.sh", "verify.sh", "README.md", "jdk-11",
)


def _host_tools_cache(project_root: Path) -> Path:
    if (project_root / "gms-runtime").is_file():
        return Path(env_get("GMS_DATA_ROOT") or project_root / "data") / "host-tools"
    return project_root / "tools/GMS-Host-Tools"


def _prepare_gms_host_tools(project_root: Path) -> None:
    """Fetch missing deployment-only host tools with mandatory checksums."""
    script = project_root / "scripts/deployment/worker/prepare_gms_host_tools.sh"
    completed = run_checked_command(
        [str(script), str(project_root)], timeout=900, env={**os.environ, "GMS_HOST_TOOLS_ROOT": str(_host_tools_cache(project_root))}, check=False,
    )
    if completed.code != 0:
        message = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(message or "GMS Host Tools preparation failed")


def _local_software_service_name() -> str:
    base = env_get("GMS_SERVICE_NAME", "gms-web-app").strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", base):
        raise RuntimeError("invalid GMS service name")
    return f"{base}-local-software.service"


def _reconfigure_local_software() -> str:
    unit = _local_software_service_name()
    systemctl = "/usr/bin/systemctl"
    if not Path(systemctl).is_file():
        systemctl = "/bin/systemctl"
    unit_state = run_local_command([systemctl, 'show', unit, '--property=LoadState', '--value'], timeout=10)
    if unit_state.ok and unit_state.stdout.strip() == 'loaded':
        command = ["sudo", systemctl, "start", unit]
    else:
        project_root = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parents[3]).resolve()
        script = project_root / "scripts/deployment/worker/configure_worker_software.sh"
        if not script.is_file():
            raise RuntimeError(f"local Software script is missing: {script}")
        command = ["/bin/bash", str(script), str(project_root), str(Path.home())]
    completed = run_local_command(command, timeout=900)
    output = completed.output
    if not completed.ok:
        raise RuntimeError(output or f'Software setup exited with {completed.code}')
    return output


def _local_worker_has_active_tests(worker: dict) -> bool:
    if int(worker.get("running_jobs") or 0) > 0:
        return True
    from foundation.proc.inventory import discover_tradefed_processes

    return bool(discover_tradefed_processes())


def _run_local_software_task(task_id: str) -> None:
    global _LOCAL_SOFTWARE_ACTIVE_TASK
    with _LOCAL_SOFTWARE_LOCK:
        task = _LOCAL_SOFTWARE_TASKS[task_id]
        task.update(status="running", started_at=utc_now())
    try:
        output = _reconfigure_local_software()
    except Exception as exc:
        with _LOCAL_SOFTWARE_LOCK:
            task.update(status="failed", error=str(exc), finished_at=utc_now())
    else:
        with _LOCAL_SOFTWARE_LOCK:
            task.update(status="completed", output=output, finished_at=utc_now())
    finally:
        with _LOCAL_SOFTWARE_LOCK:
            if task_id == _LOCAL_SOFTWARE_ACTIVE_TASK:
                _LOCAL_SOFTWARE_ACTIVE_TASK = ""


@router.post("/workers/local/software/reconfigure")
async def reconfigure_local_worker_software(
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Reinstall bundled tools used by the Controller Local Worker."""
    svc = service()
    worker = svc.repository.get_worker(svc.config.local_worker_id) or {}
    if _local_worker_has_active_tests(worker):
        raise ApiError.conflict(
            "Local Worker has running jobs",
            next_actions=({"action": "Wait for running local Worker jobs to finish before reconfiguring"},),
        )
    global _LOCAL_SOFTWARE_ACTIVE_TASK
    with _LOCAL_SOFTWARE_LOCK:
        if _LOCAL_SOFTWARE_ACTIVE_TASK:
            task = dict(_LOCAL_SOFTWARE_TASKS[_LOCAL_SOFTWARE_ACTIVE_TASK])
            return {"success": True, "already_running": True, "task": task}
        task_id = f"local-software-{uuid.uuid4().hex}"
        task = {
            "id": task_id,
            "worker_id": svc.config.local_worker_id,
            "status": "queued",
            "created_at": utc_now(),
            "started_at": "",
            "finished_at": "",
            "output": "",
            "error": "",
        }
        _LOCAL_SOFTWARE_TASKS[task_id] = task
        _LOCAL_SOFTWARE_ACTIVE_TASK = task_id
    start_daemon_thread(
        _run_local_software_task,
        task_id,
        name="LocalSoftwareReconfigure",
    )
    return {"success": True, "accepted": True, "task": dict(task)}


@router.get("/workers/local/software/reconfigure/{task_id}")
def local_worker_software_reconfiguration_status(
    task_id: str,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    with _LOCAL_SOFTWARE_LOCK:
        task = _LOCAL_SOFTWARE_TASKS.get(task_id)
        if task is None:
            raise ApiError.not_found("local Software task not found")
        return {"success": True, "task": dict(task)}


def _validated_adbproxy_package(project_root: Path) -> tuple[Path, Path]:
    package = project_root / _ADBPROXY_PACKAGE_RELATIVE
    checksum = package.with_name(f"{package.name}.sha256")
    if not package.is_file() or not checksum.is_file():
        raise RuntimeError(
            "adbproxy-rs offline package is missing; run "
            "scripts/native/build_adbproxy_rs.sh on the Controller"
        )
    fields = checksum.read_text(encoding="utf-8").split()
    if (
        len(fields) < 2
        or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0])
        or Path(fields[1]).name != package.name
    ):
        raise RuntimeError("adbproxy-rs package checksum file is invalid")
    digest = hashlib.sha256()
    with package.open("rb") as package_file:
        for chunk in iter(lambda: package_file.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest().lower() != fields[0].lower():
        raise RuntimeError("adbproxy-rs offline package checksum mismatch")
    return package, checksum


def _add_adbproxy_package(bundle: tarfile.TarFile, project_root: Path) -> None:
    package, checksum = _validated_adbproxy_package(project_root)
    bundle.add(package, arcname=str(_ADBPROXY_PACKAGE_RELATIVE))
    bundle.add(
        checksum,
        arcname=f"{_ADBPROXY_PACKAGE_RELATIVE}.sha256",
    )


def _validate_gts_credential(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ValueError("GMS_GTS_CREDENTIAL_FILE must reference a file")
    if stat.S_IMODE(resolved.stat().st_mode) & 0o077:
        raise ValueError("GTS credential file permissions must be 0600")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("GTS credential must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("GTS credential must be a service-account document")
    private_key = str(payload.get("private_key") or "")
    if (
        payload.get("type") != "service_account"
        or not str(payload.get("client_email") or "").strip()
        or "-----BEGIN PRIVATE KEY-----" not in private_key
        or "-----END PRIVATE KEY-----" not in private_key
    ):
        raise ValueError("GTS credential must be a service-account document")
    return resolved


def _resolve_gts_credential() -> Path:
    """Resolve the operator-supplied GTS service-account file.

    Credentials never ship inside the repository or release tree: deployments
    must point GMS_GTS_CREDENTIAL_FILE at a repository-external 0600 JSON.
    """

    configured = env_get("GMS_GTS_CREDENTIAL_FILE", "").strip()
    if not configured:
        raise ValueError(
            "GMS_GTS_CREDENTIAL_FILE is required; repository-bundled "
            "credentials are no longer supported"
        )
    return _validate_gts_credential(Path(configured))


def _deployment_host(connection: str) -> tuple[str, str, int]:
    if "@" not in connection:
        raise ApiError.malformed_request(
            "SSH host must use user@host format",
            next_actions=({"action": "Provide ssh_host formatted as username@hostname"},),
        )
    username, raw_host = connection.split("@", 1)
    hostname, port = split_host_port(raw_host)
    if (
        not username
        or not re.fullmatch(r"[A-Za-z0-9._-]+", username)
        or not hostname
        or not (1 <= port <= 65535)
    ):
        raise ApiError.malformed_request("invalid SSH host")
    return username, hostname, port


def _ssh_connect_error(
    exc: BaseException, *, username: str, hostname: str, ssh_port: int,
) -> ApiError:
    logger.warning(
        "SSH connect failed for %s@%s:%s (%s)",
        username, hostname, ssh_port, type(exc).__name__,
    )
    if isinstance(exc, paramiko.AuthenticationException):
        return ApiError.upstream_failure(
            f"SSH authentication failed for {username}@{hostname}; "
            "please verify the SSH username and password",
            service="ssh",
        )
    if isinstance(exc, TimeoutError):
        return ApiError.dependency_timeout(f"cannot connect to {hostname}:{ssh_port}")
    if isinstance(exc, OSError):
        return ApiError.upstream_failure(
            f"cannot connect to {hostname}:{ssh_port}", service="ssh",
        )
    if isinstance(exc, paramiko.SSHException):
        return ApiError.upstream_failure(
            f"SSH negotiation failed for {username}@{hostname}", service="ssh",
        )
    return ApiError.upstream_failure("SSH connection failed", service="ssh")


def _host_key_scan_error(exc: BaseException) -> ApiError:
    if isinstance(exc, ValueError):
        return ApiError.malformed_request(str(exc))
    timed_out = isinstance(exc.__cause__, subprocess.TimeoutExpired)
    if timed_out:
        return ApiError.dependency_timeout("SSH host-key scan timed out")
    return ApiError.upstream_failure("SSH host-key scan failed", service="ssh")


def _installer_failure(result: CommandResult) -> ApiError | None:
    if getattr(result, "timed_out", False):
        return ApiError.dependency_timeout("安装脚本执行超时")
    if result.code != 0:
        logger.warning("worker installer failed code=%s", result.code)
        return ApiError.upstream_failure("installer failed", service="ssh")
    return None


@router.post("/workers/ssh-host-key/scan")
async def scan_worker_ssh_host_key(
    body: dict,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Return untrusted fingerprints for explicit administrator verification."""
    connection = str(body.get("ssh_host") or "").strip()
    _username, hostname, port = _deployment_host(connection)
    logger.info("SSH host-key scan requested for %s (parsed: host=%s port=%s)",
                connection, hostname, port)
    try:
        keys = await asyncio.to_thread(scan_ssh_host_keys, hostname, port)
    except (RuntimeError, ValueError) as exc:
        logger.warning(
            "SSH host-key scan failed for %s:%s", hostname, port, exc_info=True,
        )
        raise _host_key_scan_error(exc) from exc
    return {"success": True, "host": hostname, "port": port, "keys": keys}


@router.post("/workers/ssh-host-key/trust")
async def trust_worker_ssh_host_key(
    body: dict,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Persist only fingerprints that match a fresh server-side key scan."""
    connection = str(body.get("ssh_host") or "").strip()
    _username, hostname, port = _deployment_host(connection)
    keys = body.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ApiError.malformed_request(
            "verified SSH host keys are required",
            next_actions=({"action": "Scan host keys and submit verified fingerprints"},),
        )
    try:
        trusted = await asyncio.to_thread(
            trust_scanned_ssh_host_keys,
            hostname,
            port,
            keys,
            replace=bool(body.get("replace", False)),
        )
    except ValueError as exc:
        raise ApiError.conflict(str(exc)) from exc
    except RuntimeError as exc:
        logger.warning(
            "SSH host-key trust failed for %s:%s", hostname, port, exc_info=True,
        )
        raise _host_key_scan_error(exc) from exc
    return {"success": True, "host": hostname, "port": port, "keys": trusted}


def _adb_proxy_source_worker_id(connection: str, hostname: str) -> str:
    host_label = re.sub(r"[^a-z0-9]+", "-", hostname.lower()).strip("-")
    digest = hashlib.sha256(connection.encode("utf-8")).hexdigest()[:8]
    return f"adb-source-{host_label[:32] or 'host'}-{digest}"


def _adb_proxy_source_install_command(
    *,
    worker_id: str,
    controller_url: str,
    hostname: str,
    remote_archive: str,
    remote_token: str,
    controller_ca_arg: str,
    require_sudo: bool,
) -> str:
    return (
        "set -e; "
        "cleanup() { rm -f "
        f"{shlex.quote(remote_archive)} "
        f"{shlex.quote(remote_token)}; }}; "
        "trap cleanup EXIT; "
        + ("sudo -S -p '' -v; " if require_sudo else "")
        + "rm -rf ~/gms-adb-proxy-source-setup && "
        "mkdir -p ~/gms-adb-proxy-source-setup && "
        f"tar -xzf {shlex.quote(remote_archive)} "
        "-C ~/gms-adb-proxy-source-setup && "
        "cd ~/gms-adb-proxy-source-setup && "
        f"GMS_DEFAULT_MAX_JOBS={ClusterConfig.load().default_max_jobs} "
        "bash scripts/deployment/worker/install_adb_proxy_source_worker.sh "
        f"{shlex.quote(worker_id)} "
        f"{shlex.quote(controller_url)} "
        f"{shlex.quote(remote_token)} "
        f"{shlex.quote(controller_ca_arg)} "
        f"{shlex.quote(hostname)}"
    )


@router.post("/workers/deploy-adb-proxy-source")
async def deploy_adb_proxy_source(
    body: dict,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Install a source-only Worker and bundled adbproxy-rs on an Ubuntu host."""
    connection = str(body.get("ssh_host") or "").strip()
    password = str(body.get("password") or "")
    controller_url = str(body.get("controller_url") or "").strip().rstrip("/")
    if not controller_url.startswith("https://"):
        raise ApiError.malformed_request(
            "Controller URL must use HTTPS",
            next_actions=({"action": "Specify an https:// Controller URL"},),
        )
    username, hostname, ssh_port = _deployment_host(connection)
    worker_id = _adb_proxy_source_worker_id(connection, hostname)
    token = secrets.token_urlsafe(36)

    def _deploy() -> dict:
        from features.system import ssh_manager

        try:
            ssh = ssh_manager.create_connection(
                {
                    "host": hostname,
                    "port": ssh_port,
                    "username": username,
                    "password": password,
                },
                raise_on_error=True,
            )
        except (paramiko.AuthenticationException, paramiko.SSHException, OSError) as exc:
            raise _ssh_connect_error(
                exc, username=username, hostname=hostname, ssh_port=ssh_port,
            ) from exc
        if ssh is None:
            raise ApiError.upstream_failure("SSH connection failed", service="ssh")

        archive_path: Path | None = None
        remote_archive = _staged_credential_path(
            f"gms-adb-source-{worker_id}.tar.gz"
        )
        # Token 暂存名随机化（同 _staged_credential_path 注释）。
        remote_token = _staged_credential_path(f"gms-adb-source-{worker_id}.token")
        try:
            project_root = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parents[3]).resolve()
            with tempfile.NamedTemporaryFile(
                suffix=".tar.gz", delete=False
            ) as temporary:
                archive_path = Path(temporary.name)
            with tarfile.open(archive_path, "w:gz") as bundle:
                add_worker_runtime(bundle, project_root)
                bundle.add(
                    project_root / "scripts/deployment/worker/install_adb_proxy_source_worker.sh",
                    arcname="scripts/deployment/worker/install_adb_proxy_source_worker.sh",
                )
                bundle.add(
                    project_root / "scripts/native/install_adbproxy_rs.sh",
                    arcname="scripts/native/install_adbproxy_rs.sh",
                )
                _add_adbproxy_package(bundle, project_root)
                controller_certificate = _controller_cert_for_bundle(project_root)
                if controller_certificate.is_file():
                    bundle.add(
                        controller_certificate,
                        arcname="controller-ca.crt",
                    )
            sftp = open_bulk_sftp_channel(ssh)
            try:
                upload_via_ssh(ssh, str(archive_path), remote_archive)
                write_remote_token_file(sftp, remote_token, token)
            except Exception:
                remove_remote_files_quietly(sftp, remote_archive, remote_token)
                raise
            finally:
                sftp.close()
            controller_ca_arg = "controller-ca.crt"
            install = _adb_proxy_source_install_command(
                worker_id=worker_id,
                controller_url=controller_url,
                hostname=hostname,
                remote_archive=remote_archive,
                remote_token=remote_token,
                controller_ca_arg=controller_ca_arg,
                require_sudo=bool(password),
            )
            previous_token = persist_worker_token(worker_id, token)
            try:
                # 统一执行层：sudo -S 密码经 input_text 写入 stdin，
                # stdout/stderr 并发 drain 由 SSHExecutor 保证。
                from foundation.ssh_runtime.executor import ssh_executor

                result = ssh_executor.run(
                    ssh, install, timeout=900, get_pty=True,
                    input_text=(password + "\n") if password else None,
                )
                failure = _installer_failure(result)
                if failure is not None:
                    raise failure
                output = result.stdout + result.stderr
                for secret in (password, token):
                    if secret:
                        output = output.replace(secret, "[REDACTED]")
                output = output[-12000:]
            except Exception:
                restore_worker_token(worker_id, token, previous_token)
                raise
            return {
                "success": True,
                "worker_id": worker_id,
                "ssh_host": connection,
                "output": output,
            }
        finally:
            close_ssh(ssh)
            if archive_path:
                archive_path.unlink(missing_ok=True)

    try:
        result = await asyncio.to_thread(_deploy)
        installed_at = utc_now()
        timeout = service().config.worker_registration_timeout_seconds
        for _ in range(timeout):
            worker = service().repository.get_worker(worker_id)
            heartbeat_at = str((worker or {}).get("last_heartbeat_at") or "")
            capabilities = (worker or {}).get("capabilities") or {}
            if (
                heartbeat_at > installed_at
                and capabilities.get("adb_proxy")
                and capabilities.get("adb_proxy_source_only")
            ):
                return {
                    **result,
                    "registered": True,
                    "last_heartbeat_at": heartbeat_at,
                }
            await asyncio.sleep(1)
        raise ApiError.upstream_failure(
            f"adbproxy-rs已安装，但来源 Agent 在 {timeout} 秒内未产生有效心跳。"
            "请在目标主机检查 systemctl --user status gms-worker-agent",
            service="worker",
        )
    except (HTTPException, ApiError):
        raise
    except RuntimeError as exc:
        logger.warning("ADB Proxy source dependency unavailable: %s", exc)
        raise ApiError.dependency_unavailable("部署依赖不可用") from exc
    except Exception as exc:
        raise ApiError.internal(record_internal_error(
            logger, "ADB Proxy 来源部署", "deploy failed",
        )) from exc


@router.post("/workers/deploy")
async def deploy_worker(
    body: dict,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Upload and install a Worker using explicitly supplied SSH credentials."""
    worker_id = str(body.get("worker_id") or "").strip()
    connection = str(body.get("ssh_host") or "").strip()
    password = str(body.get("password") or "")
    token = str(body.get("token") or "").strip()
    controller_url = str(body.get("controller_url") or "").strip().rstrip("/")
    suite_root = str(body.get("suite_root") or "~/GMS-Suite").strip()
    save_password = body.get("save_password") is True
    if not re.fullmatch(r"[A-Za-z0-9._-]+", worker_id):
        raise ApiError.malformed_request("invalid worker ID")
    if (
        not re.fullmatch(r"[A-Za-z0-9._~-]{8,256}", token)
        or not controller_url.startswith("https://")
    ):
        raise ApiError.malformed_request(
            "SSH host, Worker Token and Controller URL are required",
            next_actions=({"action": "Provide valid ssh_host, bearer token, and https:// controller_url"},),
        )
    username, hostname, ssh_port = _deployment_host(connection)
    try:
        gts_credential = _resolve_gts_credential()
    except ValueError as exc:
        raise ApiError.dependency_unavailable(str(exc)) from exc

    def _deploy() -> dict:
        from features.system import ssh_manager

        try:
            ssh = ssh_manager.create_connection(
                {
                    "host": hostname,
                    "port": ssh_port,
                    "username": username,
                    "password": password,
                },
                raise_on_error=True,
            )
        except (paramiko.AuthenticationException, paramiko.SSHException, OSError) as exc:
            raise _ssh_connect_error(
                exc, username=username, hostname=hostname, ssh_port=ssh_port,
            ) from exc
        if ssh is None:
            raise ApiError.upstream_failure("SSH connection failed", service="ssh")
        archive_path = None
        try:
            if save_password and password and not config_manager.upsert_device_host_password(
                connection, password
            ):
                raise RuntimeError("saving the host credential failed")
            project_root = Path(env_get("GMS_PROJECT_ROOT") or Path(__file__).resolve().parents[3]).resolve()
            with tempfile.NamedTemporaryFile(
                suffix=".tar.gz", delete=False
            ) as temporary:
                archive_path = Path(temporary.name)
            build_worker_bundle(project_root, archive_path)
            sftp = open_bulk_sftp_channel(ssh)
            remote_archive = _staged_credential_path("gms-worker-setup.tar.gz")
            # 凭据暂存名随机化：固定名允许同主机低权用户预置 symlink 或
            # 抢在 chmod 前读取；随机名使预置不可行（见 _staged_credential_path）。
            # Token/GTS 凭据上传为 0600 文件并按路径传给安装器，内容绝不
            # 进入远程命令 argv（ps 对同主机任意用户可见）。
            remote_token = _staged_credential_path(f"gms-worker-token-{worker_id}")
            remote_credential = _staged_credential_path(f"gms-worker-gts-{worker_id}.json")
            try:
                upload_via_ssh(ssh, str(archive_path), remote_archive)
                write_remote_token_file(sftp, remote_token, token)
                write_remote_private_file(
                    sftp, remote_credential, gts_credential.read_bytes()
                )
            except Exception:
                remove_remote_files_quietly(sftp, remote_archive, remote_token, remote_credential)
                raise
            finally:
                sftp.close()
            controller_ca_arg = "controller-ca.crt"
            install = (
                "set -e; "
                f"cleanup() {{ rm -f {shlex.quote(remote_archive)} "
                f"{shlex.quote(remote_token)} "
                f"{shlex.quote(remote_credential)}; }}; trap cleanup EXIT; "
                + ("sudo -S -p '' -v; " if password else "")
                + "rm -rf ~/gms-worker-setup && mkdir -p ~/gms-worker-setup && "
                f"tar -xzf {shlex.quote(remote_archive)} -C ~/gms-worker-setup && "
                "cd ~/gms-worker-setup && "
                f"GMS_DEFAULT_MAX_JOBS={ClusterConfig.load().default_max_jobs} "
                f"bash scripts/deployment/worker/install_cluster_worker.sh {shlex.quote(worker_id)} "
                f"{shlex.quote(controller_url)} {shlex.quote(remote_token)} "
                f"{shlex.quote(controller_ca_arg)} "
                f"{shlex.quote(suite_root)} {shlex.quote(hostname)} "
                f"{shlex.quote(remote_credential)}"
            )
            previous_token = persist_worker_token(worker_id, token)
            try:
                # 统一执行层：sudo -S 密码经 input_text 写入 stdin，
                # stdout/stderr 并发 drain 由 SSHExecutor 保证。
                from foundation.ssh_runtime.executor import ssh_executor

                result = ssh_executor.run(
                    ssh, install, timeout=900, get_pty=True,
                    input_text=(password + "\n") if password else None,
                )
                failure = _installer_failure(result)
                if failure is not None:
                    raise failure
                output = result.stdout + result.stderr
                for secret in (password, token):
                    if secret:
                        output = output.replace(secret, "[REDACTED]")
                output = output[-12000:]
            except Exception:
                restore_worker_token(worker_id, token, previous_token)
                raise
            return {"success": True, "worker_id": worker_id, "output": output}
        finally:
            close_ssh(ssh)
            if archive_path:
                archive_path.unlink(missing_ok=True)

    try:
        result = await asyncio.to_thread(_deploy)
        # An installer exiting successfully only proves that files and units
        # were created. An old row with the same Worker ID is not proof that
        # this deployment started; require a registration/heartbeat newer than
        # the completed installation.
        installed_at = utc_now()
        timeout = service().config.worker_registration_timeout_seconds
        for _ in range(timeout):
            worker = service().repository.get_worker(worker_id)
            heartbeat_at = str((worker or {}).get("last_heartbeat_at") or "")
            if heartbeat_at > installed_at:
                return {
                    **result,
                    "registered": True,
                    "last_heartbeat_at": heartbeat_at,
                }
            await asyncio.sleep(1)
        raise ApiError.upstream_failure(
            f"安装脚本已完成，但 Worker 在 {timeout} 秒内未产生新心跳。请在目标主机执行 "
            "systemctl --user status gms-worker-agent 和 "
            "journalctl --user -u gms-worker-agent -n 50 --no-pager",
            service="worker",
        )
    except (HTTPException, ApiError):
        raise
    except RuntimeError as exc:
        logger.warning("worker deployment dependency unavailable: %s", exc)
        raise ApiError.dependency_unavailable("部署依赖不可用") from exc
    except Exception as exc:
        raise ApiError.internal(record_internal_error(
            logger, "Worker 自动部署", "deploy failed",
        )) from exc


def write_remote_private_file(sftp, remote_path: str, payload: bytes) -> None:
    """Exclusively create ``remote_path`` as a 0600 file holding ``payload``.

    Two properties matter for credential staging on a shared host:
    - ``x`` (O_EXCL) fails instead of following a pre-placed symlink, which
      a plain ``w`` open would happily write through;
    - chmod runs on the open handle *before* the first byte is written, so
      the content is never visible under a broader mode.
    Callers should pass a randomized ``remote_path`` (see
    ``_staged_credential_path``) so pre-placement is infeasible.
    """
    with sftp.open(remote_path, "wx") as handle:
        handle.chmod(0o600)
        handle.write(payload)


def write_remote_token_file(sftp, remote_path: str, token: str) -> None:
    """Create remote_path as a 0600 file containing token + newline."""
    write_remote_private_file(sftp, remote_path, (token + "\n").encode("utf-8"))


def _staged_credential_path(base: str) -> str:
    """Randomized /tmp staging name for one credential upload.

    A predictable name lets a same-host unprivileged user pre-place a
    symlink or race the writer for the whole staging window; the random
    suffix makes that infeasible (sticky /tmp keeps others from touching
    the file once created).
    """
    return f"/tmp/{base}-{secrets.token_hex(8)}"


def remove_remote_files_quietly(sftp, *remote_paths: str) -> None:
    """Best-effort cleanup of uploaded staging files on failure."""
    for remote_path in remote_paths:
        try:
            sftp.remove(remote_path)
        except OSError:
            pass


_NATIVE_TOOL_NAMES = ("gms-process-inventory", "gms-usbip-control")


def add_worker_python_runtime(
    bundle: tarfile.TarFile,
    project_root: Path,
) -> None:
    """Bundle every in-repository Python package imported by the Worker."""
    bundle.add(project_root / "worker", arcname="worker")
    bundle.add(project_root / "foundation", arcname="foundation")


def add_worker_native_runtime(
    bundle: tarfile.TarFile,
    project_root: Path,
) -> None:
    """Validate and bundle the required Rust Worker executors."""
    installer = project_root / "scripts/native/install_gms_worker_native.sh"
    dist_root = project_root / "tools/gms-worker-native/dist"
    if (
        not installer.is_file()
        or not os.access(installer, os.X_OK)
        or not dist_root.is_dir()
    ):
        raise RuntimeError(
            "native Worker package is missing; run "
            "scripts/native/build_gms_worker_native.sh on the Controller"
        )

    architecture_roots = sorted(path for path in dist_root.iterdir() if path.is_dir())
    if not architecture_roots:
        raise RuntimeError(
            "native Worker package is empty; run "
            "scripts/native/build_gms_worker_native.sh on the Controller"
        )
    for architecture_root in architecture_roots:
        manifest = architecture_root / "SHA256SUMS"
        if not manifest.is_file():
            raise RuntimeError(
                f"native Worker checksum manifest is missing: {manifest}"
            )
        checksums: dict[str, str] = {}
        for line in manifest.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
                checksums[Path(fields[-1].lstrip("*")).name] = fields[0].lower()
        for binary_name in _NATIVE_TOOL_NAMES:
            binary = architecture_root / binary_name
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise RuntimeError(f"native Worker executable is missing: {binary}")
            expected = checksums.get(binary_name)
            if expected is None:
                raise RuntimeError(
                    f"native Worker checksum is missing for {binary_name}"
                )
            from foundation.storage.files import sha256_file

            if sha256_file(binary) != expected:
                raise RuntimeError(
                    f"native Worker checksum mismatch for {binary_name}"
                )

    bundle.add(installer, arcname="scripts/native/install_gms_worker_native.sh")
    bundle.add(dist_root, arcname="tools/gms-worker-native/dist")


def add_worker_runtime(
    bundle: tarfile.TarFile,
    project_root: Path,
) -> None:
    """Bundle the complete Python and native Worker runtime."""
    if (project_root / "gms-runtime").is_file():
        for relative, path in compiled_worker_members(project_root):
            bundle.add(path, arcname=f"compiled-runtime/{relative}", recursive=False)
    else:
        add_worker_python_runtime(bundle, project_root)
    add_worker_native_runtime(bundle, project_root)


def build_worker_bundle(project_root: Path, archive_path: Path) -> None:
    """Create the same offline bundle for automatic and manual Worker deployments."""
    compiled = (project_root / "gms-runtime").is_file()
    _prepare_gms_host_tools(project_root)
    metadata = project_root / "tools/GMS-Host-Tools"
    host_tools = _host_tools_cache(project_root)
    certificate = _controller_cert_for_bundle(project_root)
    with tarfile.open(archive_path, "w:gz") as bundle:
        add_worker_runtime(bundle, project_root)
        _add_adbproxy_package(bundle, project_root)
        for relative in WORKER_DEPLOY_FILES:
            if compiled and relative.endswith(".py"):
                continue  # compiled entrypoint owns these helper operations
            bundle.add(project_root / relative, arcname=relative)
        for name in WORKER_HOST_TOOL_FILES:
            source = (host_tools if name in {"platform-tools-gms-linux.zip", "jdk-11"} else metadata) / name
            if not source.exists():
                raise RuntimeError(f"GMS Host Tools bundle is incomplete: {name}")
            if name == "jdk-11" and not (
                (source / "bin/java").is_file()
                and (source / "lib/modules").is_file()
                and (source / "lib/modules").stat().st_size > 0
            ):
                raise RuntimeError("GMS Host Tools bundle is incomplete: jdk-11")
            bundle.add(source, arcname=f"tools/GMS-Host-Tools/{name}")
        bundle.add(certificate, arcname="controller-ca.crt", recursive=False)
