function resourceBytes(bytes) {
    const value = Math.max(0, Number(bytes) || 0);
    return value >= 1024**3
        ? formatBinaryBytes(value, {decimals: 2})
        : formatBinaryBytes(value, {decimals: 1});
}

async function loadRuns({signal} = {}) {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', async () => {
            const pane = activeWorkflowPane;
            try {
                if (await loadRuns() && activeWorkflowPane === pane) {
                    toast('运行记录已刷新');
                }
            }
            catch (error) { toast(error.message); }
        });
    }
    return withAtsRead('runs', signal, currentSignal => readAtsList('task', currentSignal, readRuns));
}

async function readRuns(signal) {
    const view = 'runs';
    const state = atsHistoryViews[view];
    const query = new URLSearchParams({limit: state.limit, cursor: state.cursors[state.index] || ''});
    for (const key of ['query', 'profile_id', 'worker_id', 'outcome']) {
        if (state[key]) query.set(key, state[key]);
    }
    if (state.reports_only) query.set('reports_only', 'true');
    if (atsStatus) query.set('status', atsStatus);
    const data = await api('/api/automation/runs?' + query, {signal});
    if (signal.aborted) return;
    atsRuns = data.items || [];
    refreshHistoryFilterOptions();
    state.hasMore = Boolean(data.has_more && data.next_cursor);
    state.nextCursor = data.next_cursor || '';
    renderRunHistoryPager(view);
    renderBlockedRunsBanner();
    const list = qs('automation-runs');
    const empty = qs('task-list-empty');
    empty.hidden = atsRuns.length > 0;
    const filtered = atsStatus || ['query','profile_id','worker_id','outcome'].some(key => state[key]) || state.reports_only;
    qs('task-list-empty-message').textContent = filtered ? '没有匹配的任务，可调整筛选条件。' : '暂无自动化任务';
    qs('task-empty-create').hidden = Boolean(filtered || atsRuns.length);
    if (!atsRuns.length) { list.replaceChildren(); return true; }
    const resumedChildrenBySource = new Map();
    for (const item of atsRuns) {
        const srcId = item.resume_origin?.source_run_id;
        if (srcId && !resumedChildrenBySource.has(srcId)) {
            resumedChildrenBySource.set(srcId, item);
        }
    }
    const html = atsRuns.map(run => {
        const profileName = atsProfiles.find(profile => profile.id === run.profile_id)?.name || run.profile_id || '手动任务';
        const creator = run.created_by_username || run.created_by || '-';
        const devices = formatDevices(run.devices_json, run.worker_id);
        const scope = [run.test_type, run.test_summary?.suite_version, run.test_module].filter(Boolean).join(' · ') || '-';
        const stage = run.current_stage && run.current_stage !== run.status ? statusLabel(run.current_stage) : '';
        const staging = run.status === 'flashing' && run.flash_staging_progress?.percent < 100;
        const status = staging ? '固件暂存中' : statusLabel(run.status);
        const resumeOrigin = run.resume_origin?.source_run_id ? run.resume_origin : null;
        const resumedChild = resumedChildrenBySource.get(run.id) || null;
        const supersededByResume = Boolean(
            resumedChild && (!TERMINAL_STATUSES.has(resumedChild.status) || resumedChild.status === 'completed')
        );
        const resumeBadge = resumeOrigin
            ? `<span class="badge ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.toneClass('info') : 'is-info'} task-resume-tag" title="${esc(`续跑自 ${resumeOrigin.source_run_id} · 跳过：${(resumeOrigin.skipped_stages || []).join('、') || '无'}`)}">续跑 · ${esc(resumeOrigin.stage_label || resumeOrigin.target_stage)}</span>`
            : resumedChild
                ? `<button type="button" class="btn-xs task-resumed-jump" data-click="loadEvents" data-a0="${esc(resumedChild.id)}" title="${esc(`已由 ${resumedChild.id} 继续执行（${statusLabel(resumedChild.status)}），点击查看续跑任务`)}" data-busy-size="plain">已续跑 ↗</button>`
                : '';
        return `
        <tr class="task-row${supersededByResume ? ' task-row--superseded' : ''}" aria-selected="${run.id === selectedRunId}" data-run-key="${esc(run.id)}">
            <td class="task-identity-cell" title="${esc(`${profileName} · ${run.id} · 创建者 ${creator}${run.plan_batch_id ? ` · 计划批次 ${run.plan_batch_id}` : ''}`)}">
                <div class="task-line">
                    <span class="task-cell-primary">${esc(profileName)}</span>
                    <code class="task-run-id">${esc(run.id)}</code>
                    ${resumeBadge}
                    ${run.source_type === 'assistant_chat' ? `<button type="button" class="btn-xs" data-click="jumpToAgentConversation" data-a0="${esc(run.id)}" data-busy-size="plain">私人助理 ↗</button>` : ''}
                </div>
            </td>
            <td class="task-start-time-cell task-time-cell" title="${esc(run.started_at || run.created_at || '-')}">
                <div class="task-line">${esc(compactTime(run.started_at || run.created_at))}</div>
            </td>
            <td class="task-device-cell" title="${esc(`设备 ${devices}`)}">
                <div class="task-line"><span class="task-cell-primary">${esc(devices)}</span></div>
            </td>
            <td class="task-host-cell" title="${esc(`主机 ${run.worker_id || '-'}`)}">
                <div class="task-line"><span class="task-cell-primary">${esc(run.worker_id || '-')}</span></div>
            </td>
            <td class="task-test-scope" title="${esc(scope)}">
                <div class="task-line"><span class="task-cell-primary">${esc(scope)}</span></div>
            </td>
            <td class="task-progress-cell" title="${esc([stage, status].filter(Boolean).join(' · '))}">
                <div class="task-line">
                    ${stage ? `<span class="task-cell-primary">${esc(stage)}</span>` : ''}
                    <span class="badge ui-status task-progress-status ${automationStatusTone(run.status)} ${esc(run.status)}">${esc(status)}</span>
                    ${run.status === 'artifact_fetching' ? renderArtifactDownload(run.artifact_download) : ''}
                    ${staging ? renderArtifactStaging(run.flash_staging_progress) : ''}
                </div>
            </td>
            <td class="task-result-cell" title="${esc([statusLabel(run.status), run.error || ''].filter(Boolean).join(' · '))}">
                <div class="task-line">
                    ${renderTestOutcome(run)}
                    ${run.error && FAILURE_STATUSES.has(run.status) ? `<span class="task-cell-error" title="${esc(run.error)}">失败原因</span>` : ''}
                </div>
            </td>
            <td class="task-time-cell" title="${esc(run.updated_at || run.created_at || '-')}"><div class="task-line">${esc(compactTime(run.updated_at || run.created_at))}</div></td>
            <td><div class="task-line ui-table-actions">
                ${runRowActionsMarkup(run)}
            </div></td>
        </tr>`;
    }).join('');
    list.innerHTML = html;
    return true;
}

