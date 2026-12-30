"""Framework-independent ExecutionSpec validation and argv building.

Shared by the Controller (features.cluster.execution_spec wraps it with
FastAPI HTTP errors) and the Worker Agent (worker.runtime rebuilds
argv from the spec instead of trusting Controller-supplied argv).  Keep
this module free of feature and web-framework imports so it can ship with
both deployment trees.
"""

from __future__ import annotations

import os
import re
from typing import Any

from foundation.tradefed.execution_options import validate_execution_options


SUITE_CONFIG_EXTENSIONS = (".configv2", ".config")
SUITE_MODULE_EXTENSIONS = (".apk", ".jar", ".configv2", ".config", ".xml")

_VALID_TEST_TYPES = {"cts", "gsi", "gts", "gts-root", "gts-interactive", "sts", "vts", "apts"}
_TEST_TYPE_ALIASES = {
    "cts-on-gsi": "gsi",
}
_SUITE_TEST_TYPES = {
    "cts": {"cts", "gsi"},
    "gts": {"gts", "gts-root", "gts-interactive", "apts"},
    "sts": {"sts"},
    "vts": {"vts"},
}
_DEVICE_SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
_LOCAL_SERVER_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}@[A-Za-z0-9][A-Za-z0-9.:[\]_-]{0,254}"
)


def normalize_test_type(test_type: str) -> str:
    """Normalize UI/API test type aliases (e.g. CTS-ON-GSI -> gsi) to script tokens."""
    plan = str(test_type or "").strip().lower().replace("_", "-")
    return _TEST_TYPE_ALIASES.get(plan, plan)


def suite_type_for_test(test_type: str) -> str:
    """Return the installed suite family for a test plan."""
    plan = normalize_test_type(test_type)
    return next((suite for suite, plans in _SUITE_TEST_TYPES.items() if plan in plans), plan)


def resolve_gms_auto_script_path(suite_path: str) -> str:
    """Resolve the canonical ``run_GMS_Test_Auto.sh`` path for a suite tools directory."""
    cleaned = str(suite_path or "").strip()
    if not cleaned:
        return "run_GMS_Test_Auto.sh"
    script = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(cleaned))),
        "run_GMS_Test_Auto.sh",
    )
    # Prefer locating the script via a GMS-Suite root when present.
    parts = os.path.normpath(cleaned).split(os.sep)
    try:
        root_index = next(i for i, part in enumerate(parts) if part == "GMS-Suite")
        script = os.path.join(os.sep.join(parts[: root_index + 1]), "run_GMS_Test_Auto.sh")
    except StopIteration:
        pass
    return script


def normalize_retry_dir(retry_dir: str, *, strict: bool = False) -> str:
    """Normalize a retry directory reference to its canonical folder basename."""
    raw = str(retry_dir or "").strip()
    if not raw:
        return ""
    trimmed = raw.rstrip("/\\")
    name = os.path.basename(trimmed.replace("\\", "/"))
    if name in {"", ".", ".."}:
        if strict:
            raise ExecutionSpecError(400, "invalid retry_dir in execution_spec")
        return ""
    return name


def build_device_args(devices: list[str], *, shard_count: int = 0) -> str:
    """Format the ``--device-args`` value shared by real dispatch and UI previews."""
    effective_shards = shard_count or len(devices)
    parts: list[str] = []
    if effective_shards > 1:
        parts.extend(["--shard-count", str(effective_shards)])
    for serial in devices:
        parts.extend(["-s", serial])
    return " ".join(parts)


def find_tradefed_binary_in_dir(
    suite_path: str, *, require_executable: bool = True
) -> str | None:
    """Find a ``*-tradefed`` launcher directly inside ``suite_path``."""
    directory = os.path.realpath(os.path.expanduser(str(suite_path or "").strip()))
    if not directory or not os.path.isdir(directory):
        return None
    for name in sorted(os.listdir(directory), key=str.lower):
        if not name.endswith("-tradefed"):
            continue
        candidate = os.path.join(directory, name)
        if not os.path.isfile(candidate):
            continue
        if require_executable and not os.access(candidate, os.X_OK):
            continue
        return candidate
    return None


