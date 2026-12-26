"""Suite transfers run under the shared task registry, so tests bind one.

Production binds the registry during Controller startup; a store-level test has
no lifespan, so an isolated registry is installed here for the duration of each
test. Without it ``SuiteTaskStore.reclaim`` would have no authority to issue a
fence from, which is the behavior these tests rely on being real.
"""

import pytest

from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import task_registry


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path):
    bind_task_registry(task_registry(tmp_path / 'task_registry.sqlite3'))
    yield
    bind_task_registry(None)
