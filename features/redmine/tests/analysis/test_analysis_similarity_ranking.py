"""Similar-issue candidates rank by observed failure overlap, never by a model score."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from features.redmine.agent import RedmineAgent
from features.redmine.analysis.ai import IssueModelAnalysis
from features.redmine.analysis.similarity import IssueSimilarity
from features.redmine.repository import RedmineAgentDB


ISSUE = {
    "issue_id": 101,
    "subject": "CtsSecurityTestCases testFailsAcrossUsers FAILURE",
    "description": "AssertionError",
}
FAILURES = [{
    "module": "CtsSecurityTestCases",
    "name": "testFailsAcrossUsers",
    "reason": "AssertionError differs",
}]
OTHER_FAILURE_ROW = {
    "issue_id": 201,
    "subject": "CtsSecurityTestCases unrelated test failure",
    "status_name": "Closed",
}
SAME_FAILURE_ROW = {
    "issue_id": 202,
    "subject": "CtsSecurityTestCases testFailsAcrossUsers AssertionError",
    "status_name": "Closed",
}


class Searcher(IssueSimilarity):
    def __init__(self):
        super().__init__(SimpleNamespace(search_similar=lambda *args, **kwargs: []))


class SimilarityRankingTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_failure_is_prioritized_over_same_module_other_failure(self):
        remote = AsyncMock(return_value=[OTHER_FAILURE_ROW, SAME_FAILURE_ROW])
        refs = await Searcher().find_similar_references(
            SimpleNamespace(search_issues_by_subject=remote), ISSUE, FAILURES
        )
        self.assertTrue(refs)
        self.assertEqual(refs[0]["issue_id"], 202)
        self.assertTrue(refs[0]["match_details"]["same_test_case"])
        self.assertEqual(refs[0]["match_details"]["redmine_direct_match_bonus"], 20)
        self.assertFalse(any(r["issue_id"] == 201 and
                             r["similarity_level"] == "high" for r in refs))
        # The search must include every accessible Redmine project.
        self.assertNotIn("project_id", remote.await_args.kwargs)

    async def test_candidate_ranking_never_consults_the_model(self):
        """A wired model factory and a usable provider still spend no model call."""
        model_calls: list[str] = []
        model_config = {
            "primary_provider": "primary",
            "providers": {"primary": {"base_url": "https://model.invalid", "model": "test-model"}},
        }

        def analyzer_factory(config):
            model_calls.append("factory")
            return SimpleNamespace(get_primary_provider=lambda: "primary")

        def record_model_request(*args, **kwargs):
            model_calls.append("request")
            return '{"scores": [{"id": 202, "score": 0.99}]}'

        with (
            TemporaryDirectory() as tmp,
            patch.object(IssueModelAnalysis, "load_config", return_value=model_config),
            patch.object(IssueModelAnalysis, "call_model_raw", record_model_request),
        ):
            root = Path(tmp)
            agent = RedmineAgent(
                db=RedmineAgentDB(db_path=root / "redmine.sqlite3", docs_dir=root / "docs"),
                attachments_dir=root / "attachments",
                ai_analyzer_factory=analyzer_factory,
            )
            refs = await agent._similarity.find_similar_references(
                SimpleNamespace(search_issues_by_subject=AsyncMock(return_value=[SAME_FAILURE_ROW])),
                ISSUE,
                FAILURES,
            )

        self.assertEqual(model_calls, [])
        self.assertEqual([r["issue_id"] for r in refs], [202])
        self.assertNotIn("ai_semantic_score", refs[0]["match_details"])
        self.assertNotIn("AI语义相似", refs[0]["reason"])
        # The rule score is reported as computed: 30 same test case + 20 same
        # module + 3 error keyword + 7.5 title overlap + 20 direct match bonus.
        self.assertEqual(refs[0]["score"], 80.5)


if __name__ == "__main__":
    unittest.main()
