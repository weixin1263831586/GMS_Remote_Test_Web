"""Failure triage, patch guardrails, diffing, flaky detection, and incremental build mapping.

Pure domain logic for failure triage & anti-cheat validation, run-to-run diffing
& convergence decisions, and modified-path incremental build/flash mapping &
flaky quarantine.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any


ENVIRONMENT_FAILURE_RUN_STATUSES = frozenset({
    "artifact_missing",
    "flash_failed",
    "aoa_failed",
    "wifi_failed",
})

BUILD_FAILURE_RUN_STATUSES = frozenset({
    "jenkins_failed",
})

_ENV_ERROR_PATTERNS = (
    re.compile(r"\bdevice\s+(?:not\s+found|offline|unauthorized)\b", re.IGNORECASE),
    re.compile(r"\badb\s+(?:error|timeout|disconnected|connection\s+reset)\b", re.IGNORECASE),
    re.compile(r"\b(?:fastboot|usbip|aoa)\s+(?:failed|timeout|error)\b", re.IGNORECASE),
    re.compile(r"\bwifi\s+(?:connect|verification)\s+failed\b", re.IGNORECASE),
    re.compile(r"\bno\s+space\s+left\s+on\s+device\b", re.IGNORECASE),
)

_VOLATILE_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_VOLATILE_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_VOLATILE_PID_RE = re.compile(r"\b(?:pid|tid|uid|port|elapsed|duration|timeout)\s*[=:]\s*\d+\b", re.IGNORECASE)
_VOLATILE_NUM_RE = re.compile(r"\b\d{5,}\b")
_JAVA_CLASS_RE = re.compile(r"\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){2,}\.[A-Z][A-Za-z0-9_$]*)\b")

# Anti-cheat rules: prevent autonomous patches from bypassing CTS/VTS/GTS/STS
# assertions or weakening platform security posture.
_FORBIDDEN_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:cts|vts|gts|sts|xts|testcases)/|(?:Test|Tests)\.(?:java|kt|cc|cpp)$",
    re.IGNORECASE,
)

_FORBIDDEN_ADDED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("selinux_permissive", re.compile(r"\b(?:setenforce\s+0|androidboot\.selinux=permissive|permissive\s+[a-z0-9_]+;)\b", re.IGNORECASE)),
    ("debuggable_bypass", re.compile(r"\bro\.debuggable\s*[:=]\s*1\b", re.IGNORECASE)),
    ("test_ignore_annotation", re.compile(r"^\s*@(?:Ignore|Disabled|Suppress)\b")),
    ("assume_false_bypass", re.compile(r"\bAssume\.assume(?:True\s*\(\s*false|False\s*\(\s*true)\b")),
    ("security_check_bypass", re.compile(r"\b(?:checkCallingOrSelfPermission|enforceCallingPermission)\b.*//.*(?:bypass|skip|hack)", re.IGNORECASE)),
)

# Android SDK path prefixes -> minimal incremental build & flash mapping.
_PATH_PARTITION_RULES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (
        ("vendor_dlkm/", "kernel/modules/vendor_dlkm/"),
        "vendor_dlkmimage",
        "vendor_dlkm",
        "vendor_dlkm",
    ),
    (
        ("system_dlkm/", "kernel/modules/system_dlkm/"),
        "system_dlkmimage",
        "system_dlkm",
        "system_dlkm",
    ),
    (
        ("init_boot/",),
        "init_bootimage",
        "init_boot",
        "init_boot",
    ),
    (
        ("vendor_boot/",),
        "vendor_bootimage",
        "vendor_boot",
        "vendor_boot",
    ),
    (
        ("kernel/", "common/", "drivers/", "arch/"),
        "bootimage",
        "boot",
        "kernel_boot",
    ),
    (
        ("system/sepolicy/", "device/rockchip/common/sepolicy/"),
        "systemimage",
        "system",
        "sepolicy",
    ),
    (
        ("hardware/", "vendor/", "device/", "hal/"),
        "vendorimage",
        "vendor",
        "vendor_hal",
    ),
    (
        ("frameworks/", "packages/", "system/", "art/", "libcore/", "bionic/"),
        "systemimage",
        "system",
        "framework_system",
    ),
)

_GKI_KERNEL_PREFIXES: tuple[str, ...] = ("kernel/", "common/", "drivers/", "arch/")
_GRF_VENDOR_SEPOLICY_PREFIXES: tuple[str, ...] = (
    "device/rockchip/common/sepolicy/vendor/",
    "vendor/rockchip/common/sepolicy/",
)


def canonical_case_key(module: str, test_class: str, test_name: str) -> str:
    mod = str(module or "UNKNOWN_MODULE").strip()
    cls = str(test_class or "").strip()
    name = str(test_name or "unknown_test").strip()
    if cls and name and not name.startswith(cls):
        return f"{mod}::{cls}#{name}"
    return f"{mod}::{name or cls}"


def extract_failed_cases(report_payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extract normalized failed test case entries from a stored TestReportDB payload."""
    if not isinstance(report_payload, dict):
        return []

    raw_items: list[dict[str, Any]] = []
    for key in ("failures", "failed_tests", "failed_cases"):
        entries = report_payload.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    raw_items.append(entry)

    if not raw_items:
        modules = report_payload.get("modules")
        if isinstance(modules, list):
            for mod in modules:
                if not isinstance(mod, dict):
                    continue
                mod_name = str(mod.get("name") or mod.get("module") or "").strip()
                abi = str(mod.get("abi") or "").strip()
                for case in mod.get("test_cases") or mod.get("cases") or []:
                    if not isinstance(case, dict):
                        continue
                    result = str(case.get("result") or case.get("status") or "").strip().lower()
                    if result in {"fail", "failed", "error"}:
                        merged = dict(case)
                        merged.setdefault("module", mod_name)
                        if abi:
                            merged.setdefault("abi", abi)
                        raw_items.append(merged)

    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_items):
        module = str(item.get("module") or item.get("module_name") or "UNKNOWN_MODULE").strip()
        test_class = str(item.get("test_class") or item.get("class_name") or item.get("class") or "").strip()
        test_name = str(item.get("test_name") or item.get("name") or item.get("case_name") or f"case_{idx}").strip()
        if "#" in test_name and not test_class:
            cls_part, method_part = test_name.split("#", 1)
            test_class, test_name = cls_part.strip(), method_part.strip()
        case_key = canonical_case_key(module, test_class, test_name)
        if case_key in seen_keys:
            continue
        seen_keys.add(case_key)
        error_msg = str(item.get("error_message") or item.get("message") or item.get("error") or "").strip()
        stack_trace = str(item.get("stack_trace") or item.get("stacktrace") or item.get("details") or "").strip()
        normalized.append({
            "case_key": case_key,
            "module": module,
            "test_class": test_class,
            "test_name": test_name,
            "abi": str(item.get("abi") or "").strip(),
            "error_message": error_msg[:2000],
            "stack_trace": stack_trace[:4000],
        })
    return normalized


