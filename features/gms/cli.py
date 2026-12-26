"""The only production scan CLI."""
import argparse
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from foundation.storage.database import open_sqlite

from .repository import DB_PATH
from .scan_locks import acquire_sources, release_sources, source_lock
from .scanner import run_scan
from .sources import SOURCE_KEYS, select_sources


def main():
    p=argparse.ArgumentParser(description='Scan the seven GMS update sources into one database')
    p.add_argument('--db',type=Path,default=DB_PATH)
    p.add_argument('--mode',choices=('full','incremental'),default='full')
    p.add_argument('--source',action='append',choices=SOURCE_KEYS)
    p.add_argument('--trigger',choices=('manual','schedule','radar','cli'),default='cli')
    p.add_argument('--timeout',type=float,default=25)
    p.add_argument('--browser',choices=('auto','firefox','chromium'),default='auto')
    p.add_argument('--mainline-month-depth',type=int,choices=range(121),default=0)
    p.add_argument('--audit',action='store_true',help='Reconcile in a temporary database without modifying business data')
    p.add_argument('--sync-lock-fd',type=int,action='append',help=argparse.SUPPRESS)
    p.add_argument('--run-id',type=int,help=argparse.SUPPRESS)
    args=p.parse_args()
    keys = [source.key for source in select_sources(args.source)]
    owned = args.sync_lock_fd is None
    descriptors = {}
    if args.audit:
        if not owned or args.run_id is not None:
            p.error('audit cannot use a production reservation')
    elif owned:
        if args.run_id is not None:
            p.error('run-id requires an inherited reservation')
        descriptors = acquire_sources(args.db, keys)
        if descriptors is None:
            print('requested source already running', file=sys.stderr)
            return 2
    else:
        import fcntl
        if len(args.sync_lock_fd) != len(keys) or args.run_id is None:
            p.error('invalid inherited scan reservation')
        for key, fd in zip(keys, args.sync_lock_fd):
            if not os.path.samestat(os.fstat(fd), source_lock(args.db, key).stat()):
                raise ValueError('scan lock does not match source')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        def execute(db):
            return run_scan(db,args.mode,args.source,trigger=args.trigger,
                            timeout=args.timeout,browser=args.browser,mainline_depth=args.mainline_month_depth,
                            run_id=args.run_id)
        if args.audit:
            with TemporaryDirectory(prefix='gms-update-audit-') as directory:
                target=Path(directory)/'audit.sqlite3'
                if args.db.exists():
                    with closing(open_sqlite(args.db, readonly=True)) as src, closing(open_sqlite(target)) as dst:
                        src.backup(dst)
                result=execute(target)
        else:
            result=execute(args.db)
        print('GMS_SCAN='+json.dumps({**{k:v for k,v in result.items() if k!='errors'},'audit':args.audit}),flush=True)
        return int(result['state']!='completed')
    finally:
        if owned:
            release_sources(descriptors)


if __name__=='__main__':
    raise SystemExit(main())
