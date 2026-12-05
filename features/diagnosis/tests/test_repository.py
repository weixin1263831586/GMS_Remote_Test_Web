import pytest

from features.diagnosis import DiagnosisRepository
from foundation.database import connect_sqlite


def test_legacy_report_receipt_keeps_subject_binding(tmp_path):
    path = tmp_path / "diagnosis.sqlite3"
    with connect_sqlite(path) as conn:
        conn.execute("""CREATE TABLE diagnosis_runs (
            diagnosis_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            actor_id TEXT NOT NULL, report_id TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, finished_at TEXT, result_json TEXT NOT NULL DEFAULT '{}'
        )""")
        conn.execute("INSERT INTO diagnosis_runs VALUES ('legacy','owner','actor','report-1','completed','','','{}')")

    DiagnosisRepository(path)
    DiagnosisRepository(path)
    reader = DiagnosisRepository(path, initialize=False)
    receipt = reader.get("legacy", "owner", "actor")
    assert receipt["report_id"] == receipt["subject_id"] == "report-1"
    assert receipt["subject_type"] == "report"
    assert reader.get("legacy", "owner", "other") is None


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


def test_startup_reconciliation_only_closes_unfinished_receipts(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    interrupted = repo.begin("owner-a", "actor-a", "report-1")
    completed = repo.begin("owner-b", "actor-b", "report-2")
    repo.finish(completed, "owner-b", "actor-b", "completed", {"conclusion_status": "possible"})
    restarted = DiagnosisRepository(path)
    # Constructing another repository during a request must not reconcile.
    assert restarted.get(interrupted, "owner-a", "actor-a")["status"] == "running"
    assert restarted.reconcile_interrupted() == 1
    receipt = restarted.get(interrupted, "owner-a", "actor-a")
    assert receipt["status"] == "failed"
    assert receipt["finished_at"]
    assert receipt["result"] == {"reason": "controller_restart", "interrupted": True}
    assert restarted.get(completed, "owner-b", "actor-b")["result"] == {"conclusion_status": "possible"}
    assert restarted.get(interrupted, "owner-b", "actor-b") is None
    assert restarted.reconcile_interrupted() == 0
    with pytest.raises(ValueError):
        restarted.finish(interrupted, "owner-a", "actor-a", "completed", {})


def test_expired_lease_cannot_publish_or_renew(tmp_path):
    path = tmp_path / "diagnosis" / "runs.sqlite3"
    repo = DiagnosisRepository(path)
    key = repo.begin("owner", "actor", "report")
    assert repo.renew(key, "owner", "actor")
    assert not repo.renew(key, "owner", "other")
    with connect_sqlite(path) as conn:
        conn.execute("UPDATE diagnosis_leases SET expires_at=0 WHERE diagnosis_id=?", (key,))
    assert not repo.renew(key, "owner", "actor")
    with pytest.raises(ValueError):
        repo.finish(key, "owner", "actor", "completed", {})
    assert repo.get(key, "owner", "actor")["status"] == "running"
    assert repo.recover_expired() == 1
    receipt = repo.get(key, "owner", "actor")
    assert receipt["status"] == "failed"
    assert receipt["result"]["reason"] == "lease_expired"
    assert repo.recover_expired() == 0


def test_completed_diagnosis_is_reused_only_inside_the_owner_boundary(tmp_path):
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    key = repo.begin("owner-a", "actor-a", "report", input_fingerprint="fp-1")
    repo.finish(key, "owner-a", "actor-a", "completed", {"conclusion": {"status": "pass"}})

    reused = repo.find_reusable("owner-a", "actor-a", "fp-1")
    assert reused is not None
    assert reused["diagnosis_id"] == key
    assert reused["reused"] is True
    assert reused["result"]["conclusion"]["status"] == "pass"

    # Another owner never reuses private evidence, even with an identical input.
    assert repo.find_reusable("owner-b", "actor-a", "fp-1") is None
    # A changed input (new stack trace / package) is a different diagnosis.
    assert repo.find_reusable("owner-a", "actor-a", "fp-2") is None
    # A caller may refuse stale evidence.
    assert repo.find_reusable("owner-a", "actor-a", "fp-1", max_age_seconds=0) is None


def test_interrupted_or_input_scoped_diagnosis_is_not_reused(tmp_path):
    repo = DiagnosisRepository(tmp_path / "diagnosis" / "runs.sqlite3")
    failed = repo.begin("owner", "actor", "report", input_fingerprint="fp-f")
    repo.finish(failed, "owner", "actor", "failed", {})
    assert repo.find_reusable("owner", "actor", "fp-f") is None

    # Free-form failure input stays with the actor that supplied it.
    supplied = repo.begin("owner", "actor-a", "input-1", subject_type="report_input",
                          input_fingerprint="fp-i")
    repo.finish(supplied, "owner", "actor-a", "completed", {})
    assert repo.find_reusable("owner", "actor-a", "fp-i", subject_type="report_input") is not None
    assert repo.find_reusable("owner", "actor-b", "fp-i", subject_type="report_input") is None
