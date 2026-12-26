"""Suite transfer reclaim: issuance, contention and the abandoned window.

A transfer's generation is minted by the shared registry, and the row only
records a copy. The registry call therefore has to happen under this domain's
write lock: that lock is what decides which caller's generation survives.
"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.test_execution import suite_tasks, suite_transfers
from features.test_execution.suite_tasks import SUITE_TRANSFER, SuiteTaskStore
from features.test_execution.transfers_api import recover_suite_tasks
from foundation.task_runtime.lifecycle import idempotency_key
from foundation.task_runtime.mirror import bind_task_registry, flush_task_outbox
from foundation.task_runtime.registry import TaskRegistry
from foundation.web.error_model import ApiError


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


def _abandon(store, task_id):
    """Model a creator that died before any lease was recorded on its row."""
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE suite_tasks SET recovery_executor_id='' WHERE task_id=?", (task_id,)
        )


def test_concurrent_reclaim_serializes_onto_one_current_authority(store_and_registry):
    """Only one recovery caller may start work on an abandoned transfer."""
    store, registry = store_and_registry
    store.create(_task())
    _abandon(store, "task-1")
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
    # The creator died before handing the transfer off; no fence is recorded
    # on its row, so recovery reclaims it and loses that row commit.
    _abandon(store, "task-1")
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


def test_live_creator_lease_blocks_takeover_until_death_is_proven(store_and_registry):
    """A created row belongs to its creating process until that process dies.

    Another Controller's startup recovery opens the same database; while the
    creator is alive its first generation cannot be stolen, and only a proven
    death (here: the identity check reports gone) releases the row.
    """
    store, _registry = store_and_registry
    store.create(_task())
    other_controller = SuiteTaskStore(store.db_path)

    assert store.holds("task-1", 1)
    assert other_controller.reclaim("task-1") is None
    assert store.holds("task-1", 1)
    assert store.get("task-1", "owner-1")["execution_generation"] == 1

    with patch(
        "features.test_execution.suite_tasks.process_identity_matches",
        return_value=False,
    ):
        reclaimed = other_controller.reclaim("task-1")
    assert reclaimed is not None and reclaimed["execution_generation"] == 2
    assert not store.holds("task-1", 1)
    assert store.holds("task-1", 2)


def test_reject_created_is_scoped_to_the_untouched_creation(store_and_registry):
    """Only the creator's untouched generation-1 row may be closed as refused."""
    store, _registry = store_and_registry
    store.create(_task())
    store.create(_task("task-2"))

    store.update("task-1", expected_generation=1, status="downloading", progress=10)
    assert store.reject_created("task-1", error="refused") is False
    assert store.get("task-1", "owner-1")["status"] == "downloading"

    store.reclaim("task-2")
    assert store.get("task-2", "owner-1")["execution_generation"] == 1
    _abandon(store, "task-2")
    store.reclaim("task-2")
    assert store.get("task-2", "owner-1")["execution_generation"] == 2
    assert store.reject_created("task-2", error="refused") is False
    assert store.get("task-2", "owner-1")["status"] == "queued"

    store.create(_task("task-3"))
    assert store.reject_created("task-3", error="refused") is True
    closed = store.get("task-3", "owner-1")
    assert (closed["status"], closed["error"], closed["retryable"]) == ("error", "refused", False)
    assert {task["task_id"] for task in store.list_active()} == {"task-1", "task-2"}
    assert store.reject_created("task-3", error="refused again") is False


def test_refused_creation_is_never_resumed_after_delivery_recovers(store_and_registry):
    """A refused transfer closes at creation, including after the registry heals.

    Delivery fails while the creation is recorded, so the shared registry never
    accepted the row. The refusal must commit as a terminal state with its own
    receipt: once delivery recovers, replay forwards queued then error, and no
    startup recovery may schedule the refused transfer.
    """
    store, registry = store_and_registry
    with (
        patch.object(suite_transfers.runtime, "suite_task_store", store),
        patch("foundation.task_runtime.mirror._deliver_task", return_value=(False, "")),pytest.raises(ApiError) as refused
    ):
        suite_transfers.open_transfer(
            SimpleNamespace(owner_id="owner-1", actor_id="actor-1"),
            kind="download",
            url="https://example.com/cts.zip",
            archive_path="/srv/suites/cts.zip",
        )
    assert refused.value.code == "DEPENDENCY_UNAVAILABLE"
    assert store.list_active() == []
    closed, = [
        task for task in (
            store.get(task_id, "owner-1") for task_id in _stored_task_ids(store)
        ) if task is not None
    ]
    assert (closed["status"], closed["retryable"]) == ("error", False)

    # Delivery recovers: the queued receipt and the terminal receipt replay in
    # order, so the projection ends terminal instead of advertising queued.
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE task_status_outbox SET retry_at=0")
    assert flush_task_outbox(store.db_path) == 2
    projected = registry.domain_projection_state(
        idempotency_key(SUITE_TRANSFER.kind, closed["task_id"], owner_id="owner-1"),
        owner_id="owner-1",
    )
    assert projected["status"] in SUITE_TRANSFER.terminal

    scheduled = []
    with (
        patch.object(suite_tasks.runtime, "suite_task_store", store),
        patch.object(suite_tasks.runtime, "config_manager") as config,
        patch(
            "features.test_execution.transfers_api._schedule_suite_task",
            side_effect=scheduled.append,
        ),
    ):
        config.load_config.return_value = {"suites_path": "/srv/suites"}
        assert recover_suite_tasks() == []
    assert scheduled == []
    assert store.get(closed["task_id"], "owner-1")["status"] == "error"


def _stored_task_ids(store):
    with sqlite3.connect(store.db_path) as conn:
        return [str(row[0]) for row in conn.execute("SELECT task_id FROM suite_tasks")]


def test_recovery_that_lost_authority_after_reclaim_takes_no_action(store_and_registry):
    """Authority is re-checked before the pass's first side effect.

    A remote publication is reconciled by deleting its stage on the host. If
    the row's authority moved on between reclaim and that step, the pass must
    stop instead of acting for a generation it no longer owns.
    """
    store, _registry = store_and_registry
    store.create({**_task(), "transport": "ssh", "stage_dir": "/srv/suites/.stage-1",
                  "suite_root": "/srv/suites", "published_name": "cts.zip"})
    _abandon(store, "task-1")
    published = []

    with (
        patch(
            "features.test_execution.suite_tasks.process_identity_matches",
            return_value=False,
        ),
        patch.object(suite_tasks.runtime, "suite_task_store", store),
        patch.object(suite_tasks.runtime, "config_manager") as config,
        patch(
            "features.test_execution.transfers_api.suite_remote_publish.recover_ssh_suite_task",
            side_effect=lambda *args: published.append(args),
        ),
        patch.object(SuiteTaskStore, "holds", return_value=False),
    ):
        config.load_config.return_value = {"suites_path": "/srv/suites"}
        assert recover_suite_tasks() == []
    assert published == []
    assert store.get("task-1", "owner-1")["status"] == "queued"
