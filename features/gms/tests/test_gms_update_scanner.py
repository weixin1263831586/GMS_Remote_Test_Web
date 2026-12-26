"""Unified source scanning, idempotence, partial coverage and lock tests."""
import sys
import threading
from collections import Counter
from contextlib import closing
from dataclasses import replace

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lxml import html

from features.gms import cli, scanner, service
from features.gms.api import router
from features.gms.fetching import BatchFetcher, canonical_url
from features.gms.mainline_records import upsert_issues
from features.gms.parsers.mainline import KnownIssue, ReleasePage
from features.gms.repository import connect
from features.gms.scan_locks import acquire_sources, busy_sources, release_sources
from features.gms.sources import SOURCES, TASK_SOURCES, sources_for_tasks
from foundation.web.error_model import ApiError, register_api_error_handler


CTS=next(s.url for s in SOURCES if s.key=='cts_downloads')
INDEX=next(s.url for s in SOURCES if s.key=='mainline_preload')
PATH='/mainline/release/release-notes/2026/nov/notes-PRELOAD-2026-11-01'
PAGE='https://docs.partner.android.com'+PATH
OTHER=PAGE+'-other'
VTS=next(s.url for s in SOURCES if s.key=='vts_downloads')


def doc(content):
    return '<html><article class="devsite-article">'+content+'</article></html>'


def cts(name='android-cts-17_r1-linux_x86-arm.zip'):
    return doc('<h2>Android 17</h2><p><a href="https://example.test/'+name+'">CTS 17 R1 ARM</a></p>')


def index(extra=False):
    return doc('<nav class="devsite-book-nav"><li><span class="devsite-nav-title-no-path">2026 Build Release Notes</span>'
               '<ul class="devsite-nav-section"><li><a href="'+PATH+'">November</a></li>'+
               ('<li><a href="'+PATH+'-other">Other</a></li>' if extra else '')+'</ul></li></nav>')


def release():
    return doc('''<table><tr><td>Preload partner zip</td><td>123456</td></tr></table>
        <h2>Android</h2><ul><li><strong>CTS known issues:</strong><ul>
        <li>[17][test] <code>Module</code> internal bug ref. 123456
        <ul><li><code>pkg.Test#testFoo</code></li></ul></li></ul></li></ul>
        <h2>Security patches in this Mainline release</h2><table>
        <tr><th>CVE</th><th>Module</th><th>Version</th></tr>
        <tr><td>CVE-2026-1234, CVE-2026-5678</td><td>Media</td><td>17</td></tr></table>''')


class Session:
    def __init__(self, pages):
        self.pages={canonical_url(k):v for k,v in pages.items()}
        self.calls=Counter()

    def __enter__(self):
        return self

    def __exit__(self,*args):
        pass

    def get(self,url,**kwargs):
        url=canonical_url(url)
        self.calls[url]+=1
        status,body=self.pages.get(url,(404,''))
        response=requests.Response()
        response.status_code=status
        response.url=url
        response.encoding='utf-8'
        response._content=body.encode('utf-8')
        return response


def scan(db,pages,keys,mode='full'):
    session=Session(pages)
    result=scanner.run_scan(db,mode,keys,session_factory=lambda _:session)
    return result,session


def test_requirements_sync_status_progress_covers_every_phase(tmp_path, monkeypatch):
    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    source = next(s for s in SOURCES if s.key == 'gms_requirements')
    locks = acquire_sources(path, [source.key])
    try:
        with closing(connect(path)) as conn:
            run_id = scanner.begin_run(conn, 'full', [source], 'manual')
            def progress():
                return service.status()['active_runs'][0]['sources'][0]
            assert (progress()['progress_percent'], progress()['progress_phase']) == (0, 'pending')
            with conn:
                conn.execute("UPDATE gms_update_source_results SET state='running' WHERE run_id=?", (run_id,))
            assert (progress()['progress_percent'], progress()['progress_phase']) == (0, 'fetching')
            with conn:
                conn.execute("UPDATE gms_update_source_results SET fetched=1 WHERE run_id=?", (run_id,))
            assert (progress()['progress_percent'], progress()['progress_phase']) == (10, 'preparing')
            with conn:
                conn.execute("UPDATE gms_update_source_results SET progress_done=45,progress_total=100 WHERE run_id=?", (run_id,))
            assert (progress()['progress_percent'], progress()['progress_phase']) == (50, 'parsing')
            with conn:
                conn.execute("UPDATE gms_update_source_results SET progress_done=100 WHERE run_id=?", (run_id,))
            assert (progress()['progress_percent'], progress()['progress_phase']) == (99, 'publishing')
            with conn:
                conn.execute("UPDATE gms_update_source_results SET state='ready' WHERE run_id=?", (run_id,))
            assert (progress()['progress_percent'], progress()['progress_phase']) == (100, 'completed')
    finally:
        release_sources(locks)


