"""Automation unit tests act as one explicit test principal.

Production binds a run's Owner and Actor at the service boundary (a human
principal or a declared machine trigger). A store-level test has no HTTP
session, so it declares the identity it acts as here instead of letting the
store accept a run that the shared task registry could never address.

The shared task registry is the only issuer of execution fences, so these
tests bind an isolated registry for the duration of each test exactly as
bootstrap does for the Controller process.
"""

import pytest

from features.automation.models import AutomationRunCreateRequest
from foundation.task_runtime.mirror import bind_task_registry
from foundation.task_runtime.registry import task_registry


TEST_OWNER = 'owner-fixture'
TEST_ACTOR = 'actor-fixture'


@pytest.fixture(autouse=True)
def test_run_identity(monkeypatch):
    """Fill the identity fields a test did not set itself."""
    original = AutomationRunCreateRequest.to_run_dict

    def to_run_dict(self, run_id):
        payload = original(self, run_id)
        if not str(payload.get('created_by') or '').strip():
            payload['created_by'] = TEST_OWNER
        if not str(payload.get('actor_id') or '').strip():
            payload['actor_id'] = TEST_ACTOR
        return payload

    monkeypatch.setattr(AutomationRunCreateRequest, 'to_run_dict', to_run_dict)
    yield


@pytest.fixture(autouse=True)
def isolated_task_registry(tmp_path):
    """Bind a per-test registry so run fences are issued by a real authority."""
    bind_task_registry(task_registry(tmp_path / 'task_registry.sqlite3'))
    yield
    bind_task_registry(None)
