"""Bind isolated task, claim and remote-execution registries in device tests."""

import pytest

from features.devices import device_lock_manager
from foundation.devices.claims import DeviceClaimRegistry
from foundation.net.remote_execution import bind_remote_claim_verifier, bind_remote_execution_journal
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path_factory):
    bind_task_registry(TaskRegistry(tmp_path_factory.mktemp("task-registry") / "tasks.db"))
    bind_remote_execution_journal(
        tmp_path_factory.mktemp("remote-exec") / "remote_executions.sqlite3"
    )
    previous_registry = device_lock_manager.registry
    previous_db_path = device_lock_manager.db_path
    claims_path = tmp_path_factory.mktemp("device-claims") / "device_claims.sqlite3"
    device_lock_manager.db_path = claims_path
    device_lock_manager.registry = DeviceClaimRegistry(claims_path)
    bind_remote_claim_verifier(device_lock_manager.registry.claim_is_active)
    try:
        yield
    finally:
        device_lock_manager.db_path = previous_db_path
        device_lock_manager.registry = previous_registry
        bind_remote_claim_verifier(None)
        bind_remote_execution_journal(None)
        bind_task_registry(None)
