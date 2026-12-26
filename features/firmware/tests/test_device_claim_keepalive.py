"""A burn's device claim must outlive the lock TTL it was granted for.

``DeviceLockManager`` grants a claim for ``LOCK_TTL_SECONDS`` and renews
nothing by itself. A firmware copy/flash can exceed that window, and an
expired claim admits a second owner for the same physical device (an ATS
reservation or another burn). These tests pin the renewal contract that the
firmware workflow now runs for the whole burn.
"""

import asyncio

import pytest

from features.devices import device_lock_manager
from features.firmware.api_helpers import DeviceClaimKeepalive as _DeviceClaimKeepalive
from foundation.devices.claims import DeviceClaimRegistry
from foundation.web.error_model import ApiError


def _lock(owner: str, serial: str, *, source: str) -> tuple[bool, list[dict]]:
    return device_lock_manager.lock_devices(
        [serial], owner, owner, source_id=source,
        source_type="firmware", allow_existing_source=False,
    )


def test_claim_keepalive_extends_a_claim_past_its_ttl():
    from datetime import timedelta

    from foundation.observability.timestamps import utc_iso, utc_now

    locked, _ = _lock("owner-a", "RK3572", source="firmware:owner-a")
    assert locked

    # Rewind the claim to a fraction of its TTL, as a long burn would find it.
    registry = device_lock_manager.registry
    near_expiry = utc_iso(utc_now() + timedelta(seconds=30))
    with registry._lock:
        conn = registry._connect()
        try:
            conn.execute(
                "UPDATE device_claims SET expires_at=?"
                " WHERE source_id='firmware:owner-a'",
                (near_expiry,),
            )
            conn.commit()
        finally:
            registry._close(conn)

    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    assert keepalive.renew() is True

    claims = registry.list_by_source("firmware:owner-a")
    assert [row["device_key"] for row in claims] == ["ats-worker-controller:RK3572"]
    # The renewal granted a full TTL again, not the near-expiry stamp.
    assert claims[0]["expires_at"] > near_expiry
    # And another owner is still refused.
    still_blocked, _ = _lock("owner-b", "RK3572", source="firmware:owner-b")
    assert still_blocked is False


def test_claim_keepalive_reports_a_claim_it_no_longer_holds():
    """A release elsewhere is not silently ignored by the renewal loop."""
    assert _lock("owner-a", "RK3572", source="firmware:owner-a")[0]
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    assert keepalive.lost is False

    from foundation.devices.locks import device_lock_manager as manager

    released, _ = manager.unlock_device(
        "RK3572", "owner-a", source_id="firmware:owner-a",
    )
    assert released
    # renewal cannot resurrect the released claim
    assert keepalive.renew() is False


@pytest.mark.asyncio
async def test_claim_keepalive_marks_loss_and_stops(monkeypatch):
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a", interval=30,
    )
    monkeypatch.setattr(keepalive, "renew", lambda: False)
    keepalive.interval = 0.01
    keepalive.start()
    await asyncio.sleep(0.1)
    assert keepalive.lost is True
    await keepalive.stop()
    assert keepalive._task is None


@pytest.mark.asyncio
async def test_claim_keepalive_is_inert_without_devices():
    keepalive = _DeviceClaimKeepalive(
        "owner-a", [], source_id="firmware:owner-a",
    )
    keepalive.start()
    assert keepalive._task is None
    await keepalive.stop()


def test_ats_reservation_and_burn_claim_exclude_each_other():
    """Both orchestrations share one claim registry, in either order."""
    assert _lock("owner-a", "RK3572", source="firmware:owner-a")[0]
    registry = DeviceClaimRegistry(device_lock_manager.db_path)
    acquired, records = registry.acquire(
        [{"device_key": "ats-worker-controller:RK3572",
          "worker_id": "ats-worker-controller", "serial": "RK3572"}],
        owner_id="owner-b", username="owner-b",
        source_type="cluster-reservation", source_id="reservation:r1",
        ttl_seconds=600,
    )
    assert acquired is False
    assert records[0]["source_type"] == "firmware"


def test_lost_claim_refuses_the_next_physical_step():
    """Losing the claim aborts the burn instead of only logging it."""
    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    keepalive.authorize()  # held: no raise
    keepalive.lost = True
    with pytest.raises(ApiError) as rejected:
        keepalive.authorize()
    assert rejected.value.status_code == 409
    assert "烧写已中止" in str(rejected.value)


def test_composed_step_guard_checks_lease_and_claim():
    """The dispatch guard refuses when either witness is gone."""
    from features.firmware.firmware_api import _authorize_step

    calls: list[str] = []

    class _Burn:
        def check_execution(self) -> None:
            calls.append("lease")

    keepalive = _DeviceClaimKeepalive(
        "owner-a", ["RK3572"], source_id="firmware:owner-a",
    )
    guard = _authorize_step(_Burn(), keepalive)
    guard()
    assert calls == ["lease"]

    keepalive.lost = True
    with pytest.raises(ApiError):
        guard()
