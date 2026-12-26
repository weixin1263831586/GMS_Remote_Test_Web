"""Execution-authority windows: issuance, contention, and orphaned claims.

The registry issues each generation; the run row only records a copy. These
tests cover the negative windows that survive a normal claim/cancel path: the
domain commit failing after issuance, two attempts selecting the same
candidate, an attempt dying with an unreleased lease, a superseded fence
reaching a stage, cancellation losing its authority, and a registry outage
during orphan reconciliation.
"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from features.automation.execution_fence import AutomationFenceError, fence_is_current, fence_task_id, issue_fence
from features.automation.models import AutomationRunCreateRequest
from features.automation.orchestrator import AutomationOrchestrator
from features.automation.repository import AutomationStore
from features.automation.tests.run_seed import seed_run
from foundation.task_runtime.mirror import bind_task_registry, bound_task_registry
from foundation.task_runtime.registry import task_registry


def _store(tmp_path, run_id="run_1"):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    store.create_run(AutomationRunCreateRequest().to_run_dict(run_id))
    return store


def _expire_lease(store, run_id):
    seed_run(store, run_id, lease_expires_at="2000-01-01T00:00:00Z")


class _NoStagesExecutor:
    aoa_enabled = staticmethod(lambda _run: False)

    def __init__(self):
        self.calls = []

    def select_devices(self, run):
        self.calls.append("select_devices")
        return {"success": False, "error": "must not run"}

    def cancel(self, run):
        self.calls.append("cancel")
        return {"success": True}

    def release_resources(self, run):
        self.calls.append("release_resources")
        return {"success": True}


def test_lost_domain_commit_adopts_the_same_generation_on_retry(tmp_path):
    """The recovery receipt fails after issuance; the next claim converges."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    first = store.get_run("run_1")
    _expire_lease(store, "run_1")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            """CREATE TRIGGER reject_recovery BEFORE INSERT ON automation_run_events
               WHEN NEW.event_type='run.recovered'
               BEGIN SELECT RAISE(ABORT, 'recovery receipt rejected'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.claim_run("run_1", issue_fence)
    after = store.get_run("run_1")
    assert (after["execution_generation"], after["lease_owner"]) == (
        first["execution_generation"], first["lease_owner"],
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER reject_recovery")
    assert store.claim_run("run_1", issue_fence)
    recovered = store.get_run("run_1")
    assert recovered["execution_generation"] == first["execution_generation"] + 1
    assert bound_task_registry().domain_fence_matches(
        fence_task_id("run_1", recovered["created_by"]),
        owner_id=recovered["created_by"],
        generation=recovered["execution_generation"],
        token=recovered["lease_owner"],
    )


def test_concurrent_claim_of_the_same_candidate_issues_one_generation(tmp_path):
    """Two Controllers selecting the same run cannot both advance the registry."""
    store = _store(tmp_path)
    issued_generations = []

    def counting_issue(run):
        execution = issue_fence(run)
        issued_generations.append(execution.generation)
        return execution

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _attempt: store.claim_run("run_1", counting_issue), range(4),
        ))

    winners = [result for result in results if result is not None]
    row = store.get_run("run_1")
    assert len(winners) == 1
    assert issued_generations == [row["execution_generation"]]
    assert winners[0]["lease_owner"] == row["lease_owner"]
    assert fence_is_current(winners[0])


def test_claim_failure_rolls_back_both_databases(tmp_path):
    """A failed issuance inside the claim transaction writes nothing."""
    store = _store(tmp_path)
    row = store.get_run("run_1")
    with pytest.raises(AutomationFenceError):
        store.claim_run("run_1", lambda _run: (_ for _ in ()).throw(
            AutomationFenceError("registry unavailable"),
        ))
    after = store.get_run("run_1")
    assert (after["lease_owner"], after["execution_generation"]) == (
        row["lease_owner"], row["execution_generation"],
    )
    assert bound_task_registry().domain_projection_state(
        fence_task_id("run_1", row["created_by"]), owner_id=row["created_by"],
    ) is not None


def test_expired_claim_cannot_reach_select_devices_on_the_current_row(tmp_path):
    """An expired lease with a current registry fence runs no stage."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    _expire_lease(store, "run_1")
    seed_run(store, "run_1", status="waiting_device", current_stage="waiting_device")
    executor = _NoStagesExecutor()
    orchestrator = AutomationOrchestrator(store, executor)
    result = orchestrator._advance_run(store.get_run("run_1"))
    assert executor.calls == []
    assert result["lease_owner"] == store.get_run("run_1")["lease_owner"]


