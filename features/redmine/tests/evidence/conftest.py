"""Evidence tests act as one explicit principal.

Production binds a snapshot's actor at the API boundary (``principal_actor_id``)
and a scheduled refetch declares its own. A store-level test has no request, so
it declares the principal it acts as here instead of the store accepting a
snapshot nobody performed.
"""

import pytest

from features.redmine.evidence.store import EvidenceStore


TEST_ACTOR = "actor-fixture"


@pytest.fixture(autouse=True)
def evidence_actor(monkeypatch):
    """Fill the acting principal a test did not set itself."""
    original = EvidenceStore.create_snapshot

    def create_snapshot(self, *, issue_id, download_policy="none", actor_id=""):
        return original(
            self,
            issue_id=issue_id,
            download_policy=download_policy,
            actor_id=str(actor_id or "").strip() or TEST_ACTOR,
        )

    monkeypatch.setattr(EvidenceStore, "create_snapshot", create_snapshot)
    yield
