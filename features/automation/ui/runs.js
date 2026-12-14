function resourceBytes(bytes) {
    const value = Number(bytes) || 0;
    return value >= 1024**3 ? `${(value / 1024**3).toFixed(2)} GiB` : `${(value / 1024**2).toFixed(1)} MiB`;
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
    return withAtsRead('runs', signal, readRuns);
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
    const html = atsRuns.map(run => `
        <tr class="task-row${run.id === selectedRunId ? ' active' : ''}" data-run-key="${esc(run.id)}">
            <td title="${esc(`${run.profile_id || '手动任务'} · ${run.id} · 创建者 ${run.created_by_username || run.created_by || '-'}`)}"><strong>${esc(atsProfiles.find(profile => profile.id === run.profile_id)?.name || run.profile_id || '手动任务')}</strong> <span class="muted">${esc(run.id)} · 创建者 ${esc(run.created_by_username || run.created_by || '-')}</span>
            ${run.source_type === 'assistant_chat' ? `<button type="button" class="btn-xs" data-click="jumpToAgentConversation" data-a0="${esc(run.id)}" data-busy-size="plain">私人助理 ↗</button>` : ''}
            ${run.retry_of_run_id ? `<button type="button" class="btn-xs" data-click="loadEvents" data-a0="${esc(run.retry_of_run_id)}" data-busy-size="plain">重跑来源</button>` : ''}
            ${run.plan_batch_id ? `<span class="muted">计划批次 ${esc(run.plan_batch_id)}</span>` : ''}
            </td>
            <td title="${esc(`${formatDevices(run.devices_json)} · ${run.worker_id || '-'}`)}">${esc(formatDevices(run.devices_json, run.worker_id))} <span class="muted">${esc(run.worker_id || '-')}</span></td>
            <td>${esc([run.test_type, run.test_summary?.suite_version, run.test_module].filter(Boolean).join(' · ') || '-')}</td>
            <td>${esc(statusLabel(run.current_stage || run.status))}${run.status === 'artifact_fetching' ? renderArtifactDownload(run.artifact_download) : ''}</td>
            <td><span class="badge ui-status ${automationStatusTone(run.status)} ${esc(run.status)}">${esc(statusLabel(run.status))}</span>${renderTestOutcome(run)}${run.error && FAILURE_STATUSES.has(run.status) ? `<span class="muted" title="${esc(run.error)}"> · 查看失败原因</span>` : ''}</td>
            <td>${esc(compactTime(run.updated_at || run.created_at))}</td>
            <td><div class="ui-table-actions">
                <button type="button" class="btn-xs" data-click="loadEvents" data-a0="${esc(run.id)}" data-busy-size="short">详情</button>
                <button type="button" class="btn-xs" data-click="loadTrace" data-a0="${esc(run.id)}" data-busy-size="short">链路</button>
                ${run.report_timestamp ? `<button type="button" class="btn-xs" data-click="openRunReport" data-r0="event" data-a1="${esc(run.id)}" data-busy-size="plain">报告详情</button><button type="button" class="btn-xs" data-click="openRunAnalysis" data-r0="event" data-a1="${esc(run.id)}" data-busy-size="plain">分析报告</button>` : ''}
                ${run.permissions?.can_manage !== true
                    ? '<span class="muted" title="仅运行创建者或管理员可操作">只读</span>'
                    : TERMINAL_STATUSES.has(run.status)
                    ? `<button type="button" class="btn-xs" data-click="retryRun" data-a0="${esc(run.id)}"  title="使用原配置重跑全链路（构建→烧写→测试）；区别于失败用例自动 Retry，这里会重新构建和烧写" data-busy-size="long">重跑流水线</button>
                       ${run.status === 'completed' && run.device_reservation_id && run.resource_cleanup_state !== 'released'
                           ? `<button type="button" class="btn-xs btn-danger" data-click="releaseRunReservation" data-a0="${esc(run.id)}"  title="核对预约归属与设备命令结束状态后，释放这笔已完成运行的遗留预约" data-busy-size="plain">释放预约</button>` : ''}`
                    : ['flashing', 'aoa_recovering', 'wifi_connecting'].includes(run.status)
                    ? '<button type="button" class="btn-xs danger" disabled title="设备操作完成前不能安全中止" data-busy-size="long">设备操作中不可取消</button>'
                    : `<button type="button" class="btn-xs danger" data-click="cancelRun" data-a0="${esc(run.id)}"  data-busy-size="short">取消</button>`}

            </div></td>
        </tr>`).join('');
    list.innerHTML = html;
    return true;
}

