"""Deterministic routing, an opt-in fake model bridge and a bound task registry."""

import pytest

from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry


@pytest.fixture(autouse=True)
def isolate_planning_model(monkeypatch):
    # Reset per test even if a preceding test explicitly enables the model.
    monkeypatch.setenv("GMS_ASSISTANT_KKAGENT_ENABLED", "0")
    monkeypatch.setenv("GMS_ASSISTANT_PREFER_NATIVE", "0")


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path_factory):
    """Inject the durable registry production binds at Controller startup."""
    bind_task_registry(TaskRegistry(tmp_path_factory.mktemp("task-registry") / "tasks.db"))
    try:
        yield
    finally:
        bind_task_registry(None)
