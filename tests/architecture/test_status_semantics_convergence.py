"""Architecture guardrail: cross-page status semantics must converge on GmsStatusSemantics."""

from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SEMANTICS_JS = ROOT / "web/static/js/shell/status-semantics.js"


def test_status_semantics_single_source_of_truth_covers_all_device_and_dash_states():
    text = SEMANTICS_JS.read_text(encoding="utf-8")
    assert "window.GmsStatusSemantics = Object.freeze(" in text
    for state in (
        "online:",
        "available:",
        "fastboot:",
        "loader:",
        "maskrom:",
        "usb_only:",
        "unauthorized:",
        "unresponsive:",
        "offline:",
        "allocated:",
        "reserved:",
        "external_busy:",
    ):
        assert state in text, f"Missing canonical device state {state} in status-semantics.js"
    for dash_state in (
        "'available'",
        "'allocated'",
        "'reserved'",
        "'external_busy'",
        "'fastboot'",
        "'loader'",
        "'maskrom'",
        "'usb_only'",
        "'unauthorized'",
        "'unresponsive'",
        "'unknown'",
    ):
        assert dash_state in text, f"Missing CLUSTER_DASH_STATES entry {dash_state}"
    for export_name in (
        "PIPELINE_STAGES",
        "STAGE_LABELS_ZH",
        "FAILURE_STATUSES",
        "FAILURE_STAGE_INDEX",
        "TASK_LABELS_ZH",
        "isDeviceSelectable",
        "severityToneClass",
        "changeToneClass",
        "verificationToneClass",
    ):
        assert export_name in text, f"Missing shared export {export_name} in status-semantics.js"


def test_all_entrypoint_html_pages_load_status_semantics_before_business_scripts():
    expectations = (
        ("web/shell/components/head.html", "/static/js/shell/device-presentation.js"),
        ("features/cluster/ui/page.html", "/cluster/state.js"),
        ("features/automation/ui/page.html", "/automation/state.js"),
        ("features/devices/ui/page.html", "/devices-console/page.js"),
        ("features/gms/ui/page.html", "/static/js/gms-scan-controller.js"),
        ("features/gms/radar/ui/page.html", "/gms-update-radar/page.js"),
        ("features/redmine/ui/page.html", "/redmine-agent/assets/core.js"),
        ("features/gerrit/ui/page.html", "/static/js/toast.js"),
    )
    needle = "/static/js/shell/status-semantics.js"
    for html_rel, consumer_script in expectations:
        content = (ROOT / html_rel).read_text(encoding="utf-8")
        sem_pos = content.find(needle)
        consumer_pos = content.find(consumer_script)
        assert sem_pos != -1, f"{html_rel} must load {needle}"
        assert consumer_pos != -1, f"{html_rel} missing expected consumer {consumer_script}"
        assert sem_pos < consumer_pos, f"{html_rel} must load {needle} before {consumer_script}"


def test_all_business_ui_layers_delegate_to_gms_status_semantics():
    consumers = (
        "web/static/js/shell/device-presentation.js",
        "web/static/js/shell/shell-user-management.js",
        "web/static/js/pages/test-suite-browser-devices.js",
        "web/static/js/pages/report-analysis.js",
        "web/static/js/pages/conversational-agent.js",
        "web/static/js/pages/vpn-control.js",
        "web/static/js/pages/audit-disk.js",
        "web/static/js/pages/agent-access.js",
        "web/static/js/pages/sdk-config.js",
        "web/static/js/embedded-ui/task-progress.js",
        "features/cluster/ui/state.js",
        "features/cluster/ui/dash-charts.js",
        "features/cluster/ui/management.js",
        "features/automation/ui/state.js",
        "features/automation/ui/convergence.js",
        "features/automation/ui/run-launch.js",
        "features/automation/ui/trace.js",
        "features/automation/ui/runs.js",
        "features/automation/ui/devices.js",
        "features/automation/ui/ops-panel.js",
        "features/automation/ui/plans.js",
        "features/devices/ui/page.js",
        "features/gms/ui/page.js",
        "features/gms/radar/ui/page.js",
        "features/gerrit/ui/render.js",
        "features/redmine/ui/daily-brief.js",
        "features/redmine/ui/issues.js",
        "features/redmine/ui/knowledge.js",
        "features/redmine/ui/core.js",
    )
    for rel in consumers:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "GmsStatusSemantics" in text, f"{rel} must delegate status tones to window.GmsStatusSemantics"


def test_no_dead_noncanonical_ui_status_classes_in_frontend_js():
    dead_pattern = re.compile(r"""ui-status\s+(?:ok|primary|info|muted)\b""")
    js_roots = (ROOT / "web/static/js", ROOT / "features")
    offenders: list[str] = []
    for base in js_roots:
        for path in sorted(base.rglob("*.js")):
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            for match in dead_pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{rel}:{line_no} -> {match.group(0)}")
    assert not offenders, "Dead non-canonical ui-status classes found:\n" + "\n".join(offenders)


def test_backend_automation_and_convergence_statuses_are_covered_by_status_semantics():
    semantics_text = SEMANTICS_JS.read_text(encoding="utf-8")
    task_tone_start = semantics_text.index("const TASK_TONE = Object.freeze({")
    task_tone_end = semantics_text.index("});", task_tone_start)
    task_tone_block = semantics_text[task_tone_start:task_tone_end]
    defined_keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*:", task_tone_block, re.MULTILINE))

    missing: list[str] = []
    for py_rel, prefix in (
        ("features/automation/models.py", "RUN_STATUS_"),
        ("features/automation/convergence_models.py", "SESSION_STATUS_"),
    ):
        py_text = (ROOT / py_rel).read_text(encoding="utf-8")
        for value in re.findall(rf"^{prefix}[A-Z0-9_]+\s*=\s*['\"]([a-z0-9_]+)['\"]", py_text, re.MULTILINE):
            if value not in defined_keys and not value.endswith("_failed"):
                missing.append(f"{py_rel}: {value}")
    assert not missing, "Backend statuses missing from TASK_TONE:\n" + "\n".join(missing)


def test_no_duplicate_pipeline_stage_maps_or_local_device_unavailable_whitelists():
    agent_js = (ROOT / "web/static/js/pages/conversational-agent.js").read_text(encoding="utf-8")
    ats_state_js = (ROOT / "features/automation/ui/state.js").read_text(encoding="utf-8")
    ats_devices_js = (ROOT / "features/automation/ui/devices.js").read_text(encoding="utf-8")

    assert "const AGENT_STAGE_LABELS_ZH = {" not in agent_js
    assert "const STAGE_LABELS_ZH = {" not in ats_state_js
    assert "isDeviceSelectable" in ats_devices_js
    assert "['offline', 'unauthorized', 'unknown', 'fastboot']" not in ats_devices_js
