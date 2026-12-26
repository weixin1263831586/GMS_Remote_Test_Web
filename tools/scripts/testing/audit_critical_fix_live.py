"""Live read-only Critical Fix evidence audit; outputs aggregate statistics only."""
import argparse
import json
import os
import re
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import requests
from lxml import html


# Support direct script execution from a fresh Runner checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


sys.path.insert(0, str(find_repo_root()))

from features.gms.fetching import build_session, fetch_source
from features.gms.parsers.critical import _cf_month_link, parse_gms_bulletins
from features.gms.parsing import text_content
from features.gms.sources import SOURCES
from features.gms.update_records import bulletin_detail_coverage
from foundation.net.outbound import create_http_session
from foundation.storage.database import connect_readonly
from tools.scripts.testing.resolve_soak_host_config import resolve


API = '/api/gms-update-center/critical-patches'
FIELDS = ('year','bulletin_month','patch_id','patch_kind','android_versions','description',
          'deadline','bulletin_url','detail_text','patch_rows_json')
STATES = ('merged','partial','open','missing','unknown')


def emit(stage, **data):
    print('CF_AUDIT='+json.dumps({'stage':stage, **data}, ensure_ascii=True), flush=True)


def guarded(stage, fn):
    try:
        return fn()
    except Exception as exc:
        emit(stage, completed=False, error_type=type(exc).__name__)
        return None


def index(db):
    with connect_readonly(db) as conn:
        rows=[dict(r) for r in conn.execute('SELECT * FROM gms_update_bulletin_patches')]
        cov=bulletin_detail_coverage(conn)
    kinds=Counter(r['patch_kind'] for r in rows)
    emit('index',completed=True,records=len(rows),months_scanned=cov['months_scanned'],
         months_discovered=cov['months_discovered'],incomplete_records=cov['incomplete_records'],
         kinds={k:kinds[k] for k in ('mandatory','recommended','strongly_recommended','functional_unspecified','')},
         non_numbered=sum(not r['patch_id'] for r in rows),no_version=sum(not r['android_versions'] for r in rows),
         duplicate_month_id=sum(n-1 for n in Counter((r['year'],r['bulletin_month'],r['patch_id'])
                  for r in rows if r['patch_id']).values() if n>1))
    return rows


def compare(rows, fresh, stage, **extra):
    old={r['item_key']:r for r in rows}
    new={r['item_key']:r for r in fresh}
    shared=old.keys() & new.keys()
    emit(stage,completed=True,old_count=len(old),new_count=len(new),
         old_only=len(old.keys()-new.keys()),new_only=len(new.keys()-old.keys()),
         field_mismatches={f:sum(old[k].get(f)!=new[k].get(f) for k in shared) for f in FIELDS},**extra)


def source(rows):
    args=argparse.Namespace(browser='auto',cookie_file=None,cookie_header=None,verbose=False)
    src=next(s for s in SOURCES if s.key=='gms_bulletins')
    independent=set()
    visited=set()
    pattern=re.compile(r'^([APR])(?:\s*[-‐‑‒–—−]\s*|\s+)(\d+)\b')
    with build_session(args) as session:
        class Observed:
            def get(self,url,**kwargs):
                response=session.get(url,**kwargs)
                month=_cf_month_link(src.url,response.url)
                if response.status_code==200 and month:
                    doc=html.fromstring(response.content)
                    articles=doc.xpath('//article[contains(@class,"devsite-article")]')
                    if articles:
                        visited.add(month[1:])
                        for node in articles[0].xpath('.//h2|.//h3|.//h4|.//h5|.//h6'):
                            m=pattern.match(text_content(node))
                            if m:
                                independent.add((month[1],month[2],m[1]+'-'+m[2]))
                return response
        observed=Observed()
        parsed=parse_gms_bulletins(fetch_source(observed,src,20),session=observed,timeout=20)
    fresh=[asdict(r) for r in parsed.bulletin_patches]
    ids={(r['year'],r['bulletin_month'],r['patch_id']) for r in rows}
    compare(rows,fresh,'source',visited_months=len(visited),ready_months=sum(s=='ready' for s in parsed.bulletin_month_status.values()),
            discovered_months=len(parsed.bulletin_month_status),independent_heading_ids=len(independent),
            independent_heading_ids_missing=len(independent-ids))
    return True


