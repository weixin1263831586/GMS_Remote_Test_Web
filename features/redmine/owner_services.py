"""Owner-scoped Redmine service registry decoupled from HTTP routers."""

from __future__ import annotations

import contextlib
from typing import Any

from features.redmine.agent import RedmineAgent
from features.redmine.config import config_manager
from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.repository import (
    RedmineAgentDB,
    owner_attachments_dir,
    owner_db_path,
    owner_docs_dir,
    owner_knowledge_db_path,
)
from features.redmine.service import RedmineService
from foundation.storage.store_registry import process_store_registry


def _cleanup_redmine_service(service: RedmineService) -> None:
    holder = getattr(service, "task", None)
    if holder is None:
        return
    # SingleFlightTask exposes the underlying asyncio.Task via `.task`
    # (its own `.cancel()` is an async coroutine).
    inner = getattr(holder, "task", holder)
    if inner is not None and callable(getattr(inner, "cancel", None)):
        with contextlib.suppress(Exception):
            if not callable(getattr(inner, "done", None)) or not inner.done():
                inner.cancel()


_USER_REDMINE_SERVICES = process_store_registry.register_keyed(
    "features.redmine.owner_services",
    on_reset=_cleanup_redmine_service,
)
_REPORT_ANALYZER_FACTORY = None
_AI_ANALYZER_FACTORY = None
_UNSET: Any = object()


def configure_agent_factories(
    *,
    report_analyzer_factory=_UNSET,
    ai_analyzer_factory=_UNSET,
) -> None:
    """Register per-owner agent analyzer factories from the composition root."""
    global _REPORT_ANALYZER_FACTORY, _AI_ANALYZER_FACTORY
    if report_analyzer_factory is not _UNSET:
        _REPORT_ANALYZER_FACTORY = report_analyzer_factory
    if ai_analyzer_factory is not _UNSET:
        _AI_ANALYZER_FACTORY = ai_analyzer_factory


def _build_user_redmine_service(owner_id: str) -> RedmineService:
    user_config = config_manager.for_owner(owner_id)
    repository = RedmineAgentDB(
        db_path=owner_db_path(owner_id),
        docs_dir=owner_docs_dir(owner_id),
    )
    knowledge_cfg = user_config.load_config().get("redmine_agent") or {}
    return RedmineService(
        repository=repository,
        agent=RedmineAgent(
            repository,
            redmine_config_manager=user_config,
            attachments_dir=owner_attachments_dir(owner_id),
            ai_analyzer_factory=_AI_ANALYZER_FACTORY,
            report_analyzer_factory=_REPORT_ANALYZER_FACTORY,
        ),
        knowledge_db=RedmineKnowledgeDB(owner_knowledge_db_path(owner_id)),
        knowledge_config=knowledge_cfg,
    )


def get_redmine_service_for_owner(owner_id: str) -> RedmineService:
    return _USER_REDMINE_SERVICES.get_or_create(
        owner_id,
        lambda: _build_user_redmine_service(owner_id),
    )
