"""Suite transfer reclaim: issuance, contention and the abandoned window.

A transfer's generation is minted by the shared registry, and the row only
records a copy. The registry call therefore has to happen under this domain's
write lock: that lock is what decides which caller's generation survives.
"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from features.test_execution.suite_tasks import SUITE_TRANSFER, SuiteTaskStore
from foundation.task_lifecycle import idempotency_key
from foundation.task_mirror import bind_task_registry
from foundation.task_registry import TaskRegistry


def _task(task_id='task-1'):
    return {
        'task_id': task_id,
        'owner_id': 'owner-1',
        'actor_id': 'actor-1',
        'kind': 'download',
        'status': 'queued',
        'archive_path': '/srv/suites/cts.zip',
    }


@pytest.fixture
def store_and_registry(tmp_path):
    registry = TaskRegistry(tmp_path / 'registry.sqlite3')
    bind_task_registry(registry)
    try:
        yield SuiteTaskStore(tmp_path / 'suite_tasks.sqlite3'), registry
    finally:
        bind_task_registry(None)


def _fence_matches(registry, row):
    return registry.domain_fence_matches(
        idempotency_key(SUITE_TRANSFER.kind, row['task_id'], owner_id='owner-1'),
        owner_id='owner-1',
        generation=row['execution_generation'],
        token=row['fence_token'],
    )


def test_concurrent_reclaim_serializes_onto_one_current_authority(store_and_registry):
    """Only one recovery caller may start work, even on the same process."""
    store, registry = store_and_registry
    store.create(_task())
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(store.reclaim, ["task-1"] * 4))
    winner, = [result for result in results if result is not None]
    assert winner["execution_generation"] == 2
    assert _fence_matches(registry, winner)
    assert store.holds("task-1", 2)
    assert not store.holds("task-1", 1)
    assert store.reclaim("task-1") is None


def test_lost_row_commit_fences_the_first_generation_and_reuses_issuance(store_and_registry):
    store, registry = store_and_registry
    store.create(_task())
    assert store.holds("task-1", 1)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("""CREATE TRIGGER lose_write BEFORE UPDATE OF execution_generation
                        ON suite_tasks BEGIN SELECT RAISE(ABORT, 'injected rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected rollback"):
        store.reclaim("task-1")
    state = registry.domain_projection_state(
        idempotency_key(SUITE_TRANSFER.kind, "task-1", owner_id="owner-1"), owner_id="owner-1",
    )
    assert state["generation"] == 2 and state["fence_token"]
    assert store.get("task-1", "owner-1")["execution_generation"] == 1
    assert not store.holds("task-1", 1)
    assert store.update("task-1", expected_generation=1, status="completed") is None
    assert store.get("task-1", "owner-1")["status"] == "queued"
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER lose_write")
    recovered = store.reclaim("task-1")
    assert recovered["fence_token"] == state["fence_token"]
    assert store.holds("task-1", 2)
    bind_task_registry(None)
    assert not store.holds("task-1", 2)
