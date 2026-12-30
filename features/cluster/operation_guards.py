"""Shared Cluster operation guards for idempotency and fenced claim release.

The persistence layer and the executor use identical lease and operation
identity rules without depending on one another. The injected repository
provides only its durable claim registry; this module never dispatches work.
"""
from __future__ import annotations

from typing import Any

from foundation.web.error_model import ApiError


class DeviceClaimConflictError(ValueError):
    """A device is already held by another claim.

    Raised by the Cluster claim acquisition right after its atomic attempt, so
    only the conflict snapshot it already has is reported: the holder's account
    id, worker alias rows and username never leave that transaction. ``str``
    stays the historical "already claimed" text for the generic ``ValueError``
    callers, while :meth:`to_api_error` gives the HTTP entry points a structured
    conflict without reading the database again.
    """

    def __init__(self, *, status: str = "active", source_type: str = "") -> None:
        self.status = str(status or "active")
        # Recorded so a caller can tell a job holder from an operation holder
        # without a second read; the remedy itself depends only on the state.
        self.source_type = str(source_type or "")
        super().__init__("device is already claimed")

    @property
    def reason(self) -> str:
        return (
            "device_claim_review_required"
            if self.status == "review_required"
            else "device_claim_active"
        )

    def to_api_error(self) -> ApiError:
        """Answer the conflict with the review or the active-claim remedy."""
        if self.reason == "device_claim_review_required":
            return ApiError.conflict(
                "设备已隔离待审核，请先确认旧任务和远端操作已退出",
                details={"reason": self.reason},
                next_actions=({"action": "在设备管理中核对后审核释放隔离锁"},),
            )
        return ApiError.conflict(
            "设备正被其它任务占用",
            details={"reason": self.reason},
            next_actions=({"action": "等待占用设备的活动任务结束，或取消对应任务后重试"},),
        )



def claim_conflict_message(record: dict[str, Any], *, owner: str = "") -> str:
    """Name the holder, the holder's operation kind and when the claim lapses.

    The bare ``device is already claimed by <owner>`` text left callers unable
    to tell a stale 20-minute leftover from a live job. The holder's account id
    never appears here: only the display name the listing already exposes, the
    claim kind and its expiry.
    """
    record = record if isinstance(record, dict) else {}
    holder = str(owner or record.get("username") or record.get("owner_id") or "")
    message = f"device is already claimed by {holder}"
    if str(record.get("status") or "") == "review_required":
        return (
            f"{message} (isolated after an unconfirmed exit; "
            "an administrator must review and release it in device management)"
        )
    details = []
    source_type = str(record.get("source_type") or "").strip()
    if source_type:
        details.append(f"source={source_type}")
    expires_at = str(record.get("expires_at") or "").strip()
    if expires_at:
        details.append(f"expires_at={expires_at}")
    if details:
        message = (
            f"{message} ({', '.join(details)}; wait for that claim to lapse or "
            "release it in device management)"
        )
    return message


def require_same_request(command: dict, owner_id: str, digest: str) -> None:
    payload = command.get("payload") or {}
    if payload.get("owner_id") != owner_id:
        raise ApiError.not_found("device action operation not found")
    if payload.get("request_sha256") != digest:
        raise ApiError.conflict("operation key is already bound to a different request")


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
        try:
            generation = int(generation)
        except (TypeError, ValueError, OverflowError):
            # Malformed or stale claim receipts must never broaden a release.
            return False
        leases.append((device_key, lease_id, generation))
    if not leases:
        return False
    return bool(repository.claims.release_source_if_current(source_id, leases, status=status))


def _current_operation_leases(
    repository, source: str, tokens, *, tolerate_borrowed: bool = False,
    strict_tokens: bool = False,
) -> list[tuple[str, str, int]] | None:
    """Validate recorded lease tokens against the current claims.

    Returns the ``(device_key, lease_id, generation)`` triples that are still
    this source's leases, or ``None`` when any recorded row moved on and no
    release may happen. ``tolerate_borrowed`` keeps the pre-existing contract
    for commands queued before release fences were recorded: a borrowed
    reservation row alongside the operation's own tokens is skipped, while a
    missing source identity never is. ``strict_tokens`` additionally refuses
    the whole set when it carries a non-object entry, so an explicit release
    list never degrades into releasing a subset.
    """
    matched: list[tuple[str, str, int]] = []
    for token in tokens or []:
        if not isinstance(token, dict):
            if strict_tokens:
                return None
            continue
        lease_id = str(token.get("lease_id") or "")
        device_id = str(token.get("device_id") or "")
        generation = token.get("generation")
        if not lease_id or not device_id or generation is None:
            return None
        try:
            expected_generation = int(generation)
        except (TypeError, ValueError, OverflowError):
            return None
        current = repository.claims.active_claim(device_id)
        if not current or current.get("id") != lease_id:
            return None
        try:
            current_generation = int(current.get("generation"))
        except (TypeError, ValueError, OverflowError):
            return None
        if current_generation != expected_generation:
            return None
        # Missing source identity is not proof that this operation owns a
        # lease. Never fall back to the request's claimed source id.
        current_source = str(current.get("source_id") or "")
        if current_source != source:
            if tolerate_borrowed and current_source.startswith("reservation:"):
                continue
            return None
        matched.append((device_id, lease_id, expected_generation))
    return matched


