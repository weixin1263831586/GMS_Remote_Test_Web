// Automation page trace chunk; loaded by page.html in dependency order.

function traceField(label, value) {
    if (value === undefined || value === null || value === '') return '';
    return `<div class="trace-key">${esc(label)}</div><div class="trace-val">${esc(value)}</div>`;
}

async function loadDashboard({signal} = {}) {
    return withAtsRead('dashboard', signal, readDashboard);
}

async function readDashboard(signal) {
    const data = await api('/api/automation/dashboard', {signal});
    if (signal.aborted) return;
    const stats = qs('dashboard-stats');
    if (!stats) return;
    const byStatus = data.run_by_status || {};
    let inProgress = 0, failedTotal = 0;
    for (const [s, c] of Object.entries(byStatus)) {
        if (!TERMINAL_STATUSES.has(s)) inProgress += c;
        if (FAILURE_STATUSES.has(s)) failedTotal += c;
    }
    const card = (value, label, cls = '') => `<div class="stat-card ui-kpi-card--icon ${cls}"><span class="ui-kpi-icon"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#${({primary:'play',ok:'check',danger:'warning'})[cls] || 'chart'}"></use></svg></span><span class="ui-kpi-copy"><span class="stat-label">${esc(label)}</span><strong class="stat-value">${esc(value)}</strong></span></div>`;
    stats.innerHTML = [
        card(data.run_total || 0, '运行总数'),
        card(inProgress, '进行中', 'primary'),
        card(byStatus.completed || 0, '执行完成', 'ok'),
        card(failedTotal, '执行失败', failedTotal ? 'danger' : ''),
    ].join('');

}

async function loadTrace(runId) {
    return withAtsRead('trace', undefined, signal => readTrace(runId, signal));
}

async function readTrace(runId, signal) {
    try {
        const data = await api(`/api/automation/runs/${encodeURIComponent(runId)}/trace`, {signal});
        if (signal.aborted) return;
        qs('trace-title').textContent = `运行链路 / ${data.run_id}`;
        const commit = data.commit || {};
        const patch = commit.applied_patch || {};
        qs('trace-commit').innerHTML = [
            traceField('Change-Id', commit.gerrit_change_id),
            traceField('Patchset', commit.gerrit_patchset ? `PS${commit.gerrit_patchset}` : ''),
            traceField('分支', patch.branch || commit.branch),
            traceField('项目', patch.project || commit.project),
            traceField('已应用提交', patch.commit),
            traceField('构建源码树', patch.tree),
            traceField('主题', commit.gerrit_subject),
        ].join('') || '<div class="muted">无 Gerrit 提交信息（手动运行）。</div>';

        const build = data.build_job;
        qs('trace-build').innerHTML = build ? [
            `<div class="trace-key">状态</div><div class="trace-val"><span class="badge ui-status ${automationStatusTone(build.status)} ${esc(build.status)}" title="${esc(build.status)}">${esc(statusLabel(build.status))}</span></div>`,
            traceField('模板', build.template_id),
            traceField('工作目录', build.remote_workspace),
            traceField('产物', (build.artifacts || [])[0]?.path || ''),
            data.build_job_id ? `<div class="trace-key">任务</div><div class="trace-val"><a href="#" data-click="jumpToBuildLog" data-a0="${esc(data.build_job_id)}" data-prevent>${esc(data.build_job_id)}</a></div>` : '',
        ].join('') : '<div class="muted">无关联构建任务。</div>';

        qs('trace-artifact').innerHTML = [
            traceField('产物路径', data.artifact_path),
            traceField('产物 ID', data.build_artifact_id),
            traceField('固件 SHA-256', data.firmware_sha256),
            traceField('Worker', data.worker_id),
            traceField('设备预约', data.device_reservation_id),
            traceField('烧写暂存', data.flash_stage_id),
            traceField('烧写命令', data.flash_command_id),
        ].join('') || '<div class="muted">（无固件产物）</div>';

        const configuration = data.test_configuration || {};
        qs('trace-test').innerHTML = [
            traceField('测试类型', configuration.test_type),
            traceField('测试套件', configuration.test_suite),
            traceField('模块', configuration.test_module),
            traceField('用例重试目录', configuration.retry_dir),
            traceField('重跑来源', data.retry_of_run_id),
            traceField('自动重试轮次 / 上限', `${data.retry_index || 0} / ${data.retry_limit || 0}`),
            traceField('计划批次', data.plan_batch_id),
            traceField('Trace ID', data.trace_id),
            traceField('状态版本', data.state_version),
            traceField('恢复次数', data.recovery_count),
            traceField('Cluster Job', data.cluster_job_id),
            traceField('Attempt', data.attempt_id),
            traceField('任务状态', data.cluster_job?.status),
            traceField('Worker', data.cluster_job?.assigned_worker_id),
        ].join('') || '<div class="muted">尚未创建集群测试任务。</div>';

        const summary = data.result_summary || {};
        const reportRows = [
            `<div class="trace-key">用例结果</div><div class="trace-val">${renderTestOutcome(data)}</div>`,
            traceField('报告时间', compactTime(data.report_timestamp)),
            traceField('报告 ID', data.report_id),
            ...Object.entries(summary).slice(0, 8).map(([k, v]) => traceField(k, typeof v === 'object' ? JSON.stringify(v) : v)),
        ].join('');
        qs('trace-report').innerHTML = reportRows
            + (data.report_timestamp ? `<div class="trace-link-row"><button type="button" data-click="closeTraceOpenReport" data-r0="event" data-a1="${esc(runId)}">报告详情</button> <button type="button" class="primary" data-click="closeTraceOpenAnalysis" data-r0="event" data-a1="${esc(runId)}">分析报告</button></div>` : '')
            || '<div class="muted">尚未生成报告。</div>';

        openTrace();
    } catch (err) { if (!signal.aborted) toast(err.message); }
}

function jumpToBuildLog(jobId) {
    closeTrace();
    switchWorkflowPane('build');
    loadBuildLog(jobId).catch(err => toast(err.message));
}

function openTrace() {
    const drawer = qs('ats-trace-drawer');
    if (drawer.classList.contains('open')) return;
    window.atsTraceFocusOrigin = document.activeElement;
    drawer.classList.add('open');
    if (qs('workflow-pane-events').classList.contains('show')) qs('workflow-pane-events').inert = true;
    qs('ats-trace-backdrop').classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
    syncAutomationOverlayState();
    drawer.focus({preventScroll: true});
}
function closeTrace() {
    atsReads.cancel('trace');
    qs('ats-trace-drawer').classList.remove('open');
    qs('workflow-pane-events').inert = false;
    qs('ats-trace-backdrop').classList.remove('open');
    qs('ats-trace-drawer').setAttribute('aria-hidden', 'true');
    syncAutomationOverlayState();
    if (window.atsTraceFocusOrigin && window.atsTraceFocusOrigin.isConnected) {
        window.atsTraceFocusOrigin.focus({preventScroll: true});
    }
    window.atsTraceFocusOrigin = null;
}