function renderArtifactDownload(download) {
    const total = Number(download?.total_bytes);
    const done = Number(download?.downloaded_bytes);
    const speed = Number(download?.bytes_per_second);
    if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(done) || done < 0 || done > total) return '';
    const percent = (done * 100 / total).toFixed(1);
    const rate = Number.isFinite(speed) && speed > 0 ? ` · ${resourceBytes(speed)}/s` : '';
    return `<div class="artifact-download">固件下载 ${percent}% · ${resourceBytes(done)} / ${resourceBytes(total)}${rate}<br><progress max="100" value="${percent}" aria-label="固件下载进度"></progress></div>`;
}

function renderTestOutcome(run) {
    const summary = run.test_summary || {};
    const labels = {passed: '用例通过', failed: '用例失败', incomplete: '统计不完整'};
    const outcome = Object.hasOwn(labels, summary.outcome) ? summary.outcome : 'unknown';
    const label = labels[outcome] || (TERMINAL_STATUSES.has(run.status) || run.report_timestamp ? '结果待确认' : '等待结果');
    const counts = Number.isInteger(summary.failed) && Number.isInteger(summary.total)
        ? ` · 失败 ${summary.failed} / ${summary.total}` : '';
    return `<span class="test-outcome ${outcome}" title="执行状态与用例结果分别统计；计数来自归档报告">${esc(label + counts)}</span>`;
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
    renderPagerControls({
        first, previous, next, label: qs(`history-page-${view}`),
        canPrevious: state.index > 0, canNext: state.hasMore, busy,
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
// 不经过 loadEvents，先写入目标 run 的上下文再导航，避免 Agent 页续接
// 上一次查看的 run（act-bridge 只把 data-a0 的 run id 传进来）。
function jumpToAgentConversation(runId) {
    const target = String(runId || '').trim();
    if (!target) return;
    const run = atsRuns.find(item => item.id === target);
    window.GmsEmbeddedWorkspace?.update({
        automation_run_id: target,
        worker_id: run?.worker_id || selectedWorkerId(),
        cluster_job_id: run?.cluster_job_id || '',
        attempt_id: run?.attempt_id || '',
        report_id: run?.report_id || '',
        report_timestamp: run?.report_timestamp || '',
        gerrit_change_id: run?.gerrit_change_id || '',
        gerrit_patchset: run?.gerrit_patchset || '',
    });
    window.GmsEmbeddedWorkspace?.navigate('agent', {origin_page: 'automation'});
}

async function retryRun(runId) {
    if (atsRuns.find(run => run.id === runId)?.permissions?.can_manage !== true) {
        toast('仅运行创建者或管理员可操作');
        return;
    }
    try {
        const message = '将使用原配置重新执行整条流水线，包含已配置的构建、烧写和测试。新运行会保留来源记录。是否继续？';
        const confirmed = typeof window.parent.showConfirmDialog === 'function'
            ? await window.parent.showConfirmDialog('重跑流水线', message)
            : await GmsDialogs.confirm('重跑流水线', message);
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
    if (atsRuns.find(run => run.id === runId)?.permissions?.can_manage !== true) {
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
    const run = atsRuns.find(item => item.id === runId);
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
