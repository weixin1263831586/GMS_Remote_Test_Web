"""Guard: pipeline stage tables shared via status-semantics.js match ATS UI, Agent page and backend.

The 23-stage pipeline model is authored once in
``web/static/js/shell/status-semantics.js`` (``window.GmsStatusSemantics``) and
consumed by both:

- ``features/automation/ui/state.js``          (ATS 页阶段条 + 标签)
- ``web/static/js/pages/conversational-agent.js`` (Agent 步骤面板实时进展)

These tests pin the shared JS source of truth, both consumer fallbacks, and
backend ``RUN_STAGE_LABELS_ZH`` / ``AUTOMATION_TERMINAL_STATUSES`` together.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from features.assistant.workflow_execution import RUN_STAGE_LABELS_ZH
from features.automation import AUTOMATION_TERMINAL_STATUSES


ROOT = Path(__file__).resolve().parents[2]

STATUS_SEMANTICS_JS = ROOT / "web/static/js/shell/status-semantics.js"
ATS_STATE_JS = ROOT / "features/automation/ui/state.js"
AGENT_PAGE_JS = ROOT / "web/static/js/pages/conversational-agent.js"

_SEMANTICS_ARRAY_RE = re.compile(r"const\s+PIPELINE_STAGES\s*=\s*Object\.freeze\(\[(.*?)\]\);", re.DOTALL)
_SEMANTICS_LABELS_RE = re.compile(r"const\s+STAGE_LABELS_ZH\s*=\s*Object\.freeze\(\{(.*?)\}\);", re.DOTALL)
_SEMANTICS_TASK_LABELS_RE = re.compile(r"const\s+TASK_LABELS_ZH\s*=\s*Object\.freeze\(\{(.*?)\}\);", re.DOTALL)
_SEMANTICS_FAILURE_SET_RE = re.compile(r"const\s+FAILURE_STATUSES\s*=\s*Object\.freeze\(\[(.*?)\]\);", re.DOTALL)
_CONSUMER_ARRAY_RE = re.compile(
    r"const\s+(?:AGENT_)?PIPELINE_STAGES\s*=\s*window\.GmsStatusSemantics\?\.PIPELINE_STAGES\s*\|\|\s*\[(.*?)\];",
    re.DOTALL,
)
_CONSUMER_FAILURE_RE = re.compile(
    r"const\s+(?:AGENT_)?FAILURE_STATUSES\s*=\s*new Set\(window\.GmsStatusSemantics\?\.FAILURE_STATUSES\s*\|\|\s*\[(.*?)\]\);",
    re.DOTALL,
)
_TERMINAL_SET_RE = re.compile(
    r"const\s+TERMINAL_STATUSES\s*=\s*new Set\(\[(.*?)\]\);",
    re.DOTALL,
)
_FAILURE_INDEX_RE = re.compile(r"([a-z_]+):\s*PIPELINE_STAGES\.indexOf\('([a-z_]+)'\)")


def _parse(source: str, regex: re.Pattern[str], kind: str) -> str:
    match = regex.search(source)
    if not match:
        raise AssertionError(f"mirrored {kind} constant not found; did the declaration move?")
    return match.group(1)


def _stage_list(body: str) -> list[str]:
    return re.findall(r"'([a-z_]+)'", body)


def _label_map(body: str) -> dict[str, str]:
    return dict(re.findall(r"([a-z_]+):\s*'([^']*)'", body))


def _status_set(body: str) -> set[str]:
    return set(re.findall(r"'([a-z_]+)'", body))


def _failure_index_map(source: str) -> dict[str, str]:
    return dict(_FAILURE_INDEX_RE.findall(source))


class PipelineStageMirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.semantics = STATUS_SEMANTICS_JS.read_text(encoding="utf-8")
        self.ats_state = ATS_STATE_JS.read_text(encoding="utf-8")
        self.agent_page = AGENT_PAGE_JS.read_text(encoding="utf-8")

    def test_stage_order_matches_between_semantics_ats_and_agent(self):
        canonical = _stage_list(_parse(self.semantics, _SEMANTICS_ARRAY_RE, "status-semantics PIPELINE_STAGES"))
        ats = _stage_list(_parse(self.ats_state, _CONSUMER_ARRAY_RE, "ATS fallback PIPELINE_STAGES"))
        agent = _stage_list(_parse(self.agent_page, _CONSUMER_ARRAY_RE, "Agent fallback AGENT_PIPELINE_STAGES"))
        self.assertEqual(canonical, ats)
        self.assertEqual(canonical, agent)

    def test_consumers_delegate_labels_to_shared_status_semantics(self):
        self.assertIn("window.GmsStatusSemantics?.STAGE_LABELS_ZH", self.ats_state)
        self.assertIn("window.GmsStatusSemantics?.STAGE_LABELS_ZH", self.agent_page)
        self.assertIn("window.GmsStatusSemantics?.TASK_LABELS_ZH", self.ats_state)
        self.assertIn("window.GmsStatusSemantics?.TASK_LABELS_ZH", self.agent_page)

    def test_backend_labels_cover_every_stage_with_same_text(self):
        stages = _label_map(_parse(self.semantics, _SEMANTICS_LABELS_RE, "STAGE_LABELS_ZH"))
        missing = {stage for stage in stages if RUN_STAGE_LABELS_ZH.get(stage) != stages[stage]}
        self.assertEqual(set(), missing, "backend RUN_STAGE_LABELS_ZH drifted from status-semantics.js")

    def test_backend_extra_labels_covered_by_shared_task_labels(self):
        stages = _label_map(_parse(self.semantics, _SEMANTICS_LABELS_RE, "STAGE_LABELS_ZH"))
        task_labels = _label_map(_parse(self.semantics, _SEMANTICS_TASK_LABELS_RE, "TASK_LABELS_ZH"))
        expected = {
            status: label for status, label in RUN_STAGE_LABELS_ZH.items()
            if status not in stages
        }
        actual = {status: task_labels.get(status) for status in expected}
        self.assertEqual(expected, actual)

    def test_failure_status_sets_match_across_all_copies(self):
        canonical = _status_set(_parse(self.semantics, _SEMANTICS_FAILURE_SET_RE, "FAILURE_STATUSES"))
        ats = _status_set(_parse(self.ats_state, _CONSUMER_FAILURE_RE, "ATS FAILURE_STATUSES"))
        agent = _status_set(_parse(self.agent_page, _CONSUMER_FAILURE_RE, "AGENT_FAILURE_STATUSES"))
        backend = set(AUTOMATION_TERMINAL_STATUSES) - {"completed", "cancelled"}
        self.assertEqual(canonical, ats)
        self.assertEqual(canonical, agent)
        self.assertEqual(backend, canonical)

    def test_terminal_status_sets_match_between_ats_ui_and_models(self):
        ats = _status_set(_parse(self.ats_state, _TERMINAL_SET_RE, "TERMINAL_STATUSES"))
        self.assertEqual(set(AUTOMATION_TERMINAL_STATUSES), ats)

    def test_failure_stage_index_mapping_covers_failure_stages(self):
        index_map = _failure_index_map(self.semantics)
        canonical_stages = set(_stage_list(_parse(self.semantics, _SEMANTICS_ARRAY_RE, "PIPELINE_STAGES")))
        self.assertTrue(index_map)
        self.assertTrue(set(index_map.values()).issubset(canonical_stages))
        self.assertIn("window.GmsStatusSemantics?.FAILURE_STAGE_INDEX", self.ats_state)
        self.assertIn("window.GmsStatusSemantics?.FAILURE_STAGE_INDEX", self.agent_page)


if __name__ == "__main__":
    unittest.main()
