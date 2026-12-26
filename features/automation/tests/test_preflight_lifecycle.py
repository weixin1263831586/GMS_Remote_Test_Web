"""Durable ATS preflight task lifecycle, cancellation, timeout budget, and signed receipt reuse tests."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from features.auth import AutomationCapabilityError, CurrentUser
from features.automation import api as automation_api
from features.automation.preflight import PreflightCoordinator, PreflightReceiptError
from features.build.gerrit_workspace import (
    PREFLIGHT_COMMAND_TIMEOUT_SECONDS,
    PREFLIGHT_SSH_TIMEOUT_SECONDS,
    patch_compatibility_command,
)
from foundation.task_runtime.registry import (
    TaskExecution,
    TaskRegistry,
    TaskRegistryError,
    default_registry_path,
)
from foundation.web.error_model import ApiError


def _human(name: str = "alice") -> CurrentUser:
    return CurrentUser(
        id=f"user:{name}",
        username=name,
        role="client",
        extra_permissions=frozenset({"automation.run", "automation.read", "build.create"}),
        resource_owner_id=f"owner:{name}",
    )


def _dummy_service():
    return SimpleNamespace(preflight=lambda req, **_kw: {"ready": True, "worker_id": "w1", "test_type": "CTS"})


def test_async_submission_requires_authority_before_registering(monkeypatch):
    principal = CurrentUser(id="alice", username="alice", role="user")
    req = {"test_plan": {"test_type": "CTS", "flash": {"mode": "firmware"}}}
    request = SimpleNamespace()
    submitted = []
    monkeypatch.setattr(automation_api, "is_elevated", lambda _req: False)
    monkeypatch.setattr(
        automation_api, "preflight_coordinator",
        SimpleNamespace(submit_preflight_task=lambda *a, **kw: submitted.append(kw) or {"task_id": "pf-ok"}),
    )
    with pytest.raises(ApiError) as exc:
        automation_api.start_automation_preflight_task(req, request, principal)
    assert exc.value.status_code == 403
    assert exc.value.details["elevation_required"] is True
    assert set(exc.value.details["missing_capabilities"]) == {
        "devices.lease", "devices.read", "firmware.stage",
    }
    assert submitted == []
    monkeypatch.setattr(automation_api, "is_elevated", lambda _req: True)
    result = automation_api.start_automation_preflight_task(req, request, principal)
    assert result["data"]["task_id"] == "pf-ok"
    assert len(submitted) == 1 and submitted[0]["elevated"] is True


def test_async_task_failure_preserves_public_error_after_restart(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    principal = _human()

    def denied(*_args, **_kwargs):
        raise AutomationCapabilityError(["devices.lease"])

    task = coord.submit_preflight_task(
        SimpleNamespace(preflight=denied), {"test_plan": {}},
        principal=principal, elevated=False,
    )
    for _ in range(100):
        polled = coord.get_preflight_task(task["task_id"], owner_id=principal.resource_owner_id)
        if polled and polled["status"] == "failed":
            break
        time.sleep(0.05)
    assert polled and polled["status"] == "failed"
    reopened = PreflightCoordinator(data_root=tmp_path).get_preflight_task(
        task["task_id"], owner_id=principal.resource_owner_id,
    )
    assert reopened["error_info"] == AutomationCapabilityError(["devices.lease"]).to_api_error().task_failure()
    assert not reopened["receipt_id"]
    assert reopened["error"] == "当前操作需要管理员临时授权"
    assert coord.get_preflight_task(task["task_id"], owner_id="other") is None


@pytest.mark.parametrize(("failing_stage", "progress"), [("worker_suite", 44), ("target_recovery", 66)])
def test_stage_progress_reports_real_checks_and_preserves_failure(tmp_path, failing_stage, progress):
    coord = PreflightCoordinator(data_root=tmp_path)
    principal = _human()
    entered = threading.Event()
    release = threading.Event()

    def preflight(_req, *, report_stage, **_kwargs):
        report_stage("recovery")
        report_stage("build")
        report_stage("artifact", skipped=True)
        report_stage("worker_suite")
        if failing_stage == "target_recovery":
            report_stage("device")
            report_stage("target_recovery")
        entered.set()
        release.wait(timeout=5)
        raise ValueError("Preflight check failed")

    task = coord.submit_preflight_task(
        SimpleNamespace(preflight=preflight), {"test_plan": {}},
        principal=principal, elevated=False,
    )
    try:
        assert entered.wait(timeout=3)
        current = coord.get_preflight_task(task["task_id"], owner_id=principal.resource_owner_id)
        assert current["progress"] == progress
        states = {row["id"]: row["state"] for row in current["stages"]}
        assert states["validation"] == "passed"
        assert states["artifact"] == "skipped"
        assert states[failing_stage] == "running"
        assert states["device"] == ("passed" if failing_stage == "target_recovery" else "waiting")
        assert current["elapsed_seconds"] >= 0
    finally:
        release.set()
    for _ in range(100):
        current = coord.get_preflight_task(task["task_id"], owner_id=principal.resource_owner_id)
        if current and current["status"] == "failed":
            break
        time.sleep(0.05)
    assert current["status"] == "failed"
    reopened = PreflightCoordinator(data_root=tmp_path).get_preflight_task(
        task["task_id"], owner_id=principal.resource_owner_id,
    )
    states = {row["id"]: row["state"] for row in reopened["stages"]}
    assert states[failing_stage] == "failed"
    assert states["device"] == ("passed" if failing_stage == "target_recovery" else "waiting")
    assert states["patch"] == "waiting"
    assert reopened["progress"] == progress


def test_stage_progress_success_and_skipped_patch_are_durable(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    principal = _human()

    def preflight(_req, *, report_stage, **_kwargs):
        report_stage("recovery")
        report_stage("build")
        report_stage("artifact", skipped=True)
        report_stage("worker_suite")
        report_stage("device")
        report_stage("target_recovery", skipped=True)
        return {"ready": True}

    data = asyncio.run(coord.run_sync_preflight(
        SimpleNamespace(preflight=preflight), {"test_plan": {}},
        principal=principal, elevated=False,
    ))
    task = PreflightCoordinator(data_root=tmp_path).get_preflight_task(
        data["preflight_task_id"], owner_id=principal.resource_owner_id,
    )
    assert task["status"] == "completed"
    assert task["progress"] == 100
    assert task["receipt_id"]
    states = {row["id"]: row["state"] for row in task["stages"]}
    assert states == {
        "validation": "passed", "recovery": "passed", "build": "passed",
        "artifact": "skipped", "worker_suite": "passed", "device": "passed",
        "target_recovery": "skipped", "patch": "skipped", "receipt": "passed",
    }


def test_preflight_budget_constants_are_unified():
    assert PREFLIGHT_COMMAND_TIMEOUT_SECONDS == 240
    assert PREFLIGHT_SSH_TIMEOUT_SECONDS == 270
    cmd = patch_compatibility_command(
        {"gerrit_fetch_base": "https://gerrit.example.com", "gerrit_project_bindings": {}},
        "/src/aosp",
        [{"change_id": "123", "patchset": "1", "project": "p/a", "branch": "main", "commit": "a" * 40}],
        {"workspace_mode": "single_repo", "projects": [{"project": "p/a", "repo_path": "p/a", "base_commit": "b" * 40}]},
    )
    assert f"{PREFLIGHT_COMMAND_TIMEOUT_SECONDS}s" in cmd


def test_sync_preflight_persists_task_and_validates_signed_receipt(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    alice = _human("alice")
    bob = _human("bob")
    identity = {
        "change_id": "333983",
        "patchset": "1",
        "project": "android/rk/rksdk",
        "branch": "main",
        "commit": "a" * 40,
    }
    req = {"test_plan": {"build": {"gerrit_patch": identity}}}
    with patch("features.automation.preflight.resolve_run_patch_identity", return_value={
        "patches": [identity],
        "project_identity": {"workspace_mode": "single_repo", "projects": []},
        "compatibility": {"status": "compatible"},
    }):
        data = asyncio.run(coord.run_sync_preflight(_dummy_service(), req, principal=alice, elevated=False))

    receipt_id = data["preflight_receipt_id"]
    task_id = data["preflight_task_id"]
    task = coord.get_preflight_task(task_id, owner_id=alice.resource_owner_id)
    assert task is not None and task["status"] == "completed" and task["receipt_id"] == receipt_id

    # Same owner + untouched plan reuses signed patch resolution without SSH rerun
    reused = coord.verify_receipt_patch_resolution(
        receipt_id, req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
    )
    assert reused is not None and reused["patches"] == [identity]

    # Wrong owner fails closed
    try:
        coord.verify_receipt_patch_resolution(
            receipt_id, req, owner_id=bob.resource_owner_id, actor_id=bob.id, elevated=False,
        )
    except PreflightReceiptError:
        pass
    else:
        raise AssertionError("Cross-owner receipt reuse must fail closed")

    # Altered plan fails closed
    changed_req = {"test_plan": {"build": {"gerrit_patch": {**identity, "commit": "b" * 40}}}}
    try:
        coord.verify_receipt_patch_resolution(
            receipt_id, changed_req, owner_id=alice.resource_owner_id,
            actor_id=alice.id, elevated=False,
        )
    except PreflightReceiptError:
        pass
    else:
        raise AssertionError("Modified plan must invalidate preflight receipt")


def test_async_preflight_task_supports_cancellation_and_restart_reconcile(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    alice = _human("alice")
    entered = threading.Event()
    release = threading.Event()

    def _slow_preflight(req, **_kw):
        entered.set()
        release.wait(timeout=2)
        return {"ready": True}

    slow_svc = SimpleNamespace(preflight=_slow_preflight)
    task = coord.submit_preflight_task(slow_svc, {"test_plan": {"test_type": "CTS"}}, principal=alice, elevated=False)
    assert entered.wait(timeout=2)
    cancelled = coord.cancel_preflight_task(task["task_id"], owner_id=alice.resource_owner_id)
    assert cancelled is not None and cancelled["status"] in {"stopping", "cancelled"}
    release.set()
    for _ in range(30):
        polled = coord.get_preflight_task(task["task_id"], owner_id=alice.resource_owner_id)
        if polled and polled["status"] == "cancelled":
            break
        time.sleep(0.05)
    assert polled is not None and polled["status"] == "cancelled"

    # Simulate an abandoned running task from an older process PID; get_preflight_task reconciles it.
    registry = TaskRegistry(default_registry_path(tmp_path))
    rec, _ = registry.register(
        "automation_preflight",
        task_id="pf-interrupted-test",
        owner_id=alice.resource_owner_id,
        actor_id=alice.id,
    )
    registry.update(rec.task_id, status="running", owner_id=alice.resource_owner_id, execution=rec.execution)
    with registry._read_lock if hasattr(registry, "_read_lock") else patch("foundation.task_runtime.registry.TaskRegistry"):
        pass
    import sqlite3

    with sqlite3.connect(default_registry_path(tmp_path)) as conn:
        conn.execute(
            "UPDATE tasks SET lease_expires_at = '2000-01-01T00:00:00+00:00', process_id = '999999999' WHERE task_id = ?",
            (rec.task_id,),
        )
        conn.commit()
    reconciled = coord.get_preflight_task(rec.task_id, owner_id=alice.resource_owner_id)
    assert reconciled is not None and reconciled["status"] == "failed"


def test_create_automation_run_reuses_valid_preflight_receipt(tmp_path, monkeypatch):
    from foundation.config import settings

    monkeypatch.setattr("foundation.config.settings", replace(settings, data_root=tmp_path))
    coord = PreflightCoordinator(data_root=tmp_path)
    monkeypatch.setattr(automation_api, "preflight_coordinator", coord)

    alice = _human("alice")
    identity = {
        "change_id": "333983",
        "patchset": "1",
        "project": "android/rk/rksdk",
        "branch": "main",
        "commit": "a" * 40,
    }
    resolution = {
        "patches": [identity],
        "project_identity": {"workspace_mode": "single_repo", "projects": []},
        "compatibility": {"status": "compatible"},
    }
    req = {"test_plan": {"build": {"gerrit_patch": identity}}}
    receipt_id, _ = coord.issue_receipt(
        req,
        owner_id=alice.resource_owner_id,
        actor_id=alice.id,
        elevated=False,
        patch_resolution=resolution,
        data={"ready": True},
    )
    fake_request = SimpleNamespace(
        headers={}, cookies={}, state=SimpleNamespace(user=alice, elevated=False),
    )
    create_req = {**req, "preflight_receipt_id": receipt_id, "expected_patch_resolution": resolution}

    called = {"resolve": 0, "create": 0}
    monkeypatch.setattr(automation_api, "require_human_principal", lambda _r: alice)
    monkeypatch.setattr(automation_api, "principal_owner_id", lambda _r: alice.resource_owner_id)
    monkeypatch.setattr(automation_api, "is_elevated", lambda _r: False)
    monkeypatch.setattr(
        automation_api,
        "resolve_run_patch_identity",
        lambda *_a, **_kw: called.__setitem__("resolve", called["resolve"] + 1),
    )
    monkeypatch.setattr(
        automation_api,
        "automation_service",
        SimpleNamespace(
            preflight=lambda *_a, **_kw: {"ready": True},
            create_run=lambda *_a, **kw: called.__setitem__("create", called["create"] + 1) or {"id": "run-1", **kw},
        ),
    )
    out = asyncio.run(automation_api.create_automation_run(create_req, fake_request))
    assert out["success"] is True and out["data"]["patch_resolution"] == resolution
    assert called["resolve"] == 0 and called["create"] == 1


# ---------------------------------------------------------------------------
# R04: two independent real processes, stale-generation rejection and
# receipt hardening (cross actor / revoked elevation / tamper / expiry).
# ---------------------------------------------------------------------------

_PREFLIGHT_SPAWN = multiprocessing.get_context("spawn")


def _preflight_child_entry(mode: str, payload_json: str, queue) -> None:
    """Spawn-child dispatch; runs in a fresh interpreter over a shared data root."""
    try:
        payload = json.loads(payload_json)
        if mode == "run_blocked_preflight":
            from features.auth import CurrentUser
            from features.automation.preflight import PreflightCoordinator

            alice = CurrentUser(
                id=payload["actor_id"], username="alice", role="client",
                extra_permissions=frozenset({"automation.run"}),
                resource_owner_id=payload["owner_id"],
            )
            coord = PreflightCoordinator(data_root=Path(payload["data_root"]))
            release_marker = payload["release_marker"]

            def _blocked(req, **_kw):
                with open(payload["entered_marker"], "w", encoding="utf-8") as handle:
                    handle.write("entered")
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline and not os.path.exists(release_marker):
                    time.sleep(0.02)
                return {"ready": True, "worker_id": "w1", "test_type": "CTS"}

            data = asyncio.run(coord.run_sync_preflight(
                SimpleNamespace(preflight=_blocked),
                {"test_plan": {"test_type": "CTS"}},
                principal=alice,
                elevated=False,
            ))
            queue.put({"outcome": "completed", "receipt_id": data["preflight_receipt_id"]})
            return
        if mode == "cancel_preflight":
            from features.automation.preflight import PreflightCoordinator

            coord = PreflightCoordinator(data_root=Path(payload["data_root"]))
            task = coord.cancel_preflight_task(payload["task_id"], owner_id=payload["owner_id"])
            queue.put({"outcome": "cancelled", "status": (task or {}).get("status")})
            return
        if mode == "count_receipts":
            from features.automation.preflight import PreflightCoordinator

            coord = PreflightCoordinator(data_root=Path(payload["data_root"]))
            with coord._open_db() as conn:
                receipts = conn.execute("SELECT COUNT(*) FROM preflight_receipts").fetchone()[0]
                results = conn.execute("SELECT task_id, receipt_id, error FROM preflight_task_results").fetchall()
            queue.put({"outcome": "counted", "receipts": receipts, "results": [tuple(row) for row in results]})
            return
        raise RuntimeError(f"unknown child mode {mode}")
    except BaseException as exc:
        queue.put({"outcome": "error", "error": f"{type(exc).__name__}: {exc}"})


def _run_preflight_child(mode: str, payload: dict, *, timeout: float = 90.0):
    queue = _PREFLIGHT_SPAWN.Queue()
    proc = _PREFLIGHT_SPAWN.Process(target=_preflight_child_entry, args=(mode, json.dumps(payload), queue))
    proc.start()
    try:
        result = queue.get(timeout=timeout)
    except Exception:
        result = {"outcome": "error", "error": "child result timeout"}
    proc.join(timeout=60)
    return result, proc.exitcode


def test_independent_process_b_cancels_preflight_running_in_process_a(tmp_path):
    """Process A runs the preflight core; process B's cancel must abort it durably."""
    entered_marker = tmp_path / "entered.marker"
    release_marker = tmp_path / "release.marker"
    payload = {
        "data_root": str(tmp_path),
        "owner_id": "owner:alice",
        "actor_id": "user:alice",
        "entered_marker": str(entered_marker),
        "release_marker": str(release_marker),
    }
    queue = _PREFLIGHT_SPAWN.Queue()
    proc_a = _PREFLIGHT_SPAWN.Process(target=_preflight_child_entry, args=("run_blocked_preflight", json.dumps(payload), queue))
    proc_a.start()
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not entered_marker.exists():
            time.sleep(0.05)
        assert entered_marker.exists(), "process A never reached its preflight body"

        coord = PreflightCoordinator(data_root=tmp_path)
        task_id = None
        for _ in range(100):
            tasks = coord._registry().list_tasks(owner_id="owner:alice", kind="automation_preflight")
            open_tasks = [task for task in tasks if not task.terminal]
            if open_tasks:
                task_id = open_tasks[0].task_id
                break
            time.sleep(0.05)
        assert task_id, "process A never registered its durable task"

        # A different real process issues the cancel; only the persisted
        # registry phase can bridge the two interpreters.
        cancel_result, cancel_exit = _run_preflight_child("cancel_preflight", {
            "data_root": str(tmp_path), "owner_id": "owner:alice", "task_id": task_id,
        })
        assert cancel_exit == 0, cancel_result
        assert cancel_result["outcome"] == "cancelled", cancel_result
        assert cancel_result["status"] in {"stopping", "cancelled"}, cancel_result
    finally:
        release_marker.write_text("go", encoding="utf-8")
    try:
        result = queue.get(timeout=90)
    except Exception:
        result = {"outcome": "error", "error": "process A result timeout"}
    proc_a.join(timeout=60)
    assert result["outcome"] == "error", result
    assert "取消" in result["error"], result

    final = coord.get_preflight_task(task_id, owner_id="owner:alice")
    assert final is not None and final["status"] == "cancelled", final

    # The cancel race must not leave a reusable signed receipt behind.
    count_result, count_exit = _run_preflight_child("count_receipts", {"data_root": str(tmp_path)})
    assert count_exit == 0 and count_result["outcome"] == "counted", count_result
    assert count_result["receipts"] == 0, count_result
    assert all(not row[1] for row in count_result["results"]), count_result


