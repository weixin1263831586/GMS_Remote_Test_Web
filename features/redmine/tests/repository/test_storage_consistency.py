import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context

import pytest

from features.redmine.knowledge.repository import RedmineKnowledgeDB
from features.redmine.repository import RedmineAgentDB
from features.redmine.repository.storage import RepositoryStorageMixin


def test_scheduled_run_claim_is_persisted_across_repository_instances(tmp_path, monkeypatch):
    monkeypatch.setattr('features.redmine.repository.schema.utc_iso', lambda: '2026-12-03T10:00:00Z')
    first = RedmineAgentDB(tmp_path / 'redmine.sqlite3', tmp_path / 'docs')
    second = RedmineAgentDB(tmp_path / 'redmine.sqlite3', tmp_path / 'docs')
    window = ('2026-12-02T10:00:00Z', '2026-12-03T10:00:00Z', 10)
    with ThreadPoolExecutor(2) as pool:
        claims = [
            pool.submit(repository.create_run, f'schedule-{number}', 'scheduled', *window)
            for number, repository in enumerate((first, second))
        ]
        assert sorted(claim.result() for claim in claims) == [False, True]
    assert first.mark_stale_running_runs() == 1
    assert not second.create_run('retry-after-restart', 'scheduled', *window)
    assert second.create_run('manual-scan', 'manual', *window)


def _claim_today_at_process_start(root, number):
    repository = RedmineAgentDB(root / 'redmine.sqlite3', root / 'docs')
    return repository.create_run(f'scheduled-{number}', 'scheduled', '', '', 10)


def test_cold_initialization_and_scheduled_claim_are_process_safe(tmp_path):
    with ProcessPoolExecutor(4, mp_context=get_context('spawn')) as pool:
        claims = [pool.submit(_claim_today_at_process_start, tmp_path, number) for number in range(4)]
        assert sorted(claim.result(timeout=30) for claim in claims) == [False, False, False, True]


@pytest.mark.parametrize(
    "repository,table,payload",
    [
        (RepositoryStorageMixin(), "redmine_agent_issue_fts", {"issue_id": 1}),
        (RedmineKnowledgeDB.__new__(RedmineKnowledgeDB), "redmine_case_facts_fts",
         {"issue_id": 1, "subject": "new", "problem_summary": "",
          "error_signature": "", "root_cause": "", "solution": "", "keywords_json": "[]"}),
    ],
)
def test_failed_fts_replacement_rolls_back_delete(repository, table, payload):
    with sqlite3.connect(":memory:") as conn:
        conn.execute(f"CREATE TABLE {table} (issue_id INTEGER, subject TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES (1, 'old')")
        conn.commit()
        with pytest.raises(sqlite3.OperationalError), conn:
            repository._replace_fts(conn, payload)
        assert conn.execute(f"SELECT subject FROM {table}").fetchone() == ("old",)


def test_issue_documents_use_atomic_publication(tmp_path):
    repository = RepositoryStorageMixin()
    repository.docs_dir = tmp_path
    path = repository.write_issue_doc(1, "first")
    assert path == str(tmp_path / "redmine-1.md")
    repository.write_issue_doc(1, "second")
    assert (tmp_path / "redmine-1.md").read_text(encoding="utf-8") == "second"
    assert list(tmp_path.iterdir()) == [tmp_path / "redmine-1.md"]


def test_scheduled_retry_budget_survives_restart_and_claim_closes_occurrence(tmp_path):
    db = tmp_path / 'redmine.sqlite3'
    docs = tmp_path / 'docs'
    instances = [RedmineAgentDB(db, docs), RedmineAgentDB(db, docs)]
    day = '2026-12-03'

    def reserve(repository, now, scan_day=day):
        return repository.reserve_scheduled_attempt(scan_day, now, retry_delay=30, max_attempts=2)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda repo: reserve(repo, 100), instances)) == [False, True]
    restarted = RedmineAgentDB(db, docs)
    assert not reserve(restarted, 129)
    assert reserve(restarted, 130)
    assert not reserve(restarted, 160)
    assert restarted.create_run('scheduled-id', 'scheduled', '', '', 10, scheduled_day=day)
    assert not restarted.create_run('duplicate', 'scheduled', '', '', 10, scheduled_day=day)
    assert reserve(restarted, 160, '2026-12-04')


def test_late_redmine_worker_cannot_overwrite_terminal_scan(tmp_path):
    repository = RedmineAgentDB(tmp_path / 'redmine.sqlite3', tmp_path / 'docs')
    assert repository.create_run('scan-1', 'manual', '', '', 10)
    assert repository.mark_stale_running_runs() == 1
    repository.update_run('scan-1', status='done', report_path='late-report')
    stored = repository.list_runs()[0]
    assert stored['status'] == 'interrupted'
    assert stored['report_path'] is None