function renderTransferProgress(download, label, ariaLabel) {
    const total = Number(download?.total_bytes);
    const done = Number(download?.downloaded_bytes);
    const speed = Number(download?.bytes_per_second);
    if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(done) || done < 0 || done > total) return '';
    const percent = (done * 100 / total).toFixed(1);
    const rate = Number.isFinite(speed) && speed > 0 ? ` · ${resourceBytes(speed)}/s` : '';
    return `<div class="artifact-download"><div class="artifact-download-head"><span class="artifact-download-label">${esc(label)}</span><span class="artifact-download-meta">${resourceBytes(done)} / ${resourceBytes(total)}${rate}</span><strong class="artifact-download-pct">${percent}%</strong></div><progress max="100" value="${percent}" aria-label="${esc(ariaLabel)}"></progress></div>`;
}

function renderArtifactDownload(download) {
    return renderTransferProgress(download, '固件下载', '固件下载进度');
}

function renderArtifactStaging(download) {
    return renderTransferProgress(download, '固件暂存', '固件暂存进度');
}

function renderTestOutcome(run) {
    const summary = run.test_summary || {};
    const labels = {passed: '用例通过', failed: '用例失败', incomplete: '统计不完整'};
    const outcome = Object.hasOwn(labels, summary.outcome) ? summary.outcome : 'unknown';
    const label = labels[outcome] || (TERMINAL_STATUSES.has(run.status) || run.report_timestamp ? '结果待确认' : '等待结果');
    const counts = Number.isInteger(summary.failed) && Number.isInteger(summary.total)
        ? ` · 失败 ${summary.failed} / ${summary.total}` : '';
    const modules = Number.isInteger(summary.modules_total) && summary.modules_total > 0
        && (!Number.isInteger(summary.modules_done) || summary.modules_done < summary.modules_total)
        ? ` · 模块 ${Number.isInteger(summary.modules_done) ? summary.modules_done : 0}/${summary.modules_total}` : '';
    const title = summary.module_error
        ? `模块异常：${summary.module_error}`
        : '执行状态与用例结果分别统计；计数来自归档报告';
    return `<span class="test-outcome ${outcome}" title="${esc(title)}">${esc(label + counts + modules)}</span>`;
}