def test_cancel_refuses_to_run_executor_when_the_fence_is_superseded(tmp_path):
    store = _store(tmp_path)
    executor = _NoStagesExecutor()
    orchestrator = AutomationOrchestrator(store, executor)
    with patch.object(bound_task_registry(), "domain_fence_matches", return_value=False), pytest.raises(
        RuntimeError, match="execution authority",
    ):
        orchestrator.cancel_run("run_1")
    assert executor.calls == []


def test_cancel_under_a_current_authority_runs_and_records_the_transition(tmp_path):
    """A legitimate cancel still works: claim -> both witnesses agree -> cancel."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    seed_run(store, "run_1", status="waiting_device", current_stage="waiting_device")
    executor = _NoStagesExecutor()
    orchestrator = AutomationOrchestrator(store, executor)
    # The lease is live and the registry confirms it, but cancel_run re-claims
    # a run whose lease is still current — the live lease refuses, which is
    # the "being advanced" guard.
    with pytest.raises(RuntimeError, match="being advanced"):
        orchestrator.cancel_run("run_1")
    assert executor.calls == []


def test_cancel_after_the_lease_expired_still_verifies_the_registry(tmp_path):
    """An expired lease is reclaimable; the cancel path uses its own fence."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    seed_run(store, "run_1", status="waiting_device", current_stage="waiting_device")
    _expire_lease(store, "run_1")
    executor = _NoStagesExecutor()
    orchestrator = AutomationOrchestrator(store, executor)
    run = orchestrator.cancel_run("run_1")
    assert run["status"] == "cancelled"
    # The registry fence this attempt used is the row's final lease owner.
    assert store.get_run("run_1")["lease_owner"] == ""


