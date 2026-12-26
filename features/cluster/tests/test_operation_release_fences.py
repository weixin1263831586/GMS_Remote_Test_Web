"""A clean exit must release every lease the command itself acquired.

An ADB Proxy target also locks its source Worker's device, so the release set
spans workers while the Worker fencing set stays the requested target.
"""
from __future__ import annotations

from unittest import mock

import pytest

from features.cluster.device_operations import execution
from features.cluster.device_operations.execution import (
    device_action_claim_payload,
    operation_claim_payload,
    release_current_operation_claim,
)
from features.cluster.repository import ClusterRepository
from foundation.web.error_model import ApiError
from worker.config import WorkerConfig
from worker.runtime import WorkerRuntime


WORKER = "worker"
KEY = f"{WORKER}:ABC"
PORT = f"{WORKER}:@usb:1-6"


def _proxy_repository(tmp_path) -> ClusterRepository:
    repository = ClusterRepository(
        tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3"
    )
    for worker in ("proxy", "source"):
        repository.register_worker({"worker_id": worker, "name": worker, "hostname": worker,
                                    "address": "127.0.0.1", "agent_version": "1", "max_jobs": 2})
    repository.heartbeat("source", {"devices": [{"serial": "PHYSICAL", "state": "available"}],
                                   "running_jobs": [], "suites": []})
    repository.heartbeat("proxy", {"devices": [{
        "serial": "PROXY", "state": "available", "transport": "adb_proxy",
        "properties": {"adb_proxy_source_worker_id": "source", "adb_proxy_source_serial": "PHYSICAL"},
    }], "running_jobs": [], "suites": []})
    return repository


def _single_device_repository(tmp_path) -> ClusterRepository:
    repository = ClusterRepository(
        tmp_path / "cluster.sqlite3", claim_db_path=tmp_path / "claims.sqlite3"
    )
    repository.register_worker({"worker_id": WORKER, "name": WORKER, "hostname": WORKER,
                                "address": "127.0.0.1", "agent_version": "1", "max_jobs": 1})
    repository.heartbeat(WORKER, {"devices": [
        {"serial": "ABC", "state": "available", "properties": {"usb": "1-6"}},
    ], "running_jobs": [], "suites": []})
    return repository


def test_cross_worker_alias_is_released_on_clean_exit(tmp_path):
    repository = _proxy_repository(tmp_path)
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")
    payload["devices"] = ["proxy:PROXY"]

    # Worker fencing stays on the requested target only.
    assert [token["device_id"] for token in payload["lease_tokens"]] == ["proxy:PROXY"]
    assert {token["device_id"] for token in payload["release_claim_fences"]} == {
        "proxy:PROXY", "source:PHYSICAL",
    }
    runtime = WorkerRuntime(WorkerConfig(worker_id="proxy", controller_url="http://127.0.0.1",
                                         token="synthetic", data_root=tmp_path / "worker"))
    runtime.validate_fencing({"command_type": "device_action", "payload": payload})
    assert repository.claims.active_claim("source:PHYSICAL") is not None

    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim("proxy:PROXY") is None
    assert repository.claims.active_claim("source:PHYSICAL") is None


def test_recorded_release_leaves_an_unrecorded_row_of_the_same_source(tmp_path):
    repository = _proxy_repository(tmp_path)
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")
    # A row of the same source that this command never recorded (for example an
    # alias resolved after the fences were taken) keeps its lock.
    repository.acquire_device_operation_claim(
        "source", ["source:EXTRA"], owner_id="owner",
        source_type="cluster-device-action", source_id=payload["claim_source_id"],
    )
    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim("proxy:PROXY") is None
    assert repository.claims.active_claim("source:PHYSICAL") is None
    assert repository.claims.active_claim("source:EXTRA") is not None


def test_stale_release_keeps_a_reused_operation_source(tmp_path):
    repository = _proxy_repository(tmp_path)
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")
    release_current_operation_claim(repository, payload)
    successor = repository.acquire_device_operation_claim(
        "proxy", ["proxy:PROXY"], owner_id="bob",
        source_type="cluster-device-action", source_id=payload["claim_source_id"],
    )[0]
    # Replaying the same terminal release must not revoke the new operation.
    release_current_operation_claim(repository, payload)
    active = repository.claims.active_claim("proxy:PROXY")
    assert active is not None
    assert active["id"] == successor["id"]


