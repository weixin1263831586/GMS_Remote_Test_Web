"""Lazy singleton holder for AutomationService decoupled from FastAPI routers."""

from __future__ import annotations

from pathlib import Path

from features.automation.repository import AutomationStore
from features.automation.service import AutomationService
from foundation.config import settings
from foundation.config.paths import automation_profiles_path
from foundation.ports.cluster import get_cluster_service
from foundation.storage.store_registry import process_store_registry


def default_profiles_path() -> Path:
    return automation_profiles_path(settings.project_root)


_AUTOMATION_SERVICE_HOLDER = process_store_registry.register(
    "features.automation.service",
    lambda: AutomationService(
        store=AutomationStore(settings.data_root / "automation/automation.sqlite3"),
        profiles_path=default_profiles_path(),
        cluster_provider=get_cluster_service,
    ),
)


def get_automation_service() -> AutomationService:
    return _AUTOMATION_SERVICE_HOLDER.get()