function resetRunHistoryPage(view) {
    Object.assign(atsHistoryViews[view], {cursors: [''], index: 0, nextCursor: '', hasMore: false});
}

function refreshHistoryFilterOptions() {
    const state = atsHistoryViews.runs;
    const sources = {
        profile_id: [...atsProfiles.map(p => [p.id, p.name || p.id]), ...atsRuns.map(r => [r.profile_id, r.profile_id])],
        worker_id: [...Array.from(qs('automation-worker').options).map(o => [o.value, o.textContent]), ...atsRuns.map(r => [r.worker_id, r.worker_id])],
    };
    for (const [key, entries] of Object.entries(sources)) {
        const select = qs('history-' + key + '-runs');
        const current = select.value || state[key];
        const values = new Map();
        for (const [id, label] of entries) if (id && !values.has(id)) values.set(id, label);
        if (current && !values.has(current)) values.set(current, current);
        if (state[key] && !values.has(state[key])) values.set(state[key], state[key]);
        select.replaceChildren(new Option(key === 'profile_id' ? '全部模板' : '全部主机', ''));
        for (const [id, label] of values) select.add(new Option(label, id));
        select.value = current || '';
    }
}

function restoreRunHistoryControls() {
    refreshHistoryFilterOptions();
    for (const view of ['runs']) {
        const state = atsHistoryViews[view];
        for (const key of ['query', 'profile_id', 'worker_id', 'outcome', 'limit']) {
            const input = qs(`history-${key}-${view}`);
            if (input) input.value = state[key];
        }
        qs('history-reports-only-runs').checked = state.reports_only;
        renderRunHistoryPager(view);
    }
}

async function applyRunHistoryFilters(view) {
    const state = atsHistoryViews[view];
    for (const key of ['query', 'profile_id', 'worker_id', 'outcome']) {
        state[key] = String(qs(`history-${key}-${view}`)?.value || '').trim();
    }
    setStatusFilter(qs('history-status-runs').value, {load: false});
    state.reports_only = qs('history-reports-only-runs').checked;
    state.limit = Number(qs(`history-limit-${view}`).value);
    resetRunHistoryPage(view);
    try { window.gmsPrivateSessionStorage.setItem(`gms_automation_history_${view}`, JSON.stringify(state)); } catch (_) {}
    try { await loadRuns(); } catch (error) { toast(error.message); }
}

async function clearRunHistoryFilters(view) {
    const state = atsHistoryViews[view];
    Object.assign(state, {query: '', profile_id: '', worker_id: '', outcome: '', reports_only: false});
    qs('history-profile_id-runs').value = '';
    qs('history-worker_id-runs').value = '';
    setStatusFilter('', {load: false});
    resetRunHistoryPage(view);
    restoreRunHistoryControls();
    await applyRunHistoryFilters(view);
}