def test_mainline_child_retries_temporary_404_and_empty_article(monkeypatch):
    monkeypatch.setattr('features.gms.fetching.time.sleep', lambda _: None)

    class RecoveringSession(Session):
        def get(self, url, **kwargs):
            response = super().get(url, **kwargs)
            if self.calls[canonical_url(url)] == 1:
                response.status_code = 404
                response._content = b''
            elif self.calls[canonical_url(url)] == 2:
                response._content = b'<html><body>Temporary shell</body></html>'
            return response

    session = RecoveringSession({PAGE: (200, release())})
    fetcher = BatchFetcher(session)
    assert fetcher.get(PAGE).status_code == 200
    assert fetcher.documents[canonical_url(PAGE)][2:] == ('ready', 3)
    assert session.calls[canonical_url(PAGE)] == 3


def test_mainline_child_does_not_retry_forbidden_or_login_redirect(monkeypatch):
    monkeypatch.setattr('features.gms.fetching.time.sleep', lambda _: None)
    session = Session({PAGE: (403, '')})
    fetcher = BatchFetcher(session)
    assert fetcher.get(PAGE).status_code == 403
    assert fetcher.documents[canonical_url(PAGE)][2:] == ('failed', 1)

    class RedirectSession(Session):
        def get(self, url, **kwargs):
            response = super().get(url, **kwargs)
            response.url = 'https://accounts.google.com/ServiceLogin'
            return response

    session = RedirectSession({PAGE: (200, release())})
    fetcher = BatchFetcher(session)
    assert fetcher.get(PAGE).status_code == 200
    assert fetcher.documents[canonical_url(PAGE)][2:] == ('failed', 1)


def test_full_scan_uses_one_database_and_fetches_mainline_once(tmp_path):
    path=tmp_path/'gms_update.sqlite3'
    result,session=scan(path,{CTS:(200,cts()),INDEX:(200,index()),PAGE:(200,release())},['cts_downloads','mainline_preload'])
    assert result['state']=='completed',result
    assert session.calls[canonical_url(PAGE)]==1
    assert not (tmp_path/'mainline_known_issues.sqlite3').exists()
    assert not (tmp_path/'gms_update_monitor.sqlite3').exists()
    with closing(connect(path)) as conn:
        for table,count in [('gms_update_artifacts',1),('gms_update_mainline_packages',1),
                            ('mainline_known_issues',1),('mainline_security_patches',2)]:
            assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]==count
        assert {r[0] for r in conn.execute('SELECT origin FROM gms_update_change_events')}=={'baseline'}
    second,_=scan(path,{CTS:(200,cts()),INDEX:(200,index()),PAGE:(200,release())},['cts_downloads','mainline_preload'])
    assert second['state']=='completed' and second['changes']==0


