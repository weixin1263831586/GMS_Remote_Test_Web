"""Import the modules that declare a task kind contract.

A kind exists only after its owning module is imported, and most of them are
loaded lazily on first use. Bootstrap imports them all once so durable task
recovery and registry validation see the complete declared set instead of the
subset some earlier request happened to load.
"""

from __future__ import annotations


def register_task_kinds() -> None:
    """Import every contract-owning module; imports are idempotent."""
    import features.apk.service
    import features.assistant.turn_task
    import features.automation.models
    import features.build.models
    import features.cluster.state_machine
    import features.devices.serial.task_contract
    import features.diagnosis.repository
    import features.firmware.task_contract
    import features.gms.radar.repository
    import features.gms.scanner
    import features.knowledge.upload_progress
    import features.redmine.ai_execution_ledger
    import features.redmine.daily_brief.repository
    import features.redmine.evidence.store
    import features.redmine.repository.schema
    import features.reports.task_contract
    import features.test_execution.suite_tasks  # noqa: F401
