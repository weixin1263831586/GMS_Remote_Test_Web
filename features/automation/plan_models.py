"""Validated schedules and bounded retry policies for human-owned test plans."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from foundation.devices.firmware_flash_policy import validate_staged_firmware_options
from foundation.observability.timestamps import as_utc, next_wall_occurrence, utc_iso


def utc_text(value: datetime) -> str:
    return utc_iso(value, timespec='microseconds', naive_timezone=None)


class RetryPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    max_retries: int = Field(default=0, ge=0, le=5, strict=True)
    delay_seconds: int = Field(default=60, ge=10, le=3600, strict=True)


class PlanSchedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['manual', 'interval', 'daily', 'weekly'] = 'manual'
    timezone: str = Field(default='Asia/Shanghai', max_length=64)
    time: str = '02:00'
    weekdays: list[int] = Field(default_factory=lambda: [0], max_length=7)
    interval_minutes: int = Field(default=1440, ge=5, le=10080, strict=True)

    @model_validator(mode='after')
    def validate_wall_clock(self):
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError('Unknown schedule timezone') from exc
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', self.time):
            raise ValueError('Schedule time must be HH:MM')
        if any(type(day) is not int or not 0 <= day <= 6 for day in self.weekdays):
            raise ValueError('Weekdays must be integers from 0 (Monday) to 6')
        if self.kind == 'weekly' and not self.weekdays:
            raise ValueError('Select at least one weekday')
        self.weekdays = sorted(set(self.weekdays))
        return self

    def next_after(self, now: datetime) -> str:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('Schedule requires a timezone-aware clock')
        if self.kind == 'manual':
            return ''
        if self.kind == 'interval':
            return utc_text(as_utc(now) + timedelta(minutes=self.interval_minutes))
        hour, minute = map(int, self.time.split(':'))
        return utc_text(next_wall_occurrence(
            now, zone=ZoneInfo(self.timezone), clock=time(hour, minute),
            weekdays=self.weekdays if self.kind == 'weekly' else None,
            gap_policy='skip',
        ))


class PlanSettingsRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=100)
    enabled: bool = False
    stop_on_failure: bool = True
    schedule: PlanSchedule = Field(default_factory=PlanSchedule)
    version: int = Field(default=0, ge=0)
    labels: list[str] = Field(default_factory=list, max_length=20)

    @field_validator('labels')
    @classmethod
    def valid_labels(cls, values):
        if any(not value.strip() or len(value) > 64 or any(ord(c) < 32 for c in value) for value in values):
            raise ValueError('Labels must be nonempty text of at most 64 characters')
        return sorted(set(value.strip() for value in values))


class TestPlanRequest(PlanSettingsRequest):
    runs: list[dict[str, Any]] = Field(min_length=1, max_length=20)


def workflow_wifi_ssid(plan: dict) -> str:
    """A workflow refers to the configured network, never carries its credential."""
    wifi = plan.get('wifi')
    if wifi is None:
        return ''
    if not isinstance(wifi, dict) or set(wifi) != {'ssid'}:
        raise ValueError('test_plan.wifi must contain only the configured SSID')
    ssid = wifi.get('ssid')
    if (not isinstance(ssid, str) or not ssid or len(ssid.encode('utf-8')) > 32
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in ssid)):
        raise ValueError('Invalid configured Wi-Fi SSID')
    return ssid


def validate_staged_flash_plan(plan: dict) -> None:
    """Fail closed when an ATS plan requests a different flash transport.

    ATS executes the shared Cluster full-image staging contract. Erasure
    requires the separate human-elevated local USB path; GKI selection is
    specific to GSI partition images. Neither may silently become an upgrade.
    """
    flash = plan.get("flash")
    if flash is None:
        flash = {}
    if not isinstance(flash, dict):
        raise ValueError("test_plan.flash must be an object")
    for options in (plan, flash):
        validate_staged_firmware_options(options)


def validate_partition_plan(plan: dict) -> None:
    """Secondary images are not full firmware options; never silently ignore them."""
    environment = plan.get("retry_environment")
    if environment is not None and (not isinstance(environment, dict)
            or set(environment) != {"system_fingerprint", "vendor_fingerprint", "bootloader_locked"}
            or any(not isinstance(value, str) or not value or len(value) > 512 for value in environment.values())
            or environment["bootloader_locked"] not in ("0", "1")):
        raise ValueError("Invalid Retry partition identity")
    gsi = plan.get("gsi")
    bootloader = plan.get("bootloader", "keep")
    if bootloader not in ("keep", "lock", "unlock"):
        raise ValueError("Invalid Bootloader policy")
    if bootloader != "keep" and (plan.get("aoa") or {}).get("mode") != "user_build_recovery":
        raise ValueError("Bootloader state changes require AOA USB debugging recovery")
    if gsi is None:
        return
    if not isinstance(gsi, dict) or set(gsi) - {
        "system_path", "vendor_path", "vendor_from_build", "gki", "system_fingerprint", "sha256",
        "recovery_profile", "recovery",
    }:
        raise ValueError("Invalid GSI partition configuration")
    profile = gsi.get("recovery_profile", "")
    if not isinstance(profile, str) or len(profile) > 128 or any(ord(ch) < 32 for ch in profile):
        raise ValueError("Invalid GSI recovery profile reference")
    if "recovery" in gsi and (not profile or not isinstance(gsi["recovery"], dict)):
        raise ValueError("Invalid frozen GSI recovery configuration")
    paths = [gsi.get(key, "") for key in ("system_path", "vendor_path")]
    auto_vendor = gsi.get("vendor_from_build", False)
    if type(auto_vendor) is not bool:
        raise ValueError("vendor_from_build must be a boolean")
    if auto_vendor:
        build = plan.get("build") or {}
        if paths[1] or not isinstance(build, dict) or not build.get("server_id"):
            raise ValueError("Automatic Vendor Boot requires the same registered build and no manual vendor path")
    if (not any(paths) and not auto_vendor) or any(not isinstance(path, str) or
            (path and (not path.startswith("/") or not path.lower().endswith(".img")
                       or len(path) > 4096 or any(ord(ch) < 32 for ch in path))) for path in paths):
        raise ValueError("GSI requires authorized Controller .img paths")
    if type(gsi.get("gki", True)) is not bool:
        raise ValueError("GKI must be a boolean")
    fingerprint = gsi.get("system_fingerprint", "")
    if not isinstance(fingerprint, str) or len(fingerprint) > 512 or any(ord(ch) < 32 for ch in fingerprint):
        raise ValueError("Invalid GSI System fingerprint")
    if bootloader == "lock":
        raise ValueError("Automatic relocking after partition flashing is not supported")
    if (plan.get("flash") or {}).get("mode") == "skip":
        raise ValueError("GSI requires a base update.img flash")
    has_debug_boot = bool(paths[1] or auto_vendor)
    if not has_debug_boot and (plan.get("aoa") or {}).get("mode") != "user_build_recovery":
        raise ValueError("GSI requires AOA USB debugging recovery after update.img")
    hashes = gsi.get("sha256")
    if hashes is not None and (not isinstance(hashes, dict)
            or set(hashes) != {kind for kind, path in zip(("system", "vendor"), paths) if path}
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                   for value in hashes.values())):
        raise ValueError("Invalid GSI SHA256 identity")


def partition_expected_hashes(plan: dict, state: dict) -> dict:
    """Resolve the frozen partition identity without mutating the input plan."""
    gsi = plan.get("gsi") or {}
    hashes = dict(gsi.get("sha256") or {})
    if gsi.get("vendor_from_build"):
        receipt = state.get("build_receipt") or {}
        vendor = receipt.get("vendor_artifact") or {}
        digest = vendor.get("sha256", "")
        base_digest = receipt.get("artifact_sha256", "")
        if ("vendor" in hashes or not isinstance(digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(base_digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}", base_digest)
                or not receipt.get("job_id") or not vendor.get("path")):
            raise ValueError("Missing sealed same-build Vendor Boot artifact")
        hashes["vendor"] = digest
    return hashes


def validate_test_execution_spec(plan: dict, *, require_suite_path: bool = False) -> None:
    """Validate test execution parameters up front using the shared ExecutionSpec contract."""
    if str(plan.get("test_mode") or "").strip().lower() == "skip":
        return
    test_type = str(plan.get("test_type") or "").strip()
    retry_dir = str(plan.get("retry_dir") or "").strip()
    module = str(plan.get("test_module") or (plan.get("modules") or [""])[0] or "").strip()
    test_case = str(plan.get("test_case") or "").strip()
    local_server = str(plan.get("local_server") or "").strip()
    suite_path = str(plan.get("test_suite") or "").strip()
    if not any((test_type, retry_dir, module, test_case, local_server)) and not require_suite_path:
        return
    from foundation.task_runtime.execution_spec import ExecutionSpecError, build_argv_from_spec

    spec = {
        "test_type": test_type or "cts",
        "suite_path": suite_path or ("" if require_suite_path else "/GMS-Suite/placeholder/tools"),
        "module": module,
        "test_case": test_case,
        "retry_dir": retry_dir,
        "devices": ["placeholder-device"],
        "local_server": local_server,
    }
    try:
        build_argv_from_spec(spec)
    except ExecutionSpecError as exc:
        raise ValueError(exc.detail) from exc


def validate_persisted_execution_plan(plan: dict) -> RetryPolicy:
    """Use the same execution option contract for new and stored runs."""
    from features.automation.stage_retry import validate_stage_retries
    from foundation.tradefed.execution_options import validate_execution_options

    if not isinstance(plan, dict):
        raise ValueError("test_plan must be an object")
    policy = RetryPolicy.model_validate(plan.get("retry_policy") or {})
    validate_staged_flash_plan(plan)
    validate_partition_plan(plan)
    validate_stage_retries(plan)
    validate_execution_options(plan)
    validate_test_execution_spec(plan)
    workflow_wifi_ssid(plan)
    return policy