def test_partial_source_preserves_verified_records_and_other_sources_update(tmp_path):
    path=tmp_path/'gms_update.sqlite3'
    pages={CTS:(200,cts()),INDEX:(200,index()),PAGE:(200,release())}
    first,_=scan(path,pages,['cts_downloads','mainline_preload'])
    assert first['state']=='completed',first
    pages={CTS:(200,cts('cts-new.zip')),INDEX:(200,index(extra=True)),PAGE:(200,release()),OTHER:(404,'')}
    result,_=scan(path,pages,['cts_downloads','mainline_preload','vts_downloads'])
    assert result['state']=='partial' and set(result['errors'])=={'mainline_preload','vts_downloads'}
    assert 'HTTP 404: 1' in result['errors']['mainline_preload']
    assert f"/api/gms-update-center/scan/runs/{result['run_id']}" in result['errors']['mainline_preload']
    with closing(connect(path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM mainline_known_issues').fetchone()[0]==1
        assert conn.execute('SELECT COUNT(*) FROM mainline_security_patches').fetchone()[0]==2
        assert conn.execute('SELECT file_name FROM gms_update_artifacts').fetchone()[0]=='cts-new.zip'
        assert conn.execute("SELECT state FROM gms_update_source_results WHERE run_id=? AND source_key='mainline_preload'",(result['run_id'],)).fetchone()[0]=='partial'
        assert conn.execute('SELECT COUNT(*) FROM gms_update_documents WHERE run_id=? AND status_code=404',(result['run_id'],)).fetchone()[0]==2


def test_parse_failed_preload_does_not_publish_exemptions_or_cves(tmp_path):
    database = tmp_path / 'gms_update.sqlite3'
    second_path = PATH.replace('2026-11-01', '2026-11-02')
    second_url = PAGE.replace(PATH, second_path)
    index_html = index(extra=True).replace(PATH + '-other', second_path)
    first_html = release()
    verified_pages = {INDEX: (200, index_html), PAGE: (200, first_html), second_url: (200, first_html)}
    baseline, _ = scan(database, verified_pages, ['mainline_preload'])
    assert baseline['state'] == 'completed'

    incomplete = first_html.replace('Preload partner zip', 'Unverified build')
    incomplete = incomplete.replace('pkg.Test#testFoo', 'pkg.Test#unverified')
    incomplete = incomplete.replace('CVE-2026-1234', 'CVE-2026-9999')
    verified_pages[second_url] = (200, incomplete)
    partial, _ = scan(database, verified_pages, ['mainline_preload'])
    assert partial['state'] == 'partial'
    assert 'missing PRELOAD partner zip: 1' in partial['errors']['mainline_preload']

    with closing(connect(database)) as conn:
        evidence = conn.execute(
            'SELECT state FROM gms_update_documents WHERE run_id=? AND url=?',
            (partial['run_id'], canonical_url(second_url)),
        ).fetchone()
        assert evidence['state'] == 'parse_failed'
        issues = {row['test_case'] for row in conn.execute('SELECT test_case FROM mainline_known_issues')}
        cves = {row['cve_id'] for row in conn.execute('SELECT cve_id FROM mainline_security_patches')}
        assert issues == {'pkg.Test#testFoo'}
        assert cves == {'CVE-2026-1234', 'CVE-2026-5678'}
        assert partial['changes'] == 0


def test_scan_api_returns_shared_error_envelopes(tmp_path, monkeypatch):
    monkeypatch.setattr(service, 'DB_PATH', tmp_path / 'gms_update.sqlite3')
    app = FastAPI()
    register_api_error_handler(app)
    app.include_router(router)

    with TestClient(app) as client:
        bad_source = client.post('/api/gms-update-center/scan', params={'source': 'unknown'})
        missing_run = client.get('/api/gms-update-center/scan/runs/999999')
    assert bad_source.status_code == 400
    assert bad_source.json() == {'success': False, 'error': 'unknown scan source', 'code': 'MALFORMED_REQUEST'}
    assert missing_run.status_code == 404
    assert missing_run.json() == {'success': False, 'error': 'scan run not found', 'code': 'NOT_FOUND'}


def test_incremental_checks_hash_without_generating_changes(tmp_path):
    path=tmp_path/'gms_update.sqlite3'
    pages={CTS:(200,cts())}
    first,_=scan(path,pages,['cts_downloads'])
    assert first['state']=='completed',first
    result,_=scan(path,pages,['cts_downloads'],'incremental')
    assert result['state']=='completed' and result['skipped']==1 and result['changes']==0


def test_source_locks_allow_independent_scans_and_reject_overlap(tmp_path, monkeypatch):
    path = tmp_path / 'test.db'
    first = acquire_sources(path, ['cts_downloads'])
    second = acquire_sources(path, ['gms_requirements'])
    try:
        assert first and second
        assert acquire_sources(path, ['cts_downloads', 'gts_downloads']) is None
        assert set(busy_sources(path)) == {'cts_downloads', 'gms_requirements'}
        calls = []
        monkeypatch.setattr(cli, 'run_scan', lambda db, *args, **kwargs: calls.append(db) or {'state': 'completed'})
        args = ['scan', '--db', str(path), '--source', 'cts_downloads']
        monkeypatch.setattr(sys, 'argv', args)
        assert cli.main() == 2 and not calls
        monkeypatch.setattr(sys, 'argv', [*args, '--sync-lock-fd', str(first['cts_downloads']), '--run-id', '1'])
        assert cli.main() == 0 and calls == [path]
        assert 'cts_downloads' in busy_sources(path)
    finally:
        release_sources(first)
        release_sources(second)
    assert not busy_sources(path)


def test_parallel_batches_do_not_interrupt_or_report_each_other(tmp_path, monkeypatch):
    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    first = acquire_sources(path, ['cts_downloads'])
    second = acquire_sources(path, ['gms_requirements'])
    try:
        with closing(connect(path)) as conn:
            first_id = scanner.begin_run(conn, 'full', [SOURCES[0]], 'manual')
            second_id = scanner.begin_run(conn, 'incremental', [s for s in SOURCES if s.key == 'gms_requirements'], 'manual')
        state = service.status()
        assert {run['run_id'] for run in state['active_runs']} == {first_id, second_id}
        assert service.start('full', ['cts_downloads'])['run_id'] == first_id
        with pytest.raises(ApiError) as error:
            service.start('full', ['gms_requirements'])
        assert error.value.status_code == 409
        with closing(connect(path)) as conn, conn:
            scanner.interrupt_run(conn, first_id)
        assert [run['run_id'] for run in service.status()['active_runs']] == [second_id]
        assert service.get_run(second_id)['state'] == 'running'
    finally:
        release_sources(first)
        release_sources(second)


def test_read_only_audit_does_not_create_target_database(tmp_path,monkeypatch):
    path=tmp_path/'never.sqlite3'
    called=[]
    monkeypatch.setattr(cli,'run_scan',lambda db,*args,**kwargs:called.append(db) or {'state':'completed'})
    monkeypatch.setattr(sys,'argv',['scan','--db',str(path),'--audit'])
    assert cli.main()==0 and not path.exists()
    assert called[0]!=path and not called[0].exists()


def test_restart_reports_interrupted_state(tmp_path,monkeypatch):
    path=tmp_path/'gms_update.sqlite3'
    monkeypatch.setattr(service,'DB_PATH',path)
    with closing(connect(path)) as conn:
        run_id=scanner.begin_run(conn,'full',[SOURCES[0]],'manual')
    state=service.status()
    assert state['state']=='interrupted' and state['run_id']==run_id
    assert state['mode']=='full' and state['started_at'] and not state['running']
    assert state['returncode']==1 and state['error']


def test_mainline_three_tasks_share_one_source():
    assert sources_for_tasks(['mainline','exemptions','security_patches'])==['mainline_preload']


def test_exemption_identity_retains_distinct_android_versions(tmp_path):
    issue=KnownIssue('https://example.test/notes','Notes',2026,'Nov','Android','CTS','16','cat','M','C','E','text')
    with closing(connect(tmp_path/'gms_update.sqlite3')) as conn,conn:
        upsert_issues(conn,[issue,replace(issue,android_versions='17')],'now')
        assert [r[0] for r in conn.execute('SELECT android_versions FROM mainline_known_issues ORDER BY android_versions')]==['16','17']


def test_security_patch_row_preserves_all_cves_and_ignores_note_references():
    from features.gms.parsers.mainline import extract_security_patches

    page = ReleasePage(2026, 'Nov', 'https://example.test/notes')
    doc = html.fromstring('''<article class="devsite-article">
        <h2>Security patches in this Mainline release</h2>
        <table><tr><th>CVE</th><th>Module</th><th>Version</th></tr>
        <tr><td>CVE-2026-1234, CVE-2026-5678, CVE-2026-1234</td>
        <td>Media</td><td>16; reference CVE-2026-9999</td></tr>
        <tr><td>CVE-2026-5678</td><td>Network</td><td>17</td></tr></table>
        </article>''')
    rows = extract_security_patches(page, doc)
    assert [(r.cve_id, r.mainline_module) for r in rows] == [
        ('CVE-2026-1234','Media'), ('CVE-2026-5678','Media'), ('CVE-2026-5678','Network')]
    assert rows[0].version_note == '16; reference CVE-2026-9999'


def test_mainline_fingerprint_keeps_previous_encoding():
    import hashlib

    from features.gms.parsing import mainline_doc_hash, stable_doc_hash

    document = html.fromstring('<article class="devsite-article"><h2>Notes</h2><script>ignored</script><a href="/a">Link</a><table><tr><td rowspan="2">Patch</td></tr></table></article>')
    previous_payload = repr(('Notes Link Patch', ['/a'], [('h2', None, None), ('td', '2', None)]))
    assert mainline_doc_hash(document) == hashlib.sha256(previous_payload.encode('utf-8')).hexdigest()
    assert stable_doc_hash(document) != mainline_doc_hash(document)


def test_manual_workers_run_all_disjoint_groups_concurrently(tmp_path, monkeypatch):
    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    groups = ['requirements', 'packages', 'mainline', 'artifacts', 'bulletins']
    entered = threading.Barrier(len(groups) + 1)
    finish = threading.Event()
    finished = threading.Condition()
    remaining = set()
    from types import SimpleNamespace

    def fake_command(argv, **kwargs):
        run_id = int(argv[argv.index('--run-id') + 1])
        entered.wait(timeout=15)
        assert finish.wait(timeout=15)
        with closing(connect(path)) as conn, conn:
            conn.execute("UPDATE gms_update_source_results SET state='ready' WHERE run_id=?", (run_id,))
            conn.execute("UPDATE gms_update_scan_runs SET state='completed',success=1 WHERE id=?", (run_id,))
        return SimpleNamespace(ok=True, stderr='')

    original_release = service.release_sources

    def release(descriptors):
        original_release(descriptors)
        with finished:
            remaining.difference_update(descriptors)
            finished.notify_all()

    monkeypatch.setattr(service, 'run_local_command', fake_command)
    monkeypatch.setattr(service, 'release_sources', release)
    runs = []
    try:
        for task in groups:
            keys = sources_for_tasks([task])
            remaining.update(keys)
            runs.append(service.start('full', keys))
        entered.wait(timeout=15)
        assert len({run['run_id'] for run in runs}) == len(groups)
        assert len(service.status()['active_runs']) == len(groups)
        assert service.start('full', sources_for_tasks(['exemptions']))['run_id'] == runs[2]['run_id']
    finally:
        finish.set()
        with finished:
            assert finished.wait_for(lambda: not remaining, timeout=15)
    assert not service.status()['running']
    assert all(service.get_run(run['run_id'])['state'] == 'completed' for run in runs)


def test_status_is_read_only_and_reports_storage_error(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    with closing(connect(path)) as conn:
        scanner.begin_run(conn, 'full', [SOURCES[0]], 'manual')
    monkeypatch.setattr(service, 'connect', lambda *_: (_ for _ in ()).throw(AssertionError('status must not initialize schema')))
    app = FastAPI()
    register_api_error_handler(app)
    app.include_router(router)
    with TestClient(app) as client:
        result = client.get('/api/gms-update-center/scan/status')
        assert result.status_code == 200
        assert result.json()['data']['status']['state'] == 'interrupted'
        assert result.json()['data']['status']['task_sources'] == {key: list(value) for key, value in TASK_SOURCES.items()}
        assert not list(tmp_path.glob('*.sync.lock'))
        def unavailable():
            raise sqlite3.OperationalError('database is locked')
        monkeypatch.setattr(service, '_read_connection', unavailable)
        result = client.get('/api/gms-update-center/scan/status')
        assert result.status_code == 503
        assert result.json()['success'] is False


def test_wal_status_reads_during_independent_source_write(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    descriptors = acquire_sources(path, ['cts_downloads'])
    try:
        with closing(connect(path)) as writer:
            assert writer.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
            run_id = scanner.begin_run(writer, 'full', [SOURCES[0]], 'manual')
            with closing(sqlite3.connect(path, timeout=0.1)) as reader:
                reader.execute('BEGIN')
                reader.execute('SELECT * FROM gms_update_scan_runs').fetchall()
                writer.execute('BEGIN IMMEDIATE')
                writer.execute("UPDATE gms_update_source_results SET state='running' WHERE run_id=?", (run_id,))
                state = service.status()
                assert state['busy_sources'] == ['cts_downloads']
                assert state['active_runs'][0]['run_id'] == run_id
                writer.commit()
                reader.rollback()
            assert service.get_run(run_id)['sources'][0]['state'] == 'running'
    finally:
        release_sources(descriptors)


def test_lost_scan_cannot_publish_catalog_or_ready_source(tmp_path):
    """A run that has left ``running`` must not commit a newer catalog."""
    path = tmp_path / 'gms_update.sqlite3'
    kept = 'android-cts-kept.zip'
    first, _ = scan(path, {CTS: (200, cts(kept))}, ['cts_downloads'])
    assert first['state'] == 'completed', first

    class InterruptDuringFetch(Session):
        def get(self, url, **kwargs):
            with closing(connect(path)) as conn:
                run_id = conn.execute(
                    "SELECT id FROM gms_update_scan_runs WHERE state='running'"
                ).fetchone()[0]
                with conn:
                    scanner.interrupt_run(conn, run_id, 'stopped')
            return super().get(url, **kwargs)

    result = scanner.run_scan(
        path, 'full', ['cts_downloads'],
        session_factory=lambda _args: InterruptDuringFetch({CTS: (200, cts('android-cts-new.zip'))}),
    )
    assert result['state'] == 'interrupted'
    with closing(connect(path)) as conn:
        names = {row[0] for row in conn.execute('SELECT file_name FROM gms_update_artifacts')}
        source_states = {
            row[0] for row in conn.execute(
                "SELECT state FROM gms_update_source_results WHERE run_id!=?",
                (conn.execute(
                    "SELECT id FROM gms_update_scan_runs WHERE state='completed'"
                ).fetchone()[0],),
            )
        }
        projected = [
            row[0] for row in conn.execute(
                """SELECT status FROM task_status_outbox
                   WHERE kind='gms_update_scan' AND task_id!=?
                   ORDER BY seq""",
                (str(conn.execute(
                    "SELECT id FROM gms_update_scan_runs WHERE state='completed'"
                ).fetchone()[0]),),
            )
        ]
    assert names == {kept}
    assert source_states == {'interrupted'}
    assert projected[-1] == 'interrupted'
    assert 'completed' not in projected


def test_scan_finish_does_not_overwrite_an_interrupted_run(tmp_path):
    path = tmp_path / 'gms_update.sqlite3'
    source = next(item for item in SOURCES if item.key == 'cts_downloads')
    seen = {}

    class InterruptOnEnter:
        def __enter__(self):
            with closing(connect(path)) as conn:
                run_id = conn.execute('SELECT id FROM gms_update_scan_runs').fetchone()[0]
                seen['id'] = run_id
                with conn:
                    scanner.interrupt_run(conn, run_id, 'stopped')
            return Session({source.url: (200, cts())})

        def __exit__(self, *_args):
            return False

    result = scanner.run_scan(path, 'full', ['cts_downloads'], session_factory=lambda _args: InterruptOnEnter())
    assert result['state'] == 'interrupted'
    with closing(connect(path)) as conn:
        state = conn.execute(
            'SELECT state FROM gms_update_scan_runs WHERE id=?', (seen['id'],),
        ).fetchone()[0]
    assert state == 'interrupted'


def test_failed_process_does_not_rewrite_a_completed_scan(tmp_path, monkeypatch):
    from foundation.proc.command_result import CommandResult

    path = tmp_path / 'gms_update.sqlite3'
    monkeypatch.setattr(service, 'DB_PATH', path)
    source = next(item for item in SOURCES if item.key == 'cts_downloads')
    with closing(connect(path)) as conn:
        run_id = scanner.begin_run(conn, 'full', [source], 'manual')
        conn.execute(
            "UPDATE gms_update_scan_runs SET state='completed',success=1 WHERE id=?",
            (run_id,),
        )
        conn.commit()
    monkeypatch.setattr(
        service, 'run_local_command',
        lambda *_args, **_kwargs: CommandResult(code=1, stderr='scanner exited'),
    )
    with pytest.raises(RuntimeError, match='批次状态不一致'):
        service.execute_reserved('full', ['cts_downloads'], descriptors={source.key: 1}, run_id=run_id)
    assert service.get_run(run_id)['state'] == 'completed'
