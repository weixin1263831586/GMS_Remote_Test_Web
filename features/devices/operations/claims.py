"""Atomic fencing and immutable audit for direct device mutations."""

from __future__ import annotations

import contextlib
import uuid

from fastapi.responses import JSONResponse

from features.auth import (
    auth_service,
    ensure_agent_device_allowed,
    ensure_agent_worker_allowed,
    require_authenticated_user,
)
from foundation.devices.locks import (
    configure_display_name_resolver,
    device_lock_manager,
)
from foundation.ports import cluster as cluster_port
from foundation.ports.cluster import get_cluster_service, get_local_worker_id
from foundation.security import sanitize_device_ids
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response


def devices_display_name_resolver(client_id: str, username: str | None) -> str:
    """Resolve a lock owner's display name from user identity."""
    cleaned = str(username or "").strip()
    with contextlib.suppress(Exception):
        from features.users import resolve_client_display_id

        return resolve_client_display_id(client_id, cleaned)
    if cleaned and cleaned not in {"unknown", client_id}:
        return cleaned
    with contextlib.suppress(Exception):
        for user in auth_service.list_users():
            if str(user.get("id") or "") == str(client_id):
                return str(user.get("username") or user.get("display_name") or client_id)
    return cleaned or client_id


# Install the resolver at the lowest devices-layer module that touches
# device_lock_manager so direct imports of operations.claims (isolated CLI,
# worker, or test entry points) never depend on support.py being imported first.
configure_display_name_resolver(devices_display_name_resolver)


_RESERVATION_EXIT_REQUIRED = {"bootloader-lock", "bootloader-unlock", "factory_reset"}


def _owned_local_device_keys(owner_id: str, device_keys: list[str]) -> dict[str, dict]:
    """Return the caller's active claims for the requested devices.

    Used for claim-borrow semantics: a device the same owner already holds
    through a claim, reservation or running job is reused (its fencing
    token carries the holder's generation) instead of being re-acquired
    under a new source_id — which would 409 against the owner's own
    long-lived claim.
    """
    owned: dict[str, dict] = {}
    active = device_lock_manager.registry.list_active(worker_id=None)
    wanted = set(device_keys)
    for claim in active:
        key = str(claim.get("device_key") or "")
        if claim.get("owner_id") == owner_id and key in wanted:
            owned[key] = claim
    return owned


# Source types whose claims a concurrent operation may BORROW instead of
# acquiring a new one. Only long-lived holder states qualify — borrowing
# another in-flight operation's claim let two parallel mutations share one
# lifecycle: when the first finished it released the claim while the second
# was still executing, and neither had an independent source_id.
#
# cluster-job claims are deliberately NOT borrowable: a running cluster job
# is an active exclusive workflow, and letting the same owner silently
# borrow its claim from a device page (reboot/remount/flash...) would
# mutate hardware under a live CTS/GTS run. Such requests must conflict
# (409) with the holding job instead (review: workflow-level reentrancy).
# Reservation and manual-lock claims stay borrowable by the SAME owner:
# the holder owns the device as a long-lived session/workflow lock and
# direct device actions (wake-screen, reboot, wifi, remount) reuse its
# fencing token without releasing the underlying hold on completion.
_BORROWABLE_SOURCE_TYPES = {"cluster-reservation", "local", "manual"}


def _borrowable(claim: dict) -> bool:
    source_type = str(claim.get("source_type") or "")
    return source_type in _BORROWABLE_SOURCE_TYPES


def _has_permission(user, permission: str) -> bool:
    try:
        return user.has_permission(permission)
    except Exception:
        return False


def _machine_reservation_error(request, user, device_keys: list[str]) -> str:
    if getattr(request.state, "auth_method", None) != "machine_authority":
        return ""
    run_id = str(user.actor_id or "").removeprefix("automation:")
    try:
        reservation = cluster_port.reservation_by_source(get_cluster_service(), run_id)
    except (AttributeError, RuntimeError):
        reservation = None
    if not reservation or reservation.get("owner_id") != user.resource_owner_id:
        return "machine principal has no active reservation"
    if reservation.get("worker_id") != get_local_worker_id():
        return "machine principal reservation belongs to another Worker"
    reserved = {
        str(item.get("id") or "") for item in reservation.get("devices") or []
    }
    if any(device_key not in reserved for device_key in device_keys):
        return "machine principal may only operate devices in its own reservation"
    expected_source = f"reservation:{reservation['id']}"
    active_claims = _owned_local_device_keys(user.resource_owner_id, device_keys)
    if any(
        str((active_claims.get(device_key) or {}).get("source_id") or "")
        != expected_source
        for device_key in device_keys
    ):
        return "machine principal reservation claim is missing or expired"
    return ""


