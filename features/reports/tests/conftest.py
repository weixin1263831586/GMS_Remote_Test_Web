"""Bind an isolated task registry so fenced work is provable in tests.

Production binds one at Controller startup; tests inject the same dependency
instead of running unregistered work.
"""

import pytest

from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import TaskRegistry


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path_factory):
    bind_task_registry(TaskRegistry(tmp_path_factory.mktemp("task-registry") / "tasks.db"))
    try:
        yield
    finally:
        bind_task_registry(None)