def auth(host: Path) -> tuple[requests.Session, str] | None:
    cfg, _ = resolve(host / 'configs/local', dict(os.environ))
    base_url = cfg.get('GMS_SOAK_BASE_URL', '').rstrip('/')
    try:
        origin = urlsplit(base_url)
        if (
            origin.scheme != 'https' or not origin.hostname or '@' in origin.netloc
            or origin.path or origin.query or origin.fragment
        ):
            raise ValueError('Expected an HTTPS Controller origin')
    except ValueError:
        emit('auth', completed=False, controller_configured=False)
        return None

    session = create_http_session(trust_env=False)
    ca = host / 'configs/secrets/certs/gms-local-ca.crt'
    if not ca.is_file():
        ca = host / 'configs/secrets/certs/gms-local.crt'
    if ca.is_file():
        session.verify = str(ca)
    authenticated = False
    try:
        token = cfg.get('GMS_SOAK_SESSION_TOKEN')
        if token:
            session.cookies.set('gms_session', token, domain=origin.hostname, path='/', secure=True)
        elif cfg.get('GMS_SOAK_USERNAME') and cfg.get('GMS_SOAK_PASSWORD'):
            identity = {'username': cfg['GMS_SOAK_USERNAME'], 'password': cfg['GMS_SOAK_PASSWORD']}
            for path in ('/api/auth/login', '/api/auth/elevate'):
                result = session.post(base_url + path, json=identity, timeout=20, allow_redirects=False)
                if result.status_code != 200:
                    emit('auth', completed=False, http=result.status_code)
                    return None
        else:
            emit('auth', completed=False, credentials_configured=False)
            return None
        result = session.get(base_url + '/api/auth/status', timeout=20, allow_redirects=False)
        status = result.json() if result.status_code == 200 else None
        authenticated = isinstance(status, dict) and status.get('authenticated') is True
        emit('auth', completed=authenticated, http=result.status_code)
        return (session, base_url) if authenticated else None
    except (requests.RequestException, ValueError) as exc:
        emit('auth', completed=False, error_type=type(exc).__name__)
        return None
    finally:
        if not authenticated:
            session.close()


def get(session,base_url,path,params=None,timeout=100):
    r=session.get(base_url+path,params=params,timeout=timeout,allow_redirects=False)
    r.raise_for_status()
    return r.json()


def platform(session,base_url,rows):
    page=session.get(base_url+'/gms-update-center?tab=critical',timeout=20,allow_redirects=False)
    page.raise_for_status()
    doc=html.fromstring(page.content)
    items=[]
    sizes=[]
    total=None
    while total is None or len(items)<total:
        result=get(session,base_url,API,{'limit':100,'offset':len(items)})
        total=result['total']
        sizes.append(len(result['items']))
        if not result['items']:
            break
        items.extend(result['items'])
        if len(items)>10000:
            raise ValueError('unexpected index size')
    compare(rows,items,'platform',page_http=page.status_code,page_table=bool(doc.xpath('//*[@id="tables-area"]')),
            api_total=total,page_sizes=sizes,coverage=bool(result.get('coverage_complete')),
            associated_exemptions=sum(bool(r.get('exemptions')) for r in items))
    return items


