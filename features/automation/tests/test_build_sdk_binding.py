"""profile 的 build.sdk_source_id/sdk_revision 透传 build 服务 pin/recheck 链路。

覆盖四个环节：executor 载荷透传、preflight 存在性校验、retry 保留绑定、
Gerrit 匹配把 profile 的 SDK 绑定写进 run 计划。
"""

import json
from unittest.mock import patch

import pytest

from features.automation.models import AutomationRunCreateRequest
from features.automation.repository import AutomationStore
from features.automation.service import AutomationService
from tests.support.cluster_doubles import service_double


class FakeBuildService:
    """捕获编译提交和预检请求。"""

    def __init__(self):
        self.payloads = []

    def create_job(self, payload, start=True):
        self.payloads.append(dict(payload))
        return {"id": "job-1", "status": "queued"}

    def validate_definition(self, server_id, template_id, parameters, *, sdk_source_id, patch_requested):
        from features.build import BuildExecutionError

        assert (server_id, template_id, patch_requested) == ("srv-1", "tpl-1", False)
        if sdk_source_id != "sdk-real":
            raise BuildExecutionError(f"Unknown SDK source: {sdk_source_id}")


def _online_cluster():
    class Repository:
        @staticmethod
        def list_suites():
            return [{
                "worker_id": "worker-1", "available": True,
                "suite_type": "CTS", "suite_version": "17_r1",
                "suite_key": "CTS:17_r1", "tools_path": "/suite/tools",
                "last_scanned_at": "2026-07-13T00:00:00Z",
            }]

        @staticmethod
        def get_worker(worker_id):
            return {"id": worker_id, "status": "online"}

        @staticmethod
        def list_devices(worker_id):
            return [{"id": f"{worker_id}:ABC", "serial": "ABC", "state": "available"}]

    return service_double(
        effective_enabled=True,
        repository=Repository(),
        has_command_agent=lambda _worker_id: True,
        list_workers=lambda: [{
            "id": "worker-1", "status": "online",
            "running_jobs": 0, "max_jobs": 1,
            "disk_free_gb": 100, "memory_available_gb": 32,
        }],
    )


def _preflight_request(sdk_source_id):
    return {
        "devices": ["ABC"],
        "test_plan": {
            "worker_id": "worker-1",
            "test_type": "CTS",
            "flash": {"mode": "skip"},
            "build": {
                "server_id": "srv-1",
                "template_id": "tpl-1",
                "sdk_source_id": sdk_source_id,
            },
        },
    }


def test_ssh_build_payload_carries_sdk_binding():
    from features.automation.executors import HttpAutomationExecutor

    run = {
        "id": "run-gerrit-1",
        "source_type": "gerrit_webhook",
        "created_by": "owner-1",
        "test_plan_json": json.dumps({"build": {
            "server_id": "srv-1",
            "template_id": "tpl-1",
            "sdk_source_id": "sdk-mainline",
            "sdk_revision": "android16-release",
        }}),
    }
    fake = FakeBuildService()
    with patch("features.build.get_build_service", return_value=fake):
        result = HttpAutomationExecutor().trigger_build(run)

    assert result["success"] is True
    payload = fake.payloads[0]
    assert payload["sdk_source_id"] == "sdk-mainline"
    assert payload["sdk_revision"] == "android16-release"
    assert payload["automation_run_id"] == "run-gerrit-1"


def test_ssh_build_payload_defaults_sdk_binding_to_empty():
    """未配置 SDK 绑定时载荷为空串，不改变现网行为。"""
    from features.automation.executors import HttpAutomationExecutor

    run = {
        "id": "run-plain",
        "source_type": "manual",
        "created_by": "owner-1",
        "test_plan_json": json.dumps({
            "build": {"server_id": "srv-1", "template_id": "tpl-1"},
        }),
    }
    fake = FakeBuildService()
    with patch("features.build.get_build_service", return_value=fake):
        result = HttpAutomationExecutor().trigger_build(run)

    assert result["success"] is True
    assert fake.payloads[0]["sdk_source_id"] == ""
    assert fake.payloads[0]["sdk_revision"] == ""


def test_preflight_rejects_unknown_sdk_source(tmp_path):
    service = AutomationService(
        store=AutomationStore(tmp_path / "automation.sqlite3"),
        profiles_path=tmp_path / "profiles.json",
        cluster_provider=_online_cluster,
    )
    with (
        patch("features.build.get_build_service", return_value=FakeBuildService()),
        pytest.raises(ValueError, match="Unknown SDK source: sdk-ghost"),
    ):
        service.preflight(_preflight_request("sdk-ghost"))


def test_preflight_accepts_known_sdk_source(tmp_path):
    service = AutomationService(
        store=AutomationStore(tmp_path / "automation.sqlite3"),
        profiles_path=tmp_path / "profiles.json",
        cluster_provider=_online_cluster,
    )
    with patch("features.build.get_build_service", return_value=FakeBuildService()):
        result = service.preflight(_preflight_request("sdk-real"))

    assert result["ready"] is True


def test_retry_keeps_sdk_binding_in_plan(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    run = AutomationRunCreateRequest(
        profile_id="nightly", project="rk3576", devices=["ABC"],
        test_plan={"test_type": "CTS", "build": {
            "server_id": "srv-1",
            "template_id": "tpl-1",
            "sdk_source_id": "sdk-mainline",
        }},
    ).to_run_dict("run-sdk-1")
    run.update(created_by="alice", status="completed", created_at="2026-10-31T00:00:00Z")
    original = store.create_run(run)

    service = AutomationService(
        store=store, profiles_path=tmp_path / "profiles.json",
    )
    retried = service.retry_run(original["id"])

    assert json.loads(retried["test_plan_json"])["build"]["sdk_source_id"] == "sdk-mainline"


def test_gerrit_profile_build_sdk_binding_flows_into_run_request():
    from features.automation.profiles import normalize_gerrit_event

    service = object.__new__(AutomationService)
    event = normalize_gerrit_event({
        "type": "patchset-created",
        "change": {
            "project": "rk3576_android16",
            "branch": "master",
            "number": "123",
            "subject": "Fix GMS",
            "owner": {"email": "dev@rock-chips.com"},
        },
        "patchSet": {"number": "7", "revision": "abcdef"},
    })
    profile = {
        "id": "p1",
        "enabled": True,
        "gerrit": {"project_regex": "rk3576.*"},
        "build": {
            "server_id": "srv-1",
            "template_id": "tpl-1",
            "sdk_source_id": "sdk-mainline",
        },
    }

    request = service._run_request_from_gerrit_event(event, profile)

    assert request.test_plan["build"]["sdk_source_id"] == "sdk-mainline"
    assert request.test_plan["build"]["template_id"] == "tpl-1"
