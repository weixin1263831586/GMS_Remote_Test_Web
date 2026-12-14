"""Lease fencing, request binding and execution receipts for device operations."""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess

from foundation.error_model import ApiError
from foundation.remote_execution import (
    begin_remote_execution,
    finalize_device_execution,
)


logger = logging.getLogger(__name__)


def _protect_borrowed_claims(repository, worker_id: str, records: list[dict]) -> None:
    """Arm expiry isolation for the exact reservation leases and their physical aliases."""
    claims = {}
    for record in records:
        device_key = record["device_key"]
        claims[device_key] = record
        for target in repository.alias_claim_targets(worker_id, device_key):
            key = target["device_key"]
            if key == device_key:
                continue
            alias = repository.claims.active_claim(key)
            if not alias or (alias["source_id"], alias["owner_id"]) != (record["source_id"], record["owner_id"]):
                raise ApiError.conflict("设备预约已失去同一物理设备的别名租约")
            claims[key] = alias
    if claims and not repository.claims.require_exit_confirmation(list(claims.values())):
        raise ApiError.conflict("设备预约租约已变化，无法授权修改操作")


def device_action_claim_payload(
    repository, worker_id: str, device_ids: list[str], operation_id: str,
    owner_id: str, *, username: str = "",
) -> dict:
    """Fence every target while preserving the lifetime of borrowed claims.

    Only reservation claims may be borrowed (the holder's flash→test
    workflow umbrella). cluster-job claims are NOT borrowable: mutating a
    device under the owner's own running job must 409 instead of silently
    borrowing the job's claim (workflow-level reentrancy; see ADR 0011 on
    claim-consistency semantics).
    """
    source_id = f"operation:{operation_id}"
    owned = {
        str(claim.get("device_key") or ""): claim
        for claim in repository.claims.list_active(owner_id=owner_id)
        if claim.get("source_type") == "cluster-reservation"
        or str(claim.get("source_id") or "").startswith("reservation:")
    }
    borrowed = [owned[key] for key in device_ids if key in owned]
    records = list(borrowed)
    missing = [key for key in device_ids if key not in owned]
    if missing:
        try:
            records.extend(repository.acquire_device_operation_claim(
                worker_id, missing, owner_id=owner_id,
                source_type="cluster-device-action", source_id=source_id,
                ttl_seconds=3600, username=username,
            ))
        except ValueError as exc:
            raise ApiError.conflict(
                str(exc),
                next_actions=({"action": "Wait for the active device claim to finish or review-release it"},),
            ) from exc
    tokens = repository.claim_fencing_tokens(records, operation_id, device_ids=set(device_ids))
    payload = {
        "owner_id": owner_id,
        "claim_source_id": source_id,
        "release_claim_on_terminal": bool(missing),
        "lease_tokens": tokens,
        "release_lease_tokens": [token for token in tokens if token["device_id"] in missing],
    }
    try:
        _protect_borrowed_claims(repository, worker_id, borrowed)
    except Exception:
        if missing:
            release_current_operation_claim(repository, payload, status="failed")
        raise
    return payload


def operation_claim_payload(
    repository,
    worker_id: str,
    device_id: str,
    operation_id: str,
    owner_id: str,
    *,
    reservation_id: str = "",
    username: str = "",
) -> dict:
    if reservation_id:
        reservation = repository.get_reservation(reservation_id)
        if not reservation or reservation.get("status") != "active":
            raise ApiError.conflict("device reservation is missing or expired")
        if reservation.get("owner_id") != owner_id:
            raise ApiError.not_found("device reservation not found")
        claim = repository.claims.active_claim(device_id)
        expected_source = f"reservation:{reservation_id}"
        if not claim or claim.get("source_id") != expected_source:
            raise ApiError.conflict("device reservation claim is missing or expired")
        records = [claim]
        _protect_borrowed_claims(repository, worker_id, records)
        claim_source = expected_source
        release_on_terminal = False
    else:
        claim_source = f"operation:{operation_id}"
        try:
            records = repository.acquire_device_operation_claim(
                worker_id,
                [device_id],
                owner_id=owner_id,
                source_type="cluster-firmware",
                source_id=claim_source,
                ttl_seconds=6 * 60 * 60,
                username=username,
            )
        except ValueError as exc:
            raise ApiError.conflict(
                str(exc),
                next_actions=({"action": "Wait for the active device claim to finish or review-release it"},),
            ) from exc
        release_on_terminal = True
    return {
        "owner_id": owner_id,
        "claim_source_id": claim_source,
        "release_claim_on_terminal": release_on_terminal,
        "lease_tokens": repository.claim_fencing_tokens(
            records, operation_id, device_ids={device_id}
        ),
    }


