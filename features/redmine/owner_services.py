"""Owner-scoped Redmine service registry decoupled from HTTP routers."""

from __future__ import annotations

import threading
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


_USER_REDMINE_SERVICES: dict[str, RedmineService] = {}
_USER_REDMINE_SERVICE_LOCK = threading.Lock()
_USER_REDMINE_INIT_LOCKS: dict[str, threading.Lock] = {}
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
    with _USER_REDMINE_SERVICE_LOCK:
        service = _USER_REDMINE_SERVICES.get(owner_id)
        if service is not None:
            return service
        init_lock = _USER_REDMINE_INIT_LOCKS.setdefault(owner_id, threading.Lock())
    with init_lock:
        with _USER_REDMINE_SERVICE_LOCK:
            service = _USER_REDMINE_SERVICES.get(owner_id)
            if service is not None:
                return service
        created = _build_user_redmine_service(owner_id)
        with _USER_REDMINE_SERVICE_LOCK:
            existing = _USER_REDMINE_SERVICES.get(owner_id)
            if existing is not None:
                return existing
            _USER_REDMINE_SERVICES[owner_id] = created
            return created
