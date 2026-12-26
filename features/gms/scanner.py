"""Unified, source-transactional GMS scanner; no legacy database reads."""
import argparse
import json
import logging
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from foundation.observability.timestamps import utc_iso_offset as utc_now
from foundation.security.redaction import redact_sensitive_text
from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    register_task_kind,
    validate_transition,
)
from foundation.task_runtime.mirror import (
    bound_task_registry,
    flush_task_outbox,
    quarantined_outbox_head,
    reconcile_task_outbox_conflict,
    stage_task_mirror,
    summarize_task_outbox,
)

from . import mainline_records as mr
from .fetching import BatchFetcher, PartnerSessionUnverifiedError, build_session, canonical_url, fetch_source
from .models import ParsedSource
from .parsers import PARSERS, mainline_entries, parse_mainline_package
from .parsers import mainline as ml
from .parsing import stable_hash
from .repository import connect
from .sources import MAINLINE, select_sources
from .update_records import bulletin_detail_coverage, record_change, sync_source


# An update-center scan keeps the same machine as the radar scan: a run that
# stopped without completing is reported as interrupted, never as a success.
GMS_UPDATE_SCAN = register_task_kind(TaskKindContract(
    kind='gms_update_scan',
    scope=TaskScope.SYSTEM,
    transitions={'running': {'completed', 'partial', 'failed', 'interrupted'}},
    phases={
        'running': TaskPhase.RUNNING,
        'completed': TaskPhase.SUCCEEDED,
        'partial': TaskPhase.PARTIAL,
        'failed': TaskPhase.FAILED,
        'interrupted': TaskPhase.FAILED,
    },
    terminal=frozenset({'completed', 'partial', 'failed', 'interrupted'}),
    resumable=frozenset({'running'}),
    cancellable=frozenset({'running'}),
))


def repair_scan_outbox_conflict(path, *, seq: int, expected_reason: str) -> bool:
    """Redeliver a quarantined GMS scan projection after checking run state truth."""
    reason = str(expected_reason or '').strip()
    db_path = Path(path)
    row = quarantined_outbox_head(db_path, seq=seq, expected_reason=reason)
    if row is None or row['kind'] != 'gms_update_scan':
        return False
    with closing(connect(db_path)) as conn:
        run = conn.execute(
            'SELECT state FROM gms_update_scan_runs WHERE id=?',
            (str(row['task_id']),),
        ).fetchone()
    if run is None or str(run[0]) != str(row['status']) or str(row['owner_id'] or ''):
        return False
    registry = bound_task_registry()
    if registry is None:
        return False
    durable_id = idempotency_key('gms_update_scan', row['task_id'], owner_id='')
    record = registry.get(durable_id, owner_id='')
    if record is None or record.actor_id != str(row['actor_id'] or ''):
        return False
    target = str(row['status'])
    if record.status != target and not validate_transition('gms_update_scan', record.status, target):
        return False
    return reconcile_task_outbox_conflict(db_path, seq=int(seq), expected_reason=reason)


def flush_scan_events(path) -> None:
    """Deliver committed scan states and repair provably valid outbox conflicts."""
    if not path:
        return
    try:
        db_path = Path(path)
        flush_task_outbox(db_path)
        for item in summarize_task_outbox(db_path).get('conflicts') or []:
            repair_scan_outbox_conflict(
                db_path,
                seq=int(item['seq']),
                expected_reason=str(item.get('conflict_reason') or ''),
            )
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).exception("GMS scan task event delivery failed; retained for replay")


# Bump whenever parser semantics change. A new parser is a reindex, not
# evidence that Google published new information.
PARSER_VERSION = '11'
ISSUE_KEYS = ('product_section','issue_type','test_module','test_case','exemption_id','android_versions')
CVE_KEYS = ('source_url','cve_id','mainline_module')
VOLATILE = {'id','first_seen_at','last_seen_at','content_hash','detail_fetched_at'}


def recover_interrupted(conn, keys):
    """Only recover batches overlapping sources already exclusively reserved."""
    placeholders = ','.join('?' for _ in keys)
    ids = [row[0] for row in conn.execute(
        f"""SELECT DISTINCT s.id FROM gms_update_scan_runs s
            JOIN gms_update_source_results r ON r.run_id=s.id
            WHERE s.state='running' AND r.source_key IN ({placeholders})""", tuple(keys))]
    for run_id in ids:
        interrupt_run(conn, run_id)


