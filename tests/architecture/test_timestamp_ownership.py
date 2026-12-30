"""Prevent independent instant clocks from returning to migrated modules.

All application Python sources are checked for deprecated naive UTC generation.
The stricter direct-clock/parser rule covers migrated modules; explicit local
calendar, file-format and scheduler semantics are not interchangeable with UTC.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MIGRATED = (
    "features/gms/radar/repository.py",    "features/reports/weekly_report_api.py",
    "features/redmine/scheduler.py",
    "features/redmine/daily_brief/cli.py",
    "features/redmine/daily_brief/snapshot.py",
    "features/redmine/service.py",
    "features/redmine/agent.py",
    "features/devices/api.py",
    "features/gerrit/api.py",
    "features/devices/configuration/config_override.py",
    "features/sdk/source_manage_api.py",
    "features/system/icon_fetcher.py",
    "features/gerrit/config.py",
    "features/knowledge/external/web_sources.py",
    "features/gms/radar/notifications.py",
    "features/gms/radar/periods.py",
    "features/cluster/repository/claims.py",
    "features/automation/repository.py",
    "features/assistant/kkagent_bridge.py",
    "features/assistant/redmine_analysis.py",
    "features/assistant/report_query.py",
    "features/assistant/session_log.py",
    "features/assistant/session_registry.py",
    "features/automation/models.py",
    "features/automation/plan_models.py",
    "features/automation/planning.py",
    "features/automation/recovery_executor.py",
    "features/automation/telemetry.py",
    "features/build/repository.py",
    "features/build/service.py",
    "features/cluster/local_bridge.py",
    "features/cluster/repository/commands.py",
    "features/cluster/repository/inventory.py",
    "features/cluster/repository/observability.py",
    "features/cluster/repository/reconciliation.py",
    "features/cluster/repository/reservations.py",
    "features/cluster/service.py",
    "features/devices/aoa/service.py",
    "features/devices/serial/service.py",
    "features/devices/aoa/calibrations.py",
    "features/devices/aoa/certifications.py",
    "features/devices/monitor.py",
    "features/devices/inventory/management.py",
    "features/gms/radar/models.py",
    "features/gms/recall.py",
    "features/gms/scanner.py",
    "features/knowledge/external/cdd_intelligence.py",
    "features/knowledge/external/android_internals.py",
    "features/knowledge/storage.py",
    "features/knowledge/versions.py",
    "features/mcp/tasks.py",
    "features/ops/disk_artifacts.py",
    "features/ops/store.py",
    "features/gms/gerrit_match.py",
    "features/redmine/client.py",
    "features/redmine/repository/queries.py",
    "features/redmine/users.py",
    "features/redmine/utils.py",
    "features/redmine/knowledge/service.py",
    "features/redmine/ai_execution_ledger.py",
    "features/redmine/daily_brief/analysis_events.py",
    "features/redmine/daily_brief/models.py",
    "features/redmine/daily_brief/repository.py",
    "features/redmine/daily_brief/service.py",
    "features/redmine/evidence/api.py",
    "features/redmine/evidence/store.py",
    "features/reports/repository.py",
    "foundation/retrieval/understanding.py",
    "features/sdk/source_user_store.py",
    "features/system/host/novnc_access.py",
    "features/system/notifications.py",
    "features/system/state.py",
    "features/test_execution/logs.py",
    "features/test_execution/logs_api.py",
    "features/users/workspace_context.py",
    "foundation/devices/claims.py",
    "foundation/security/audit.py",
)


def _datetime_calls(source: str, names: set[str]) -> list[int]:
    tree = ast.parse(source)
    classes = set()
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "datetime")
        elif isinstance(node, ast.ImportFrom) and node.module == "datetime":
            classes.update(a.asname or a.name for a in node.names if a.name == "datetime")
    matches = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        if node.func.attr in names and (
            (isinstance(owner, ast.Name) and owner.id in classes)
            or (isinstance(owner, ast.Attribute) and owner.attr == "datetime"
                and isinstance(owner.value, ast.Name) and owner.value.id in modules)
        ):
            matches.append(node.lineno)
    return matches


def test_detector_handles_import_aliases():
    assert _datetime_calls("from datetime import datetime as DT\nDT.now()", {"now"}) == [2]
    assert _datetime_calls("import datetime as dt\ndt.datetime.utcnow()", {"utcnow"}) == [2]
    assert not _datetime_calls("from datetime import datetime\ndatetime(2026, 1, 1)", {"now"})


def test_application_does_not_generate_naive_utc():
    failures = []
    for directory in ("foundation", "features", "worker", "bootstrap", "agent", "plugins"):
        for path in (ROOT / directory).rglob("*.py"):
            relative = path.relative_to(ROOT)
            if "tests" in relative.parts or path.name.startswith("test_"):
                continue
            for line in _datetime_calls(path.read_text(encoding="utf-8"), {"utcnow", "utcfromtimestamp"}):
                failures.append(f"{relative}:{line}")
    assert not failures, "Use an offset-aware UTC instant: " + ", ".join(failures)


def test_migrated_modules_use_foundation_timestamp_contract():
    failures = []
    for relative in MIGRATED:
        source = (ROOT / relative).read_text(encoding="utf-8")
        for line in _datetime_calls(source, {"now", "fromisoformat"}):
            failures.append(f"{relative}:{line}")
    assert not failures, "Use foundation.observability.timestamps: " + ", ".join(failures)


def test_application_has_no_direct_datetime_now_outside_timestamps():
    failures = []
    for directory in ("foundation", "features", "worker", "bootstrap"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            if "tests" in path.relative_to(ROOT).parts or path.name.startswith("test_") or relative == "foundation/observability/timestamps.py":
                continue
            for line in _datetime_calls(path.read_text(encoding="utf-8"), {"now"}):
                failures.append(f"{relative}:{line}")
    assert not failures, "Use foundation.observability.timestamps (utc_now / local_clock): " + ", ".join(failures)


def test_migrated_browser_views_use_shared_timestamp_parser():
    failures = []
    for root in (ROOT / "web/static/js", ROOT / "features"):
        for path in sorted(root.rglob("*.js")):
            relative = path.relative_to(ROOT).as_posix()
            if (
                {"vendor", "lib", "tests"} & set(path.relative_to(ROOT).parts)
                or relative == "web/static/js/utils.js"
            ):
                continue
            source = path.read_text(encoding="utf-8")
            if "Date.parse(" in source:
                failures.append(relative)
    assert not failures, "Use parseTimestampMillis from web/static/js/utils.js: " + ", ".join(failures)


_FROMISOFORMAT_ALLOWED: frozenset[str] = frozenset()
_LOCALE_FORMATTER_ALLOWED: frozenset[str] = frozenset()


def test_application_has_no_direct_datetime_fromisoformat_outside_allowlist():
    failures = []
    seen = set()
    for directory in ("foundation", "features", "worker", "bootstrap"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            if "tests" in path.relative_to(ROOT).parts or path.name.startswith("test_") or relative == "foundation/observability/timestamps.py":
                continue
            lines = _datetime_calls(path.read_text(encoding="utf-8"), {"fromisoformat"})
            if lines:
                seen.add(relative)
                if relative not in _FROMISOFORMAT_ALLOWED:
                    failures.append(f"{relative}:{lines[0]}")
    assert not failures, "Use foundation.observability.timestamps (parse_utc): " + ", ".join(failures)
    stale = sorted(_FROMISOFORMAT_ALLOWED - seen)
    assert not stale, f"Remove migrated modules from _FROMISOFORMAT_ALLOWED: {stale}"


def test_browser_views_use_shared_timestamp_formatter_outside_allowlist():
    failures = []
    seen = set()
    for root in (ROOT / "web/static/js", ROOT / "features"):
        for path in sorted(root.rglob("*.js")):
            relative = path.relative_to(ROOT).as_posix()
            if (
                {"vendor", "lib", "tests"} & set(path.relative_to(ROOT).parts)
                or relative == "web/static/js/utils.js"
            ):
                continue
            source = path.read_text(encoding="utf-8")
            if ".toLocaleTimeString(" in source or ".toLocaleDateString(" in source:
                seen.add(relative)
                if relative not in _LOCALE_FORMATTER_ALLOWED:
                    failures.append(relative)
    assert not failures, "Use formatLocalTimestamp from web/static/js/utils.js: " + ", ".join(failures)
    stale = sorted(_LOCALE_FORMATTER_ALLOWED - seen)
    assert not stale, f"Remove migrated scripts from _LOCALE_FORMATTER_ALLOWED: {stale}"


def test_migrated_browser_views_use_shared_timestamp_formatter():
    for relative in (
        "features/automation/ui/state.js",
        "features/cluster/ui/dash-render.js",
        "web/static/js/pages/device-debug-review.js",
        "web/static/js/pages/device-deployment-review.js",
        "web/static/js/pages/file-browser.js",
        "web/static/js/pages/test-suite-browser-transfer.js",
        "web/static/js/shell/logging.js",
        "web/static/js/shell/shell-aoa.js",
        "web/static/js/shell/vpn-proxy-panel.js",
        "web/static/js/shell/weekly-report.js",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "formatLocalTimestamp(" in source, relative
        assert ".toLocaleTimeString(" not in source, relative
        assert ".toLocaleDateString(" not in source, relative
        if relative.endswith("-review.js"):
            assert ".toLocaleString(" not in source, relative


def test_live_elapsed_formats_and_tabular_nums_are_unified():
    css = (ROOT / "web/static/css/ui-foundations.css").read_text(encoding="utf-8")
    assert "[data-live-elapsed-start]" in css and "tabular-nums" in css
    bad_formats = []
    for root in (ROOT / "web/static/js", ROOT / "features"):
        for path in sorted(root.rglob("*.js")):
            relative = path.relative_to(ROOT).as_posix()
            if {"vendor", "lib", "tests"} & set(path.relative_to(ROOT).parts):
                continue
            source = path.read_text(encoding="utf-8")
            for token in (
                'data-live-elapsed-format="cn"',
                'data-live-elapsed-format="sec"',
                'data-live-elapsed-format="hms"',
                'data-live-elapsed-format="ms"',
                'data-live-elapsed-format="compact"',
                'data-live-elapsed-format="clock_full"',
                "liveElapsedFormat = 'cn'",
                "liveElapsedFormat = 'sec'",
                "liveElapsedFormat = 'hms'",
                "liveElapsedFormat = 'ms'",
                "liveElapsedFormat = 'compact'",
                "liveElapsedFormat = 'clock_full'",
            ):
                if token in source:
                    bad_formats.append(f"{relative}:{token}")
    assert not bad_formats, "Use unified clock live-elapsed format: " + ", ".join(bad_formats)
