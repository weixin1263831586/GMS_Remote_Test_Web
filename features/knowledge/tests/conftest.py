"""Knowledge tests never touch the Controller's durable task registry.

``upload_progress`` uses the process registry bound at startup (the same seam
every other task kind uses), so a suite run on a development host would
otherwise write real rows and then trip its own idempotency check on the next
run (fixed browser upload tokens are reused across runs). Every test gets a
throwaway registry instead.
"""

import pytest

from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import task_registry


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path):
    registry = task_registry(tmp_path / "tasks" / "task_registry.db")
    bind_task_registry(registry)
    try:
        yield registry
    finally:
        bind_task_registry(None)
