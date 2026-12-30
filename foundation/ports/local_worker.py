"""Access port for same-host Controller -> Worker operations.

``features/cluster/`` must not import ``worker.*`` directly (ADR 0004).
The composition root (``bootstrap/dependencies.py``) registers late-bound
delegators backed by ``worker.config``, ``worker.device_actions``, and
``worker.suite_actions`` so same-host execution works without coupling
``features/`` to ``worker/`` implementation modules.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class LocalWorkerConfig:
    """Minimal same-host config carrier expected by suite action helpers."""

    suite_roots: list[Path] = field(default_factory=list)
    data_root: Path | None = None


_aoa_capabilities: Callable[[], dict[str, Any]] | None = None
_probe_devices: Callable[..., list[dict[str, Any]]] | None = None
_execute_device_action: Callable[..., Any] | None = None
_browse_directory: Callable[..., dict[str, Any]] | None = None
_scan_suite_roots: Callable[[list[Path]], list[dict[str, Any]]] | None = None
_tradefed_launcher_families: Callable[[list[Path]], set[str]] | None = None
_execute_suite_action: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None
_prepare_suite_export: Callable[[Any, dict[str, Any]], tuple[Path, bool]] | None = None
_import_suite_report: Callable[[Any, Path, str, str], dict[str, Any]] | None = None
_read_runtime_config: Callable[[], dict[str, Any]] | None = None
_update_runtime_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None
_run_host_preflight: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None


def configure_local_worker_port(
    *,
    aoa_capabilities: Callable[[], dict[str, Any]] | None = None,
    probe_devices: Callable[..., list[dict[str, Any]]] | None = None,
    execute_device_action: Callable[..., Any] | None = None,
    browse_directory: Callable[..., dict[str, Any]] | None = None,
    scan_suite_roots: Callable[[list[Path]], list[dict[str, Any]]] | None = None,
    tradefed_launcher_families: Callable[[list[Path]], set[str]] | None = None,
    execute_suite_action: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None,
    prepare_suite_export: Callable[[Any, dict[str, Any]], tuple[Path, bool]] | None = None,
    import_suite_report: Callable[[Any, Path, str, str], dict[str, Any]] | None = None,
    read_runtime_config: Callable[[], dict[str, Any]] | None = None,
    update_runtime_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    run_host_preflight: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None,
) -> None:
    """Register same-host Worker delegators from the composition root."""
    global _aoa_capabilities, _probe_devices, _execute_device_action, _browse_directory
    global _scan_suite_roots, _tradefed_launcher_families, _execute_suite_action
    global _prepare_suite_export, _import_suite_report
    global _read_runtime_config, _update_runtime_config, _run_host_preflight
    if aoa_capabilities is not None:
        _aoa_capabilities = aoa_capabilities
    if probe_devices is not None:
        _probe_devices = probe_devices
    if execute_device_action is not None:
        _execute_device_action = execute_device_action
    if browse_directory is not None:
        _browse_directory = browse_directory
    if scan_suite_roots is not None:
        _scan_suite_roots = scan_suite_roots
    if tradefed_launcher_families is not None:
        _tradefed_launcher_families = tradefed_launcher_families
    if execute_suite_action is not None:
        _execute_suite_action = execute_suite_action
    if prepare_suite_export is not None:
        _prepare_suite_export = prepare_suite_export
    if import_suite_report is not None:
        _import_suite_report = import_suite_report
    if read_runtime_config is not None:
        _read_runtime_config = read_runtime_config
    if update_runtime_config is not None:
        _update_runtime_config = update_runtime_config
    if run_host_preflight is not None:
        _run_host_preflight = run_host_preflight


def _require(fn: Any, name: str) -> Any:
    if fn is None:
        raise RuntimeError(f"local_worker port {name!r} is not configured")
    return fn


def aoa_capabilities() -> dict[str, Any]:
    return _require(_aoa_capabilities, "aoa_capabilities")()


def probe_devices(*, include_details: bool = False) -> list[dict[str, Any]]:
    return _require(_probe_devices, "probe_devices")(include_details=include_details)


def execute_device_action(action: str, devices: list[str], options: dict[str, Any], **kwargs: Any) -> Any:
    return _require(_execute_device_action, "execute_device_action")(action, devices, options, **kwargs)


def browse_directory(
    path: str,
    *,
    default_path: Path | None = None,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    return _require(_browse_directory, "browse_directory")(
        path, default_path=default_path, allowed_roots=allowed_roots
    )


def scan_suite_roots(roots: list[Path]) -> list[dict[str, Any]]:
    return _require(_scan_suite_roots, "scan_suite_roots")(roots)


def tradefed_launcher_families(roots: list[Path]) -> set[str]:
    return _require(_tradefed_launcher_families, "tradefed_launcher_families")(roots)


def execute_suite_action(config: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return _require(_execute_suite_action, "execute_suite_action")(config, payload)


def run_host_preflight(config: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return _require(_run_host_preflight, "run_host_preflight")(config, payload)


def prepare_suite_export(config: Any, payload: dict[str, Any]) -> tuple[Path, bool]:
    return _require(_prepare_suite_export, "prepare_suite_export")(config, payload)


def import_suite_report(
    config: Any, archive: Path, target_suite_path: str, report_name: str
) -> dict[str, Any]:
    return _require(_import_suite_report, "import_suite_report")(
        config, archive, target_suite_path, report_name
    )


def read_runtime_config() -> dict[str, Any]:
    return _require(_read_runtime_config, "read_runtime_config")()


def update_runtime_config(updates: dict[str, Any]) -> dict[str, Any]:
    return _require(_update_runtime_config, "update_runtime_config")(updates)
