"""Shared stage retry budgets and ATS reconciliation contract."""

import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from features.automation.orchestrator import AutomationOrchestrator
from features.automation.stage_retry import (
    BoundedStageRetryPolicy,
    retry_policy_for,
    validate_stage_retries,
)


def _run(stage="wifi_connecting", policy=None, checkpoint=None):
    plan = {"stage_retries": policy} if policy is not None else {}
    return {
        "id": "run-1",
        "status": stage,
        "lease_owner": "fenced-1",
        "test_plan_json": json.dumps(plan),
        "result_json": json.dumps(checkpoint or {}),
    }


def test_shared_policy_is_strictly_bounded():
    policy = BoundedStageRetryPolicy(3, 10, True)
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    assert (policy.next_at(now, attempts=1) - now).total_seconds() == 10
    assert policy.next_at(now, attempts=3) is None
    for attempts, seconds in [(0, 10), (61, 10), (True, 10), (1, 0), (1, 3601), (1, False)]:
        with pytest.raises(ValueError):
            BoundedStageRetryPolicy(attempts, seconds)


def test_ats_stage_defaults_keep_historical_budgets_and_fencing_policy():
    assert retry_policy_for(_run("artifact_fetching")) == BoundedStageRetryPolicy(3, 30)
    assert retry_policy_for(_run("jenkins_building")) == BoundedStageRetryPolicy(6, 30, True)
    assert retry_policy_for(_run("wifi_connecting")) == BoundedStageRetryPolicy(3, 10, True)
    assert retry_policy_for(_run("report_collecting")) == BoundedStageRetryPolicy(60, 10)


def test_stage_limits_cannot_weaken_reconciliation_or_increase_safe_budget():
    configured = {"wifi_connecting": {"max_attempts": 2, "delay_seconds": 25}}
    validate_stage_retries({"stage_retries": configured})
    assert retry_policy_for(_run(policy=configured)) == BoundedStageRetryPolicy(2, 25, True)
    for invalid in (
        [],
        {"flash": {"max_attempts": 2}},
        {"wifi_connecting": {"max_attempts": 4}},
        {"wifi_connecting": {"max_attempts": True}},
        {"wifi_connecting": {"delay_seconds": 0}},
        {"wifi_connecting": {"reconcile_on_exhaustion": False}},
    ):
        with pytest.raises(ValueError):
            validate_stage_retries({"stage_retries": invalid})


def test_durable_ats_stage_checkpoint_uses_shared_policy():
    store = Mock()
    store.update_run_if_status.return_value = ({"id": "run-1", "status": "wifi_connecting"}, True)
    orchestrator = AutomationOrchestrator(store, Mock())
    result = orchestrator._retry_stage(
        _run(policy={"wifi_connecting": {"max_attempts": 2, "delay_seconds": 20}}),
        {"success": False, "retry": True, "error": "temporarily offline"},
        "wifi_failed",
    )
    assert result["status"] == "wifi_connecting"
    updates = store.update_run_if_status.call_args.kwargs
    assert updates["expected_lease_owner"] == "fenced-1"
    assert updates["not_before"]
    checkpoint = json.loads(updates["result_json"])["stage_retry"]
    assert checkpoint["stage"] == "wifi_connecting"
    assert checkpoint["attempts"] == 1
    assert checkpoint["next_at"] == updates["not_before"]


def test_retry_exhaustion_requires_reconciliation_on_wifi():
    orchestrator = AutomationOrchestrator(Mock(), Mock())
    orchestrator._fail = Mock(return_value={"status": "wifi_failed"})
    result = orchestrator._retry_stage(
        _run(policy={"wifi_connecting": {"max_attempts": 1}}),
        {"success": False, "retry": True, "error": "no confirmation"},
        "wifi_failed",
    )
    assert result["status"] == "wifi_failed"
    payload = orchestrator._fail.call_args.args[3]
    assert payload["reconcile_required"] is True
    assert payload["retry_exhausted"] is True
    assert payload["attempts"] == 1


def test_stage_retry_configuration_matches_execution_policy():
    from features.automation.stage_retry import stage_retry_configuration

    for stage, config in stage_retry_configuration().items():
        policy = retry_policy_for(_run(stage=stage))
        assert config["max_attempts"] == policy.max_attempts
        assert config["delay_seconds"] == policy.delay_seconds
        assert config["reconcile_on_exhaustion"] == policy.reconcile_on_exhaustion
        validate_stage_retries({"stage_retries": {stage: {"max_attempts": config["max_attempts"],
                                                         "delay_seconds": config["max_delay_seconds"]}}})


def test_progressive_backoff_doubles_until_cap():
    policy = BoundedStageRetryPolicy(6, 10, True, initial_delay_seconds=2)
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    delays = [
        (policy.next_at(now, attempts=attempt) - now).total_seconds()
        for attempt in range(1, 6)
    ]
    assert delays == [2, 4, 8, 10, 10]
    assert policy.next_at(now, attempts=6) is None


def test_http_executor_json_response_returns_failure_on_4xx_json():
    from features.automation.executors import HttpAutomationExecutor

    class _FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

        def raise_for_status(self):
            raise RuntimeError(f"HTTP {self.status_code}")

    executor = HttpAutomationExecutor()
    bad_req = executor._json_response(
        _FakeResp(400, {"success": False, "error": "invalid test_type"})
    )
    assert bad_req["success"] is False
    assert "invalid test_type" in bad_req["error"]
    assert bad_req["status_code"] == 400

    with pytest.raises(RuntimeError, match="HTTP 503"):
        executor._json_response(_FakeResp(503, {"success": False, "error": "unavailable"}))