def acquire_device_operation_claim(
    request,
    device_ids: list[str],
    operation: str,
    *,
    ttl_seconds: int = 3600,
) -> tuple[str, list[dict], JSONResponse | None]:
    """Atomically fence a dynamic set of devices for one HTTP operation."""

    user = require_authenticated_user(request)
    requested = list(dict.fromkeys(
        str(device_id or "").strip()
        for device_id in device_ids
        if str(device_id or "").strip()
    ))
    devices = list(dict.fromkeys(sanitize_device_ids(requested)))
    if len(devices) != len(requested):
        return "", [], error_response(
            "Invalid device serial",
            status_code=400,
        )
    if not devices:
        return "", [], None
    device_keys = [device_lock_manager._device(item)["device_key"] for item in devices]
    local_worker_id = get_local_worker_id()
    ensure_agent_worker_allowed(request, local_worker_id)
    for device in devices:
        ensure_agent_device_allowed(request, device)
    reservation_error = _machine_reservation_error(request, user, device_keys)
    if reservation_error:
        return "", [], error_response(
            reservation_error,
            status_code=403,
        )
    # Agent Service Token（ADR 0006）在任何设备操作上都需要显式的
    # devices.use_leased scope。人类普通用户不做“先租后用”限制：常规
    # 操作（wifi/reboot/remount/scrcpy 等）可直接作用于空闲设备，设备
    # 归属冲突由下方 409 fencing 兜底；高危操作（bootloader/verity/
    # override）已在路由层挂 require_elevated_admin_when_auth_required，
    # 普通用户到不了那一步。
    # Fencing is keyed by the RESOURCE owner (ADR 0010): an ATS machine
    # principal executes on devices its creating human account reserved
    # (reservation owner = created_by, machine actor = automation:<run>),
    # and an agent token reuses its enrolling account's claims. The
    # synthetic actor id must never fight its own owner's reservation.
    owned = _owned_local_device_keys(user.resource_owner_id, device_keys)
    if user.role == "agent_service" and not _has_permission(user, "devices.use_leased"):
        return "", [], error_response(
            "Agent token lacks devices.use_leased scope",
            status_code=403,
        )
    # Borrow semantics: a device held by THIS owner through a
    # reservation or running job is reused (its fencing token carries the
    # holder's generation); a device held by another in-flight OPERATION
    # is NOT borrowed — concurrent operations get independent claims and
    # conflict with each other instead of sharing one lifecycle.
    borrowed = [
        owned[key] for key in device_keys
        if key in owned and _borrowable(owned[key])
    ]
    missing = [
        item for item, key in zip(devices, device_keys)
        if not (key in owned and _borrowable(owned[key]))
    ]
    source_id = f"operation:{operation}:{uuid.uuid4().hex}"
    records = list(borrowed)
    if missing:
        acquired, new_records = device_lock_manager.lock_devices(
            missing,
            user.resource_owner_id,
            user.username,
            source_id=source_id,
            source_type=f"local-{operation}",
            ttl_seconds=ttl_seconds,
            allow_existing_source=False,
        )
        if not acquired:
            conflicts = [
                {
                    "device_id": row.get("serial", ""),
                    "source_type": row.get("source_type", "operation"),
                    "username": row.get("username", ""),
                }
                for row in new_records
            ]
            # Keep the full conflicting claim records on the response so the
            # caller can surface who holds the device (API contract).
            return "", new_records, JSONResponse(
                content={
                    "success": False,
                    "error": "Device is reserved by an active operation",
                    "conflicts": conflicts,
                },
                status_code=409,
            )
        records.extend(new_records)
    if borrowed and operation in _RESERVATION_EXIT_REQUIRED:
        try:
            cluster = get_cluster_service()
        except RuntimeError:
            release_device_operation_claim(source_id, records)
            return "", [], ApiError.dependency_unavailable(
                "设备预约服务暂不可用，无法授权设备操作",
            ).to_response()
        try:
            cluster_port.protect_borrowed_claims(cluster, local_worker_id, borrowed)
        except ApiError as exc:
            release_device_operation_claim(source_id, records)
            return "", [], exc.to_response()
        except Exception:
            release_device_operation_claim(source_id, records)
            raise
    request.state.device_lease_tokens = [
        {
            "lease_id": row["id"],
            "device_id": row["device_key"],
            "generation": row["generation"],
            "owner_id": user.resource_owner_id,
        }
        for row in records
    ]
    request.state.device_claim_source_id = source_id if missing else ""
    request.state.retain_device_lock = False
    # All requested devices were satisfied by existing claims: no new
    # operation claim was created, so there is nothing to release by
    # source_id (borrowed claims belong to their reservation/job).
    if not missing:
        return "", records, None
    return source_id, records, None


