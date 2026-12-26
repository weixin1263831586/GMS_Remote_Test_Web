"""Remote execution ids stay unconfirmed until an exit status is observed."""

import pytest

from foundation.net.remote_execution import (
    RemoteExecution,
    _stored_remote_execution,
    begin_remote_execution,
    bind_remote_claim_verifier,
    bind_remote_execution_journal,
    observe_remote_execution,
    public_remote_execution,
    reconcile_persisted_remote_executions,
    reconcile_remote_execution,
    remote_confirmation,
    request_remote_stop,
)
from foundation.proc.command_result import CommandResult
from foundation.web.error_model import ApiError


CLAIM = {"claim_id": "lease-1", "claim_generation": 3}


@pytest.fixture(autouse=True)
def journal(tmp_path):
    """A device-affecting execution is only startable with a durable journal."""
    bind_remote_execution_journal(tmp_path / "tasks" / "remote_executions.sqlite3")
    bind_remote_claim_verifier(lambda claim_id, generation: (claim_id, generation) == ("lease-1", 3))
    try:
        yield
    finally:
        bind_remote_claim_verifier(None)
        bind_remote_execution_journal(None)


def test_timeout_does_not_confirm_stop_or_completion():
    execution = request_remote_stop(begin_remote_execution("firmware_burn", **CLAIM))
    observed = observe_remote_execution(
        execution, CommandResult(code=-1, timed_out=True, remote_exit_confirmed=False),
    )
    assert observed.execution_id == execution.execution_id
    assert observed.stop_requested is True
    assert remote_confirmation(observed) == "unconfirmed"
    restarted = reconcile_remote_execution(observed, restarted=True)
    assert remote_confirmation(restarted) == "unconfirmed"
    assert public_remote_execution(restarted)["execution_id"] == execution.execution_id


def test_observed_exit_after_stop_is_stop_confirmed():
    execution = observe_remote_execution(
        request_remote_stop(begin_remote_execution("gsi_reboot", **CLAIM)),
        CommandResult(code=0, remote_exit_confirmed=True),
    )
    assert remote_confirmation(execution) == "stop_confirmed"
    assert reconcile_remote_execution(execution, restarted=True) is execution


def test_observed_exit_without_stop_reports_completion_or_failure():
    completed = observe_remote_execution(
        begin_remote_execution("firmware_burn", **CLAIM),
        CommandResult(code=0),
    )
    failed = observe_remote_execution(
        begin_remote_execution("firmware_burn", **CLAIM),
        CommandResult(code=2),
    )
    assert remote_confirmation(completed) == "completed"
    assert remote_confirmation(failed) == "failed"


def test_late_stop_and_disconnect_do_not_change_confirmed_exit():
    execution = observe_remote_execution(
        begin_remote_execution("firmware_burn", **CLAIM), CommandResult(code=0),
    )
    assert request_remote_stop(execution) is execution
    assert observe_remote_execution(
        execution, CommandResult(code=-1, timed_out=True, remote_exit_confirmed=False),
    ) is execution
    assert observe_remote_execution(execution, CommandResult(code=2)) is execution
    assert remote_confirmation(execution) == "completed"


def test_journal_keeps_an_unconfirmed_reboot_across_restart(tmp_path):
    open_execution = begin_remote_execution("firmware_fastboot_reboot", **CLAIM)
    confirmed = observe_remote_execution(
        begin_remote_execution("firmware_burn", **CLAIM),
        CommandResult(code=0),
    )
    stale = RemoteExecution(execution_id=confirmed.execution_id, kind="firmware_burn")
    observe_remote_execution(
        stale, CommandResult(code=-1, timed_out=True, remote_exit_confirmed=False),
    )
    stored_confirmed = _stored_remote_execution(confirmed.execution_id)
    assert stored_confirmed["exit_confirmed"] == 1
    assert stored_confirmed["exit_code"] == 0
    # A new process has observed no exit for the execution the old one left open.
    path = tmp_path / "tasks" / "remote_executions.sqlite3"
    bind_remote_execution_journal(None)
    bind_remote_execution_journal(path)
    assert reconcile_persisted_remote_executions() == 1
    stored_open = _stored_remote_execution(open_execution.execution_id)
    assert stored_open["exit_confirmed"] == 0
    assert stored_open["disconnected"] == 1
    assert remote_confirmation(open_execution) == "unconfirmed"


def test_unbound_journal_refuses_an_irreversible_execution():
    """A side effect nobody journals cannot be reconciled after a restart."""
    bind_remote_execution_journal(None)
    with pytest.raises(ApiError) as refused:
        begin_remote_execution("gsi_burn", **CLAIM)
    assert refused.value.status_code == 503


def test_unbound_claim_verifier_refuses_an_irreversible_execution():
    bind_remote_claim_verifier(None)
    with pytest.raises(ApiError) as refused:
        begin_remote_execution("firmware_erase_flash", execution_id="erase-refused", **CLAIM)
    assert refused.value.status_code == 503
    assert _stored_remote_execution("erase-refused") is None


def test_irreversible_execution_refuses_a_runtime_change_during_verification(tmp_path):
    replacement = tmp_path / "replacement.sqlite3"

    def verify(claim_id, generation):
        bind_remote_execution_journal(replacement)
        return (claim_id, generation) == ("lease-1", 3)

    with pytest.raises(ApiError) as refused:
        begin_remote_execution(
            "firmware_erase_flash", execution_id="erase-refused", claim_verifier=verify, **CLAIM,
        )
    assert refused.value.status_code == 503
    assert _stored_remote_execution("erase-refused") is None


def test_irreversible_execution_requires_the_device_claim_that_authorised_it():
    with pytest.raises(ApiError) as refused:
        begin_remote_execution("firmware_burn")
    assert refused.value.status_code == 409
    with pytest.raises(ApiError):
        begin_remote_execution("bootloader_unlock", claim_id="lease-1")


def test_irreversible_execution_verifies_live_claim_and_distinct_task_generation(tmp_path):
    from foundation.devices.claims import DeviceClaimRegistry

    registry = DeviceClaimRegistry(tmp_path / "claims.sqlite3")
    acquired, records = registry.acquire(
        [{"device_key": "local:D1", "worker_id": "local", "serial": "D1"}],
        owner_id="owner-a",
        username="alice",
        source_type="firmware",
        source_id="firmware:owner-a",
        ttl_seconds=60,
    )
    assert acquired
    lease_id = records[0]["id"]
    claim_gen = records[0]["generation"]

    execution = begin_remote_execution(
        "gsi_burn",
        claim_id=lease_id,
        claim_generation=claim_gen,
        task_id="burn-durable-1",
        task_generation=4,
        claim_verifier=registry.claim_is_active,
    )
    assert execution.claim_generation == claim_gen
    assert execution.task_generation == 4
    assert execution.task_id == "burn-durable-1"

    assert registry.release("firmware:owner-a") == 1
    with pytest.raises(ApiError) as stale:
        begin_remote_execution(
            "gsi_burn",
            claim_id=lease_id,
            claim_generation=claim_gen,
            task_id="burn-durable-2",
            task_generation=5,
            claim_verifier=registry.claim_is_active,
        )
    assert stale.value.status_code == 409


def test_read_only_probe_needs_no_claim():
    """A probe that cannot change the device is not gated on a claim."""
    execution = begin_remote_execution("device_probe")
    assert (execution.claim_id, execution.claim_generation) == ("", None)