def test_unconfirmed_exit_keeps_the_recorded_leases(tmp_path):
    repository = _proxy_repository(tmp_path)
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")

    def unconfirmed(*_args, **_kwargs):
        raise OSError("worker exit could not be confirmed")

    with (
        mock.patch.object(execution, "finalize_device_execution", return_value=(
            None, "failed", {"retain_lock": True, "remote_fields": {}, "cleanup_errors": []},
        )),
        pytest.raises(ApiError),
    ):
        execution.execute_local_device_action(
            repository, "op", "reboot", ["proxy:PROXY"], payload, unconfirmed,
        )
    assert repository.claims.active_claim("proxy:PROXY") is not None
    assert repository.claims.active_claim("source:PHYSICAL") is not None


def test_malformed_release_fence_refuses_the_whole_release(tmp_path):
    repository = _proxy_repository(tmp_path)
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")
    # A malformed entry must not degrade into releasing only the valid subset.
    payload["release_claim_fences"] = [*payload["release_claim_fences"], "not-a-token"]
    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim("proxy:PROXY") is not None
    assert repository.claims.active_claim("source:PHYSICAL") is not None
    payload["release_claim_fences"] = [{"device_id": "proxy:PROXY"}]
    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim("proxy:PROXY") is not None
    assert repository.claims.active_claim("source:PHYSICAL") is not None


def test_borrowed_reservation_is_not_released_by_the_operation(tmp_path):
    repository = _proxy_repository(tmp_path)
    repository.reserve_devices("proxy", ["proxy:PROXY"], owner_id="owner", source_id="run")
    payload = device_action_claim_payload(repository, "proxy", ["proxy:PROXY"], "op", "owner")
    assert payload["release_claim_on_terminal"] is False
    assert "release_claim_fences" not in payload
    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim("proxy:PROXY")["source_id"].startswith("reservation:")
    assert repository.claims.active_claim("source:PHYSICAL") is not None


def test_legacy_release_tokens_keep_the_worker_scoped_release(tmp_path):
    """Commands queued before release fences existed keep their older rules."""
    repository = _single_device_repository(tmp_path)
    records = repository.acquire_device_operation_claim(
        WORKER, [KEY], owner_id="owner",
        source_type="cluster-device-action", source_id="operation:legacy",
    )
    # The legacy payload shape recorded only the requested target, so the
    # primary-scoped release also covers this Worker's USB port alias row.
    legacy = {
        "claim_source_id": "operation:legacy",
        "lease_tokens": repository.claim_fencing_tokens(records, "legacy", device_ids={KEY}),
        "release_lease_tokens": repository.claim_fencing_tokens(records, "legacy", device_ids={KEY}),
    }
    assert "release_claim_fences" not in legacy
    release_current_operation_claim(repository, legacy)
    assert repository.claims.active_claim(KEY) is None
    assert repository.claims.active_claim(PORT) is None


@pytest.mark.parametrize("reservation", [False, True])
def test_firmware_claim_records_port_fences_only_when_it_acquired_them(tmp_path, reservation):
    repository = _single_device_repository(tmp_path)
    reservation_id = ""
    if reservation:
        reservation_id = repository.reserve_devices(
            WORKER, [KEY], owner_id="owner", source_id="run",
        )["id"]
    payload = operation_claim_payload(
        repository, WORKER, KEY, "burn", "owner", reservation_id=reservation_id,
    )
    if reservation:
        assert payload["release_claim_on_terminal"] is False
        assert "release_claim_fences" not in payload
        return
    assert {token["device_id"] for token in payload["lease_tokens"]} == {KEY}
    assert {token["device_id"] for token in payload["release_claim_fences"]} == {KEY, PORT}
    release_current_operation_claim(repository, payload)
    assert repository.claims.active_claim(KEY) is None
    assert repository.claims.active_claim(PORT) is None