def normalize_error_signature(error_message: str, stack_trace: str = "") -> str:
    """Normalize a failure message/stack into a stable clustering signature."""
    primary = (error_message or "").strip().splitlines()[0] if error_message else ""
    if not primary and stack_trace:
        primary = stack_trace.strip().splitlines()[0]
    cleaned = _VOLATILE_TS_RE.sub("<TS>", primary)
    cleaned = _VOLATILE_HEX_RE.sub("<HEX>", cleaned)
    cleaned = _VOLATILE_PID_RE.sub("<ID>", cleaned)
    cleaned = _VOLATILE_NUM_RE.sub("<NUM>", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:220] or "unknown_error"


def _extract_class_hints(error_message: str, stack_trace: str, test_class: str) -> list[str]:
    hints: list[str] = []
    if test_class:
        hints.append(test_class)
    for text in (error_message, stack_trace):
        for match in _JAVA_CLASS_RE.findall(text or ""):
            if match not in hints:
                hints.append(match)
            if len(hints) >= 8:
                return hints
    return hints


def _is_environment_error_text(text: str) -> bool:
    if not text:
        return False
    return any(pattern.search(text) for pattern in _ENV_ERROR_PATTERNS)


def cluster_report_failures(
    report_payload: dict[str, Any] | None,
    *,
    run: dict[str, Any] | None = None,
    flaky_cases: set[str] | list[str] | None = None,
    exempted_cases: set[str] | list[str] | None = None,
) -> dict[str, Any]:
    """Triage and cluster failed cases from an automation run and its report.

    Separates infrastructure/environment failures and build failures from
    actionable code failures so autonomous agents never edit SDK code for
    device/network glitches.
    """
    run = run or {}
    run_status = str(run.get("status") or "").strip().lower()
    run_error = str(run.get("error") or "").strip()

    if run_status in BUILD_FAILURE_RUN_STATUSES:
        return {
            "triage_kind": "build_failure",
            "environment_reason": run_error or f"Build stage failed ({run_status})",
            "total_failures": 0,
            "actionable_failures": 0,
            "flaky_filtered_count": 0,
            "exempted_filtered_count": 0,
            "clusters": [],
            "failed_case_keys": [],
            "failed_modules": [],
        }

    if run_status in ENVIRONMENT_FAILURE_RUN_STATUSES or (
        run_status != "completed" and _is_environment_error_text(run_error)
    ):
        return {
            "triage_kind": "environment_failure",
            "environment_reason": run_error or f"Device/environment stage failed ({run_status})",
            "total_failures": 0,
            "actionable_failures": 0,
            "flaky_filtered_count": 0,
            "exempted_filtered_count": 0,
            "clusters": [],
            "failed_case_keys": [],
            "failed_modules": [],
        }

    all_cases = extract_failed_cases(report_payload)
    flaky_set = set(flaky_cases or ())
    exempt_set = set(exempted_cases or ())

    actionable: list[dict[str, Any]] = []
    flaky_filtered = 0
    exempted_filtered = 0
    env_error_cases = 0

    for case in all_cases:
        key = case["case_key"]
        if key in exempt_set:
            exempted_filtered += 1
            continue
        if key in flaky_set:
            flaky_filtered += 1
            continue
        if _is_environment_error_text(case.get("error_message", "")):
            env_error_cases += 1
        actionable.append(case)

    if not all_cases and run_status and run_status != "completed":
        return {
            "triage_kind": "environment_failure",
            "environment_reason": run_error or f"Run ended with status '{run_status}' without a failure report",
            "total_failures": 0,
            "actionable_failures": 0,
            "flaky_filtered_count": 0,
            "exempted_filtered_count": 0,
            "clusters": [],
            "failed_case_keys": [],
            "failed_modules": [],
        }

    if not actionable:
        return {
            "triage_kind": "passed",
            "environment_reason": "",
            "total_failures": len(all_cases),
            "actionable_failures": 0,
            "flaky_filtered_count": flaky_filtered,
            "exempted_filtered_count": exempted_filtered,
            "clusters": [],
            "failed_case_keys": [],
            "failed_modules": [],
        }

    if env_error_cases == len(actionable) and env_error_cases > 0:
        return {
            "triage_kind": "environment_failure",
            "environment_reason": actionable[0].get("error_message") or "All failures match device/environment errors",
            "total_failures": len(all_cases),
            "actionable_failures": 0,
            "flaky_filtered_count": flaky_filtered,
            "exempted_filtered_count": exempted_filtered,
            "clusters": [],
            "failed_case_keys": [],
            "failed_modules": [],
        }

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for case in actionable:
        sig = normalize_error_signature(case.get("error_message", ""), case.get("stack_trace", ""))
        grouped.setdefault((case["module"], sig), []).append(case)

    clusters: list[dict[str, Any]] = []
    for (module, signature), cases in grouped.items():
        digest = hashlib.sha256(f"{module}\n{signature}".encode()).hexdigest()[:12]
        sample = cases[0]
        class_hints = _extract_class_hints(
            sample.get("error_message", ""),
            sample.get("stack_trace", ""),
            sample.get("test_class", ""),
        )
        clusters.append({
            "cluster_id": f"clu_{digest}",
            "module": module,
            "signature": signature,
            "count": len(cases),
            "priority_score": len(cases) * 10 + (5 if class_hints else 0),
            "sample_error": sample.get("error_message", "")[:600],
            "sample_stack_trace": sample.get("stack_trace", "")[:1500],
            "class_hints": class_hints,
            "case_keys": [c["case_key"] for c in cases],
            "sample_cases": [
                {
                    "case_key": c["case_key"],
                    "test_class": c["test_class"],
                    "test_name": c["test_name"],
                }
                for c in cases[:10]
            ],
        })

    clusters.sort(key=lambda item: (-item["priority_score"], item["module"], item["cluster_id"]))
    failed_case_keys = sorted({c["case_key"] for c in actionable})
    failed_modules = sorted({c["module"] for c in actionable if c["module"]})

    return {
        "triage_kind": "code_failure",
        "environment_reason": "",
        "total_failures": len(all_cases),
        "actionable_failures": len(actionable),
        "flaky_filtered_count": flaky_filtered,
        "exempted_filtered_count": exempted_filtered,
        "clusters": clusters,
        "failed_case_keys": failed_case_keys,
        "failed_modules": failed_modules,
    }