def release_device_operation_claim(source_id: str, records: list[dict]) -> int:
    """Release leases this operation recorded. A newer generation stays held.

    Rows borrowed from another source are skipped. An empty record list does
    not release by source.
    """
    if not source_id:
        return 0
    recorded = []
    for record in records:
        if str(record.get("source_id") or "") != source_id:
            continue
        device_key = str(record.get("device_key") or "")
        lease_id = str(record.get("id") or "")
        generation = record.get("generation")
        if not device_key or not lease_id or generation is None:
            return 0
        recorded.append((device_key, lease_id, int(generation)))
    if recorded and device_lock_manager.registry.release_source_if_current(source_id, recorded):
        return len(recorded)
    return 0



def audit_device_operation(
    request,
    operation: str,
    records: list[dict],
    status_code: int,
    *,
    error: str = "",
) -> None:
    """Write an immutable, fenced device-mutation audit event."""
    from foundation.security.audit import security_audit_logger

    user = require_authenticated_user(request)
    security_audit_logger.log_event({
        "action_type": "device_mutation",
        "source": "web",
        "operation": operation,
        "method": getattr(request, "method", ""),
        "path": str(getattr(getattr(request, "url", None), "path", "")),
        "status_code": int(status_code),
        # 两个身份都要记（ADR 0010）：owner 是资源归属账号（与 fencing 一致），
        # actor 是实际执行的 principal（human 账号 / agent:<token> /
        # automation:<run>），只记其一就无法回答“谁在谁的设备上做了什么”。
        "owner_id": user.resource_owner_id,
        "actor_id": user.actor_id,
        "username": user.username,
        "leases": [
            {
                "lease_id": row.get("id", ""),
                "device_id": row.get("device_key", ""),
                "generation": row.get("generation", 0),
                "owner_id": row.get("owner_id", ""),
            }
            for row in records
        ],
        "error": error,
    })


def force_release_conflicting_claims(
    request,
    conflict_records: list[dict],
    *,
    reason: str = "",
) -> list[dict]:
    """Force-release conflicting local device claims after admin confirmation.

    Only call from admin-elevated endpoints after explicit ``force=True``.
    Writes an immutable security audit event recording the broken leases.
    """
    released_records: list[dict] = []
    released_summaries: list[dict] = []
    seen_keys: set[str] = set()
    for row in conflict_records or []:
        if not isinstance(row, dict):
            continue
        serial = str(row.get("serial") or row.get("device_id") or "").strip()
        device_key = str(row.get("device_key") or "").strip()
        if not device_key and serial:
            device_key = device_lock_manager._device(serial)["device_key"]
        if not device_key or device_key in seen_keys:
            continue
        seen_keys.add(device_key)
        expected_claim = (
            row
            if all(
                row.get(key) is not None
                for key in ("id", "generation", "owner_id", "source_id", "source_type")
            )
            else device_lock_manager.registry.active_claim(device_key)
        )
        if expected_claim is None:
            continue
        released = device_lock_manager.registry.force_release(
            device_key, expected_claim=expected_claim
        )
        if released is None:
            continue
        released_records.append(released)
        released_summaries.append({
            "device_id": serial or device_key,
            "source_type": str(released.get("source_type") or row.get("source_type") or "operation"),
            "username": str(released.get("username") or row.get("username") or ""),
        })
    if released_records:
        audit_device_operation(
            request,
            "usbip-force-disconnect-release",
            released_records,
            200,
            error=reason,
        )
    return released_summaries


__all__ = [
    "acquire_device_operation_claim",
    "audit_device_operation",
    "force_release_conflicting_claims",
    "release_device_operation_claim",
]
