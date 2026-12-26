from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from foundation.observability.timestamps import local_clock
from foundation.task_runtime.tasks import SingleFlightTask, run_owned_thread

from .agent import RedmineAgent
from .knowledge.repository import RedmineKnowledgeDB
from .knowledge.service import RedmineKnowledgeService
from .repository import RedmineAgentDB


logger = logging.getLogger(__name__)


class RedmineService:
    """Application service for Redmine runs, sync, and issue analysis."""

    def __init__(
        self,
        *,
        repository: RedmineAgentDB,
        agent: RedmineAgent | None = None,
        knowledge_db: RedmineKnowledgeDB | None = None,
        knowledge_config: dict[str, Any] | None = None,
    ):
        self.repository = repository
        self.agent = agent or RedmineAgent(repository)
        self.task = SingleFlightTask()
        # check-then-act 与 task.start 的内部守卫分属两段：并发 start/cancel
        # 交错时，后到者可能拿到 success=True 却报出从未启动的 run_id（幽灵
        # run）。检查、登记 active_run_id、启动必须在同一临界区内完成。
        self._start_lock = asyncio.Lock()
        self.active_run_id: str | None = None
        self._stale_runs_marked = False
        # 知识库使用独立数据库；无持久化路径时使用临时数据库。
        if knowledge_db is not None:
            self.knowledge_db = knowledge_db
        else:
            repo_path = getattr(repository, "db_path", None)
            if repo_path is not None:
                self.knowledge_db = RedmineKnowledgeDB(repo_path.parent / "knowledge.sqlite3")
            else:
                # 无持久化仓库时知识库降级为磁盘临时库；仍留在 data 树内，
                # 便于统一清理。
                from foundation.config.paths import runtime_tmp_root

                self.knowledge_db = RedmineKnowledgeDB(runtime_tmp_root() / "redmine_knowledge.sqlite3")
        self.knowledge = RedmineKnowledgeService(
            knowledge_db=self.knowledge_db,
            issue_repository=repository,
            agent=self.agent,
            config=knowledge_config or {},
        )

    def _mark_stale_runs_once(self) -> None:
        if self._stale_runs_marked:
            return
        self.repository.mark_stale_running_runs()
        self._stale_runs_marked = True

    async def _start(self, *, run_id: str, message: str, operation) -> dict:
        self._mark_stale_runs_once()
        async with self._start_lock:
            if self.task.running:
                return {
                    "success": False,
                    "error": "RedmineAgent already running",
                    "run_id": self.active_run_id,
                }
            self.active_run_id = run_id
            await self.task.start(operation)
            return {"success": True, "message": message, "run_id": run_id}

    async def start_run(
        self,
        *,
        hours: int,
        max_issues: int,
        mode: str,
        scheduled_day: str | None = None,
    ) -> dict:
        run_id = (
            local_clock().strftime("%Y%m%d%H%M%S")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        return await self._start(
            run_id=run_id,
            message="RedmineAgent started",
            operation=lambda: self.agent.run(
                hours=hours,
                max_issues=max_issues,
                run_id=run_id,
                mode=mode,
                **({"scheduled_day": scheduled_day} if scheduled_day else {}),
            ),
        )

    async def start_sync(
        self,
        *,
        max_analyze: int,
        assignee_id: int | None = None,
        assignee_name: str = "",
    ) -> dict:
        run_id = "sync-" + local_clock().strftime("%Y%m%d%H%M%S")
        return await self._start(
            run_id=run_id,
            message="RedmineAgent sync started",
            operation=lambda: self.agent.sync_all_assigned_issues(
                analyze_new=True,
                max_analyze=max_analyze,
                run_id=run_id,
                assignee_id=assignee_id,
                assignee_name=assignee_name,
            ),
        )

    async def reset_data(self) -> dict[str, Any]:
        """Delete all per-user Redmine scan and knowledge data.

        This is a destructive operation used when the user wants to start over
        with a clean slate (e.g. after changing assignee filters).
        """
        self.repository.reset()
        self.knowledge_db.reset()
        return {"success": True, "message": "Redmine data reset"}

    async def fetch_and_analyze_issue(self, issue_id: int) -> dict:
        """Start the explicit model-backed analysis of one issue.

        This is the only caller that opts in to the model summary; scan, sync
        and knowledge fetches only collect evidence. A row that already holds
        a completed model analysis is returned as ``exists``.
        """
        existing = self.repository.get_issue(issue_id)
        if existing and existing.get("analysis_status") == "done":
            return {
                "success": True,
                "data": {"action": "exists", "issue": existing},
            }
        run_id = f"fetch-{local_clock().strftime('%Y%m%d%H%M%S')}"

        async def analyze() -> dict[str, Any]:
            client = self.agent._make_client()
            try:
                return await self.agent.analyze_issue(
                    client,
                    issue_id,
                    run_id,
                    model_summary=True,
                )
            finally:
                await client.close()

        return await self._start(
            run_id=run_id,
            message=f"Fetching #{issue_id} from Redmine",
            operation=analyze,
        )

    async def refresh_issue_metadata(self, issue_id: int) -> dict:
        """Fetch issue detail, journals, and attachment metadata only.

        This deliberately does not download or parse attachments; it stores
        Redmine metadata (filename/id/url/size) so the UI can link back to the
        source issue.
        """
        run_id = f"metadata-{local_clock().strftime('%Y%m%d%H%M%S')}"
        client = self.agent._make_client()
        try:
            payload = await self.agent.fetch_issue_snapshot(client, int(issue_id), run_id)
        finally:
            await client.close()
        def save_snapshot():
            existing = self.repository.get_issue(int(issue_id)) or {}
            if existing:
                self.agent._preserve_existing_analysis_fields(payload, existing)
            self.repository.upsert_issue(payload)

        await run_owned_thread(save_snapshot)
        return {"success": True, "data": {"action": "metadata", "issue": payload}}

    def status(self) -> dict:
        last_result = self.task.last_result
        if self.task.last_error is not None:
            logger.error(
                "redmine background task failed",
                exc_info=self.task.last_error,
            )
            last_result = {
                "status": "failed",
                "error": "Redmine 任务失败",
            }
        return {
            "running": self.task.running,
            "active_run_id": self.active_run_id,
            "last_result": last_result,
        }
