// Automation page events chunk; loaded by page.html in dependency order.

let explicitRunOpen = null;

function runHasBuild(run, trace = selectedRunTrace) {
    const stage = run?.current_stage || run?.status;
    return Boolean(
        run?.has_build_stage
        || trace?.has_build_stage
        || trace?.build_job_id
        || run?.jenkins_build_number
        || run?.jenkins_job
        || ['jenkins_queued', 'jenkins_building', 'jenkins_failed'].includes(stage)
        || run?.status === 'jenkins_failed'
    );
}

function resolveRunViewRequest(view) {
    if (view === 'system') return 'timeline';
    if (view === 'progress') return 'report';
    return ATS_RUN_VIEWS.has(view) ? view : '';
}

async function loadEvents(runId, {signal, open = !signal, expectedJobId = '', view = ''} = {}) {
    if (!open && explicitRunOpen) return;
    const token = open ? Symbol('run-open') : null;
    if (token) explicitRunOpen = token;
    try {
        return await withAtsRead('events', signal, async currentSignal => {
        try {
            return await readEvents(runId, currentSignal, open, expectedJobId, view);
        } catch (error) {
            if (!currentSignal.aborted && activeWorkflowPane === 'events' &&
                (open || selectedRunId === runId) && (open || [401,403,404].includes(error.status))) {
                switchWorkflowPane('runs', {load:false});
                toast('打开 ATS 任务失败：' + error.message);
            }
            throw error;
        }
        });
    } finally {
        if (token && explicitRunOpen === token) explicitRunOpen = null;
    }
}

async function readEvents(runId, signal, open, expectedJobId, view) {
    const originPane = activeWorkflowPane;
    const run = await api(`/api/automation/runs/${encodeURIComponent(runId)}`, {signal});
    if (signal.aborted) return;
    if (run?.id !== runId || (expectedJobId && run.cluster_job_id !== expectedJobId)) {
        throw new Error('关联 ATS 任务不存在、不可访问或与集群任务不匹配');
    }
    const changed = selectedRunId !== runId;
    if (changed) resetRunWorkspace();
    selectedRunId = runId;
    selectedRunRecord = run;
    const requestedView = resolveRunViewRequest(view);
    if (changed || requestedView) {
        selectedRunView = requestedView || defaultRunView(run, null);
    }
    if (open) window.GmsEmbeddedWorkspace?.update(atsRunNavigationContext(run));
    const staging = run.status === 'flashing' && run.flash_staging_progress?.percent < 100;
    qs('ats-run-status').className = 'ui-status ' + automationStatusTone(run.status);
    qs('ats-run-status').textContent = staging ? '固件暂存中' : statusLabel(run.status);
    renderRunActions(run);
    renderRunSummary(run, selectedRunTrace);
    renderEventSourceStrip(run);
    const alerts = renderRelatedOpsAlerts(run, signal);
    qs('automation-runs').querySelectorAll('.task-row').forEach(el => el.classList.remove('active'));
    const card = [...qs("automation-runs").querySelectorAll(".task-row")].find(row => row.dataset.runKey === runId);
    if (card) card.classList.add('active');
    const [data, trace, progressResult] = await Promise.all([
        api(`/api/automation/runs/${encodeURIComponent(runId)}/timeline`, {signal}),
        api(`/api/automation/runs/${encodeURIComponent(runId)}/trace`, {signal}).catch(() => null),
        api(`/api/automation/runs/${encodeURIComponent(runId)}/progress`, {signal})
            .then(value => ({ok: true, value}), () => ({ok: false})),
    ]);
    if (selectedRunId !== runId || signal?.aborted) return;
    if (data.run_id && data.run_id !== runId) throw new Error('运行时间线与任务不匹配');
    atsTimelineEvents = data.items || [];
    selectedRunTrace = trace && (!trace.run_id || trace.run_id === runId) ? trace : null;
    if (changed && !requestedView) selectedRunView = defaultRunView(run, selectedRunTrace);
    invalidateUnrelatedBuildLog(selectedRunTrace?.build_job_id);
    renderRunSummary(run, selectedRunTrace);
    renderRunTrace(run, selectedRunTrace);
    await Promise.all([renderRunLogLinks(selectedRunTrace, signal), alerts]);
    if (progressResult.ok) {
        if (!signal?.aborted && selectedRunId === runId) renderLiveProgress(progressResult.value);
    } else if (!signal?.aborted && selectedRunId === runId) {
        qs('ats-run-progress-note').hidden = true;
        const progressEl = qs('automation-live-progress');
        delete progressEl.dataset.markup;
        progressEl.innerHTML = '<div class="ui-empty-state">模块进度暂不可用，可查看原始日志。</div>';
    }
    if (selectedRunId !== runId || signal?.aborted) return;
    renderEventLog();
    if (open && activeWorkflowPane === originPane && originPane !== 'events') switchWorkflowPane('events', {load:false});
    if (activeWorkflowPane === 'events' && selectedRunId === runId) {
        syncRunView();
        if (selectedRunView === 'build' && selectedRunTrace?.build_job_id) {
            const jobId = selectedRunTrace.build_job_id;
            if (selectedBuildJobId !== jobId || displayedBuildLogJobId !== jobId || !open) {
                await loadBuildLog(jobId, {silent:!open && selectedBuildJobId === jobId, ...(originPane === 'events' ? {signal} : {})});
            }
        }
    }
}