def _clean_diff_path(raw_path: str) -> str:
    value = raw_path.strip().split("\t", 1)[0].strip()
    if value in {"/dev/null", ""}:
        return ""
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value


def validate_patch_proposal(
    unified_diff: str,
    *,
    allowed_path_prefixes: list[str] | None = None,
    anti_cheat_enabled: bool = True,
    max_files: int = 20,
    max_changed_lines: int = 1200,
) -> dict[str, Any]:
    """Parse and validate a unified diff against security, allowlist, and anti-cheat rules."""
    text = str(unified_diff or "")
    violations: list[str] = []
    warnings: list[str] = []
    touched_files: list[str] = []
    added_lines = 0
    deleted_lines = 0
    has_hunk = False

    if not text.strip():
        return {
            "valid": False,
            "violations": ["empty_patch: unified diff is empty"],
            "warnings": [],
            "touched_files": [],
            "added_lines": 0,
            "deleted_lines": 0,
            "allowlist_matched": False,
        }

    current_file = ""
    for line in text.splitlines():
        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            violations.append("binary_patch_forbidden: binary diffs are not permitted")
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            path = _clean_diff_path(line[4:])
            if path:
                pure = PurePosixPath(path)
                if pure.is_absolute() or ".." in pure.parts:
                    violations.append(f"path_traversal: invalid diff path '{path}'")
                else:
                    if path not in touched_files:
                        touched_files.append(path)
                    if line.startswith("+++ "):
                        current_file = path
            continue
        if line.startswith("@@ "):
            has_hunk = True
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_lines += 1
            body = line[1:]
            if anti_cheat_enabled:
                for rule_name, pattern in _FORBIDDEN_ADDED_PATTERNS:
                    if pattern.search(body):
                        violations.append(
                            f"anti_cheat:{rule_name}: forbidden pattern in '{current_file or '<unknown>'}'"
                        )
        elif line.startswith("-") and not line.startswith("---"):
            deleted_lines += 1

    if not touched_files or not has_hunk:
        violations.append("malformed_diff: unified diff must contain file headers (---/+++) and @@ hunks")

    if len(touched_files) > max_files:
        violations.append(f"patch_too_wide: touches {len(touched_files)} files (max {max_files})")

    if added_lines + deleted_lines > max_changed_lines:
        violations.append(
            f"patch_too_large: {added_lines + deleted_lines} changed lines (max {max_changed_lines})"
        )

    if anti_cheat_enabled:
        for path in touched_files:
            if _FORBIDDEN_TEST_PATH_RE.search(path):
                violations.append(f"anti_cheat:test_suite_modification: cannot modify test file '{path}'")

    prefixes = [p.strip().lstrip("/") for p in (allowed_path_prefixes or []) if p and p.strip()]
    allowlist_matched = True
    if prefixes:
        outside = [
            path for path in touched_files
            if not any(path == pref or path.startswith(pref.rstrip("/") + "/") for pref in prefixes)
        ]
        if outside:
            allowlist_matched = False
            warnings.append(
                f"outside_allowlist: paths outside auto-approve prefixes: {', '.join(outside[:5])}"
            )

    # Deduplicate violations preserving order
    deduped_violations = list(dict.fromkeys(violations))
    return {
        "valid": len(deduped_violations) == 0,
        "violations": deduped_violations,
        "warnings": warnings,
        "touched_files": touched_files,
        "added_lines": added_lines,
        "deleted_lines": deleted_lines,
        "allowlist_matched": allowlist_matched and len(deduped_violations) == 0,
    }


