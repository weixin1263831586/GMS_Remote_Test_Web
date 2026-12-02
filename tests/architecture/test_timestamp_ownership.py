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
    "features/devices/inventory/management.py",
    "features/gms/radar/models.py",
    "features/gms/recall.py",
    "features/gms/scanner.py",
    "features/knowledge/storage.py",
    "features/knowledge/versions.py",
    "features/ops/disk_artifacts.py",
    "features/redmine/ai_execution_ledger.py",
    "features/redmine/daily_brief/analysis_events.py",
    "features/redmine/daily_brief/models.py",
    "features/redmine/daily_brief/repository.py",
    "features/redmine/daily_brief/service.py",
    "features/redmine/evidence/api.py",
    "features/redmine/evidence/store.py",
    "features/reports/repository.py",
    "features/retrieval/understanding.py",
    "features/sdk/source_user_store.py",
    "features/system/host/novnc_access.py",
    "features/system/notifications.py",
    "features/system/state.py",
    "features/users/workspace_context.py",
    "foundation/device_claims.py",
    "foundation/security_audit.py",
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
    assert not failures, "Use foundation.timestamps: " + ", ".join(failures)


def test_migrated_browser_views_use_shared_timestamp_parser():
    for relative in (
        "features/redmine/ui/daily-brief.js",
        "features/redmine/ui/single-issue.js",
        "web/static/js/pages/conversational-agent.js",
        "web/static/js/pages/agent-access.js",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "Date.parse(" not in source, f"{relative}: use parseTimestampMillis"
