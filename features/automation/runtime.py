"""Lazy singleton holder for AutomationService decoupled from FastAPI routers."""

from __future__ import annotations

from pathlib import Path

from features.automation.repository import AutomationStore
from features.automation.service import AutomationService
from foundation.config import settings
from foundation.config_paths import automation_profiles_path
from foundation.ports.cluster import get_cluster_service


_automation_service: AutomationService | None = None


def default_profiles_path() -> Path:
    return automation_profiles_path(settings.project_root)


def get_automation_service() -> AutomationService:
    global _automation_service
    if _automation_service is None:
        _automation_service = AutomationService(
            store=AutomationStore(settings.data_root / "automation/automation.sqlite3"),
            profiles_path=default_profiles_path(),
            cluster_provider=get_cluster_service,
        )
    return _automation_service