def test_stale_generation_late_terminal_write_is_rejected(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    alice = _human("alice")
    registry = coord._registry()
    record, _ = registry.register(
        "automation_preflight",
        task_id="pf-stale-generation",
        owner_id=alice.resource_owner_id,
        actor_id=alice.id,
    )
    registry.update(
        record.task_id, status="running", owner_id=alice.resource_owner_id, execution=record.execution,
    )
    # A late write carrying the previous generation's fence must be refused;
    # only the current execution generation may publish a terminal state.
    stale = TaskExecution(record.task_id, record.attempt, "dead-fence-token")
    with pytest.raises(TaskRegistryError):
        registry.update(
            record.task_id, status="completed",
            owner_id=alice.resource_owner_id, execution=stale,
        )
    current = registry.get(record.task_id, owner_id=alice.resource_owner_id)
    assert current is not None and current.status == "running"


def test_late_completion_rejection_rolls_back_issued_receipt(tmp_path):
    """A completed-write rejected as late/cancelled must delete its issued receipt."""
    coord = PreflightCoordinator(data_root=tmp_path)
    real_registry = coord._registry()

    class _RejectingRegistry(TaskRegistry):
        def update(self, task_id, **kwargs):
            if kwargs.get("status") == "completed":
                raise TaskRegistryError("late cancelled write rejected")
            return super().update(task_id, **kwargs)

    alice = _human("alice")
    identity = {
        "change_id": "333983", "patchset": "1",
        "project": "android/rk/rksdk", "branch": "main", "commit": "c" * 40,
    }
    req = {"test_plan": {"build": {"gerrit_patch": identity}}}
    with patch.object(
        coord, "_registry",
        return_value=_RejectingRegistry(real_registry.path, initialize=False),
    ), patch("features.automation.preflight.resolve_run_patch_identity", return_value={
        "patches": [identity],
        "project_identity": {"workspace_mode": "single_repo", "projects": []},
        "compatibility": {"status": "compatible"},
    }):
        task = coord.submit_preflight_task(
            _dummy_service(), req, principal=alice, elevated=False,
        )
        task_id = task["task_id"]
        final = None
        for _ in range(200):
            final = coord.get_preflight_task(task_id, owner_id=alice.resource_owner_id)
            if final and final["status"] in {"failed", "cancelled", "completed"}:
                break
            time.sleep(0.05)
        assert final is not None and final["status"] == "failed", final
        assert not final.get("receipt_id"), final

    with coord._open_db() as conn:
        receipts = conn.execute("SELECT COUNT(*) FROM preflight_receipts").fetchone()[0]
    assert receipts == 0
    with pytest.raises(PreflightReceiptError):
        coord.verify_receipt_patch_resolution(
            "pfr-nonexistent", req,
            owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
        )


def test_receipt_rejects_cross_actor_revoked_elevation_tamper_and_expiry(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    alice = _human("alice")
    other_session = CurrentUser(
        id="user:alice-session-2", username="alice", role="client",
        extra_permissions=frozenset({"automation.run", "automation.read", "build.create"}),
        resource_owner_id=alice.resource_owner_id,
    )
    identity = {
        "change_id": "333983", "patchset": "1",
        "project": "android/rk/rksdk", "branch": "main", "commit": "d" * 40,
    }
    req = {"test_plan": {"build": {"gerrit_patch": identity}}}
    resolution = {
        "patches": [identity],
        "project_identity": {"workspace_mode": "single_repo", "projects": []},
        "compatibility": {"status": "compatible"},
    }
    receipt_id, _ = coord.issue_receipt(
        req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
        patch_resolution=resolution, data={"ready": True},
    )

    # Same owner + same actor still resolves.
    assert coord.verify_receipt_patch_resolution(
        receipt_id, req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
    ) == resolution

    # A different actor of the same owner must be refused.
    with pytest.raises(PreflightReceiptError, match="操作者"):
        coord.verify_receipt_patch_resolution(
            receipt_id, req, owner_id=alice.resource_owner_id,
            actor_id=other_session.id, elevated=False,
        )

    # Revoked elevation: a receipt issued under elevation fails without it.
    elevated_id, _ = coord.issue_receipt(
        req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=True,
        patch_resolution=resolution, data={"ready": True},
    )
    with pytest.raises(PreflightReceiptError, match="提权"):
        coord.verify_receipt_patch_resolution(
            elevated_id, req, owner_id=alice.resource_owner_id,
            actor_id=alice.id, elevated=False,
        )

    # Tampered signature fails closed.
    tampered_id, _ = coord.issue_receipt(
        req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
        patch_resolution=resolution, data={"ready": True},
    )
    with coord._open_db() as conn:
        conn.execute("UPDATE preflight_receipts SET signature = ? WHERE receipt_id = ?",
                     ("ab" * 32, tampered_id))
        conn.commit()
    with pytest.raises(PreflightReceiptError, match="签名"):
        coord.verify_receipt_patch_resolution(
            tampered_id, req, owner_id=alice.resource_owner_id,
            actor_id=alice.id, elevated=False,
        )

    # Expired receipt fails closed (fresh signature, expired timestamp).
    expired_id, _ = coord.issue_receipt(
        req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
        patch_resolution=resolution, data={"ready": True},
    )
    with coord._open_db() as conn:
        conn.execute("UPDATE preflight_receipts SET expires_at = ? WHERE receipt_id = ?",
                     ("2000-01-01T00:00:00+00:00", expired_id))
        conn.commit()
    with pytest.raises(PreflightReceiptError, match="过期"):
        coord.verify_receipt_patch_resolution(
            expired_id, req, owner_id=alice.resource_owner_id,
            actor_id=alice.id, elevated=False,
        )

    # Runtime-password receipts are never reusable, on either side.
    pw_req = {**req, "build_server_password": "temp-pw"}
    pw_id, _ = coord.issue_receipt(
        pw_req, owner_id=alice.resource_owner_id, actor_id=alice.id, elevated=False,
        patch_resolution=None, data={"ready": True},
    )
    with pytest.raises(PreflightReceiptError, match="密码"):
        coord.verify_receipt_patch_resolution(
            pw_id, pw_req, owner_id=alice.resource_owner_id,
            actor_id=alice.id, elevated=False,
        )


def test_preflight_deduplication_scopes_actor_within_owner(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    alice = _human("alice")
    other = replace(_human("bob"), resource_owner_id=alice.resource_owner_id)
    req = {"test_plan": {"test_type": "CTS"}}
    release = threading.Event()

    def blocked_preflight(_req, **_kw):
        if not release.wait(timeout=10):
            raise RuntimeError("test did not release preflight")
        return {"ready": True}

    service = SimpleNamespace(preflight=blocked_preflight)
    futures = []
    try:
        first, future = coord._start_preflight_task(
            service, req, principal=alice, elevated=False, refresh=False, dedup=True,
        )
        futures.append(future)
        repeated, duplicate = coord._start_preflight_task(
            service, req, principal=alice, elevated=False, refresh=False, dedup=True,
        )
        assert repeated.task_id == first.task_id
        assert duplicate is None
        second, future = coord._start_preflight_task(
            service, req, principal=other, elevated=False, refresh=False, dedup=True,
        )
        futures.append(future)
        assert second.task_id != first.task_id
        assert second.actor_id == other.id
    finally:
        release.set()
        for future in futures:
            assert future is not None
            future.result(timeout=15)


def test_preflight_result_visible_only_after_terminal_success(tmp_path):
    coord = PreflightCoordinator(data_root=tmp_path)
    registry = coord._registry()
    alice = _human("alice")
    owner = alice.resource_owner_id
    task, _ = registry.register(
        "automation_preflight", owner_id=owner, actor_id=alice.id,
    )
    registry.update(task.task_id, status="running", owner_id=owner, execution=task.execution)
    # Simulate the publication window between the separate durable stores.
    receipt = "pfr-pending"
    data = {"ready": True, "preflight_receipt_id": receipt}
    coord._store_task_result(task.task_id, owner, receipt, data)

    pending = coord.get_preflight_task(task.task_id, owner_id=owner)
    assert pending["status"] == "running"
    assert not pending["receipt_id"]
    assert not (pending.get("result") or {}).get("preflight_receipt_id")

    registry.update(
        task.task_id, status="completed", progress=100,
        owner_id=owner, execution=task.execution,
    )
    completed = coord.get_preflight_task(task.task_id, owner_id=owner)
    assert completed["receipt_id"] == receipt
    assert completed["result"] == data
    assert coord.cancel_preflight_task(task.task_id, owner_id=owner)["status"] == "completed"
    assert coord._peek_cancel_flag(task.task_id) is None