def request_digest(worker_id: str, devices: list[str], payload: dict, owner_id: str) -> str:
    canonical = json.dumps({"worker_id": worker_id, "devices": devices,
                            "payload": payload, "owner_id": owner_id},
                           sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if payload.get("verify_wifi"):
        import hmac

        from foundation.secrets import derive_application_key

        return hmac.new(derive_application_key("wifi-operation-digest-v1"), canonical.encode(), hashlib.sha256).hexdigest()
    return hashlib.sha256(canonical.encode()).hexdigest()


def require_same_request(command: dict, owner_id: str, digest: str) -> None:
    payload = command.get("payload") or {}
    if payload.get("owner_id") != owner_id:
        raise ApiError.not_found("device action operation not found")
    if payload.get("request_sha256") != digest:
        raise ApiError.conflict("operation key is already bound to a different request")


def fenced_local_payload(repository, payload: dict) -> dict:
    """Revalidate the exact device claims before each fenced local action."""
    tokens = tuple(dict(token) for token in payload.get("lease_tokens") or [])

    def validate_claims():
        if not tokens:
            raise RuntimeError("device action requires an active device claim")
        for token in tokens:
            current = repository.claims.active_claim(token["device_id"])
            if (not current or current["id"] != token["lease_id"]
                    or current["generation"] != token["generation"]):
                raise RuntimeError("device claim changed during the operation; reconcile required")

    validate_claims()
    return {**payload, "_validate_fencing": validate_claims}


def _local_aoa_progress_reporter(repository, command: dict):
    """本机 durable_local ``aoa_sequence`` 的逐条进度上报。

    远端 Worker 经 HTTP ``POST /workers/{id}/commands/{id}/events`` 上报
    （worker/app.py 的 CommandEventUploader）；本机执行与 repository
    同进程，直接 append（同 UNIQUE(command_id,sequence) 幂等去重），事件
    字段与远端路径完全一致，保证浏览器对两种执行路径的高亮行为相同。
    进度上报失败绝不打断回放：命令终态仍由 ack 收敛兜底。
    """
    worker_id = command["worker_id"]
    command_id = command["id"]

    sequence = 0

    def report_event(event: dict) -> None:
        nonlocal sequence
        sequence += 1
        index, total = event.get("index", 0), event.get("total", 0)
        text = str(event.get("command") or "")
        try:
            repository.append_command_events(worker_id, command_id, [{
                "sequence": sequence, "event_type": "progress", "source": "aoa", "level": "info",
                "message": f"{index}/{total} {event.get('phase', '')} {text}"[:500],
                "payload": {**event, "command": text[:1000]},
            }])
        except Exception:
            logger.warning("local AOA progress write failed for %s", command_id, exc_info=True)

    def report(index: int, total: int, text: str) -> None:
        report_event({"phase": "completed", "index": index, "total": total, "command": text})

    return report, report_event


def release_source_for_owner(repository, source_id: str, owner_id: str, *, status: str) -> bool:
    """Release this source only while the recorded owner's leases are still current.

    A later claim that reused the source under another owner stays. An empty
    snapshot does not fall back to releasing every active row of the source.
    """
    if not source_id or not owner_id:
        return False
    leases = []
    for item in repository.claims.list_by_source(source_id):
        if str(item.get("owner_id") or "") != owner_id:
            continue
        device_key = str(item.get("device_key") or "")
        lease_id = str(item.get("id") or "")
        generation = item.get("generation")
        if not device_key or not lease_id or generation is None:
            continue
        leases.append((device_key, lease_id, int(generation)))
    if not leases:
        return False
    return bool(repository.claims.release_source_if_current(source_id, leases, status=status))


def release_current_operation_claim(
    repository, payload: dict, *, status: str = "released", whole_source: bool = False,
) -> None:
    """Release this operation only while every fenced lease is still current.

    A later operation that reused the source id keeps its claim. A payload
    that never recorded lease tokens does not release by source. A job
    source spans workers, so ``whole_source`` releases every matching row.
    A single-worker operation still releases only that worker's aliases.
    """
    source = str(payload.get("claim_source_id") or "")
    if not source:
        return
    release_tokens = payload.get("release_lease_tokens", payload.get("lease_tokens"))
    tokens = [token for token in (release_tokens or []) if isinstance(token, dict)]
    if not tokens:
        return
    matched: list[tuple[str, str, int]] = []
    for token in tokens:
        lease_id = str(token.get("lease_id") or "")
        device_id = str(token.get("device_id") or "")
        generation = token.get("generation")
        if not lease_id or not device_id or generation is None:
            return
        current = repository.claims.active_claim(device_id)
        if (
            not current
            or current.get("id") != lease_id
            or int(current.get("generation") or 0) != int(generation)
        ):
            return
        current_source = str(current.get("source_id") or source)
        if current_source != source:
            # Commands queued before release tokens were recorded can carry
            # reservation tokens alongside their own operation tokens.
            if "release_lease_tokens" not in payload and current_source.startswith("reservation:"):
                continue
            return
        matched.append((device_id, lease_id, int(generation)))
    if not matched:
        return
    if whole_source:
        repository.claims.release_source_if_current(source, matched, status=status)
        return
    device_id, lease_id, generation = matched[0]
    other_leases = {"other_leases": tuple(matched[1:])} if len(matched) > 1 else {}
    repository.claims.release_operation_if_current(device_id, lease_id, generation, source, status=status, **other_leases)


def execute_local_device_action(repository, operation_id: str, action: str,
                                devices: list[str], payload: dict, execute) -> dict:
    """Run an inline mutation with its journal and release tied to the executor thread."""
    retain_lock = False
    try:
        payload = fenced_local_payload(repository, payload)
        token = payload["lease_tokens"][0]
        execution = begin_remote_execution(
            f"device_action:{action}",
            claim_id=token["lease_id"],
            claim_generation=token["generation"],
            task_id=operation_id,
            source_id=payload["claim_source_id"],
        )
        # Once execution starts, a journal failure must leave the lease in place.
        retain_lock = True
        try:
            result = execute(action, devices, {**payload, "remote_execution_id": execution.execution_id})
        except Exception as exc:
            _, _, outcome = finalize_device_execution(execution, exc=exc)
            retain_lock = outcome["retain_lock"]
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                raise ApiError.dependency_timeout(
                    "Worker device action timed out", details={
                        **outcome["remote_fields"], "reconcile_required": True,
                    },
                ) from exc
            if retain_lock:
                raise ApiError.upstream_failure(
                    "Worker device action exit could not be confirmed", service="worker", details={
                        **outcome["remote_fields"], "reconcile_required": True,
                    },
                ) from exc
            raise
        _, _, outcome = finalize_device_execution(execution, result=result)
        retain_lock = outcome["retain_lock"]
        return {
            **result,
            **({"retain_device_lock": True, "reconcile_required": True} if retain_lock else {}),
            **outcome["remote_fields"],
        }
    finally:
        if payload.get("release_claim_on_terminal") and not retain_lock:
            release_current_operation_claim(repository, payload)


def execute_local_operation(repository, command: dict, execute) -> None:
    """The running receipt is committed before the first physical input.

    A lost response only follows this receipt. An interrupted process must
    never restart a running HID sequence from the first command.
    """
    payload = command["payload"]
    execution = None
    retain_lock = False
    try:
        payload = fenced_local_payload(repository, payload)
        tokens = payload.get("lease_tokens") or []
        primary_token = tokens[0] if isinstance(tokens[0], dict) else {}
        # A device command carries exactly one generation: the device claim that
        # fenced the hardware. Reusing it as the task generation would claim an
        # execution authority this command never obtained, so the task identity
        # is recorded without one.
        execution = begin_remote_execution(
            "aoa_local" if payload.get("action") == "aoa_sequence" else "device_action_local",
            execution_id=str(payload.get("remote_execution_id") or ""),
            claim_id=str(primary_token.get("lease_id") or ""),
            claim_generation=primary_token.get("generation"),
            task_id=str(command.get("id") or ""),
            source_id=str(payload.get("claim_source_id") or ""),
        )
        if payload.get("aoa_debug_session_id"):
            from .aoa_playback import debug_command_source

            payload = {**payload, "_aoa_debug_source": debug_command_source(repository, command["id"])}
        report, report_event = (_local_aoa_progress_reporter(repository, command)
                                if payload.get("action") == "aoa_sequence" else (None, None))
        if payload.get("playback_control_id"):
            def control_source():
                current = repository.get_command(command["id"])
                if not current:
                    raise RuntimeError("AOA operation disappeared; stop playback")
                state = current.get("payload") or {}
                return {"action": state.get("aoa_control_action"),
                        "revision": state.get("aoa_control_revision", 0)}

            payload = {**payload, "_aoa_control_source": control_source}
        retain_lock = True
        result = execute(payload["action"], payload["devices"], payload,
                         progress_callback=report, progress_event_callback=report_event)
        current = repository.get_command(command["id"])
        current_payload = (
            current.get("payload")
            if isinstance(current, dict) and isinstance(current.get("payload"), dict)
            else {}
        )
        stop_requested = bool(
            current_payload.get("aoa_control_action") == "cancel"
            or current_payload.get("stop_requested")
            or payload.get("stop_requested")
        )
        execution, status, outcome = finalize_device_execution(
            execution,
            result=result,
            stop_requested=stop_requested,
        )
        retain_lock = outcome["retain_lock"]
        if isinstance(result, dict):
            result = {
                **result,
                **({"retain_device_lock": True, "reconcile_required": True} if retain_lock else {}),
                **outcome["remote_fields"],
            }
        ack_payload = {"status": status, "result": result}
        if status == "failed" and isinstance(result, dict) and result.get("error"):
            ack_payload["error"] = str(result["error"])
        repository.ack_command(command["worker_id"], command["id"], ack_payload)
    except Exception as exc:
        current = repository.get_command(command["id"])
        current_payload = (
            current.get("payload")
            if isinstance(current, dict) and isinstance(current.get("payload"), dict)
            else {}
        )
        stop_requested = bool(
            current_payload.get("aoa_control_action") == "cancel"
            or current_payload.get("stop_requested")
            or payload.get("stop_requested")
        )
        execution, status, outcome = finalize_device_execution(
            execution,
            exc=exc,
            stop_requested=stop_requested,
        )
        cleanup_errors = outcome["cleanup_errors"]
        cancelled = outcome["cancelled"]
        retain_lock = outcome["retain_lock"]
        remote_fields = outcome["remote_fields"]
        repository.ack_command(command["worker_id"], command["id"], {
            "status": status, "error": str(exc),
            "result": {**getattr(exc, "aoa_result", {}),
                       "success": False,
                       "reconcile_required": bool(cleanup_errors) or not cancelled or retain_lock,
                       "retain_device_lock": retain_lock,
                       "cleanup_errors": cleanup_errors,
                       **remote_fields},
        })
    finally:
        if payload.get("release_claim_on_terminal") and not retain_lock:
            release_current_operation_claim(repository, payload)