class ExecutionSpecError(ValueError):
    """Invalid execution spec; carries the HTTP-style status for callers."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _device_serials(devices: list[str], worker_id: str = "") -> list[str]:
    prefix = f"{worker_id}:" if worker_id else ""
    serials: list[str] = []
    for item in devices:
        serial = str(item or "").strip()
        if prefix and serial.startswith(prefix):
            serial = serial[len(prefix) :]
        if not _DEVICE_SERIAL_RE.fullmatch(serial):
            raise ExecutionSpecError(
                400, f"invalid device serial in execution_spec: {serial}"
            )
        if serial in serials:
            raise ExecutionSpecError(
                400, f"duplicate device in execution_spec: {serial}"
            )
        serials.append(serial)
    return serials


def canonicalize_execution_spec(
    spec: dict,
    *,
    suite_path: str,
    suite_type: str,
    devices: list[str],
    worker_id: str,
) -> dict:
    """Bind a client spec to the suite inventory and leased device request."""
    canonical = dict(spec)
    requested_serials = _device_serials(list(canonical.get("devices") or []), worker_id)
    leased_serials = _device_serials(devices, worker_id)
    if not leased_serials:
        raise ExecutionSpecError(409, "execution_spec requires at least one leased device")
    if requested_serials and requested_serials != leased_serials:
        raise ExecutionSpecError(
            409, "execution_spec devices must match the job's leased devices"
        )
    test_type = normalize_test_type(canonical.get("test_type") or "")
    compatible_types = _SUITE_TEST_TYPES.get(str(suite_type or "").lower(), set())
    if compatible_types and test_type not in compatible_types:
        raise ExecutionSpecError(
            409,
            f"execution_spec test_type {test_type} is incompatible with {suite_type}",
        )
    if test_type:
        canonical["test_type"] = test_type
    if "retry_dir" in canonical and canonical.get("retry_dir"):
        canonical["retry_dir"] = normalize_retry_dir(str(canonical["retry_dir"]), strict=True)
    canonical["suite_path"] = suite_path
    canonical["devices"] = leased_serials
    try:
        canonical.update(validate_execution_options(canonical, device_count=len(leased_serials)))
    except ValueError as exc:
        raise ExecutionSpecError(400, str(exc)) from exc
    return canonical


def build_argv_from_spec(spec: dict) -> list[str]:
    """Build a run_GMS_Test_Auto.sh argv from a structured ExecutionSpec."""
    test_type = normalize_test_type(spec.get("test_type") or "")
    if test_type not in _VALID_TEST_TYPES:
        raise ExecutionSpecError(400, f"invalid test_type in execution_spec: {test_type}")
    suite_path = str(spec.get("suite_path") or "").strip()
    if not suite_path:
        raise ExecutionSpecError(400, "suite_path is required in execution_spec")
    script = resolve_gms_auto_script_path(suite_path)
    cmd_parts = [script, test_type]
    retry_dir = str(spec.get("retry_dir") or "").strip()
    module = str(spec.get("module") or "").strip()
    test_case = str(spec.get("test_case") or "").strip()
    raw_filters = spec.get("include_filters") or []
    if not isinstance(raw_filters, list):
        raise ExecutionSpecError(400, "include_filters must be a list in execution_spec")
    include_filters: list[str] = []
    for item in raw_filters:
        token = str(item or "").strip()
        if not token:
            continue
        if len(token) > 512 or token.startswith("-") or any(ord(ch) < 32 for ch in token):
            raise ExecutionSpecError(400, f"invalid include_filter in execution_spec: {token[:80]}")
        if token not in include_filters:
            include_filters.append(token)
    if len(include_filters) > 200:
        raise ExecutionSpecError(400, "too many include_filters in execution_spec (max 200)")
    if retry_dir and (module or test_case or include_filters):
        raise ExecutionSpecError(400, "retry_dir cannot be combined with module, test_case, or include_filters")
    if test_case and not module:
        raise ExecutionSpecError(400, "test_case requires module in execution_spec")
    if retry_dir:
        retry_name = normalize_retry_dir(retry_dir, strict=True)
        cmd_parts.extend(["retry", retry_name])
    else:
        if module:
            cmd_parts.append(module)
        if test_case:
            cmd_parts.append(test_case)
        for flt in include_filters:
            cmd_parts.extend(["--include-filter", flt])
    devices = spec.get("devices") or []
    serials = _device_serials(list(devices))
    if not serials:
        raise ExecutionSpecError(400, "execution_spec requires at least one device")
    try:
        options = validate_execution_options(spec, device_count=len(serials))
    except ValueError as exc:
        raise ExecutionSpecError(400, str(exc)) from exc
    device_args = build_device_args(serials, shard_count=options["shard_count"])
    cmd_parts.extend(["--device-args", device_args, "--test-suite", suite_path])
    local_server = str(spec.get("local_server") or "").strip()
    if local_server:
        if not _LOCAL_SERVER_RE.fullmatch(local_server):
            raise ExecutionSpecError(400, "invalid local_server in execution_spec")
        cmd_parts.extend(["--local-server", local_server])
    if spec.get("copy_remote"):
        if not local_server:
            raise ExecutionSpecError(
                400, "copy_remote requires local_server in execution_spec"
            )
        cmd_parts.append("--copy-remote")
    if spec.get("no_retry"):
        cmd_parts.append("--no-retry")
    return cmd_parts


def build_preview_argv(
    *,
    test_type: str = "",
    suite_path: str = "",
    module: str = "",
    test_case: str = "",
    retry_dir: str = "",
    include_filters: list[str] | None = None,
    devices: list[str] | None = None,
    local_server: str = "",
    shard_count: int = 0,
    preparations: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build a display/preview ``run_GMS_Test_Auto.sh`` argv using the canonical grammar.

    Delegates to :func:`build_argv_from_spec` whenever the spec is complete and valid;
    otherwise renders the same command layout with ``<type>`` / ``<device>`` placeholders
    so UI previews never drift from real Worker dispatch.
    """
    normalized_type = normalize_test_type(test_type)
    cleaned_suite = str(suite_path or "").strip()
    cleaned_module = str(module or "").strip()
    cleaned_case = str(test_case or "").strip()
    cleaned_retry = normalize_retry_dir(retry_dir, strict=False)
    cleaned_filters = [str(item or "").strip() for item in (include_filters or []) if str(item or "").strip()]
    bound_devices = [str(d).strip() for d in (devices or []) if str(d).strip()] or ["<device>"]

    if normalized_type and cleaned_suite:
        preview_spec: dict[str, Any] = {
            "test_type": normalized_type,
            "suite_path": cleaned_suite,
            "module": "" if cleaned_retry else cleaned_module,
            "test_case": "" if (cleaned_retry or not cleaned_module) else cleaned_case,
            "retry_dir": cleaned_retry,
            "devices": bound_devices,
            "local_server": str(local_server or "").strip(),
            "shard_count": int(shard_count or 0) if devices else 0,
            "preparations": list(preparations or []),
        }
        if cleaned_filters and not cleaned_retry:
            preview_spec["include_filters"] = cleaned_filters
        try:
            return build_argv_from_spec(preview_spec)
        except ExecutionSpecError:
            pass

    cmd_parts = [resolve_gms_auto_script_path(cleaned_suite), normalized_type or "<type>"]
    if cleaned_retry:
        cmd_parts.extend(["retry", cleaned_retry])
    else:
        if cleaned_module:
            cmd_parts.append(cleaned_module)
        if cleaned_module and cleaned_case:
            cmd_parts.append(cleaned_case)
        for flt in cleaned_filters:
            cmd_parts.extend(["--include-filter", flt])
    cmd_parts.extend([
        "--device-args",
        build_device_args(bound_devices, shard_count=int(shard_count or 0) if devices else 0),
    ])
    if cleaned_suite:
        cmd_parts.extend(["--test-suite", cleaned_suite])
    return cmd_parts