def release_current_operation_claim(
    repository,
    payload: dict,
    *,
    status: str = "released",
    whole_source: bool = False,
    exclude_devices: set[str] | None = None,
) -> None:
    """Release this operation only while its recorded leases are still current.

    A later operation that reused the source id keeps its claim. A payload
    that never recorded lease tokens does not release by source.

    ``release_claim_fences`` is the explicit set of leases this command
    acquired, possibly on several Workers (an ADB Proxy target also locks its
    source device). Only those recorded rows are released, atomically and
    nothing else; a malformed entry refuses the whole release.

    When ``exclude_devices`` is provided on a multi-device batch, only leases
    not belonging to ``exclude_devices`` are released; leases belonging to
    ``exclude_devices`` are isolated for review instead of holding healthy
    sibling devices hostage.

    ``release_lease_tokens`` predates that field and only ever held the
    single-worker primary tokens, so a command carrying it keeps the older
    rules: the write is scoped to the primary's Worker, ``whole_source``
    releases the matched rows of a job source, and an unrecorded borrowed
    reservation row is skipped.
    """
    source = str(payload.get("claim_source_id") or "")
    if not source:
        return
    excluded_serials = {str(dev).split(":", 1)[-1] for dev in (exclude_devices or ()) if dev}
    if excluded_serials:
        tokens = (
            payload.get("release_claim_fences")
            if "release_claim_fences" in payload
            else payload.get("release_lease_tokens", payload.get("lease_tokens"))
        )
        recorded = _current_operation_leases(
            repository,
            source,
            tokens,
            strict_tokens="release_claim_fences" in payload,
            tolerate_borrowed="release_claim_fences" not in payload and "release_lease_tokens" not in payload,
        )
        if not recorded:
            return
        excluded_keys: set[str] = set()
        for dev_key, _lease_id, _gen in recorded:
            if dev_key.split(":", 1)[-1] in excluded_serials:
                excluded_keys.add(dev_key)
                if ":" in dev_key and hasattr(repository, "alias_claim_targets"):
                    worker_id = dev_key.split(":", 1)[0]
                    try:
                        for alias in repository.alias_claim_targets(worker_id, dev_key):
                            alias_key = str((alias or {}).get("device_key") or "")
                            if alias_key:
                                excluded_keys.add(alias_key)
                    except Exception:
                        pass
        to_isolate = [row for row in recorded if row[0] in excluded_keys]
        to_release = [row for row in recorded if row[0] not in excluded_keys]
        if to_isolate and hasattr(repository.claims, "isolate_recorded_group"):
            repository.claims.isolate_recorded_group(
                to_isolate,
                reason="Partial batch failure; device recovery not confirmed",
            )
        for dev_key, lease_id, generation in to_release:
            repository.claims.release_lease_if_current(
                dev_key, lease_id, generation, source, status=status,
            )
        return
    if "release_claim_fences" in payload:
        recorded = _current_operation_leases(
            repository, source, payload.get("release_claim_fences"), strict_tokens=True,
        )
        if not recorded:
            return
        repository.claims.release_source_if_current(source, recorded, status=status)
        return
    tokens = payload.get("release_lease_tokens", payload.get("lease_tokens"))
    matched = _current_operation_leases(
        repository, source, tokens,
        tolerate_borrowed="release_lease_tokens" not in payload,
    )
    if not matched:
        return
    if whole_source:
        repository.claims.release_source_if_current(source, matched, status=status)
        return
    device_id, lease_id, generation = matched[0]
    other_leases = {"other_leases": tuple(matched[1:])} if len(matched) > 1 else {}
    repository.claims.release_operation_if_current(device_id, lease_id, generation, source, status=status, **other_leases)
