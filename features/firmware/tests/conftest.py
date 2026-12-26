"""Isolate the mandatory firmware execution registry in unit tests."""

import pytest

from features.devices import device_lock_manager
from foundation.devices.claims import DeviceClaimRegistry
from foundation.net.remote_execution import bind_remote_claim_verifier, bind_remote_execution_journal
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry


@pytest.fixture(autouse=True)
def isolated_firmware_task_registry(tmp_path_factory):
    """Bind the durable stores the Controller binds at startup.

    A firmware or GSI side effect is journaled before it reaches the hardware
    and the mirrored task record is mandatory, so a test that exercises the
    real execution path needs the same stores isolated from live runtime data.
    """
    root = tmp_path_factory.mktemp('firmware-registry')
    prev_lock_db = device_lock_manager.db_path
    prev_registry = device_lock_manager.registry
    claim_db = root / 'device_claims.sqlite3'
    device_lock_manager.db_path = str(claim_db)
    device_lock_manager.registry = DeviceClaimRegistry(claim_db)
    bind_remote_claim_verifier(device_lock_manager.registry.claim_is_active)
    bind_task_registry(TaskRegistry(root / 'tasks.db'))
    bind_remote_execution_journal(root / 'remote_executions.sqlite3')
    try:
        yield
    finally:
        bind_task_registry(None)
        bind_remote_claim_verifier(None)
        bind_remote_execution_journal(None)
        device_lock_manager.db_path = prev_lock_db
        device_lock_manager.registry = prev_registry
