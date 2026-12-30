from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from fastapi import Request

from features.auth import (
    auth_service,
    ensure_agent_device_allowed,
    ensure_agent_worker_allowed,
    principal_display_name,
    principal_owner_id,
    require_resource_owner,
)
from foundation.web.error_model import ApiError

from ..api import _require_agent_scope_when_agent, service
from ..device_operations.execution import operation_claim_payload


def require_export_read(
    request: Request, worker_id: str, *, device_id: str = ""
) -> None:
    _require_agent_scope_when_agent(
        request, "devices.read" if device_id else "suites.read"
    )
    ensure_agent_worker_allowed(request, worker_id)
    if device_id:
        # Resolve only the explicitly selected Worker's namespace; TCP
        # serials may contain colons and must not be split heuristically.
        prefix = f"{worker_id}:"
        serial = device_id[len(prefix):] if device_id.startswith(prefix) else device_id
        record = getattr(request.state, "agent_token_record", None)
        if not auth_service.agent_acl_allows(record, "devices", f"{prefix}{serial}"):
            ensure_agent_device_allowed(request, serial)


def worker_devices(
    worker_id: str,
    devices: str,
    operation: str,
    reservation_id: str = "",
    automation_run_id: str = "",
    *,
    require_local_usb: bool = False,
    allowed_states: Iterable[str] | None = None,
) -> list[str]:
    requested = list(dict.fromkeys(item.strip() for item in devices.split(",") if item.strip()))
    if not requested:
        raise ApiError.malformed_request(f"cluster {operation} requires at least one device")
    known = {item["id"]: item for item in service().repository.list_devices(worker_id)}
    reservation = service().repository.get_reservation(reservation_id) if reservation_id else None
    reserved_ids = (
        {item["id"] for item in reservation.get("devices") or []}
        if (
            reservation
            and reservation.get("status") == "active"
            and reservation.get("worker_id") == worker_id
            and (not automation_run_id or reservation.get("source_id") == automation_run_id)
        )
        else set()
    )
    allowed = set(allowed_states) if allowed_states else {"available"}
    resolved: list[str] = []
    for raw in requested:
        device_id = raw if raw.startswith(f"{worker_id}:") else f"{worker_id}:{raw}"
        device = known.get(device_id)
        if not device:
            raise ApiError.conflict(f"device is not available on worker: {raw}")
        if device.get("state") not in allowed and device_id not in reserved_ids:
            raise ApiError.conflict(f"device is not available on worker: {raw}")
        if require_local_usb and device.get("transport") == "adb_proxy":
            raise ApiError.conflict(
                f"cluster {operation} requires a device attached by local USB",
                next_actions=({"action": "Target the source Worker holding the physical USB connection"},),
            )
        resolved.append(device_id)
    return resolved


def worker_device(
    worker_id: str,
    devices: str,
    operation: str,
    reservation_id: str = "",
    automation_run_id: str = "",
    *,
    require_local_usb: bool = False,
    allowed_states: Iterable[str] | None = None,
) -> str:
    requested = [item.strip() for item in devices.split(",") if item.strip()]
    if len(requested) != 1:
        raise ApiError.malformed_request(f"cluster {operation} requires exactly one device")
    return worker_devices(
        worker_id,
        requested[0],
        operation,
        reservation_id,
        automation_run_id,
        require_local_usb=require_local_usb,
        allowed_states=allowed_states,
    )[0]


def operation_claim_for_request(
    request: Request,
    worker_id: str,
    device_id: str | list[str],
    operation_id: str,
    *,
    reservation_id: str = "",
) -> dict:
    owner_id = principal_owner_id(request)
    payload = operation_claim_payload(
        service().repository,
        worker_id,
        device_id,
        operation_id,
        owner_id,
        reservation_id=reservation_id,
        username=principal_display_name(request),
    )
    request.state.device_lease_tokens = [
        {**token, "owner_id": owner_id}
        for token in payload.get("lease_tokens") or []
    ]
    return payload


def _transfer_root() -> Path:
    return service().repository.db_path.parent / "transfers"


def _firmware_root() -> Path:
    return service().repository.db_path.parent / "firmware"


def _online_worker(worker_id: str) -> dict:
    worker = service().repository.get_worker(worker_id)
    if not worker or worker.get("status") not in {"online", "busy", "draining"}:
        raise ApiError.conflict(
            "worker is not online",
            next_actions=({"action": "Wait for the Worker Agent to reconnect and retry"},),
        )
    if not service().has_command_agent(worker_id):
        raise ApiError.conflict(
            "operation requires a Worker agent",
            next_actions=({"action": "Start or register the Worker Agent for this host"},),
        )
    return worker


def _require_transfer_access(request: Request, transfer: dict) -> None:
    require_resource_owner(
        request,
        transfer.get("owner_id"),
        not_found_detail="transfer not found",
    )
    metadata = transfer.get("metadata") or {}
    require_export_read(
        request, str(transfer.get("worker_id") or ""),
        device_id=(str(metadata.get("device_id") or "")
                   if transfer.get("transfer_type") == "device_export" else ""),
    )
