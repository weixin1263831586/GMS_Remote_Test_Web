"""Automation executor interface and deterministic dry-run adapter."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Protocol


class AutomationExecutor(Protocol):
    def trigger_build(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def poll_build(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def select_artifact(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def resolve_firmware_share(
        self, run: dict[str, Any], *, on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def select_devices(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def flash(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def flash_partitions(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def prepare_bootloader(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def verify_partition_environment(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def verify_post_flash(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def connect_wifi(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def start_test(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def poll_test(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def cancel(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def collect_report(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def analyze_report(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def report_result(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def release_resources(self, run: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class StubAutomationExecutor:
    """Deterministic executor for orchestration tests and dry runs."""

    def __init__(self, fail_stage: str = ""):
        self.fail_stage = fail_stage

    def release_resources(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("release_resources", {"released": True})

    def _result(self, stage: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_stage == stage:
            return {"success": False, "error": f"{stage} failed by stub"}
        return {"success": True, **payload}

    def select_devices(self, run: dict[str, Any]) -> dict[str, Any]:
        devices = json.loads(run.get("devices_json") or "[]")
        return self._result("select_devices", {"devices": devices})

    def trigger_build(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("trigger_build", {
            "jenkins_queue_url": f"stub://jenkins/queue/{run.get('id', 'run')}",
            "jenkins_build_number": "1",
            "jenkins_build_url": f"stub://jenkins/{run.get('jenkins_job', 'job')}/1/",
        })

    def poll_build(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("poll_build", {
            "building": False,
            "result": "SUCCESS",
            "jenkins_build_number": run.get("jenkins_build_number") or "1",
            "jenkins_build_url": run.get("jenkins_build_url")
            or f"stub://jenkins/{run.get('jenkins_job', 'job')}/1/",
        })

    def select_artifact(self, run: dict[str, Any]) -> dict[str, Any]:
        job = run.get("jenkins_job", "job")
        number = run.get("jenkins_build_number") or "1"
        return self._result("select_artifact", {
            "artifact_url": f"stub://jenkins/{job}/{number}/update.img",
            "artifact_path": run.get("artifact_path", ""),
        })

    def resolve_firmware_share(
        self, run: dict[str, Any], *, on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        return self._result("resolve_firmware_share", {
            "artifact_url": "", "artifact_path": run.get("artifact_path") or "/stub/firmware-share/update.img",
        })

    def flash(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("flash", {"artifact_path": run.get("artifact_path", "")})

    def flash_partitions(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("flash_partitions", {})

    def prepare_bootloader(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("prepare_bootloader", {})

    def verify_partition_environment(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("verify_partition_environment", {"verified": True})

    def verify_post_flash(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("verify_post_flash", {"verified": True})

    def connect_wifi(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("connect_wifi", {"verified": True})

    def start_test(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result(
            "start_test",
            {"test_plan": json.loads(run.get("test_plan_json") or "{}")},
        )

    def poll_test(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("poll_test", {"running": False})

    def cancel(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("cancel", {"cancelled": True})

    def collect_report(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result(
            "collect_report", {"report_timestamp": f"stub_report_{run['id']}"}
        )

    def analyze_report(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("analyze_report", {"summary": {"total": 1, "fail": 0}})

    def report_result(self, run: dict[str, Any]) -> dict[str, Any]:
        return self._result("report_result", {
            "comment": (
                f"Automation run {run['id']} completed. "
                f"Report: {run.get('report_timestamp', '')}"
            ),
        })