def parse_gms_auto_argv(argv: list[str]) -> dict[str, Any]:
    """Parse a ``run_GMS_Test_Auto.sh`` argv built by :func:`build_argv_from_spec`.

    Returns structured metadata (``script``, ``test_type``, ``is_retry``,
    ``retry_dir``, ``module``, ``test_case``, ``include_filters``, ``suite_path``,
    ``requested_modules``) so Worker validation and diagnostics share one grammar.
    """
    tokens = [str(item) for item in (argv or [])]
    script = tokens[0] if tokens else ""
    test_type = normalize_test_type(tokens[1]) if len(tokens) > 1 else ""

    positionals: list[str] = []
    suite_path = ""
    include_filters: list[str] = []
    index = 2
    while index < len(tokens):
        token = tokens[index]
        if token == "--test-suite" and index + 1 < len(tokens):
            suite_path = tokens[index + 1]
            index += 2
            continue
        if token == "--include-filter" and index + 1 < len(tokens):
            flt = tokens[index + 1].strip()
            if flt:
                include_filters.append(flt)
            index += 2
            continue
        if token in {"--device-args", "--local-server"} and index + 1 < len(tokens):
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        positionals.append(token)
        index += 1

    is_retry = bool(positionals and positionals[0].lower() == "retry")
    retry_dir = ""
    module = ""
    test_case = ""
    if is_retry:
        retry_dir = normalize_retry_dir(positionals[1], strict=False) if len(positionals) > 1 else ""
    else:
        module = positionals[0].strip() if len(positionals) > 0 else ""
        test_case = positionals[1].strip() if len(positionals) > 1 else ""

    requested_modules: list[str] = []
    if not is_retry:
        if module:
            requested_modules.append(module)
        for flt in include_filters:
            parts = flt.split()
            mod_token = parts[0] if parts else ""
            if mod_token and mod_token not in requested_modules:
                requested_modules.append(mod_token)

    return {
        "script": script,
        "test_type": test_type,
        "is_retry": is_retry,
        "retry_dir": retry_dir,
        "module": module,
        "test_case": test_case,
        "include_filters": include_filters,
        "suite_path": suite_path,
        "requested_modules": requested_modules,
    }
