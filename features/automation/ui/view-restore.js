// Automation page view-restore chunk; loaded by page.html in dependency order.
function toast(message) {
    const el = qs('automation-toast');
    if (!el) return;
    el.textContent = String(message || '').slice(0, 600);
    el.classList.add('show');
    if (toastTimer) toastTimer();
    toastTimer = window.GmsResources.timeout(() => {
        toastTimer = null;
        el.classList.remove('show');
    }, 4200);
}
function compactTime(value) {
    return value ? formatLocalTimestamp(value) : '-';
}
function formatDevices(value, workerId = '') {
    if (!value) return '-';
    try {
        const parsed = typeof value === 'string' ? JSON.parse(value) : value;
        const items = Array.isArray(parsed) ? parsed : [parsed];
        const serials = items.map(item => {
            if (typeof item === 'string') return item;
            return item.serial || item.device_id || item.serial_no || '';
        }).filter(Boolean);
        const prefix = workerId ? workerId + ':' : '';
        const display = serials.map(serial => prefix && typeof serial === 'string' && serial.startsWith(prefix) ? serial.slice(prefix.length) : serial);
        return display.length ? display.join(', ') : String(value);
    } catch (_) {
        return String(value);
    }
}
function atsRunNavigationContext(run) {
    return {
        scope_mode: 'cluster',
        worker_id: run.worker_id || atsLocalWorkerId,
        cluster_job_id: run.cluster_job_id || '',
        attempt_id: run.attempt_id || '',
        automation_run_id: run.id,
        report_id: run.report_id || '',
        report_timestamp: run.report_timestamp || '',
        artifact_id: '',
        gerrit_change_id: run.gerrit_change_id || '',
        gerrit_patchset: run.gerrit_patchset || '',
        redmine_issue_id: run.redmine_issue_id || '',
        origin_page: 'automation',
    };
}

async function resolveReportRun(runId, {signal} = {}) {
    try {
        const run = await api('/api/automation/runs/' + encodeURIComponent(runId), {signal});
        if (signal?.aborted) return null;
        if (run?.id !== runId) throw new Error('返回的 ATS 运行与目标不匹配');
        return run;
    } catch (error) {
        if (!signal?.aborted) toast(error.message);
        return null;
    }
}
async function openRunReport(event, runId) {
    event?.stopPropagation?.();
    const run = await resolveReportRun(runId);
    if (!run?.report_timestamp) return;
    window.GmsEmbeddedWorkspace?.navigate('reports', atsRunNavigationContext(run));
}
