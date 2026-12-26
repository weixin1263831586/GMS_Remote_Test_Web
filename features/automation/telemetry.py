"""Attempt-bound module telemetry; archived reports remain the result authority."""

from __future__ import annotations

from features.automation.artifacts import artifact_download_progress, flash_staging_progress
from features.automation.models import TERMINAL_STATUSES
from foundation.observability.timestamps import parse_utc, utc_now
from foundation.ports import cluster as cluster_port


# A running module whose last report is older than this is shown as stale: the
# log stream stopped confirming it, so its row must not look live forever.
MODULE_STALE_SECONDS = 600


def run_progress(run: dict, cluster) -> dict:
    download = artifact_download_progress(run)
    staging = flash_staging_progress(run)
    base = {'modules': [], 'preparations': [], 'available': bool(download or staging),
            'artifact_download': download, 'flash_staging_progress': staging}
    if not run.get('cluster_job_id'):
        return base
    job = cluster_port.job_record(cluster, run['cluster_job_id'])
    if (not job or job.get('owner_id') != run.get('created_by')
            or job.get('current_attempt_id') != run.get('attempt_id')):
        return base
    modules, preparations = {}, {}
    for event in cluster_port.job_progress_events(cluster, job['id'], run['attempt_id']):
        progress = (event.get('payload') or {}).get('progress')
        if not isinstance(progress, dict):
            continue
        if progress.get('kind') == 'module' and progress.get('module'):
            key = (str(progress.get('module'))[:256], str(progress.get('abi') or '')[:32])
            previous = modules.get(key, {})
            updated = {
                **previous,
                **{k: progress[k] for k in ('module', 'abi', 'state', 'passed', 'failed') if k in progress},
                'first_reported_at': previous.get('first_reported_at', event['created_at']),
                'last_reported_at': event['created_at'],
            }
            if 'duration_seconds' in progress and isinstance(progress['duration_seconds'], (int, float)):
                prev_dur = previous.get('duration_seconds')
                cur_dur = max(0, int(progress['duration_seconds']))
                updated['duration_seconds'] = max(prev_dur, cur_dur) if isinstance(prev_dur, int) else cur_dur
            modules[key] = updated
        elif progress.get('kind') == 'preparation':
            key = (str(progress.get('action') or '')[:64], str(progress.get('device') or '')[:256])
            preparations[key] = {k: progress.get(k, '') for k in ('action', 'device', 'state')}
    now = utc_now()
    run_status = str(run.get('status') or '')
    run_is_terminal = run_status in TERMINAL_STATUSES
    for module in modules.values():
        # Observed duration is the span the log actually reported, not time
        # since the last report; silence is reported separately as staleness.
        try:
            started = parse_utc(module['first_reported_at'])
            reported = parse_utc(module['last_reported_at'])
            span_seconds = max(0, int((reported - started).total_seconds()))
            reported_duration = module.get('duration_seconds')
            module['observed_seconds'] = (
                max(span_seconds, reported_duration)
                if isinstance(reported_duration, int)
                else span_seconds
            )
            module['since_report_seconds'] = max(0, int((now - reported).total_seconds()))
        except (ValueError, TypeError):
            module['observed_seconds'] = (
                module['duration_seconds'] if isinstance(module.get('duration_seconds'), int) else None
            )
            module['since_report_seconds'] = None
        if run_status == 'completed' and module.get('state') == 'running':
            module['state'] = 'completed'
        since = module['since_report_seconds']
        module['stale'] = bool(
            not run_is_terminal
            and module.get('state') == 'running'
            and since is not None and since > MODULE_STALE_SECONDS
        )
    return {'modules': list(modules.values()), 'preparations': list(preparations.values()),
            'available': bool(modules or preparations or download or staging),
            'artifact_download': download, 'flash_staging_progress': staging,
            'last_output_at': cluster_port.job_last_output_at(cluster, job['id'], run['attempt_id']),
            'observed_module_count': len(modules), 'partial': True,
            'module_stale_seconds': MODULE_STALE_SECONDS}