def plan_incremental_strategy(
    touched_files: list[str] | None,
    *,
    sdk_layout: str = "standard",
) -> dict[str, Any]:
    """Map touched SDK file paths to minimal incremental build & flash targets.

    ``sdk_layout`` supports:
    - ``"standard"``: traditional single-SDK partition mapping (default).
    - ``"gki"``: Android GKI layout where kernel/driver edits also require
      ``vendor_boot`` alongside ``boot``.
    - ``"grf_ssi"`` / ``"dual_sdk"``: GRF+SSI split layout where vendor
      sepolicy edits target ``vendorimage``/``vendor`` instead of ``system``.
    """
    files = [str(f or "").strip().lstrip("/") for f in (touched_files or []) if str(f or "").strip()]
    layout = str(sdk_layout or "standard").strip().lower()
    if not files:
        return {
            "clean_mode": "incremental",
            "build_targets": ["full_incremental"],
            "flash_partitions": ["full"],
            "strategy_label": "full_incremental",
            "full_flash_required": True,
            "sdk_layout": layout,
            "reasoning": "No touched files declared; using full incremental build and standard flash.",
        }

    targets: list[str] = []
    partitions: list[str] = []
    labels: list[str] = []
    unmatched: list[str] = []

    def _add(target: str, partition: str, label: str) -> None:
        if target not in targets:
            targets.append(target)
        if partition not in partitions:
            partitions.append(partition)
        if label not in labels:
            labels.append(label)

    for path in files:
        matched = False
        if layout in {"grf_ssi", "dual_sdk"} and any(
            path.startswith(prefix) for prefix in _GRF_VENDOR_SEPOLICY_PREFIXES
        ):
            _add("vendorimage", "vendor", "vendor_sepolicy")
            matched = True
        elif layout in {"gki", "grf_ssi", "dual_sdk"} and any(
            path.startswith(prefix) for prefix in _GKI_KERNEL_PREFIXES
        ):
            _add("bootimage", "boot", "kernel_boot")
            _add("vendor_bootimage", "vendor_boot", "gki_vendor_boot")
            matched = True
        if not matched:
            for prefixes, target, partition, label in _PATH_PARTITION_RULES:
                if any(path.startswith(prefix) for prefix in prefixes):
                    _add(target, partition, label)
                    matched = True
                    break
        if not matched:
            unmatched.append(path)

    if unmatched or not partitions:
        return {
            "clean_mode": "incremental",
            "build_targets": targets or ["full_incremental"],
            "flash_partitions": ["full"],
            "strategy_label": "full_incremental_fallback",
            "full_flash_required": True,
            "sdk_layout": layout,
            "reasoning": (
                f"Touched paths include unmapped areas ({', '.join(unmatched[:3])}); "
                "falling back to full incremental build and standard flash."
            ),
        }

    return {
        "clean_mode": "incremental",
        "build_targets": targets,
        "flash_partitions": partitions,
        "strategy_label": "+".join(labels),
        "full_flash_required": False,
        "sdk_layout": layout,
        "reasoning": (
            f"Mapped {len(files)} touched file(s) to minimal incremental target(s) "
            f"{', '.join(targets)} and partition flash {', '.join(partitions)}."
        ),
    }