function renderRunSummary(run, trace) {
    const configuration = trace?.test_configuration || {};
    const fields = [
        ['运行 ID', run.id],
        ['创建者', run.created_by_username || run.created_by],
        ['启动时间', compactTime(run.started_at || run.created_at)],
        ['设备', formatDevices(run.devices_json, run.worker_id)],
        ['主机', run.worker_id],
        ['测试类型', run.test_type || configuration.test_type],
        ['测试套件', run.test_suite || configuration.test_suite],
        ['测试模块', run.test_module || configuration.test_module],
        ['重跑来源', run.retry_of_run_id],
    ];
    const host = qs('ats-run-summary-fields');
    const markup = fields.filter(([,value], index) => index < 7 || value)
        .map(([label, value]) => `<div class="ui-detail-pair ui-detail-pair--compact"><span class="ui-meta">${esc(label)}</span><span class="ui-name" title="${esc(value || '—')}">${esc(value || '—')}</span></div>`).join('');
    if (host.dataset.markup !== markup) {
        const scrollLeft = host.scrollLeft;
        host.innerHTML = markup;
        host.dataset.markup = markup;
        host.scrollLeft = scrollLeft;
    }
    const error = qs('ats-run-error');
    error.hidden = !run.error;
    error.textContent = run.error ? '失败原因：' + run.error : '';
}

function eventLevelClass(event) {
    const level = String(event.level || 'info').toLowerCase();
    if (level.includes('error') || level.includes('fail')) return 'error';
    if (level.includes('warn')) return 'warning';
    return 'info';
}

function renderLiveProgress(progress) {
    const preparationNames = {stay_awake: '充电时常亮', animations_off: '关闭动画', wifi_on: '启用 Wi-Fi'};
    const stage = selectedRunRecord?.current_stage || selectedRunRecord?.status || '';
    const note = qs('ats-run-progress-note');
    const preparations = (progress.preparations || []).map(item => `<div>${esc(preparationNames[item.action] || item.action)} · ${esc(item.device)} · ${esc(statusLabel(item.state))}</div>`).join('');
    const moduleState = item => {
        if (!item.stale) return esc(statusLabel(item.state));
        return `${esc(statusLabel(item.state))} <span class="ui-meta" title="日志已超过 ${esc(progress.module_stale_seconds ?? 600)} 秒没有上报该模块">（上报陈旧）</span>`;
    };
    const modules = (progress.modules || []).map(item => `<tr><td>${esc(item.module)}</td><td>${esc(item.abi || '-')}</td><td>${moduleState(item)}</td><td>${esc(item.passed ?? '-')}</td><td>${esc(item.failed ?? '-')}</td><td>${esc(item.observed_seconds ?? '-')} 秒</td><td>${esc(compactTime(item.last_reported_at))}</td></tr>`).join('');
    const download = renderArtifactDownload(progress.artifact_download);
    const staging = renderArtifactStaging(progress.flash_staging_progress);
    const observed = Boolean(download || staging || preparations || modules);
    note.hidden = !observed;
    note.textContent = observed ? '日志观测，最终结果以归档报告为准。' : '';
    if (selectedRunRecord?.status === 'flashing' && progress.flash_staging_progress?.percent < 100) {
        qs('ats-run-status').textContent = '固件暂存中';
    }
    const terminal = TERMINAL_STATUSES.has(selectedRunRecord?.status);
    const empty = `<div class="ui-empty-state">${esc(terminal ? '任务已结束，未观测到测试模块进度。' : `当前处于 ${statusLabel(stage)} 阶段，进入测试执行后显示模块进度。`)}</div>`;
    const progressEl = qs('automation-live-progress');
    const progressMarkup = observed ? download + staging + preparations + (modules ? `<div class="ui-workspace-scroll"><table class="ui-table"><thead><tr><th>模块</th><th>ABI</th><th>状态</th><th>通过</th><th>失败</th><th>观测耗时</th><th>最近上报</th></tr></thead><tbody>${modules}</tbody></table></div>` : '') : empty;
    if (progressEl.dataset.markup !== progressMarkup) {
        const scrollTop = progressEl.scrollTop;
        progressEl.innerHTML = progressMarkup;
        progressEl.dataset.markup = progressMarkup;
        progressEl.scrollTop = scrollTop;
    }
}