function renderRunHistoryPager(view, busy = false) {
    const state = atsHistoryViews[view];
    const previous = qs(`history-previous-${view}`);
    const next = qs(`history-next-${view}`);
    const first = qs(`history-first-${view}`);
    const label = qs(`history-page-${view}`);
    const canPrevious = state.index > 0;
    const canNext = Boolean(state.hasMore);
    const pager = label?.closest('.ui-pagination-footer');
    if (pager) pager.hidden = !(canPrevious || canNext);
    renderPagerControls({
        first, previous, next, label,
        canPrevious, canNext, busy,
        text: `第 ${state.index + 1} 页 · 每页 ${state.limit} 条`,
    });
}

async function changeRunHistoryPage(view, direction) {
    const state = atsHistoryViews[view];
    if ((direction > 0 && !state.hasMore) || (direction < 0 && !state.index)) return;
    const previousIndex = state.index;
    if (direction > 0) state.cursors[state.index + 1] = state.nextCursor;
    state.index = direction === 0 ? 0 : state.index + direction;
    renderRunHistoryPager(view, true);
    try { await loadRuns(); } catch (error) { state.index = previousIndex; toast(error.message); }
    renderRunHistoryPager(view);
}

// 反向链：从 ATS 运行卡片跳回发起该运行的私人助理 会话页。卡片点击
// Both list and detail use the same exact Run read and navigation payload.
async function jumpToAgentConversation(runId) {
    const target = String(runId || '').trim();
    if (!target) return;
    return withAtsRead('run-navigation', undefined, async signal => {
        const run = await resolveReportRun(target, {signal});
        if (!run || signal.aborted || !window.GmsEmbeddedWorkspace.isVisible()) return;
        window.GmsEmbeddedWorkspace?.navigate('agent', atsRunNavigationContext(run));
    });
}

async function resumeRun(runId) {
    const target = manageableRun(runId);
    if (target?.permissions?.can_manage !== true) {
        toast('仅运行创建者或管理员可操作');
        return;
    }
    const resumeInfo = target?.resume_info;
    if (!resumeInfo?.can_resume) {
        toast('当前任务状态不支持断点续跑，请使用重新执行');
        return;
    }
    try {
        const skippedText = Array.isArray(resumeInfo.skipped_stages) && resumeInfo.skipped_stages.length
            ? resumeInfo.skipped_stages.join('、')
            : '已完成阶段';
        const message = {
            confirmLabel: '继续执行',
            sections: [{
                fields: [
                    {label: '来源 Run', value: runId, fullWidth: true},
                    {label: '续跑起点', value: resumeInfo.stage_label || resumeInfo.target_stage, fullWidth: true},
                    {label: '跳过已完成阶段', value: skippedText, fullWidth: true},
                ],
            }],
            message: '将基于原任务已完成的构建与烧写结果，从失败阶段继续向后执行并保留来源记录。',
            risks: ['执行前会重新申请设备占用锁；请确保目标设备已恢复在线。'],
        };
        const confirmed = await GmsDialogs.confirm('继续执行任务', message);
        if (!confirmed) return;
        const run = await api(`/api/automation/runs/${encodeURIComponent(runId)}/resume`, {method: 'POST'});
        resetRunHistoryPage('runs');
        setStatusFilter('', {load: false});
        switchWorkflowPane('runs', {load: false});
        toast(`已从「${resumeInfo.stage_label || resumeInfo.target_stage}」继续执行 (${run.id})`);
        await loadRuns();
        await loadEvents(run.id);
    } catch (err) { toast(err.message); }
}

