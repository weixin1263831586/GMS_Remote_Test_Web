// Automation page view-restore chunk; loaded by page.html in dependency order.
function inferToastType(message) {
    const text = String(message || '');
    if (/失败|错误|无效|不可用|异常|未通过|不存在|冲突|超限|无权/.test(text)) return 'error';
    if (/请先|请选择|请输入|请等待|限制|仅支持|不能|须配置|提醒|注意/.test(text)) return 'warning';
    if (/已刷新|已保存|已创建|已启动|已复制|已添加|已移除|已清除|已恢复|已暂停|已启用|已导出|已导入|完成|成功/.test(text)) return 'success';
    return 'info';
}
function toast(message, type) {
    const text = String(message || '').slice(0, 600);
    if (!text) return;
    const resolvedType = type || inferToastType(text);
    try {
        if (window.parent && window.parent !== window && typeof window.parent.showToast === 'function') {
            window.parent.showToast(text, resolvedType);
            return;
        }
    } catch (_) {}
    const el = qs('automation-toast');
    if (!el) return;
    el.textContent = text;
    el.className = `toast ${resolvedType} show`;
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
