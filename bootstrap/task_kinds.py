"""Import the modules that declare a task kind contract.

A kind exists only after its owning module is imported, and most of them are
loaded lazily on first use. Bootstrap imports them all once so durable task
recovery and registry validation see the complete declared set instead of the
subset some earlier request happened to load.
"""

from __future__ import annotations

from importlib import import_module


def register_task_kinds() -> None:
    """Import every contract-owning module; imports are idempotent."""
    for module in (
        "features.apk.service",
        "features.assistant.turn_task",
        "features.automation.models",
        "features.build.models",
        "features.cluster.state_machine",
        "features.devices.serial.task_contract",
        "foundation.diagnosis.repository",
        "features.firmware.task_contract",
        "features.gms.radar.repository",
        "features.gms.scanner",
        "features.knowledge.upload_progress",
        "features.redmine.ai_execution_ledger",
        "features.redmine.daily_brief.repository",
        "features.redmine.evidence.store",
        "features.redmine.repository.schema",
        "features.reports.task_contract",
        "features.test_execution.suite_tasks",
    ):
        import_module(module)