def select_verification_scope(
    clusters: list[dict[str, Any]],
    *,
    target_cluster_ids: list[str] | None = None,
    phase: str = "targeted",
    max_targeted_cases: int = 50,
) -> dict[str, Any]:
    """Choose the layered verification scope (targeted -> module_regression -> full_regression)."""
    normalized_phase = str(phase or "targeted").strip().lower()
    if normalized_phase == "full_regression":
        return {
            "phase": "full_regression",
            "modules": [],
            "test_cases": [],
            "full_suite": True,
        }

    selected = clusters
    if target_cluster_ids:
        wanted = set(target_cluster_ids)
        filtered = [c for c in clusters if c.get("cluster_id") in wanted]
        if filtered:
            selected = filtered

    modules = sorted({str(c.get("module") or "").strip() for c in selected if c.get("module")})
    if normalized_phase == "module_regression":
        return {
            "phase": "module_regression",
            "modules": modules,
            "test_cases": [],
            "full_suite": False,
        }

    cases: list[str] = []
    for cluster in selected:
        for key in cluster.get("case_keys") or []:
            if key not in cases:
                cases.append(key)
            if len(cases) >= max_targeted_cases:
                break
        if len(cases) >= max_targeted_cases:
            break

    return {
        "phase": "targeted",
        "modules": modules,
        "test_cases": cases,
        "full_suite": False,
    }