def interrupt_run(conn, run_id, error='scan interrupted'):
    if not validate_transition('gms_update_scan', 'running', 'interrupted'):
        raise ValueError('invalid gms update scan transition: running -> interrupted')
    conn.execute("""UPDATE gms_update_source_results SET state='interrupted',error=?
                    WHERE run_id=? AND state IN ('pending','running')""", (error, run_id))
    updated = conn.execute("""UPDATE gms_update_scan_runs SET state='interrupted',finished_at=?,success=0,
                    error=? WHERE id=? AND state='running'""", (utc_now(), error, run_id))
    if updated.rowcount == 1:
        stage_task_mirror(conn, "gms_update_scan", str(run_id), owner_id="", status="interrupted")


def run_is_executing(conn, run_id) -> bool:
    """Catalog and source writes belong only to the run that is still executing."""
    row = conn.execute(
        'SELECT state FROM gms_update_scan_runs WHERE id=?', (run_id,),
    ).fetchone()
    return row is not None and row[0] == 'running'


def begin_run(conn, mode, sources, trigger):
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        recover_interrupted(conn, [source.key for source in sources])
        stamp = utc_now()
        cursor = conn.execute("""INSERT INTO gms_update_scan_runs
            (mode,source_filter,started_at,finished_at,sources_scanned,sources_skipped,
             artifacts_total,packages_total,requirement_sections_total,requirement_table_rows_total,
             changes_total,success,error,state,parser_version,trigger)
            VALUES(?,?,?,?,0,0,0,0,0,0,0,0,'','running',?,?)""",
            (mode, ','.join(s.key for s in sources), stamp, stamp, PARSER_VERSION, trigger))
        run_id = cursor.lastrowid
        conn.executemany("""INSERT INTO gms_update_source_results(run_id,source_key,state)
                         VALUES(?,?,'pending')""", [(run_id, s.key) for s in sources])
        stage_task_mirror(conn, "gms_update_scan", str(run_id), owner_id="", status="running")
    flush_scan_events(conn.execute("PRAGMA database_list").fetchone()[2])
    return run_id


def mainline_data(fetched, fetcher, timeout, depth):
    """Discover all pages and parse each verified DOM once for all outputs."""
    index = fetched.doc
    years = ml.extract_release_years(index)
    if not years:
        raise ValueError('no Mainline release years discovered')
    pages = {}
    for year in years:
        entries = ml.extract_release_pages(index, fetched.final_url, year)
        if not entries:
            raise ValueError('Mainline release year has no pages')
        for p in entries:
            url = canonical_url(p.url)
            path = urlsplit(url).path
            if not path.startswith('/mainline/release/release-notes/'):
                raise ValueError('unexpected Mainline release navigation link')
            pages[url] = ml.ReleasePage(p.year, p.label, url)
    preload_entries=mainline_entries(fetched,depth)
    if not preload_entries:
        raise ValueError('no Mainline PRELOAD links discovered')
    preload={}
    for entry in mainline_entries(fetched,0):
        year,_,slug,url=entry
        url=canonical_url(url)
        pages.setdefault(url,ml.ReleasePage(year,slug,url))
    for entry in preload_entries:
        preload[canonical_url(entry[3])]=entry
    # Register discovered pages before fetching so cancellation is observable.
    for url in pages:
        fetcher.documents.setdefault(url,(0,'','pending',0))
        if fetcher.on_document:
            fetcher.on_document(url,fetcher.documents[url])
    results=[]
    packages=[]
    failures=[]
    for p in sorted(pages.values(), key=lambda x: (x.year, x.url), reverse=True):
        try:
            f=ml.fetch_page(fetcher,p.url,timeout)
            if fetcher.documents[p.url][2]!='ready':
                raise ValueError('release document redirected or missing article')
            issues=ml.extract_known_issues(p,f.doc)
            patches=ml.extract_security_patches(p,f.doc)
            if p.url in preload:
                packages.append(parse_mainline_package(fetched, preload[p.url], f.doc))
            results.append((p, f, issues, patches))
        except Exception as exc:
            code,digest,state,attempts=fetcher.documents[p.url]
            if state == 'ready':
                reason = ('missing PRELOAD partner zip' if 'missing partner zip evidence' in str(exc)
                          else f'parse error ({type(exc).__name__})')
            elif code == 200:
                reason = 'HTTP 200 invalid article or redirect'
            elif code == 0:
                reason = 'request failed'
            else:
                reason = f'HTTP {code}'
            failures.append((p.url, reason))
            if state=='ready':
                fetcher.documents[p.url]=(code,digest,'parse_failed',attempts)
                if fetcher.on_document:
                    fetcher.on_document(p.url,fetcher.documents[p.url])
    if not results or not packages:
        raise ValueError(f'Mainline no usable release or PRELOAD evidence; {len(failures)}/{len(pages)} pages failed')
    return results, ParsedSource(mainline_packages=packages), failures


