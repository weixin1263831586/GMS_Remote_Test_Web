"""Firmware/GSI staging HTTP routes for the cluster transfer feature.

上传/下载 staging 镜像、GSI stage-from-source/transfer、固件清理。
共享路径、Worker 在线检查和传输归属校验由 support 提供。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse

from features.auth import (
    CurrentUser,
    machine_has_permission,
    principal_actor_id,
    principal_owner_id,
    require_elevated_admin_when_auth_required,
    require_human_principal,
    transfer_owner_id,
)
from foundation.aoa.recovery_policy import require_firmware_digest
from foundation.devices.firmware_flash_policy import validate_staged_firmware_options
from foundation.storage.files import controller_artifact_roots, sha256_file
from foundation.transfer import get_active_transfer_store
from foundation.web.assistant_tools import assistant_tool
from foundation.web.error_model import ApiError

from ..api import _authenticate, _require_cluster_enabled, service
from ..config import configured_max_bytes
from ..device_operations.execution import release_current_operation_claim
from ..firmware_recovery import (
    freeze_firmware_recovery,
    freeze_manual_gsi_recovery,
    preflight_firmware_recovery,
)
from ..models import FirmwareRecoveryPreflight
from .support import (
    _firmware_root,
    _online_worker,
    _require_transfer_access,
    _transfer_root,
    operation_claim_for_request,
    worker_device,
    worker_devices,
)


router = APIRouter()


@router.post("/firmware/preflight")
@assistant_tool(
    name="cluster_firmware_preflight",
    category="burn",
    description="预检 Worker 设备进行固件烧写与 AOA 恢复的前置条件（只读）",
    keywords=["Worker烧写预检", "固件预检", "cluster firmware preflight"],
    is_readonly=True,
    requires_confirm=False,
    response_type="detail",
    executor_module="features.cluster.transfers.staging",
)
def preflight_worker_firmware(request: Request, body: FirmwareRecoveryPreflight):
    require_human_principal(request)
    try:
        cluster = service()
    except RuntimeError as exc:
        raise ApiError.dependency_unavailable("Worker 清单服务尚未配置，无法检查 AOA 恢复条件") from exc
    if body.recovery_scene == "gsi_launcher":
        if not body.worker_id:
            raise ApiError.conflict("GSI 自动恢复需要已升级的 Worker")
        _online_worker(body.worker_id)
        device_id = worker_device(body.worker_id, ",".join(body.devices), "GSI flashing",
                                  require_local_usb=True)
        snapshot = freeze_manual_gsi_recovery(
            request, cluster.repository, body.worker_id, device_id,
            body.aoa_profile_id, body.aoa_boot_wait_seconds, body.gki,
        )
        return {"success": True, "ready": True, "worker_id": body.worker_id,
                "profile_id": snapshot["profile_id"], "profile_revision": snapshot["profile_revision"]}
    return preflight_firmware_recovery(request, cluster, body.worker_id, body.devices,
                                      body.aoa_profile_id, body.aoa_boot_wait_seconds)


def _stage_local_firmware_source(
    worker_id: str,
    controller_source_path: str,
    target: Path,
    limit: int,
) -> tuple[int, str]:
    """Stage a Controller-resident firmware file for the same-host local Worker without HTTP upload."""
    if worker_id != service().config.local_worker_id:
        raise ApiError.conflict("Controller local firmware staging is restricted to the local Worker")
    source = Path(controller_source_path).expanduser().resolve()
    if not source.is_file() or not any(
        source == root or source.is_relative_to(root) for root in controller_artifact_roots()
    ):
        raise ApiError.malformed_request("controller firmware source is missing or outside allowed roots")
    source_size = source.stat().st_size
    if source_size <= 0:
        raise ApiError.malformed_request("firmware image is empty")
    if source_size > limit:
        raise ApiError.payload_too_large("firmware image is too large")
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)
    actual_size = target.stat().st_size
    if actual_size <= 0:
        raise ApiError.malformed_request("firmware image is empty")
    if actual_size > limit:
        raise ApiError.payload_too_large("firmware image is too large")
    return actual_size, sha256_file(target)


def _resolve_stage_transfer_principal(request: Request) -> str:
    return transfer_owner_id(
        request,
        anonymous_owner_resolver=lambda req: req.client.host if req.client else "",
    )


def _resolve_unified_stage_transfer(request: Request, transfer_id: str, limit: int):
    store = get_active_transfer_store()
    try:
        session = store.get_session(transfer_id)
    except ValueError as exc:
        raise ApiError.malformed_request("invalid transfer_id") from exc
    principal = _resolve_stage_transfer_principal(request)
    if session is None or not session.can_read(principal):
        raise ApiError.not_found("firmware transfer session not found")
    if session.status != "completed" or not session.sha256:
        raise ApiError.conflict("firmware transfer is not complete")
    if session.size_bytes <= 0:
        raise ApiError.malformed_request("firmware image is empty")
    if session.size_bytes > limit:
        raise ApiError.payload_too_large("firmware image is too large")
    return store, session


@router.post("/firmware/stage")
@assistant_tool(
    name="cluster_firmware_stage",
    category="burn",
    description="通过 Worker Job 队列分派受控固件烧写（基于 transfer_id 或 controller_source_path，需确认与提权）",
    keywords=["Worker固件烧写", "集群烧写", "stage firmware", "Worker刷机"],
    is_readonly=False,
    is_dangerous=True,
    requires_confirm=True,
    response_type="status",
    executor_module="features.cluster.transfers.staging",
)
async def stage_worker_firmware(
    request: Request,
    worker_id: str = Form(...),
    devices: str = Form(...),
    reservation_id: str = Form(default=""),
    automation_run_id: str = Form(default=""),
    aoa_profile_id: str = Form(default=""),
    aoa_boot_wait_seconds: int = Form(default=60),
    aoa_firmware_sha256: str = Form(default="", pattern=r"^(?:[a-f0-9]{64})?$"),
    expected_sha256: str = Form(default="", pattern=r"^(?:[a-f0-9]{64})?$"),
    erase_flash: bool = Form(default=False),
    firmware_file: UploadFile | None = File(default=None),
    transfer_id: str = Form(default=""),
    controller_source_path: str = Form(default=""),
):
    # ADR 0012: a machine capability principal holding firmware.stage may
    # stage firmware for its own run; human sessions keep the elevation gate.
    if not machine_has_permission(request, "firmware.stage"):
        require_elevated_admin_when_auth_required(request)
    try:
        validate_staged_firmware_options({"erase_flash": erase_flash})
    except ValueError as exc:
        raise ApiError.conflict("集群 Worker 暂不支持擦除 Flash，请使用单台本地 USB 烧写入口") from exc
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    _online_worker(worker_id)
    device_ids = worker_devices(
        worker_id,
        devices,
        "firmware flashing",
        reservation_id,
        automation_run_id,
        require_local_usb=True,
        allowed_states=("available", "rockusb-loader", "loader", "maskrom"),
    )
    recovery = freeze_firmware_recovery(
        request, service().repository, worker_id, device_ids,
        aoa_profile_id, aoa_boot_wait_seconds)
    if automation_run_id:
        existing = service().repository.find_correlated_command(
            worker_id, "flash_firmware", "automation_run_id", automation_run_id
        )
        if existing:
            if expected_sha256 and (existing.get("payload") or {}).get("sha256") != expected_sha256:
                raise ApiError.conflict("Existing firmware command does not match the expected artifact SHA256")
            try:
                require_firmware_digest((recovery or {}).get("firmware_compatibility"), (existing.get("payload") or {}).get("sha256"))
                if aoa_firmware_sha256:
                    require_firmware_digest({"sha256": aoa_firmware_sha256}, (existing.get("payload") or {}).get("sha256"))
            except ValueError as exc:
                raise ApiError.conflict(str(exc)) from exc
            return {
                "success": True,
                "stage_id": (existing.get("payload") or {}).get("stage_id", ""),
                "command_id": existing["id"],
                "size_bytes": (existing.get("payload") or {}).get("size_bytes", 0),
                "sha256": (existing.get("payload") or {}).get("sha256", ""),
                "deduplicated": True,
            }
    transfer_id_value = transfer_id.strip()
    source_path_value = controller_source_path.strip()
    if firmware_file is None and not transfer_id_value and not source_path_value:
        raise ApiError.malformed_request("firmware_file, transfer_id, or controller_source_path is required")
    limit = configured_max_bytes(
        "GMS_CLUSTER_FIRMWARE_MAX_BYTES", service().config.firmware_max_bytes
    )
    transfer_store = None
    transfer_session = None
    if firmware_file is None and transfer_id_value:
        transfer_store, transfer_session = _resolve_unified_stage_transfer(
            request, transfer_id_value, limit,
        )
    if firmware_file is not None:
        raw_name = Path(firmware_file.filename or "firmware.img").name
    elif transfer_session is not None:
        raw_name = Path(transfer_session.filename or "firmware.img").name
    else:
        raw_name = Path(source_path_value).name or "firmware.img"
    filename = re.sub(
        r"[^A-Za-z0-9._+-]",
        "_",
        raw_name,
    )
    stage_id = "fw-" + os.urandom(16).hex()
    claim_payload = operation_claim_for_request(
        request,
        worker_id,
        device_ids,
        stage_id,
        reservation_id=reservation_id,
    )
    directory = _firmware_root() / stage_id
    directory.mkdir(parents=True, exist_ok=False)
    target = directory / filename
    try:
        if firmware_file is not None:
            digest = hashlib.sha256()
            total = 0
            with target.open("wb") as output:
                while chunk := await firmware_file.read(4 * 1024 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise ApiError.payload_too_large("firmware image is too large")
                    digest.update(chunk)
                    output.write(chunk)
            if not total:
                raise ApiError.malformed_request("firmware image is empty")
            staged_sha256 = digest.hexdigest()
        elif transfer_session is not None and transfer_store is not None:
            try:
                await asyncio.to_thread(
                    transfer_store.materialize_to, transfer_session.transfer_id, target,
                )
            except FileNotFoundError as exc:
                raise ApiError.conflict("firmware transfer blob is missing") from exc
            total = target.stat().st_size
            if total <= 0:
                raise ApiError.malformed_request("firmware image is empty")
            if total > limit:
                raise ApiError.payload_too_large("firmware image is too large")
            staged_sha256 = transfer_session.sha256
        else:
            total, staged_sha256 = _stage_local_firmware_source(
                worker_id, source_path_value, target, limit,
            )
        if expected_sha256 and staged_sha256 != expected_sha256:
            raise ApiError.conflict("Uploaded firmware does not match the expected artifact SHA256")
        try:
            require_firmware_digest((recovery or {}).get("firmware_compatibility"), staged_sha256)
            if aoa_firmware_sha256:
                require_firmware_digest({"sha256": aoa_firmware_sha256}, staged_sha256)
        except ValueError as exc:
            raise ApiError.conflict(str(exc)) from exc
        command = service().repository.create_command({
            "worker_id": worker_id,
            "command_type": "flash_firmware",
            "actor_id": principal_actor_id(request),
            "payload": {
                "stage_id": stage_id,
                "filename": filename,
                "sha256": staged_sha256,
                "size_bytes": total,
                "devices": device_ids,
                "reservation_id": reservation_id,
                "automation_run_id": automation_run_id,
                **({"aoa_firmware_sha256": aoa_firmware_sha256} if aoa_firmware_sha256 else {}),
                **({"aoa_recovery": recovery} if recovery else {}),
                **claim_payload,
            },
        })
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        if claim_payload["release_claim_on_terminal"]:
            release_current_operation_claim(
                service().repository, claim_payload, status="failed"
            )
        raise
    return {
        "success": True,
        "stage_id": stage_id,
        "command_id": command["id"],
        "size_bytes": total,
        "sha256": staged_sha256,
    }


@router.get("/workers/{worker_id}/firmware/{stage_id}")
def download_staged_firmware(
    worker_id: str,
    stage_id: str,
    filename: str = Query(...),
    authorization: str | None = Header(default=None),
):
    _authenticate(worker_id, authorization)
    if not re.fullmatch(r"fw-[a-f0-9]{32}", stage_id):
        raise ApiError.malformed_request("invalid firmware stage")
    safe_name = re.sub(r"[^A-Za-z0-9._+-]", "_", Path(filename).name)
    path = (_firmware_root() / stage_id / safe_name).resolve()
    if not path.is_relative_to(_firmware_root().resolve()) or not path.is_file():
        raise ApiError.not_found("staged firmware not found")
    return FileResponse(path, filename=safe_name)


def _gsi_recovery_intent(snapshot):
    if not snapshot:
        return {}
    return {key: snapshot.get(key) for key in ("profile_id", "profile_revision", "boot_wait_seconds", "base_command_id")}


def _manual_gsi_recovery_payload(request, worker_id, device_id, profile_id, wait, gki, files, local_sources=()):
    if not profile_id:
        return {}
    snapshot = freeze_manual_gsi_recovery(request, service().repository, worker_id, device_id, profile_id, wait, gki)
    declaration = snapshot.get("gsi_compatibility")
    actual = {item["kind"]: item["sha256"] for item in files}
    kinds = list(actual) + [item["kind"] for item in local_sources]
    if len(kinds) != len(set(kinds)):
        raise ApiError.conflict("duplicate GSI image source")
    if declaration:
        expected = declaration["sha256"]
        if (set(kinds) != set(expected)
                or any(expected[kind] != digest for kind, digest in actual.items())):
            raise ApiError.conflict("GSI image set differs from the selected AOA compatibility declaration")
    # Worker-local source bytes are checked before any destructive operation.
    return {"aoa_recovery": snapshot, "usb_port_path": snapshot["usb_port_path"]}


@router.post("/gsi/stage")
async def stage_worker_gsi(
    request: Request,
    worker_id: str = Form(...),
    devices: str = Form(...),
    system_file: UploadFile | None = File(default=None),
    vendor_file: UploadFile | None = File(default=None),
    gki: bool = Form(default=True),
    reservation_id: str = Form(default=""),
    automation_run_id: str = Form(default=""),
    system_sha256: str = Form(default="", pattern=r"^(?:[a-f0-9]{64})?$"),
    vendor_sha256: str = Form(default="", pattern=r"^(?:[a-f0-9]{64})?$"),
    usb_port_path: str = Form(default="", pattern=r"^(?:[0-9]+-[0-9]+(?:\.[0-9]+)*)?$"),
    aoa_profile_id: str = Form(default=""),
    aoa_boot_wait_seconds: int = Form(default=60),
):
    machine = machine_has_permission(request, "firmware.gsi")
    if not machine:
        require_elevated_admin_when_auth_required(request)
        if automation_run_id or reservation_id:
            raise ApiError.forbidden("ATS GSI staging requires run authority")
    elif not automation_run_id or not reservation_id or principal_actor_id(request) != f"automation:{automation_run_id}":
        raise ApiError.forbidden("GSI staging requires the current ATS run reservation")
    if machine and aoa_profile_id:
        raise ApiError.forbidden("ATS manages recovery through its own staged recovery contract")
    expected = {kind: digest for kind, digest in (("system", system_sha256), ("vendor", vendor_sha256)) if digest}
    kinds = {kind for kind, image in (("system", system_file), ("vendor", vendor_file)) if image is not None}
    if machine and set(expected) != kinds:
        raise ApiError.conflict("ATS GSI staging requires every image SHA256")
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    _online_worker(worker_id)
    if system_file is None and vendor_file is None:
        raise ApiError.malformed_request("at least one GSI image is required")
    device_id = worker_device(
        worker_id,
        devices,
        "GSI flashing",
        reservation_id,
        automation_run_id,
        require_local_usb=True,
    )
    if machine:
        inventory = {item["id"]: item for item in service().repository.list_devices(worker_id)}
        if (not usb_port_path or (inventory.get(device_id, {}).get("properties") or {}).get("usb") != usb_port_path):
            raise ApiError.conflict("ATS GSI requires the frozen physical USB identity")
    operation_id = f"automation:{automation_run_id}:flash_gsi" if machine else ""
    def checked_receipt(command):
        payload = command.get("payload") or {}
        if (payload.get("reservation_id") != reservation_id
                or payload.get("automation_run_id") != automation_run_id
                or payload.get("devices") != [device_id]
                or payload.get("gki") != gki
                or payload.get("usb_port_path") != usb_port_path
                or {item["kind"]: item["sha256"] for item in payload.get("files") or []} != expected):
            raise ApiError.conflict("Existing GSI command does not match the approved images")
        return {"success": True, "stage_id": payload["stage_id"],
                "command_id": command["id"], "sha256": expected}
    if machine:
        reservation = service().repository.get_reservation(reservation_id)
        if (not reservation or reservation.get("status") != "active"
                or reservation.get("source_id") != automation_run_id
                or reservation.get("owner_id") != principal_owner_id(request)
                or reservation.get("worker_id") != worker_id
                or {item["id"] for item in reservation.get("devices") or []} != {device_id}):
            raise ApiError.conflict("GSI requires the active owned reservation")
        existing = service().repository.get_command_by_operation(worker_id, operation_id)
        if existing:
            return checked_receipt(existing)
    stage_id = "fw-" + os.urandom(16).hex()
    claim_payload = operation_claim_for_request(
        request, worker_id, device_id, stage_id, reservation_id=reservation_id
    )
    directory = _firmware_root() / stage_id
    directory.mkdir(parents=True, exist_ok=False)
    files = []
    combined_size = 0
    limit = configured_max_bytes(
        "GMS_CLUSTER_FIRMWARE_MAX_BYTES", service().config.firmware_max_bytes
    )
    try:
        for kind, upload in (("system", system_file), ("vendor", vendor_file)):
            if upload is None:
                continue
            name = f"{kind}.img"
            target = directory / name
            digest = hashlib.sha256()
            total = 0
            with target.open("wb") as output:
                while chunk := await upload.read(4 * 1024 * 1024):
                    total += len(chunk)
                    combined_size += len(chunk)
                    if combined_size > limit:
                        raise ApiError.payload_too_large("GSI images are too large")
                    digest.update(chunk)
                    output.write(chunk)
            if not total:
                raise ApiError.malformed_request(f"{kind} image is empty")
            if machine and digest.hexdigest() != expected[kind]:
                raise ApiError.conflict("GSI image differs from the approved SHA256")
            files.append({
                "kind": kind,
                "filename": name,
                "size_bytes": total,
                "sha256": digest.hexdigest(),
            })
        command = service().repository.create_command({
            "worker_id": worker_id,
            "command_type": "flash_gsi",
            "actor_id": principal_actor_id(request),
            **({"operation_id": operation_id} if operation_id else {}),
            "payload": {
                "stage_id": stage_id,
                "files": files,
                "devices": [device_id],
                "gki": gki,
                **({"reservation_id": reservation_id, "automation_run_id": automation_run_id,
                    "usb_port_path": usb_port_path} if machine else {}),
                **_manual_gsi_recovery_payload(request, worker_id, device_id, aoa_profile_id,
                                               aoa_boot_wait_seconds, gki, files),
                **claim_payload,
            },
        })
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        if claim_payload["release_claim_on_terminal"]:
            release_current_operation_claim(
                service().repository, claim_payload, status="failed"
            )
        raise
    if machine:
        # A concurrent retry can recover the same persisted command. Remove
        # only this attempt's redundant upload, never its winner's staging.
        if (command.get("payload") or {}).get("stage_id") != stage_id:
            shutil.rmtree(directory, ignore_errors=True)
        return checked_receipt(command)
    return {"success": True, "stage_id": stage_id, "command_id": command["id"]}


async def _write_staged_image(
    upload: UploadFile, directory: Path, kind: str, limit: int
) -> dict:
    name = f"{kind}.img"
    target = directory / name
    digest = hashlib.sha256()
    total = 0
    with target.open("wb") as output:
        while chunk := await upload.read(4 * 1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise ApiError.payload_too_large("GSI images are too large")
            digest.update(chunk)
            output.write(chunk)
    if not total:
        raise ApiError.malformed_request(f"{kind} image is empty")
    return {
        "kind": kind,
        "filename": name,
        "size_bytes": total,
        "sha256": digest.hexdigest(),
    }


def _copy_controller_file_into(source: Path, target: Path, limit: int) -> dict:
    size = source.stat().st_size
    if size <= 0:
        raise ApiError.malformed_request("GSI image is empty")
    if size > limit:
        raise ApiError.payload_too_large("GSI images are too large")
    digest = hashlib.sha256()
    total = 0
    # Prefer zero-copy hardlink on the same filesystem to avoid duplicating multi-GB images.
    linked = False
    try:
        if target.exists():
            target.unlink()
        os.link(source, target)
        linked = True
    except OSError:
        linked = False
    if linked:
        with source.open("rb") as reader:
            while block := reader.read(4 * 1024 * 1024):
                total += len(block)
                if total > limit:
                    raise ApiError.payload_too_large("GSI images are too large")
                digest.update(block)
    else:
        with source.open("rb") as reader, target.open("wb") as writer:
            while block := reader.read(4 * 1024 * 1024):
                total += len(block)
                if total > limit:
                    raise ApiError.payload_too_large("GSI images are too large")
                digest.update(block)
                writer.write(block)
    if not total:
        raise ApiError.malformed_request("GSI image is empty")
    return {
        "kind": Path(target).stem,
        "filename": Path(target).name,
        "size_bytes": total,
        "sha256": digest.hexdigest(),
    }


@router.post("/gsi/stage-from-source")
async def stage_worker_gsi_from_source(
    request: Request,
    worker_id: str = Form(...),
    devices: str = Form(...),
    source_worker_id: str = Form(...),
    system_path: str = Form(default=""),
    vendor_path: str = Form(default=""),
    vendor_file: UploadFile | None = File(default=None),
    gki: bool = Form(default=True),
    aoa_profile_id: str = Form(default=""),
    aoa_boot_wait_seconds: int = Form(default=60),
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """Stage GSI images that already live on a Worker/Controller host.

    - source == target Worker: one flash_gsi command with local_sources
      (the Worker copies the image into its own staging).
    - source == Controller local worker: images are staged on the Controller.
    - other remote Worker: creates per-image transfers + file_transfer
      commands; the caller finishes with /gsi/stage-from-transfer.
    """
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    _online_worker(worker_id)
    source_worker_id = source_worker_id.strip()
    system_path = system_path.strip()
    vendor_path = vendor_path.strip()
    if not system_path and not vendor_path and vendor_file is None:
        raise ApiError.malformed_request("at least one GSI image path or file is required")
    if (system_path or vendor_path) and source_worker_id != service().config.local_worker_id:
        # Controller 本机文件由 Controller 直接读取，无需 Worker agent。
        _online_worker(source_worker_id)
    device_id = worker_device(
        worker_id,
        devices,
        "GSI flashing",
        require_local_usb=True,
    )
    local_worker_id = service().config.local_worker_id
    if source_worker_id == worker_id:
        return await _stage_gsi_from_local_sources(
            request, worker_id, device_id, system_path, vendor_path, vendor_file, gki,
            aoa_profile_id=aoa_profile_id, aoa_boot_wait_seconds=aoa_boot_wait_seconds,
        )
    if source_worker_id == local_worker_id:
        return await _stage_gsi_from_controller_files(
            request, worker_id, device_id, system_path, vendor_path, vendor_file, gki,
            aoa_profile_id=aoa_profile_id, aoa_boot_wait_seconds=aoa_boot_wait_seconds,
        )
    snapshot = freeze_manual_gsi_recovery(
        request, service().repository, worker_id, device_id, aoa_profile_id, aoa_boot_wait_seconds, gki,
    ) if aoa_profile_id else None
    return _stage_gsi_pull_from_worker(
        request, worker_id, device_id, source_worker_id, system_path, vendor_path, gki,
        recovery_intent=_gsi_recovery_intent(snapshot),
    )


async def _stage_gsi_from_local_sources(
    request: Request,
    worker_id: str,
    device_id: str,
    system_path: str,
    vendor_path: str,
    vendor_file: UploadFile | None,
    gki: bool,
    *,
    aoa_profile_id: str = "",
    aoa_boot_wait_seconds: int = 60,
):
    limit = configured_max_bytes(
        "GMS_CLUSTER_FIRMWARE_MAX_BYTES", service().config.firmware_max_bytes
    )
    stage_id = "fw-" + os.urandom(16).hex()
    claim_payload = operation_claim_for_request(request, worker_id, device_id, stage_id)
    directory = _firmware_root() / stage_id
    directory.mkdir(parents=True, exist_ok=False)
    try:
        files = []
        if vendor_file is not None:
            files.append(await _write_staged_image(vendor_file, directory, "vendor", limit))
        local_sources = [
            {"kind": kind, "path": path_text}
            for kind, path_text in (("system", system_path), ("vendor", vendor_path))
            if path_text
        ]
        command = service().repository.create_command({
            "worker_id": worker_id,
            "command_type": "flash_gsi",
            "actor_id": principal_actor_id(request),
            "payload": {
                "stage_id": stage_id,
                "files": files,
                "local_sources": local_sources,
                "devices": [device_id],
                "gki": gki,
                **_manual_gsi_recovery_payload(request, worker_id, device_id, aoa_profile_id,
                                               aoa_boot_wait_seconds, gki, files, local_sources),
                **claim_payload,
            },
        })
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        release_current_operation_claim(
            service().repository, claim_payload, status="failed"
        )
        raise
    return {"success": True, "stage_id": stage_id, "command_id": command["id"]}


async def _stage_gsi_from_controller_files(
    request: Request,
    worker_id: str,
    device_id: str,
    system_path: str,
    vendor_path: str,
    vendor_file: UploadFile | None,
    gki: bool,
    *,
    aoa_profile_id: str = "",
    aoa_boot_wait_seconds: int = 60,
):
    limit = configured_max_bytes(
        "GMS_CLUSTER_FIRMWARE_MAX_BYTES", service().config.firmware_max_bytes
    )
    stage_id = "fw-" + os.urandom(16).hex()
    claim_payload = operation_claim_for_request(request, worker_id, device_id, stage_id)
    directory = _firmware_root() / stage_id
    directory.mkdir(parents=True, exist_ok=False)
    try:
        files = []
        if vendor_file is not None:
            files.append(await _write_staged_image(vendor_file, directory, "vendor", limit))
        for kind, path_text in (("system", system_path), ("vendor", vendor_path)):
            if not path_text:
                continue
            if any(item["kind"] == kind for item in files):
                raise ApiError.conflict(f"duplicate {kind} image source")
            def _stage_controller_path(src_text: str, dst_path: Path) -> dict:
                source = Path(src_text).expanduser().resolve()
                if not source.is_file():
                    raise ApiError.malformed_request(f"file not found on Controller: {src_text}")
                return _copy_controller_file_into(source, dst_path, limit)

            files.append(await asyncio.to_thread(_stage_controller_path, path_text, directory / f"{kind}.img"))
        command = service().repository.create_command({
            "worker_id": worker_id,
            "command_type": "flash_gsi",
            "actor_id": principal_actor_id(request),
            "payload": {
                "stage_id": stage_id,
                "files": files,
                "devices": [device_id],
                "gki": gki,
                **_manual_gsi_recovery_payload(request, worker_id, device_id, aoa_profile_id,
                                               aoa_boot_wait_seconds, gki, files),
                **claim_payload,
            },
        })
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        release_current_operation_claim(
            service().repository, claim_payload, status="failed"
        )
        raise
    return {"success": True, "stage_id": stage_id, "command_id": command["id"]}


def _stage_gsi_pull_from_worker(
    request: Request,
    worker_id: str,
    device_id: str,
    source_worker_id: str,
    system_path: str,
    vendor_path: str,
    gki: bool,
    *,
    recovery_intent: dict | None = None,
):
    pulls = []
    for kind, path_text in (("system", system_path), ("vendor", vendor_path)):
        if not path_text:
            continue
        transfer = service().repository.create_transfer(
            source_worker_id,
            transfer_type="gsi_pull",
            owner_id=principal_owner_id(request),
            metadata={
                "target_worker_id": worker_id,
                "device_id": device_id,
                "kind": kind,
                "source_path": path_text,
                "gki": gki,
                "aoa_intent": recovery_intent or {},
            },
        )
        command = service().repository.create_command({
            "worker_id": source_worker_id,
            "command_type": "file_transfer",
            "actor_id": principal_actor_id(request),
            "payload": {
                "transfer_id": transfer["id"],
                "source_path": path_text,
                "owner_id": principal_owner_id(request),
            },
        })
        pulls.append({
            "kind": kind,
            "worker_id": source_worker_id,
            "transfer_id": transfer["id"],
            "command_id": command["id"],
        })
    return {"success": True, "pulls": pulls}


@router.post("/gsi/stage-from-transfer")
async def finalize_worker_gsi_from_transfer(
    request: Request,
    worker_id: str = Form(...),
    devices: str = Form(...),
    transfer_ids: str = Form(...),
    vendor_file: UploadFile | None = File(default=None),
    gki: bool = Form(default=True),
    aoa_profile_id: str = Form(default=""),
    aoa_boot_wait_seconds: int = Form(default=60),
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """Stage pulled cross-Worker GSI images and create the flash command."""
    _require_cluster_enabled(remote=worker_id != service().config.local_worker_id)
    _online_worker(worker_id)
    requested_ids = [item.strip() for item in transfer_ids.split(",") if item.strip()]
    if not requested_ids:
        raise ApiError.malformed_request("no source transfers provided")
    transfers = []
    for transfer_id in requested_ids:
        transfer = service().repository.get_transfer(transfer_id)
        if not transfer or transfer.get("status") != "completed":
            raise ApiError.conflict(f"transfer {transfer_id} is not complete")
        _require_transfer_access(request, transfer)
        metadata = transfer.get("metadata") or {}
        if metadata.get("target_worker_id") != worker_id:
            raise ApiError.conflict("transfer does not target this worker")
        if metadata.get("gki", True) != gki:
            raise ApiError.conflict("GKI mode differs from source transfer")
        transfers.append(transfer)
    device_id = worker_device(
        worker_id,
        devices,
        "GSI flashing",
        require_local_usb=True,
    )
    for transfer in transfers:
        metadata = transfer.get("metadata") or {}
        if metadata.get("device_id") and metadata["device_id"] != device_id:
            raise ApiError.conflict("GSI transfer targets a different device")
        intent = metadata.get("aoa_intent") or {}
        if (intent.get("profile_id", "") != aoa_profile_id
                or (intent and intent.get("boot_wait_seconds") != aoa_boot_wait_seconds)):
            raise ApiError.conflict("GSI recovery selection differs from source transfer")
    limit = configured_max_bytes(
        "GMS_CLUSTER_FIRMWARE_MAX_BYTES", service().config.firmware_max_bytes
    )
    stage_id = "fw-" + os.urandom(16).hex()
    claim_payload = operation_claim_for_request(request, worker_id, device_id, stage_id)
    directory = _firmware_root() / stage_id
    directory.mkdir(parents=True, exist_ok=False)
    transfer_root = _transfer_root().resolve()
    files = []
    try:
        if vendor_file is not None:
            files.append(await _write_staged_image(vendor_file, directory, "vendor", limit))
        for transfer in transfers:
            metadata = transfer.get("metadata") or {}
            kind = str(metadata.get("kind") or "")
            if kind not in {"system", "vendor"}:
                raise ApiError.malformed_request("invalid GSI transfer kind")
            if any(item["kind"] == kind for item in files):
                raise ApiError.conflict(f"duplicate {kind} image source")
            source = (transfer_root / str(transfer.get("relative_path") or "")).resolve()
            if not source.is_relative_to(transfer_root) or not source.is_file():
                raise ApiError.not_found("transferred GSI image not found")
            staged = _copy_controller_file_into(source, directory / f"{kind}.img", limit)
            if staged["sha256"] != str(transfer.get("sha256") or ""):
                raise ApiError.conflict("transferred GSI image checksum mismatch")
            files.append(staged)
        recovery_payload = _manual_gsi_recovery_payload(
            request, worker_id, device_id, aoa_profile_id, aoa_boot_wait_seconds, gki, files,
        )
        for transfer in transfers:
            if ((transfer.get("metadata") or {}).get("aoa_intent") or {}) != _gsi_recovery_intent(
                    recovery_payload.get("aoa_recovery")):
                raise ApiError.conflict("GSI recovery evidence or profile changed during transfer")
        command = service().repository.create_command({
            "worker_id": worker_id,
            "command_type": "flash_gsi",
            "actor_id": principal_actor_id(request),
            "payload": {
                "stage_id": stage_id,
                "files": files,
                "devices": [device_id],
                "gki": gki,
                **recovery_payload,
                **claim_payload,
            },
        })
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        release_current_operation_claim(
            service().repository, claim_payload, status="failed"
        )
        raise
    for transfer in transfers:
        shutil.rmtree(_transfer_root() / str(transfer["id"]), ignore_errors=True)
        service().repository.update_transfer(str(transfer["id"]), status="consumed")
    return {"success": True, "stage_id": stage_id, "command_id": command["id"]}


def cleanup_staged_firmware(command: dict) -> None:
    """Remove Controller staging after a terminal flash acknowledgement."""
    if command.get("command_type") not in {"flash_firmware", "flash_gsi"}:
        return
    if command.get("status") not in {"completed", "failed", "cancelled"}:
        return
    stage_id = str((command.get("payload") or {}).get("stage_id") or "")
    if re.fullmatch(r"fw-[a-f0-9]{32}", stage_id):
        shutil.rmtree(_firmware_root() / stage_id, ignore_errors=True)


