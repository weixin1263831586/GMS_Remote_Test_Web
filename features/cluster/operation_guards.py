"""Shared Cluster operation guards for idempotency and fenced claim release.

The persistence layer and the executor use identical lease and operation
identity rules without depending on one another. The injected repository
provides only its durable claim registry; this module never dispatches work.
"""
from __future__ import annotations

from foundation.error_model import ApiError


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
        try:
            expected_generation = int(generation)
        except (TypeError, ValueError, OverflowError):
            return
        current = repository.claims.active_claim(device_id)
        if not current or current.get("id") != lease_id:
            return
        try:
            current_generation = int(current.get("generation"))
        except (TypeError, ValueError, OverflowError):
            return
        if current_generation != expected_generation:
            return
        # Missing source identity is not proof that this operation owns a
        # lease. Never fall back to the request's claimed source id.
        current_source = str(current.get("source_id") or "")
        if current_source != source:
            # Commands queued before release tokens were recorded can carry
            # reservation tokens alongside their own operation tokens.
            if "release_lease_tokens" not in payload and current_source.startswith("reservation:"):
                continue
            return
        matched.append((device_id, lease_id, expected_generation))
    if not matched:
        return
    if whole_source:
        repository.claims.release_source_if_current(source, matched, status=status)
        return
    device_id, lease_id, generation = matched[0]
    other_leases = {"other_leases": tuple(matched[1:])} if len(matched) > 1 else {}
    repository.claims.release_operation_if_current(device_id, lease_id, generation, source, status=status, **other_leases)