def business(row):
    return {k:v for k,v in dict(row).items() if k not in VOLATILE}


def publish_mainline(conn, run_id, results, stamp, *, complete):
    old_urls = {r[0] for r in conn.execute('SELECT source_url FROM mainline_release_note_pages')}
    urls = {p.url for p, *_ in results}
    if old_urls - urls and complete:
        raise ValueError('previously indexed Mainline documents missing from navigation')
    issues = ml.dedupe_issues([r for _,_,items,_ in results for r in items], set())
    patches = [r for _,_,_,items in results for r in items]
    total_changes = 0
    for table, keys, records, upsert, entity in (
        ('mainline_known_issues', ISSUE_KEYS, issues, mr.upsert_issues, 'mainline_exemption'),
        ('mainline_security_patches', CVE_KEYS, patches, mr.upsert_security_patches, 'mainline_cve'),
    ):
        def identity(row, keys=keys):
            return tuple(row[k] for k in keys)
        before = {identity(r):dict(r) for r in conn.execute(f'SELECT * FROM {table}')}
        after = {identity(asdict(r)):asdict(r) for r in records}
        if len(after) != len(records):
            raise ValueError('conflicting Mainline record identity')
        if complete and before and not after:
            raise ValueError('Mainline parser produced no records; previous evidence retained')
        if not complete:
            # An unavailable newer page must not be replaced by an older
            # occurrence of the same exemption. Never delete on partial coverage.
            after={k:r for k,r in after.items() if k not in before or before[k]['source_url'] in urls}
            records=[r for r in records if identity(asdict(r)) in after]
        for key in sorted(before.keys() | after.keys()):
            if not complete and key not in after:
                continue
            old, new = before.get(key), after.get(key)
            if old and new and business(old) == business(new):
                continue
            typ = 'added' if old is None else 'removed' if new is None else 'changed'
            record_change(conn, run_id=run_id, source_key=MAINLINE, entity_type=entity,
                entity_key=stable_hash(list(key))[:32], change_type=typ,
                before_json=json.dumps(business(old),ensure_ascii=False) if old else '',
                after_json=json.dumps(business(new),ensure_ascii=False) if new else '', detected_at=stamp)
            total_changes += 1
            if new is None:
                conn.execute(f'DELETE FROM {table} WHERE '+' AND '.join(k+'=?' for k in keys),key)
        upsert(conn, records, stamp)
    for p,f,items,_ in results:
        old = mr.get_page_state(conn,p.url)
        mr.upsert_page_state(conn,p,f,len(items),stamp,changed=not old or old['content_hash']!=f.content_hash)
    return len(issues), len(patches), total_changes


def record_documents(conn, run_id, source, docs):
    conn.executemany('''INSERT OR REPLACE INTO gms_update_documents
        (run_id,source_key,url,status_code,content_hash,state,attempts) VALUES(?,?,?,?,?,?,?)''',
        [(run_id,source,url,*value) for url,value in docs.items()])