function pollObservationLabel(event) {
    return event.observation_count > 1 ? `重复观测 ${event.observation_count} 次 · 首次 ${compactTime(event.first_observed_at)}` : '';
}

function eventPayloadDetail(event) {
    const payload = event.payload || {};
    const parts = [];
    if (payload.command_id) parts.push(`command=${payload.command_id}`);
    if (payload.attempts) parts.push(`attempts=${payload.attempts}${payload.max_attempts ? '/' + payload.max_attempts : ''}`);
    if (payload.recovery_count) parts.push(`recovery=${payload.recovery_count}`);
    return parts;
}

function syncTimelineAlertBadge(events) {
    const tab = qs('ats-run-tab-timeline');
    if (!tab) return;
    let warnings = 0;
    let errors = 0;
    for (const item of events || []) {
        const lvl = eventLevelClass(item);
        if (lvl === 'error') errors += 1;
        else if (lvl === 'warning') warnings += 1;
    }
    const total = errors + warnings;
    if (total > 0) {
        tab.dataset.alertCount = String(total > 99 ? '99+' : total);
        tab.dataset.alertLevel = errors > 0 ? 'error' : 'warning';
    } else {
        delete tab.dataset.alertCount;
        delete tab.dataset.alertLevel;
    }
}

function eventLogLine(event) {
    const stage = event.stage || event.to_status || event.to_state || event.event_type || '-';
    const detail = [
        event.from_state && event.to_state ? `${event.from_state} -> ${event.to_state}` : '',
        pollObservationLabel(event),
        ...eventPayloadDetail(event),
        event.operation_id ? `op=${event.operation_id}` : '',
    ].filter(Boolean).join(' ');
    return `${compactTime(event.created_at)} ${eventLevelClass(event).toUpperCase().padEnd(5)} ${String(event.domain || 'automation').padEnd(10)} ${String(stage).padEnd(20)} ${event.message || ''}${detail ? ` | ${detail}` : ''}`;
}

function filteredTimelineEvents() {
    const query = String(qs('events-search')?.value || '').trim().toLowerCase();
    const level = qs('events-level')?.value || '';
    return atsTimelineEvents.filter(event => {
        if (level && eventLevelClass(event) !== level) return false;
        return !query || eventLogLine(event).toLowerCase().includes(query);
    });
}