def diff_failure_sets(
    baseline_keys: list[str] | set[str],
    current_keys: list[str] | set[str],
    *,
    quarantined_flaky: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Compute Run-to-Run failure diff (fixed / persisting / regressed)."""
    flaky = set(quarantined_flaky or ())
    base_set = set(baseline_keys or ()) - flaky
    curr_set = set(current_keys or ()) - flaky

    fixed = sorted(base_set - curr_set)
    persisting = sorted(base_set & curr_set)
    regressed = sorted(curr_set - base_set)

    return {
        "baseline_count": len(base_set),
        "current_count": len(curr_set),
        "fixed": fixed,
        "fixed_count": len(fixed),
        "persisting": persisting,
        "persisting_count": len(persisting),
        "regressed": regressed,
        "regressed_count": len(regressed),
        "net_delta": len(curr_set) - len(base_set),
    }


def detect_flaky_cases(
    iteration_failure_history: list[list[str]],
    *,
    flip_threshold: int = 2,
) -> list[str]:
    """Identify cases whose pass/fail state oscillates across iterations."""
    if len(iteration_failure_history) < 3 or flip_threshold < 1:
        return []

    sets = [set(items or ()) for items in iteration_failure_history]
    all_cases = set().union(*sets)
    flaky: list[str] = []

    for case in sorted(all_cases):
        states = [case in s for s in sets]
        flips = sum(1 for i in range(1, len(states)) if states[i] != states[i - 1])
        # Oscillated fail -> pass -> fail (or >= flip_threshold transitions)
        if flips >= flip_threshold and any(states) and not all(states):
            flaky.append(case)
    return flaky
