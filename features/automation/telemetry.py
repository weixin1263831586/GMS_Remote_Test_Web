"""Attempt-bound module telemetry; archived reports remain the result authority."""

from __future__ import annotations

from features.automation.artifacts import artifact_download_progress
from foundation import cluster_port
from foundation.timestamps import parse_utc, utc_now


def run_progress(run: dict, cluster) -> dict:
    download = artifact_download_progress(run)
    base = {'modules': [], 'preparations': [], 'available': bool(download), 'artifact_download': download}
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
            modules[key] = {**previous, **{k: progress[k] for k in ('module', 'abi', 'state', 'passed', 'failed') if k in progress},
                            'first_reported_at': previous.get('first_reported_at', event['created_at']),
                            'last_reported_at': event['created_at']}
        elif progress.get('kind') == 'preparation':
            key = (str(progress.get('action') or '')[:64], str(progress.get('device') or '')[:256])
            preparations[key] = {k: progress.get(k, '') for k in ('action', 'device', 'state')}
    for module in modules.values():
        try:
            started = parse_utc(module['first_reported_at'])
            ended = utc_now() if module.get('state') == 'running' else parse_utc(module['last_reported_at'])
            module['observed_seconds'] = max(0, int((ended - started).total_seconds()))
        except (ValueError, TypeError):
            module['observed_seconds'] = None
    return {'modules': list(modules.values()), 'preparations': list(preparations.values()),
            'available': bool(modules or preparations or download), 'artifact_download': download,
            'last_output_at': cluster_port.job_last_output_at(cluster, job['id'], run['attempt_id']),
            'observed_module_count': len(modules), 'partial': True}