def gerrit(session,base_url,items):
    cfg=get(session,base_url,'/api/gerrit-dashboard/config').get('data') or {}
    target=bool(urlsplit(str(cfg.get('base_url') or '')).hostname or cfg.get('ssh_host'))
    emit('gerrit_target',completed=target)
    if not target:
        return None
    data=get(session,base_url,API+'/gerrit',{'refresh':1})
    entries=data.get('items') or {}
    if not isinstance(entries,dict):
        raise ValueError('unexpected result')
    keys={r['item_key']:r for r in items}
    counts=Counter(r.get('status') for r in entries.values())
    versions=Counter()
    changes={}
    inconsistent=0
    for row in entries.values():
        for v in row.get('versions',[]):
            versions[v.get('status')]+=1
            if v.get('status')=='merged' and (not v.get('upstream_total') or
                v['upstream_merged']!=v['upstream_total'] or not v.get('complete_branches')):
                inconsistent+=1
        for c in [*row.get('changes',[]),*(c for up in row.get('upstreams',[]) for c in up.get('changes',[]))]:
            n=str(c.get('number') or '')
            if n.isdigit():
                changes.setdefault(n,[]).append(c)
    emit('gerrit_rollup',completed=True,configured=bool(data.get('configured')),query_error=bool(data.get('error')),
         rows=len(entries),missing_rows=len(keys.keys()-entries.keys()),statuses={k:counts[k] for k in STATES},
         versions={k:versions[k] for k in STATES},truncated=sum(bool(r.get('truncated')) for r in entries.values()),
         inconsistent_merged_versions=inconsistent,reported_changes=len(changes))
    actual={}
    errors=0
    numbers=sorted(changes,key=int)
    for i in range(0,len(numbers),15):
        batch=numbers[i:i+15]
        try:
            result=get(session,base_url,'/api/gerrit-dashboard/changes',
                       {'query':'('+' OR '.join('change:'+n for n in batch)+') limit:100'}).get('data') or {}
            errors+=bool(result.get('error') or (result.get('stats') or {}).get('moreChanges'))
            for r in result.get('items') or []:
                n=str(r.get('_number') or r.get('number') or '')
                if n in changes:
                    actual[n]=r
        except (requests.RequestException,ValueError):
            errors+=1
    mismatches=Counter()
    for n,claims in changes.items():
        if n not in actual:
            continue
        for c in claims:
            for field in ('status','branch','project'):
                if str(c.get(field) or '').casefold()!=str(actual[n].get(field) or '').casefold():
                    mismatches[field]+=1
            if c.get('subject') and not str(actual[n].get('subject') or '').startswith(str(c['subject'])):
                mismatches['subject']+=1
    emit('gerrit_independent',completed=True,requested=len(numbers),verified=len(actual),
         not_returned=len(numbers)-len(actual),failed_batches=errors,
         field_mismatches={k:mismatches[k] for k in ('status','branch','project','subject')},
         scope='reported_changes_only')
    return entries


def browser(session,base_url,items,entries):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        chromium=pw.chromium.launch(headless=True)
        try:
            ctx=chromium.new_context(viewport={'width':1600,'height':900})
            ctx.add_cookies([{'name':c.name,'value':c.value,'url':base_url} for c in session.cookies])
            page=ctx.new_page()
            page.goto(base_url+'/gms-update-center?tab=critical',wait_until='domcontentloaded',timeout=25000)
            page.wait_for_selector('#tables-area .gerrit-cell',timeout=25000)
            if entries:
                try:
                    page.wait_for_selector('#tables-area .gerrit-cell .gerrit-badge',timeout=75000)
                except Exception:
                    pass
            rendered=page.locator('#tables-area .gerrit-cell').evaluate_all("""nodes=>nodes.map(n=>{
                const b=n.querySelector('.gerrit-badge');
                const c=b&&[...b.classList].find(x=>x.startsWith('gerrit-')&&x!=='gerrit-badge');
                return {key:n.getAttribute('data-patch'),status:c&&c.slice(7)};
            })""")
            matched=[r for r in rendered if r['status'] and r['key'] in (entries or {})]
            emit('browser',completed=True,rows=len(rendered),
                 first_page_exact_order=[r['key'] for r in rendered]==[r['item_key'] for r in items[:100]],
                 gerrit_badges=len(matched),gerrit_mismatches=sum(r['status']!=entries[r['key']]['status'] for r in matched))
        finally:
            chromium.close()
    return True


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--host-root',type=Path,required=True)
    p.add_argument('--db',type=Path,required=True)
    args=p.parse_args()
    rows=guarded('index',lambda:index(args.db))
    if rows is None:
        return 1
    controller=guarded('auth',lambda:auth(args.host_root))
    platform_complete = False
    if controller is not None:
        session, base_url = controller
        with session:
            items=guarded('platform',lambda:platform(session,base_url,rows))
            if items is not None:
                entries=guarded('gerrit',lambda:gerrit(session,base_url,items))
                browser_complete = guarded('browser', lambda: browser(session, base_url, items, entries))
                platform_complete = entries is not None and browser_complete is True
    source_complete = guarded('source',lambda:source(rows))
    return int(not (platform_complete and source_complete))


if __name__=='__main__':
    raise SystemExit(main())
