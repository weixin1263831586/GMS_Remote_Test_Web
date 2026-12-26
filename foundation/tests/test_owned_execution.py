"""Shared execution handles must fail closed when their fence is revoked."""

import pytest

from foundation.task_runtime import lifecycle as task_lifecycle
from foundation.task_runtime.execution import OwnedExecution
from foundation.task_runtime.lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind
from foundation.task_runtime.mirror import bind_task_registry, bound_task_registry
from foundation.task_runtime.registry import TaskRegistry, TaskRegistryError
from foundation.web.error_model import ApiError


KIND = 'owned_execution_probe'
SYSTEM_KIND = 'owned_execution_system_probe'
_ACCOUNT_CONTRACT = TaskKindContract(
    kind=KIND,
    scope=TaskScope.ACCOUNT,
    transitions={
        'queued': {'parsing', 'stopping'},
        'parsing': {'completed', 'stopping'},
        'stopping': {'cancelled'},
    },
    phases={
        'queued': TaskPhase.QUEUED,
        'parsing': TaskPhase.RUNNING,
        'stopping': TaskPhase.STOPPING,
        'completed': TaskPhase.SUCCEEDED,
        'cancelled': TaskPhase.CANCELLED,
        'failed': TaskPhase.FAILED,
    },
    terminal=frozenset({'completed', 'cancelled', 'failed'}),
    cancellable=frozenset({'queued', 'parsing'}),
    global_targets=frozenset({'failed'}),
)
_SYSTEM_CONTRACT = TaskKindContract(
    kind=SYSTEM_KIND,
    scope=TaskScope.SYSTEM,
    transitions={'queued': {'completed'}},
    phases={'queued': TaskPhase.QUEUED, 'completed': TaskPhase.SUCCEEDED, 'failed': TaskPhase.FAILED},
    terminal=frozenset({'completed', 'failed'}),
    global_targets=frozenset({'failed'}),
)


@pytest.fixture(scope='module', autouse=True)
def _register_probe_contracts(monkeypatch_session=None):
    from unittest.mock import patch

    del monkeypatch_session
    with patch.dict(task_lifecycle._CONTRACTS):
        register_task_kind(_ACCOUNT_CONTRACT)
        register_task_kind(_SYSTEM_CONTRACT)
        yield


@pytest.fixture
def registry(tmp_path):
    previous = bound_task_registry()
    registry = TaskRegistry(tmp_path / 'tasks.sqlite3')
    bind_task_registry(registry)
    try:
        yield registry
    finally:
        bind_task_registry(previous)


def test_owned_execution_requires_identity_when_bound(registry):
    for owner, actor in (('', 'actor'), ('owner', '')):
        with pytest.raises(ApiError):
            OwnedExecution(KIND, owner, actor).open()
    assert registry.count_open(KIND) == 0


def test_revoked_handle_rejects_mutations(registry):
    handle = OwnedExecution(KIND, 'owner', 'actor')
    handle.open()
    handle.mark('parsing')
    handle._stop_heartbeat()
    handle.engaged = False
    for operation in (
        lambda: handle.mark('completed'),
        handle.request_cancel,
        handle.confirm_stop,
    ):
        with pytest.raises(TaskRegistryError):
            operation()
    assert registry.get(handle.task_id, owner_id='owner').status == 'parsing'


def test_unbinding_registry_revokes_handle_and_attach_fails_closed(registry):
    handle = OwnedExecution(KIND, 'owner', 'actor')
    handle.open()
    handle.mark('parsing')
    bind_task_registry(None)
    with pytest.raises(TaskRegistryError, match='no longer bound'):
        handle.mark('completed')
    assert not handle.engaged
    record = registry.get(handle.task_id, owner_id='owner')
    with pytest.raises(ApiError) as unavailable:
        OwnedExecution.attach(record, None)
    assert unavailable.value.status_code == 503

    bind_task_registry(registry)
    with pytest.raises(TaskRegistryError, match='fence is required'):
        OwnedExecution.attach(record, None)
    with pytest.raises(ApiError) as forbidden:
        OwnedExecution(SYSTEM_KIND, 'owner', 'actor').open()
    assert forbidden.value.status_code == 403

    duplicate_key = 'explicit-key'
    first = OwnedExecution(KIND, 'owner', 'actor', key=duplicate_key)
    first.open()
    first._stop_heartbeat()
    with pytest.raises(ApiError) as conflict:
        OwnedExecution(KIND, 'owner', 'other-actor', key=duplicate_key).open()
    assert conflict.value.status_code == 409
