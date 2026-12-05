import pytest

from features.diagnosis import DiagnosisRepository


def test_owner_actor_and_terminal_fence(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner-a", "actor-a", "report-1")
    assert repo.get(key, "owner-b", "actor-a") is None
    assert repo.get(key, "owner-a", "actor-b") is None
    with pytest.raises(ValueError):
        repo.finish(key, "owner-b", "actor-a", "completed", {})
    repo.finish(key, "owner-a", "actor-a", "completed", {"conclusion_status": "possible"})
    recovered = DiagnosisRepository(path).get(key, "owner-a", "actor-a")
    assert recovered["result"]["conclusion_status"] == "possible"
    assert recovered["historical"] is True
    with pytest.raises(ValueError):
        repo.finish(key, "owner-a", "actor-a", "failed", {})