function renderEventLog() {
    const target = qs('automation-events');
    if (!target) return;
    const events = filteredTimelineEvents();
    const autoFollow = qs('events-auto-follow')?.checked !== false;
    const markup = events.length ? events.map(event => {
        const level = eventLevelClass(event);
        const stage = event.stage || event.to_status || event.to_state || event.event_type || '-';
        const detail = [
            event.from_state && event.to_state ? `${statusLabel(event.from_state)} → ${statusLabel(event.to_state)}` : '',
            pollObservationLabel(event),
            ...eventPayloadDetail(event),
        ].filter(Boolean).join(' · ');
        const opTitle = event.operation_id ? ` title="${esc('op=' + event.operation_id)}"` : '';
        return `<div class="event-line">
            <span class="event-line-time">${esc(compactTime(event.created_at))}</span>
            <span class="event-line-level ${level}">${esc(level === 'warning' ? 'WARN' : level.toUpperCase())}</span>
            <span class="event-line-domain">${esc(event.domain || 'automation')}</span>
            <span class="event-line-stage">${esc(statusLabel(stage))}</span>
            <span class="event-line-message"${opTitle}>${esc(event.message || '-')}${detail ? ` <span class="event-line-detail">| ${esc(detail)}</span>` : ''}</span>
        </div>`;
    }).join('') : '<div class="event-log-empty">没有匹配当前筛选条件的日志。</div>';
    target.classList.remove('muted');
    if (target.dataset.loaded !== '1' || target.dataset.markup !== markup) {
        const wasNearBottom = target.scrollHeight - target.scrollTop - target.clientHeight < 48;
        const previousTop = target.scrollTop;
        target.innerHTML = markup;
        target.dataset.markup = markup;
        if (autoFollow && (wasNearBottom || !target.dataset.loaded)) {
            requestAnimationFrame(() => { target.scrollTop = target.scrollHeight; });
        } else {
            target.scrollTop = previousTop;
        }
        target.dataset.loaded = '1';
    }
    syncTimelineAlertBadge(atsTimelineEvents);
}

async function renderRunLogLinks(trace, signal) {
    const target = qs('run-log-links');
    if (!target) return;
    const links = [];
    if (trace?.cluster_job_id) {
        try {
            const payload = await window.GmsApi.requestJson(
                `/api/cluster/jobs/${encodeURIComponent(trace.cluster_job_id)}/artifacts`, {cache: 'no-store', signal}
            );
            (payload.artifacts || []).filter(item => ['stdout.log', 'stderr.log'].includes(item.filename)).forEach(item => {
                const url = `/api/cluster/jobs/${encodeURIComponent(trace.cluster_job_id)}/artifacts/${encodeURIComponent(item.id)}/download`;
                links.push(`<a class="log-artifact-link ui-task-artifact" href="${url}">${esc(item.filename)}</a>`);
            });
        } catch (_) { /* 日志产物入口是增强信息，不阻断时间线 */ }
    }
    if (!signal?.aborted) {
        target.innerHTML = links.length ? '<span class="ui-meta">测试输出</span>' + links.join('') : '';
        qs('ats-timeline-toolbar-home').hidden = !links.length;
    }
}

function copyEventLog() {
    copyText(filteredTimelineEvents().map(eventLogLine).join('\n'), '运行日志已复制')
        .catch(error => toast(error.message));
}

function downloadEventLog() {
    const content = filteredTimelineEvents().map(eventLogLine).join('\n');
    if (!content) { toast('当前没有可下载的日志'); return; }
    downloadText(`${selectedRunId || 'ats-run'}.log`, content);
}

async function refreshSelectedEvents() {
    if (!selectedRunId) { toast('请先选择一条运行。'); return; }
    await loadEvents(selectedRunId, {open:false});
}

// ==================== Run 详情增强：来源链 + 关联运维告警 ====================
// 目标：同一个任务的对话来源、执行时间线与平台级受阻根因在同一视图闭环，
// 不再要求用户在「运行监控 / 事件诊断 / 运维」三个页签间来回拼信息。

function renderEventSourceStrip(run) {
    const strip = qs('events-source-strip');
    if (!strip) return;
    if (!run) {
        strip.hidden = true;
        strip.innerHTML = '';
        return;
    }
    const chips = [];
    if (run.source_type === 'assistant_chat') {
        chips.push('<span class="test-outcome unknown">来自私人助理</span>');
    } else if (run.source_type === 'auto_retry') {
        chips.push('<span class="test-outcome unknown">失败用例自动重试</span>');
    }
    const buttons = [];
    if (run.source_type === 'assistant_chat') {
        buttons.push('<button type="button" class="btn-xs" data-click="jumpToAgentFromEvents">回到私人助理 ↗</button>');
    }
    if (!chips.length && !buttons.length) {
        strip.hidden = true;
        return;
    }
    strip.hidden = false;
    strip.innerHTML = `
        <div class="ui-action-group"><span class="ui-meta">来源</span>${chips.join('')}</div>
        <div class="ui-toolbar-actions">${buttons.join('')}</div>`;
}