async function retryRun(runId) {
    if (manageableRun(runId)?.permissions?.can_manage !== true) {
        toast('仅运行创建者或管理员可操作');
        return;
    }
    try {
        const message = {
            confirmLabel: '重跑流水线',
            sections: [{fields: [{label: '来源 Run', value: runId, fullWidth: true}]}],
            message: '新运行会保留来源记录。',
            risks: ['将使用原配置重新执行整条流水线，包含已配置的构建、烧写和测试。'],
        };
        const confirmed = await GmsDialogs.confirm('重跑流水线', message);
        if (!confirmed) return;
        const run = await api(`/api/automation/runs/${encodeURIComponent(runId)}/retry`, {method: 'POST'});
        resetRunHistoryPage('runs');
        setStatusFilter('', {load: false});
        switchWorkflowPane('runs', {load: false});
        toast(`已创建流水线重跑 ${run.id}`);
        await loadRuns();
        await loadEvents(run.id);
    } catch (err) { toast(err.message); }
}

async function cancelRun(runId) {
    if (manageableRun(runId)?.permissions?.can_manage !== true) {
        toast('仅运行创建者或管理员可操作');
        return;
    }
    try {
        const run = await api(`/api/automation/runs/${encodeURIComponent(runId)}/cancel`, {method: 'POST'});
        toast(`已取消 ${run.id}`);
        await loadRuns();
        await loadEvents(run.id);
    } catch (err) { toast(err.message); }
}

async function releaseRunReservation(runId) {
    const run = manageableRun(runId);
    if (run?.permissions?.can_manage !== true || run.status !== 'completed') {
        toast('仅运行创建者或管理员可释放已完成运行的预约');
        return;
    }
    try {
        await api(`/api/automation/runs/${encodeURIComponent(runId)}/release-reservation`, {method: 'POST'});
        toast('设备预约已释放');
        await loadRuns();
        if (selectedRunId === runId) await loadEvents(runId);
    } catch (error) { toast(error.message); }
}

// 失败终态遗留的预约需要人工核对后才能解除：设备命令已终态但结果未确认，
// 只有操作者确认设备现场与远端退出后，才以核对依据放开 reconcile_required。
async function releaseReconciledReservation(runId) {
    const run = manageableRun(runId);
    if (run?.permissions?.can_manage !== true || !TERMINAL_STATUSES.has(run?.status)) {
        toast('仅运行创建者或管理员可核对释放遗留预约');
        return;
    }
    const form = await GmsDialogs.form('核对释放遗留预约', [
        {name: 'reason', label: '核对依据', required: true, multiline: true, maxLength: 500,
         placeholder: '确认设备当前状态、现场无残留操作后填写依据'},
    ], {
        message: '确认设备现场与远端操作均已退出后填写核对依据，随后解除该运行的设备预约与占用。',
        submitLabel: '核对并释放', danger: true,
    });
    if (!form || !form.reason?.trim()) return;
    try {
        await api(`/api/automation/runs/${encodeURIComponent(runId)}/release-reservation`, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({acknowledge_unconfirmed: true, reason: form.reason.trim()}),
        });
        toast('设备预约已核对释放');
        await loadRuns();
        if (selectedRunId === runId) await loadEvents(runId);
    } catch (error) { toast(error.message); }
}

function runConvergenceAction(run) {
    const existing = typeof findConvergenceSessionForRun === 'function'
        ? findConvergenceSessionForRun(run.id)
        : null;
    if (existing) {
        const statusText = typeof convergenceStatusLabel === 'function'
            ? convergenceStatusLabel(existing.status)
            : existing.status;
        return `<button type="button" class="btn-xs btn-tone-info" data-click="openConvergenceForRun" data-a0="${esc(run.id)}" title="查看或管理该任务的智能收敛会话（${esc(statusText)}）" data-busy-size="plain">收敛进度</button>`;
    }
    if (run.permissions?.can_manage === true && run.status === 'completed' && Number(run.test_summary?.failed) > 0) {
        return `<button type="button" class="btn-xs" data-click="openConvergenceForRun" data-a0="${esc(run.id)}" title="基于当前失败用例发起自动诊断、补丁审批与回归验证闭环" data-busy-size="plain">智能收敛</button>`;
    }
    return '';
}

function runRowActionsMarkup(run) {
    return `<button type="button" class="btn-xs" data-click="loadEvents" data-a0="${esc(run.id)}" data-busy-size="short">详情</button>
                ${run.retry_of_run_id ? `<button type="button" class="btn-xs" data-click="loadEvents" data-a0="${esc(run.retry_of_run_id)}" data-busy-size="plain">来源记录</button>` : ''}
                ${runManagementActions(run)}`;
}

