import asyncio
import unittest


class _FakeRepository:
    def __init__(self):
        self.issues = {}
        self.stale_mark_count = 0

    def get_issue(self, issue_id):
        return self.issues.get(issue_id)

    def mark_stale_running_runs(self):
        self.stale_mark_count += 1


class _FakeClient:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeAgent:
    def __init__(self):
        self.run_gate = asyncio.Event()
        self.client = _FakeClient()
        self.raise_on_analyze = False
        self.analysis_requests = []

    async def run(self, **kwargs):
        await self.run_gate.wait()
        return {"status": "done", **kwargs}

    async def sync_all_assigned_issues(self, **kwargs):
        return {"status": "done", **kwargs}

    def _make_client(self):
        return self.client

    async def analyze_issue(self, client, issue_id, run_id, *, model_summary=False):
        self.analysis_requests.append({"issue_id": issue_id, "model_summary": model_summary})
        if self.raise_on_analyze:
            raise RuntimeError("analysis failed")
        return {"issue_id": issue_id, "run_id": run_id}


class RedmineServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_run_is_single_flight_and_status_tracks_run(self):
        from features.redmine.service import RedmineService

        repository = _FakeRepository()
        agent = _FakeAgent()
        service = RedmineService(repository=repository, agent=agent)

        started = await service.start_run(hours=48, max_issues=20, mode="manual")
        duplicate = await service.start_run(hours=24, max_issues=10, mode="manual")

        self.assertTrue(started["success"])
        self.assertFalse(duplicate["success"])
        self.assertEqual(duplicate["run_id"], started["run_id"])
        self.assertTrue(service.status()["running"])
        self.assertEqual(service.status()["active_run_id"], started["run_id"])
        self.assertEqual(repository.stale_mark_count, 1)

        agent.run_gate.set()
        await service.task.task
        self.assertFalse(service.status()["running"])
        self.assertEqual(service.status()["last_result"]["status"], "done")

    async def test_fetch_and_analyze_issue_closes_client_on_success(self):
        from features.redmine.service import RedmineService

        repository = _FakeRepository()
        agent = _FakeAgent()
        service = RedmineService(repository=repository, agent=agent)

        started = await service.fetch_and_analyze_issue(123)
        self.assertTrue(started["success"])
        await service.task.task

        self.assertTrue(agent.client.closed)
        self.assertEqual(service.status()["last_result"]["issue_id"], 123)
        # Only the explicit single-issue request opts in to the model summary.
        self.assertEqual(agent.analysis_requests, [{"issue_id": 123, "model_summary": True}])

    async def test_fetch_and_analyze_issue_returns_an_existing_model_analysis(self):
        from features.redmine.service import RedmineService

        repository = _FakeRepository()
        repository.issues[123] = {"issue_id": 123, "analysis_status": "done"}
        agent = _FakeAgent()
        service = RedmineService(repository=repository, agent=agent)

        result = await service.fetch_and_analyze_issue(123)

        self.assertEqual(result, {"success": True, "data": {"action": "exists", "issue": repository.issues[123]}})
        self.assertEqual(agent.analysis_requests, [])
        self.assertFalse(service.task.running)

    async def test_fetch_and_analyze_issue_reanalyzes_a_collected_row(self):
        from features.redmine.agent import ANALYSIS_COLLECTED
        from features.redmine.service import RedmineService

        repository = _FakeRepository()
        repository.issues[123] = {"issue_id": 123, "analysis_status": ANALYSIS_COLLECTED}
        agent = _FakeAgent()
        service = RedmineService(repository=repository, agent=agent)

        started = await service.fetch_and_analyze_issue(123)
        self.assertTrue(started["success"])
        await service.task.task

        self.assertEqual(agent.analysis_requests, [{"issue_id": 123, "model_summary": True}])

    async def test_fetch_and_analyze_issue_closes_client_on_error(self):
        from features.redmine.service import RedmineService

        repository = _FakeRepository()
        agent = _FakeAgent()
        agent.raise_on_analyze = True
        service = RedmineService(repository=repository, agent=agent)

        await service.fetch_and_analyze_issue(456)
        with self.assertRaisesRegex(RuntimeError, "analysis failed"):
            await service.task.task

        self.assertTrue(agent.client.closed)
        self.assertEqual(service.status()["last_result"]["status"], "failed")
        self.assertNotIn("analysis failed", service.status()["last_result"]["error"])


if __name__ == "__main__":
    unittest.main()