def run_scan(path, mode='full', keys=None, *, trigger='manual', timeout=25,
             browser='auto', mainline_depth=0, session_factory=build_session, run_id=None):
    """Caller owns the requested source locks throughout the batch."""
    sources = select_sources(keys)
    if mode not in ('full','incremental'):
        raise ValueError('invalid scan mode')
    args = argparse.Namespace(browser=browser,cookie_file=None,cookie_header=None,verbose=False)
    errors = {}
    counts = dict(scanned=0,skipped=0,artifacts=0,packages=0,sections=0,rows=0,changes=0)
    with closing(connect(path)) as conn:
        if run_id is None:
            run_id = begin_run(conn,mode,sources,trigger)
        else:
            row = conn.execute('SELECT mode,source_filter,trigger,state FROM gms_update_scan_runs WHERE id=?', (run_id,)).fetchone()
            expected = (mode, ','.join(source.key for source in sources), trigger, 'running')
            if row is None or tuple(row) != expected:
                raise ValueError('scan reservation does not match persisted batch')
        try:
            with session_factory(args) as session:
                fetcher = BatchFetcher(session)
                for source in sources:
                    fetcher.begin_source()
                    def on_document(url,evidence,source_key=source.key):
                        with conn:
                            if not run_is_executing(conn, run_id):
                                return
                            record_documents(conn,run_id,source_key,{url:evidence})
                            conn.execute('''UPDATE gms_update_source_results SET discovered=?,fetched=?
                                WHERE run_id=? AND source_key=?''',
                                (len(fetcher.documents),sum(v[2] in ('ready','parse_failed') for v in fetcher.documents.values()),run_id,source_key))
                    fetcher.on_document=on_document
                    with conn:
                        if not run_is_executing(conn, run_id):
                            break
                        conn.execute("UPDATE gms_update_source_results SET state='running' WHERE run_id=? AND source_key=?",
                                     (run_id,source.key))
                    try:
                        fetched = fetch_source(fetcher,source,timeout)
                        if not run_is_executing(conn, run_id):
                            break
                        if fetcher.documents[canonical_url(source.url)][2] != 'ready':
                            raise ValueError('source document redirected or missing article')
                        previous = conn.execute("""SELECT r.fingerprint,s.parser_version FROM gms_update_source_results r
                            JOIN gms_update_scan_runs s ON s.id=r.run_id
                            WHERE r.source_key=? AND r.state IN ('ready','unchanged') ORDER BY r.run_id DESC LIMIT 1""",
                            (source.key,)).fetchone()
                        parser = PARSERS[source.parser]
                        if (mode=='incremental' and source.key not in (MAINLINE,'gms_bulletins','gms_requirements')
                                and previous and previous['parser_version']==PARSER_VERSION
                                and previous['fingerprint']==stable_hash(sorted((u,v[1]) for u,v in fetcher.documents.items()))):
                            from .update_records import upsert_source
                            with conn:
                                if not run_is_executing(conn, run_id):
                                    break
                                upsert_source(conn,fetched,utc_now())
                                record_documents(conn,run_id,source.key,fetcher.documents)
                                conn.execute("""UPDATE gms_update_source_results SET state='unchanged',discovered=1,
                                    fetched=1,fingerprint=? WHERE run_id=? AND source_key=?""",
                                    (previous['fingerprint'],run_id,source.key))
                            counts['skipped']+=1
                            continue
                        # Mainline pages are shared by all three output categories.
                        results=[]
                        partial_error=''
                        if source.key==MAINLINE:
                            results,parsed,failures=mainline_data(fetched,fetcher,timeout,mainline_depth)
                            old_urls={r[0] for r in conn.execute('SELECT source_url FROM mainline_release_note_pages')}
                            discovered=set(fetcher.documents)
                            missing=old_urls-discovered
                            if failures or missing:
                                reasons = Counter(reason for _, reason in failures)
                                details = ', '.join(f'{reason}: {count}' for reason, count in sorted(reasons.items()))
                                partial_error = (f'Mainline coverage incomplete: {len(failures)} failed, '
                                                 f'{len(missing)} previously indexed pages absent; '
                                                 'verified records published without deletion')
                                if details:
                                    partial_error += f'; failure breakdown: {details}'
                                partial_error += f'; scan evidence: /api/gms-update-center/scan/runs/{run_id}'
                        elif source.key=='gms_bulletins':
                            parsed=parser(fetched,session=fetcher,timeout=timeout)
                            if not parsed.bulletin_month_status or any(v!='ready' for v in parsed.bulletin_month_status.values()):
                                raise ValueError('Critical Fix monthly coverage incomplete')
                        elif source.key=='gms_requirements':
                            def on_progress(done, total, *, source_key=source.key):
                                with conn:
                                    if not run_is_executing(conn, run_id):
                                        return
                                    conn.execute('''UPDATE gms_update_source_results
                                        SET progress_done=?,progress_total=? WHERE run_id=? AND source_key=?''',
                                        (done,total,run_id,source_key))
                            parsed=parser(fetched,session=fetcher,on_progress=on_progress)
                        else:
                            parsed=parser(fetched,session=fetcher)
                        fingerprint=stable_hash(sorted((u,v[1]) for u,v in fetcher.documents.items()))
                        origin=('partial' if partial_error else 'baseline' if previous is None else
                                'reindex' if previous['parser_version']!=PARSER_VERSION or previous['fingerprint']==fingerprint
                                else 'source_changed')
                        stamp=utc_now()
                        with conn:
                            if not run_is_executing(conn, run_id):
                                break
                            _, changes, parsed=sync_source(conn,run_id,fetched,force=True,timestamp=stamp,
                                                           parsed=parsed,mainline_depth=mainline_depth)
                            extra=0
                            if source.key==MAINLINE:
                                issues,patches,additional=publish_mainline(conn,run_id,results,stamp,complete=not partial_error)
                                extra=issues+patches
                                changes+=additional
                            if source.key=='gms_bulletins' and not bulletin_detail_coverage(conn)['coverage_complete']:
                                raise ValueError('Critical Fix previous evidence not fully covered')
                            total=sum(len(getattr(parsed,f)) for f in ('artifacts','gms_packages','mainline_packages',
                                'bulletin_patches','requirement_sections','requirement_table_rows','requirement_version_tags'))+extra
                            conn.execute('UPDATE gms_update_change_events SET origin=? WHERE run_id=? AND source_key=?',
                                         (origin,run_id,source.key))
                            record_documents(conn,run_id,source.key,fetcher.documents)
                            conn.execute("""UPDATE gms_update_source_results SET state=?,discovered=?,fetched=?,
                                parsed=?,fingerprint=?,origin=?,error=? WHERE run_id=? AND source_key=?""",
                                ('partial' if partial_error else 'ready',len(fetcher.documents),
                                 sum(v[2] in ('ready','parse_failed') for v in fetcher.documents.values()),
                                 total,fingerprint,origin,partial_error,run_id,source.key))
                        if partial_error:
                            errors[source.key]=partial_error
                        else:
                            counts['scanned']+=1
                        counts['changes']+=changes
                        counts['artifacts']+=len(parsed.artifacts)
                        counts['packages']+=len(parsed.gms_packages)+len(parsed.mainline_packages)
                        counts['sections']+=len(parsed.requirement_sections)
                        counts['rows']+=len(parsed.requirement_table_rows)
                    except Exception as exc:
                        if not run_is_executing(conn, run_id):
                            break
                        if isinstance(exc, PartnerSessionUnverifiedError):
                            url = canonical_url(source.url)
                            code, digest, _, attempts = fetcher.documents[url]
                            fetcher.documents[url] = (code, digest, 'partner_session_unverified', attempts)
                        error=redact_sensitive_text(str(exc))[:1000]
                        errors[source.key]=error
                        with conn:
                            if not run_is_executing(conn, run_id):
                                break
                            record_documents(conn,run_id,source.key,fetcher.documents)
                            conn.execute("""UPDATE gms_update_source_results SET state='failed',discovered=?,fetched=?,error=?
                                WHERE run_id=? AND source_key=?""",(len(fetcher.documents),
                                sum(v[2]=='ready' for v in fetcher.documents.values()),error,run_id,source.key))
        except Exception as exc:
            errors['scanner']=redact_sensitive_text(str(exc))[:1000]
        finally:
            state='completed' if not errors else 'partial' if (counts['scanned']+counts['skipped'] or conn.execute("SELECT 1 FROM gms_update_source_results WHERE run_id=? AND state='partial'",(run_id,)).fetchone()) else 'failed'
            if not validate_transition('gms_update_scan', 'running', state):
                raise ValueError(f'invalid gms update scan transition: running -> {state}')
            with conn:
                # A recovered or interrupted run already has a terminal projection.
                # The executor that lost it must not rewrite sources or stage another.
                if not run_is_executing(conn, run_id):
                    persisted=conn.execute(
                        'SELECT state FROM gms_update_scan_runs WHERE id=?', (run_id,),
                    ).fetchone()
                    if persisted:
                        state=persisted[0]
                else:
                    conn.execute("""UPDATE gms_update_source_results SET state='failed',error='scan not executed'
                        WHERE run_id=? AND state IN ('pending','running')""",(run_id,))
                    updated=conn.execute("""UPDATE gms_update_scan_runs SET finished_at=?,sources_scanned=?,sources_skipped=?,
                        artifacts_total=?,packages_total=?,requirement_sections_total=?,requirement_table_rows_total=?,
                        changes_total=?,success=?,error=?,state=? WHERE id=? AND state='running'""",
                        (utc_now(),counts['scanned'],counts['skipped'],counts['artifacts'],counts['packages'],
                         counts['sections'],counts['rows'],counts['changes'],int(not errors),
                         json.dumps(errors,ensure_ascii=False),state,run_id))
                    if updated.rowcount != 1:
                        persisted=conn.execute('SELECT state FROM gms_update_scan_runs WHERE id=?',(run_id,)).fetchone()
                        if persisted:
                            state=persisted[0]
                    else:
                        stage_task_mirror(conn, "gms_update_scan", str(run_id), owner_id="", status=state)
            flush_scan_events(path)
    return {'run_id':run_id,'state':state,'errors':errors,**counts}