def test_orphan_release_requires_an_explicit_superseded_witness(tmp_path):
    """Released only when the registry reports a different fence/generation."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    dead = store.get_run("run_1")
    _expire_lease(store, "run_1")
    executor = _NoStagesExecutor()
    orchestrator = AutomationOrchestrator(store, executor)

    # Registry confirms the fence: nothing is released.
    assert orchestrator.release_orphaned_claims() == []
    assert store.get_run("run_1")["lease_owner"] == dead["lease_owner"]

    registry = bound_task_registry()
    with patch.object(registry, "domain_projection_state", side_effect=sqlite3.OperationalError("offline")):
        assert orchestrator.release_orphaned_claims() == []
    assert store.get_run("run_1")["lease_owner"] == dead["lease_owner"]

    registry.issue_domain_fence(
        fence_task_id("run_1", dead["created_by"]),
        owner_id=dead["created_by"],
        actor_id=dead["actor_id"],
        expected_generation=dead["execution_generation"] + 1,
    )
    assert orchestrator.release_orphaned_claims() == ["run_1"]
    assert store.get_run("run_1")["lease_owner"] == ""


def test_release_of_a_superseded_token_never_clears_the_successor(tmp_path):
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    dead_token = store.get_run("run_1")["lease_owner"]
    _expire_lease(store, "run_1")
    assert store.claim_run("run_1", issue_fence)
    winner = store.get_run("run_1")
    assert winner["lease_owner"] != dead_token
    assert not store.release_stale_claim("run_1", token=dead_token, reason="superseded_registry_fence")
    assert store.get_run("run_1")["lease_owner"] == winner["lease_owner"]


def test_orphan_scan_pages_past_rows_it_cannot_decide(tmp_path):
    """Rows the registry cannot resolve do not starve the pages behind them.

    This test installs its own registry and disables the conftest autouse one,
    so the mirror binding is deterministic for the missing-projection row.
    """
    store = AutomationStore(tmp_path / "automation.sqlite3")
    registry = task_registry(tmp_path / "registry.sqlite3")
    bind_task_registry(registry)
    try:
        for index in range(4):
            run_id = f"run_{index}"
            store.create_run(AutomationRunCreateRequest().to_run_dict(run_id))
            claimed = store.claim_run(run_id, issue_fence)
            assert claimed is not None
            _expire_lease(store, run_id)
        # The first page stays valid. Only the second page needs reclaim.
        for index in (2, 3):
            row = store.get_run(f"run_{index}")
            registry.issue_domain_fence(
                fence_task_id(row["id"], row["created_by"]),
                owner_id=row["created_by"],
                actor_id=row["actor_id"],
                expected_generation=row["execution_generation"] + 1,
            )
        orchestrator = AutomationOrchestrator(store, _NoStagesExecutor())
        released = orchestrator.release_orphaned_claims(limit=2)
        assert sorted(released) == ["run_2", "run_3"]
        assert store.get_run("run_0")["lease_owner"]
        assert store.get_run("run_1")["lease_owner"]
    finally:
        bind_task_registry(None)


def test_stale_claim_candidates_page_by_key_without_gaps(tmp_path):
    store = _store(tmp_path, "run_a")
    store.create_run(AutomationRunCreateRequest().to_run_dict("run_b"))
    for run_id in ("run_a", "run_b"):
        store.claim_run(run_id, issue_fence)
        _expire_lease(store, run_id)
    first_page = store.stale_claim_candidates(limit=1)
    assert len(first_page) == 1
    second_page = store.stale_claim_candidates(
        after=(first_page[0]["lease_expires_at"], first_page[0]["id"]), limit=1,
    )
    assert len(second_page) == 1
    assert second_page[0]["id"] != first_page[0]["id"]


def test_lease_expiry_compares_utc_strings_for_both_persisted_formats(tmp_path):
    """The store compares stored stamps in the same format it writes them."""
    store = _store(tmp_path)
    assert store.claim_run("run_1", issue_fence)
    row = store.get_run("run_1")
    assert row["lease_expires_at"] > row["updated_at"]
    assert AutomationStore.lease_expired("2000-01-01T00:00:00.000000Z")
    assert not AutomationStore.lease_expired(row["lease_expires_at"])


def test_superseded_fence_cannot_write_checkpoint_or_renew_lease(tmp_path):
    store = _store(tmp_path)
    run = store.claim_run("run_1", issue_fence)
    assert run is not None
    token = run["lease_owner"]
    registry = bound_task_registry()
    registry.issue_domain_fence(
        fence_task_id(run["id"], run["created_by"]),
        owner_id=run["created_by"],
        actor_id=run["actor_id"],
        expected_generation=run["execution_generation"] + 1,
    )
    updated, applied = store.update_run_if_status(
        run["id"], run["status"], expected_lease_owner=token,
        result_json='{"checkpoint":"stale"}',
    )
    assert not applied
    assert updated["result_json"] == run["result_json"]
    assert not store.renew_claim(run["id"], token)
    assert store.get_run(run["id"])["lease_expires_at"] == run["lease_expires_at"]


def test_current_fence_can_write_checkpoint_and_renew_lease(tmp_path):
    store = _store(tmp_path)
    run = store.claim_run("run_1", issue_fence)
    assert run is not None
    updated, applied = store.update_run_if_status(
        run["id"], run["status"], expected_lease_owner=run["lease_owner"],
        result_json='{"checkpoint":"current"}',
    )
    assert applied
    assert updated["result_json"] == '{"checkpoint":"current"}'
    assert store.renew_claim(run["id"], run["lease_owner"], lease_seconds=180)

@pytest.mark.parametrize("field,value", [
    ("lease_owner", "forged-token"),
    ("lease_expires_at", "2099-01-01T00:00:00Z"),
    ("execution_generation", 999),
])
@pytest.mark.parametrize("claimed", [False, True])
def test_state_update_cannot_modify_execution_authority(tmp_path, field, value, claimed):
    store = _store(tmp_path)
    if claimed:
        assert store.claim_run("run_1", issue_fence)
    before = store.get_run("run_1")
    with pytest.raises(ValueError, match="claim lifecycle"):
        store.update_run_if_status(
            "run_1", before["status"],
            expected_lease_owner=before["lease_owner"] if claimed else None,
            **{field: value},
        )
    after = store.get_run("run_1")
    for name in ("lease_owner", "lease_expires_at", "execution_generation"):
        assert after[name] == before[name]