// 平台受阻提示只针对非终态：终态（含 failed）是运行自身的结果，与
// Worker 停转 / kill-switch 无关，不查 ops status。


async function renderRelatedOpsAlerts(run, signal) {
    const host = qs('events-related-alerts');
    if (!host) return;
    host.hidden = true;
    host.innerHTML = '';
    const runId = String(run?.id || '');
    const status = String(run?.status || '');
    if (!runId || TERMINAL_STATUSES.has(status)) return;
    let data = null;
    try {
        data = await api('/api/ops/status', {signal});
    } catch (_) { return; }
    // ops status 是异步查询：期间用户可能已切换到另一条 run，过期结果不落视图。
    if (signal?.aborted || selectedRunId !== runId) return;
    const paused = Boolean(data?.advancement_paused);
    const workerDown = Boolean(data?.worker && !data.worker.running);
    if (!paused && !workerDown) return;
    if (!['queued', 'waiting_device'].includes(String(run.current_stage || status))) return;
    const alertCount = Number(data?.open_alerts || 0);
    host.hidden = false;
    host.innerHTML = `
        <span class="ui-meta">⚠ 该运行正在排队/等待设备，但 ${esc(workerDown ? '自动化 Worker 未运行' : '推进已被暂停')}——队列不会推进</span>
        <div class="ui-toolbar-actions"><button type="button" data-busy-size="plain" data-click="switchWorkflowPane" data-a0="ops">前往运维${alertCount ? `（${alertCount} 条告警）` : ''}</button></div>`;
}

function jumpToAgentFromEvents() {
    return jumpToAgentConversation(selectedRunId);
}

function defaultRunView(run, trace = selectedRunTrace) {
    const stage = run?.current_stage || run?.status;
    if (runHasBuild(run, trace) && (['jenkins_queued', 'jenkins_building', 'jenkins_failed'].includes(stage) || run?.status === 'jenkins_failed')) return 'build';
    if ((run?.report_timestamp && TERMINAL_STATUSES.has(run?.status)) || ['testing', 'test_running'].includes(stage)) return 'report';
    return 'trace';
}

function resetRunWorkspace() {
    atsReads.cancel('build-log');
    selectedRunTrace = null;
    selectedRunRecord = null;
    atsTimelineEvents = [];
    selectedBuildJobId = '';
    clearBuildLogDisplay('正在读取构建日志…');
    syncTimelineAlertBadge([]);
    qs('events-search').value = '';
    qs('events-level').value = '';
    qs('events-auto-follow').checked = true;
    qs('build-log-search').value = '';
    qs('build-log-auto-follow').checked = true;
    delete qs('automation-events').dataset.loaded;
    delete qs('automation-events').dataset.markup;
    qs('automation-events').textContent = '正在读取运行日志…';
    qs('run-log-links').textContent = '';
    qs('ats-timeline-toolbar-home').hidden = true;
    qs('ats-run-summary-fields').replaceChildren();
    delete qs('ats-run-summary-fields').dataset.markup;
    delete qs('automation-live-progress').dataset.markup;
    qs('automation-live-progress').textContent = '';
    qs('ats-run-progress-note').textContent = '';
    qs('ats-run-progress-note').hidden = true;
    qs('ats-run-error').hidden = true;
    qs('ats-run-error').textContent = '';
    qs('trace-report').textContent = '尚未生成报告。';
    if (qs('trace-dispatch-state')) qs('trace-dispatch-state').textContent = '';
    if (qs('trace-dispatch-execution')) qs('trace-dispatch-execution').textContent = '-';
    if (qs('trace-dispatch-test')) qs('trace-dispatch-test').textContent = '-';
    if (qs('trace-dispatch-commands')) qs('trace-dispatch-commands').innerHTML = '<div class="ui-empty-state ui-empty-state--compact">正在加载下发指令…</div>';
    qs('ats-run-actions').replaceChildren();
    qs('events-source-strip').hidden = true;
    qs('events-related-alerts').hidden = true;
    qs('ats-run-trace-sections').hidden = true;
    qs('ats-run-trace-empty').hidden = false;
}