function refreshRunConvergenceButtons() {
    const list = qs('automation-runs');
    if (list && Array.isArray(atsRuns) && atsRuns.length) {
        const byId = new Map(atsRuns.map(run => [run.id, run]));
        list.querySelectorAll('tr.task-row[data-run-key]').forEach(row => {
            const run = byId.get(row.dataset.runKey);
            const actionsHost = row.querySelector('.ui-table-actions');
            if (run && actionsHost) actionsHost.innerHTML = runRowActionsMarkup(run);
        });
    }
    if (selectedRunRecord && activeWorkflowPane === 'events') {
        renderRunActions(selectedRunRecord);
    }
}

function runManagementActions(run) {
    const convergenceAction = runConvergenceAction(run);
    const activeOrDoneResumeChild = Array.isArray(atsRuns)
        ? atsRuns.find(item => item.resume_origin?.source_run_id === run.id
            && (!TERMINAL_STATUSES.has(item.status) || item.status === 'completed'))
        : null;
    const resumeAction = run.resume_info?.can_resume === true && !activeOrDoneResumeChild
        ? `<button type="button" class="btn-xs btn-tone-info" data-click="resumeRun" data-a0="${esc(run.id)}" title="从「${esc(run.resume_info.stage_label || run.resume_info.target_stage)}」继续执行，跳过已完成阶段（${esc((run.resume_info.skipped_stages || []).join('、'))}）" data-busy-size="long">继续执行</button>`
        : '';
    const terminalCleanup = run.device_reservation_id && run.resource_cleanup_state !== 'released'
        ? (run.status === 'completed'
            ? `<button type="button" class="btn-xs btn-danger" data-click="releaseRunReservation" data-a0="${esc(run.id)}"  title="核对预约归属与设备命令结束状态后，释放这笔已完成运行的遗留预约" data-busy-size="plain">释放预约</button>`
            : run.resource_cleanup_state === 'reconcile_required'
                ? `<button type="button" class="btn-xs btn-danger" data-click="releaseReconciledReservation" data-a0="${esc(run.id)}"  title="设备命令已结束但结果未确认；现场核对后填写依据释放该运行遗留的设备预约" data-busy-size="plain">核对释放预约</button>`
                : '')
        : '';
    return `${run.permissions?.can_manage !== true
                    ? `${convergenceAction}<span class="muted" title="仅运行创建者或管理员可操作">只读</span>`
                    : TERMINAL_STATUSES.has(run.status)
                    ? `${convergenceAction}${resumeAction}<button type="button" class="btn-xs" data-click="retryRun" data-a0="${esc(run.id)}"  title="使用原配置重跑全链路（构建→烧写→测试）；区别于失败用例自动 Retry，这里会重新构建和烧写" data-busy-size="long">重新执行</button>
                       ${terminalCleanup}`
                    : ['flashing', 'gsi_flashing', 'gsi_verifying', 'bootloader_preparing', 'bootloader_verifying', 'aoa_recovering', 'wifi_connecting'].includes(run.status)
                    ? `${convergenceAction}<button type="button" class="btn-xs danger" disabled title="设备操作完成前不能安全中止" data-busy-size="long">设备操作中不可取消</button>`
                    : `${convergenceAction}<button type="button" class="btn-xs danger" data-click="cancelRun" data-a0="${esc(run.id)}"  data-busy-size="short">取消</button>`}`;
}
function renderRunActions(run) {
    const host = qs('ats-run-actions');
    const html = runManagementActions(run);
    if (host.dataset.actionMarkup !== html || !host.hasChildNodes()) {
        host.innerHTML = html;
        host.dataset.actionMarkup = html;
    }
}
function manageableRun(runId) {
    return selectedRunRecord?.id === runId && activeWorkflowPane === 'events' ? selectedRunRecord : atsRuns.find(run => run.id === runId);
}