function leaveRunWorkspace() {
    restoreRunLogActions();
    qs('ats-independent-build-host').append(qs('ats-shared-build-log'));
    resetRunWorkspace();
    selectedRunId = '';
    selectedRunView = 'trace';
    qs('ats-run-build-host').hidden = true;
    clearBuildLogDisplay('选择构建任务查看日志。');
}

function invalidateUnrelatedBuildLog(jobId) {
    if (selectedBuildJobId && selectedBuildJobId !== jobId) {
        atsReads.cancel('build-log');
        selectedBuildJobId = '';
        clearBuildLogDisplay(jobId ? '正在读取构建日志…' : '尚无关联构建任务。');
    }
}

function restoreRunLogActions() {
    const buildActions = qs('ats-build-log-actions');
    const buildHome = qs('ats-build-toolbar-home');
    if (buildActions.parentElement !== buildHome) buildHome.append(buildActions);
    const timelineActions = qs('ats-timeline-log-actions');
    const timelineHome = qs('ats-timeline-toolbar-home');
    if (timelineActions.parentElement !== timelineHome) timelineHome.append(timelineActions);
    qs('ats-run-tab-actions').hidden = true;
}

function syncRunLogActions(view, jobId) {
    const host = qs('ats-run-tab-actions');
    const active = view === 'timeline' ? qs('ats-timeline-log-actions')
        : view === 'build' && jobId ? qs('ats-build-log-actions') : null;
    if (active?.parentElement === host && host.children.length === 1 && !host.hidden) return;
    restoreRunLogActions();
    if (active) {
        host.append(active);
        host.hidden = false;
    }
}

function syncRunView() {
    const hasBuild = runHasBuild(selectedRunRecord, selectedRunTrace);
    const buildTab = qs('ats-run-tab-build');
    if (buildTab) buildTab.hidden = !hasBuild;
    if (!hasBuild && selectedRunView === 'build') {
        const fallback = defaultRunView(selectedRunRecord || {}, selectedRunTrace);
        selectedRunView = fallback === 'build' ? 'trace' : fallback;
    }
    for (const key of ATS_RUN_VIEWS) {
        const selected = key === selectedRunView;
        const tab = qs('ats-run-tab-' + key);
        tab.classList.toggle('active', selected);
        tab.setAttribute('aria-selected', String(selected));
        tab.tabIndex = selected ? 0 : -1;
        qs('ats-run-view-' + key).hidden = !selected;
    }
    const jobId = selectedRunTrace?.build_job_id;
    const host = qs('ats-run-build-host');
    host.hidden = !jobId;
    qs('ats-run-build-empty').hidden = Boolean(jobId);
    qs('ats-run-build-empty').textContent = hasBuild ? '已配置编译阶段，等待触发构建任务…' : '尚无关联构建任务。';
    invalidateUnrelatedBuildLog(jobId);
    const log = qs('ats-shared-build-log');
    if (jobId && selectedRunView === 'build' && log.parentElement !== host) host.append(log);
    syncRunLogActions(selectedRunView, jobId);
    const url = new URL(location.href);
    url.searchParams.set('tab', 'events');
    url.searchParams.set('run', selectedRunId);
    url.searchParams.set('view', selectedRunView);
    url.searchParams.delete('log');
    history.replaceState({}, '', url.toString());
}

async function selectRunView(view) {
    if (activeWorkflowPane !== 'events' || !selectedRunId) return;
    const resolved = resolveRunViewRequest(view);
    if (!resolved) return;
    if (resolved === 'build' && !runHasBuild(selectedRunRecord, selectedRunTrace)) return;
    selectedRunView = resolved;
    if (resolved !== 'build') atsReads.cancel('build-log');
    syncRunView();
    if (resolved === 'build' && selectedRunTrace?.build_job_id) {
        const jobId = selectedRunTrace.build_job_id;
        await loadBuildLog(jobId, {silent: displayedBuildLogJobId === jobId});
    }
}

