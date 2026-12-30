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
    if (changed) {
        expandedCommandLogGroups.clear();
        collapsedCommandLogGroups.clear();
        resetRunWorkspace();
    }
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
        if (selectedRunView === 'testlog') {
            await loadRunTestLog({signal: originPane === 'events' ? signal : undefined});
        }
    }
}

function shortSuiteLabel(path) {
    const raw = String(path || '').trim();
    if (!raw) return '';
    const parts = raw.replace(/\/+$/, '').split('/').filter(Boolean);
    if (parts.length >= 3 && parts[parts.length - 1] === 'tools' && /^android-/.test(parts[parts.length - 2])) {
        return parts[parts.length - 3];
    }
    return parts.length > 2 ? parts[parts.length - 1] : raw;
}

function formatElapsedDuration(startIso, endIso = null) {
    const startMs = typeof startIso === 'number' ? startIso : (startIso ? parseTimestampMillis(String(startIso)) : NaN);
    if (!Number.isFinite(startMs)) return '';
    const endMs = endIso == null ? Date.now() : (typeof endIso === 'number' ? endIso : parseTimestampMillis(String(endIso)));
    if (!Number.isFinite(endMs)) return '';
    return formatDuration(Math.max(0, (endMs - startMs) / 1000), {unit: 's', style: 'clock', fallback: ''});
}

function computeStepDurations(run, steps, stageToStep) {
    const durations = {};
    const starts = {};
    if (!run || !Array.isArray(steps) || !steps.length) return {durations, starts};
    const firstSeen = {};
    const lastSeen = {};
    const events = Array.isArray(atsTimelineEvents) ? atsTimelineEvents : [];
    for (const ev of events) {
        const ts = ev?.created_at ? parseTimestampMillis(String(ev.created_at)) : NaN;
        if (!Number.isFinite(ts)) continue;
        const st = String(ev.stage || ev.to_status || ev.to_state || '');
        if (!st || ['queued', 'created'].includes(st)) continue;
        const key = stageToStep(st);
        if (!key) continue;
        if (firstSeen[key] === undefined || ts < firstSeen[key]) firstSeen[key] = ts;
        if (lastSeen[key] === undefined || ts > lastSeen[key]) lastSeen[key] = ts;
    }
    const terminal = TERMINAL_STATUSES.has(run.status);
    const runEndMs = terminal
        ? parseTimestampMillis(String(run.completed_at || run.finished_at || run.updated_at || ''))
        : Date.now();
    const effectiveEndMs = Number.isFinite(runEndMs) ? runEndMs : Date.now();

    for (let i = 0; i < steps.length; i += 1) {
        const key = steps[i].key;
        const startMs = firstSeen[key];
        if (startMs === undefined) continue;
        starts[key] = startMs;
        let nextStartMs = null;
        for (let j = i + 1; j < steps.length; j += 1) {
            if (firstSeen[steps[j].key] !== undefined && firstSeen[steps[j].key] >= startMs) {
                nextStartMs = firstSeen[steps[j].key];
                break;
            }
        }
        const endMs = nextStartMs !== null
            ? nextStartMs
            : (terminal ? (lastSeen[key] && lastSeen[key] > startMs ? lastSeen[key] : effectiveEndMs) : effectiveEndMs);
        durations[key] = formatElapsedDuration(startMs, endMs);
    }
    return {durations, starts};
}

const ACTIVE_TEST_STAGES = new Set(['test_queued', 'testing', 'test_running', 'report_collecting', 'reporting', 'analyzing']);

function isActiveTestStage(run = selectedRunRecord) {
    if (!run || TERMINAL_STATUSES.has(run.status)) return false;
    const stage = String(run.current_stage || run.status || '');
    const status = String(run.status || '');
    return ACTIVE_TEST_STAGES.has(stage) || ACTIVE_TEST_STAGES.has(status);
}

function renderStageWaitingCard({title, detail, stage, terminal = false, run = selectedRunRecord, trace = selectedRunTrace}) {
    const stageText = stage ? statusLabel(stage) : '';
    const stageKey = String(stage || '');
    const isBuildActive = !terminal && ['jenkins_queued', 'jenkins_building'].includes(stageKey) && runHasBuild(run, trace);
    const isTestActive = !terminal && ACTIVE_TEST_STAGES.has(stageKey);
    const jumpBtn = !terminal
        ? (isBuildActive
            ? '<button type="button" class="btn-xs primary ats-stage-empty-action" data-click="selectRunView" data-a0="build">查看当前构建日志 →</button>'
            : (isTestActive
                ? '<button type="button" class="btn-xs primary ats-stage-empty-action" data-click="selectRunView" data-a0="testlog">查看实时测试日志 →</button>'
                : '<button type="button" class="btn-xs ats-stage-empty-action" data-click="selectRunView" data-a0="timeline">查看执行记录 →</button>'))
        : '';
    return window.GmsEmptyState.renderStageCard({
        title,
        detail,
        pillLabel: terminal ? '最终状态' : (isTestActive ? '当前阶段' : '当前前置阶段'),
        pillText: stageText,
        actionHtml: jumpBtn,
    });
}

function renderRunStepper(run, trace) {
    const host = qs('ats-run-stepper');
    if (!host) return;
    if (!run) {
        host.hidden = true;
        return;
    }
    const overview = trace?.dispatch_overview || null;
    const exec = overview?.execution || {};
    const test = overview?.test || {};
    const hasBuild = Boolean(exec.has_build || runHasBuild(run, trace));
    const hasFlash = exec.flash_mode ? exec.flash_mode !== 'skip' : Boolean(run.flash_command_id || run.artifact_path || hasBuild);
    const hasAoa = exec.aoa ? exec.aoa.mode === 'user_build_recovery' : Boolean(run.aoa_command_id);
    const hasGsi = Boolean(exec.gsi || (exec.bootloader && exec.bootloader !== 'keep') || (trace?.result_summary || {}).gsi_receipt);
    const hasWifi = Boolean(
        exec.wifi_ssid
        || ['wifi_connecting', 'wifi_failed'].includes(String(run.status || ''))
        || ['wifi_connecting', 'wifi_failed'].includes(String(run.current_stage || ''))
    );
    const hasTest = test.test_mode !== 'skip';

    const steps = [
        ...(hasBuild ? [{key: 'build', label: '固件编译', view: 'build', viewLabel: '构建日志'}] : []),
        ...(hasFlash ? [{key: 'flash', label: '固件烧写', view: 'timeline', viewLabel: '执行记录'}] : []),
        ...(hasAoa ? [{key: 'aoa', label: 'AOA 恢复', view: 'timeline', viewLabel: '执行记录'}] : []),
        ...(hasGsi ? [{key: 'gsi', label: exec.gsi?.recovery_profile ? 'GSI 烧写与 AOA' : 'GSI / Bootloader', view: 'timeline', viewLabel: '执行记录'}] : []),
        ...(hasWifi ? [{key: 'wifi', label: '连接 Wi-Fi', view: 'timeline', viewLabel: '执行记录'}] : []),
        ...(hasTest ? [
            {key: 'test', label: '执行测试', view: 'testlog', viewLabel: '测试日志'},
            {key: 'report', label: '归档报告', view: 'report', viewLabel: '进度与报告'},
        ] : []),
    ];
    if (!steps.length) {
        host.hidden = true;
        return;
    }
    const status = String(run.status || '');
    const stage = String(run.current_stage || status);
    const failed = FAILURE_STATUSES.has(status) || status.endsWith('_failed');
    const cancelled = status === 'cancelled';
    const completed = status === 'completed';

    const resumeOrigin = run.resume_origin?.source_run_id
        ? run.resume_origin
        : (trace?.result_summary?.resume_origin?.source_run_id ? trace.result_summary.resume_origin : null);
    const resumeTarget = String(resumeOrigin?.target_stage || '');
    const stageToStep = value => {
        if (['waiting_device', 'device_locked'].includes(value)) {
            if (resumeTarget && !['waiting_device', 'device_locked'].includes(resumeTarget)) {
                return stageToStep(resumeTarget);
            }
            return steps.some(s => s.key === 'flash') ? 'flash' : steps[0].key;
        }
        if (['jenkins_queued', 'jenkins_building', 'jenkins_failed'].includes(value)) return 'build';
        if (['artifact_fetching', 'artifact_ready', 'artifact_missing', 'device_reserving', 'flashing', 'flash_verifying', 'post_flash_verifying', 'flash_failed', 'flash_completed', 'flash_verified'].includes(value)) return 'flash';
        if (['aoa_recovering', 'aoa_failed'].includes(value)) return 'aoa';
        if (['gsi_flashing', 'gsi_verifying', 'gsi_recovering', 'gsi_failed', 'bootloader_preparing', 'bootloader_verifying', 'bootloader_updating', 'bootloader_failed'].includes(value)) {
            return steps.some(s => s.key === 'gsi') ? 'gsi' : (steps.some(s => s.key === 'aoa') ? 'aoa' : 'flash');
        }
        if (['wifi_connecting', 'wifi_failed'].includes(value)) {
            return steps.some(s => s.key === 'wifi') ? 'wifi' : (steps.some(s => s.key === 'gsi') ? 'gsi' : (steps.some(s => s.key === 'aoa') ? 'aoa' : 'flash'));
        }
        if (['test_queued', 'testing', 'test_running', 'test_failed'].includes(value)) return 'test';
        if (['report_collecting', 'reporting', 'analyzing', 'analysis_failed', 'reporting_failed', 'report_failed'].includes(value)) return 'report';
        return steps[0].key;
    };
    const activeKey = completed ? '' : stageToStep(stage);
    const activeIndex = completed ? steps.length : Math.max(0, steps.findIndex(s => s.key === activeKey));
    const {durations: stepDurations, starts: stepStarts} = computeStepDurations(run, steps, stageToStep);
    const isLiveRun = !TERMINAL_STATUSES.has(status);

    const resumeTargetStepKey = resumeTarget ? stageToStep(resumeTarget) : '';
    const resumeTargetStepIndex = resumeTargetStepKey ? steps.findIndex(s => s.key === resumeTargetStepKey) : -1;
    const markup = steps.map((step, index) => {
        let state = 'pending';
        if (completed || index < activeIndex) state = 'done';
        else if (index === activeIndex) state = failed ? 'failed' : (cancelled ? 'cancelled' : 'active');
        const isReused = Boolean(resumeOrigin && resumeTargetStepIndex > 0 && index < resumeTargetStepIndex);
        const glyph = state === 'done' ? '✓' : (state === 'failed' ? '!' : String(index + 1));
        let duration = isReused ? '' : (stepDurations[step.key] || '');
        let liveStartMs = stepStarts[step.key];
        if (!isReused && !duration && state === 'active') {
            const fallbackStart = trace?.result_summary?.stage_started_at || run.started_at || run.created_at;
            liveStartMs = fallbackStart ? parseTimestampMillis(String(fallbackStart)) : NaN;
            duration = formatElapsedDuration(liveStartMs);
        }
        const liveAttr = isLiveRun && state === 'active' && Number.isFinite(liveStartMs)
            ? ` data-live-elapsed-start="${liveStartMs}" data-live-elapsed-format="clock" data-live-elapsed-prefix="· "`
            : '';
        const durationHtml = isReused
            ? `<span class="ats-step-duration">· 已复用</span>`
            : (duration && state !== 'pending'
                ? `<span class="ats-step-duration"${liveAttr}>· ${esc(duration)}</span>`
                : '');
        const isCurrentView = selectedRunView === step.view;
        const clickAttr = isReused
            ? `data-click="loadEvents" data-a0="${esc(step.key === 'build' ? (resumeOrigin.build_run_id || resumeOrigin.source_run_id) : resumeOrigin.source_run_id)}"`
            : `data-click="selectRunView" data-a0="${step.view}"`;
        const titleText = isReused
            ? `已复用来源任务 ${resumeOrigin.source_run_id} 的完成结果，点击查看来源记录`
            : `点击跳转至「${step.viewLabel}」`;
        return `<button type="button" class="ats-step ats-step--${state}${isReused ? ' ats-step--reused' : ''}${isCurrentView && !isReused ? ' is-viewed' : ''}" ${clickAttr} title="${esc(titleText)}"><span class="ats-step-index">${glyph}</span><span class="ats-step-label">${esc(step.label)}</span>${durationHtml}</button>`;
    }).join('<span class="ats-step-sep" aria-hidden="true">›</span>');

    host.hidden = false;
    if (host.dataset.markup !== markup) {
        host.innerHTML = markup;
        host.dataset.markup = markup;
    }
}

function renderRunSummary(run, trace) {
    const configuration = trace?.test_configuration || {};
    const fullSuite = run.test_suite || configuration.test_suite || '';
    const startTs = run.started_at || run.created_at;
    const isTerminal = TERMINAL_STATUSES.has(run.status);
    const endTs = isTerminal
        ? (run.completed_at || run.finished_at || run.updated_at || null)
        : null;
    const startMs = startTs ? parseTimestampMillis(String(startTs)) : NaN;
    const elapsedText = formatElapsedDuration(startTs, endTs) || '—';
    const resumeOrigin = run.resume_origin?.source_run_id
        ? run.resume_origin
        : (trace?.result_summary?.resume_origin?.source_run_id ? trace.result_summary.resume_origin : null);
    const fields = [
        ['运行 ID', run.id, run.id],
        ['创建者', run.created_by_username || run.created_by],
        ['启动时间', compactTime(startTs)],
        ['已耗时', elapsedText, isTerminal ? '总执行耗时' : '自启动以来的实时耗时', !isTerminal && Number.isFinite(startMs) ? startMs : null],
        ['主机', run.worker_id],
        ['设备', formatDevices(run.devices_json, run.worker_id)],
        ['测试类型', run.test_type || configuration.test_type],
        ['测试套件', shortSuiteLabel(fullSuite), fullSuite],
        ['测试模块', run.test_module || configuration.test_module],
        resumeOrigin
            ? ['续跑来源', `${resumeOrigin.source_run_id}（从 ${resumeOrigin.stage_label || resumeOrigin.target_stage} 继续）`, `跳过：${(resumeOrigin.skipped_stages || []).join('、') || '无'}`]
            : ['重跑来源', run.retry_of_run_id],
    ];
    const host = qs('ats-run-summary-fields');
    const markup = fields.filter(([, value], index) => index < 8 || value)
        .map(([label, value, title, liveStartMs]) => {
            const liveAttr = Number.isFinite(liveStartMs) ? ` data-live-elapsed-start="${liveStartMs}" data-live-elapsed-format="clock"` : '';
            return `<div class="ui-detail-pair ui-detail-pair--compact"><span class="ui-meta">${esc(label)}</span><span class="ui-name"${liveAttr} title="${esc(title || value || '—')}">${esc(value || '—')}</span></div>`;
        }).join('');
    if (host.dataset.markup !== markup) {
        const scrollLeft = host.scrollLeft;
        host.innerHTML = markup;
        host.dataset.markup = markup;
        host.scrollLeft = scrollLeft;
    }
    renderRunStepper(run, trace);
    window.GmsLiveClock?.sync();
    const error = qs('ats-run-error');
    const errorText = run.error ? '失败原因：' + run.error : '';
    error.hidden = !run.error;
    error.textContent = errorText;
    error.title = errorText;
}

function eventLevelClass(event) {
    const level = String(event.level || 'info').toLowerCase();
    if (level.includes('error') || level.includes('fail')) return 'error';
    if (level.includes('warn')) return 'warning';
    return 'info';
}

function renderLiveReportBanner(run, trace) {
    const banner = qs('ats-run-live-banner');
    if (!banner) return;
    if (!isActiveTestStage(run)) {
        banner.hidden = true;
        banner.innerHTML = '';
        delete banner.dataset.markup;
        return;
    }
    const stage = String(run.current_stage || run.status || 'testing');
    const startTs = trace?.result_summary?.stage_started_at || run.started_at || run.created_at;
    const startMs = startTs ? parseTimestampMillis(String(startTs)) : NaN;
    const elapsedText = formatElapsedDuration(startMs) || '00:00';
    const liveAttr = Number.isFinite(startMs)
        ? ` data-live-elapsed-start="${startMs}" data-live-elapsed-format="clock" data-live-elapsed-prefix="已运行 "`
        : '';
    const devices = formatDevices(run.devices_json, run.worker_id);
    const plannedModule = run.test_module || trace?.test_configuration?.test_module || trace?.dispatch_overview?.test?.test_module || '';
    const metaParts = [
        run.test_type || trace?.test_configuration?.test_type || '',
        devices && devices !== '-' ? `目标设备：${devices}` : '',
        plannedModule ? `模块：${plannedModule}` : '',
    ].filter(Boolean);
    const markup = `<div class="ats-live-banner-row"><div class="ats-live-banner-main"><span class="ats-live-dot" aria-hidden="true"></span><strong>${esc(statusLabel(stage))}中</strong><span class="ats-live-elapsed"${liveAttr}>已运行 ${esc(elapsedText)}</span></div><button type="button" class="btn-xs primary" data-click="selectRunView" data-a0="testlog">查看实时日志 →</button></div><div class="ats-live-banner-meta ui-meta">${esc(metaParts.join(' · ') || '等待集群回传测试进度…')}</div><div class="ats-live-progress-track" aria-hidden="true"><span class="ats-live-progress-bar"></span></div>`;
    banner.hidden = false;
    if (banner.dataset.markup !== markup) {
        banner.innerHTML = markup;
        banner.dataset.markup = markup;
    }
}

function buildSeededModuleTable(moduleName) {
    return `<div class="list-table-wrap ats-progress-table-scroll ui-workspace-scroll ui-panel-frame"><table class="ui-table list-table ats-progress-table ui-table--scroll-rows" role="table"><thead><tr><th>模块</th><th>ABI</th><th>状态</th><th class="ui-col-num">通过</th><th class="ui-col-num">失败</th><th class="ui-col-num">观测耗时</th><th>最近上报</th></tr></thead><tbody><tr><td>${esc(moduleName)}</td><td>-</td><td><span class="ats-mod-state is-live">执行中（等待首条上报）</span></td><td class="ui-col-num">统计中</td><td class="ui-col-num">统计中</td><td class="ui-col-num">-</td><td>等待上报</td></tr></tbody></table></div>`;
}

function syncReportEmptyState(run = selectedRunRecord, trace = selectedRunTrace) {
    const reportView = qs('ats-run-view-report');
    const emptyHost = qs('ats-run-report-empty');
    const progressSection = qs('ats-run-progress-section');
    const reportSection = qs('ats-run-report-section');
    const progressEl = qs('automation-live-progress');
    const reportEl = qs('trace-report');
    if (!emptyHost || !progressSection || !reportSection || !progressEl || !reportEl) return;
    const progressEmpty = progressEl.dataset.empty !== '0';
    const reportEmpty = reportEl.dataset.empty !== '0';
    const liveTesting = isActiveTestStage(run);
    if (reportView) {
        reportView.classList.toggle('is-live-testing', liveTesting);
        reportView.classList.toggle('has-report', !reportEmpty);
    }
    renderLiveReportBanner(run, trace);
    if (liveTesting) {
        const plannedModule = run?.test_module || trace?.test_configuration?.test_module || trace?.dispatch_overview?.test?.test_module || '';
        if (progressEmpty && plannedModule) {
            const seededHtml = buildSeededModuleTable(plannedModule);
            progressEl.dataset.empty = '0';
            if (progressEl.dataset.markup !== seededHtml) {
                progressEl.innerHTML = seededHtml;
                progressEl.dataset.markup = seededHtml;
            }
            const note = qs('ats-run-progress-note');
            if (note) {
                note.hidden = false;
                note.textContent = '已按计划目标预填，待测试日志回传后自动更新。';
            }
        }
        emptyHost.hidden = true;
        progressSection.hidden = false;
        reportSection.hidden = false;
        window.GmsLiveClock?.sync();
        return;
    }
    const bothEmpty = progressEmpty && reportEmpty;
    if (bothEmpty) {
        progressSection.hidden = true;
        reportSection.hidden = true;
        emptyHost.hidden = false;
        const terminal = TERMINAL_STATUSES.has(run?.status);
        const stage = run?.current_stage || run?.status || '';
        const markup = renderStageWaitingCard({
            title: terminal ? '任务已结束，未产出进度与报告' : '等待测试进度与报告',
            detail: terminal
                ? '本次运行未产生模块执行记录或归档测试报告，可查看执行记录排查。'
                : '前置阶段与测试执行完成后，此处将自动展示模块进度、用例统计与报告分析入口。',
            stage,
            terminal,
            run,
            trace,
        });
        if (emptyHost.dataset.markup !== markup) {
            emptyHost.innerHTML = markup;
            emptyHost.dataset.markup = markup;
        }
        return;
    }
    emptyHost.hidden = true;
    progressSection.hidden = false;
    reportSection.hidden = false;
}

function renderLiveProgress(progress) {
    const preparationNames = {stay_awake: '充电时常亮', animations_off: '关闭动画', wifi_on: '启用 Wi-Fi', wake_screen: '亮屏解锁'};
    const run = selectedRunRecord;
    const stage = run?.current_stage || run?.status || '';
    const note = qs('ats-run-progress-note');
    const preparations = (progress.preparations || []).length
        ? `<div class="ats-prep-list">${progress.preparations.map(item => `<span class="ats-prep-chip"><strong>${esc(preparationNames[item.action] || item.action)}</strong><span>${esc(item.device)}</span><span class="ui-meta">${esc(statusLabel(item.state))}</span></span>`).join('')}</div>`
        : '';
    const moduleState = item => {
        if (item.seeded) return `<span class="ats-mod-state is-live">${esc(item.stateLabel || '执行中（等待上报）')}</span>`;
        if (!item.stale) return esc(statusLabel(item.state));
        return `${esc(statusLabel(item.state))} <span class="ui-meta" title="日志已超过 ${esc(progress.module_stale_seconds ?? 600)} 秒没有上报该模块">（上报陈旧）</span>`;
    };
    const rawModules = Array.isArray(progress.modules) ? progress.modules.slice() : [];
    const liveTesting = isActiveTestStage(run);
    const plannedModule = run?.test_module || selectedRunTrace?.test_configuration?.test_module || selectedRunTrace?.dispatch_overview?.test?.test_module || '';
    let seededTarget = false;
    let reconciledFromReport = false;
    if (!rawModules.length && liveTesting && plannedModule) {
        seededTarget = true;
        rawModules.push({
            module: plannedModule,
            abi: '-',
            state: 'testing',
            stateLabel: '执行中（等待首条上报）',
            passed: null,
            failed: null,
            observed_seconds: null,
            last_reported_at: '',
            seeded: true,
        });
    } else if (rawModules.length === 1) {
        const only = rawModules[0];
        const summary = selectedRunTrace?.test_summary || run?.test_summary || {};
        if (only.passed == null && only.failed == null && (summary.passed != null || summary.failed != null)) {
            reconciledFromReport = true;
            rawModules[0] = {
                ...only,
                passed: summary.passed ?? '-',
                failed: summary.failed ?? '-',
            };
        }
    }
    const modules = rawModules.map(item => `<tr><td>${esc(item.module)}</td><td>${esc(item.abi || '-')}</td><td>${moduleState(item)}</td><td class="ui-col-num">${esc(item.passed ?? (item.seeded ? '统计中' : '-'))}</td><td class="ui-col-num">${esc(item.failed ?? (item.seeded ? '统计中' : '-'))}</td><td class="ui-col-num">${item.observed_seconds != null ? esc(formatDuration(item.observed_seconds, {unit: 's', style: 'clock', fallback: '—'})) : '—'}</td><td>${esc(item.last_reported_at ? compactTime(item.last_reported_at) : (item.seeded ? '等待上报' : '—'))}</td></tr>`).join('');
    const download = renderArtifactDownload(progress.artifact_download);
    const staging = renderArtifactStaging(progress.flash_staging_progress);
    const transfers = (download || staging) ? `<div class="ats-transfer-grid">${download}${staging}</div>` : '';
    const observed = Boolean(transfers || preparations || modules);
    note.hidden = !observed;
    note.textContent = observed
        ? (seededTarget
            ? '已按计划目标预填，待测试日志回传后自动更新。'
            : (reconciledFromReport
                ? '单模块计数已与归档报告对齐，最终结果以归档报告为准。'
                : '日志观测，最终结果以归档报告为准。'))
        : '';
    if (run?.status === 'flashing' && progress.flash_staging_progress?.percent < 100) {
        qs('ats-run-status').textContent = '固件暂存中';
    }
    const terminal = TERMINAL_STATUSES.has(run?.status);
    const empty = `<div class="ui-empty-state ui-empty-state--compact">${esc(terminal ? '任务已结束，未观测到测试模块进度。' : `等待进入测试执行阶段（当前处于 ${statusLabel(stage)} 阶段）。`)}</div>`;
    const progressEl = qs('automation-live-progress');
    progressEl.dataset.empty = observed ? '0' : '1';
    const progressMarkup = observed ? transfers + preparations + (modules ? `<div class="list-table-wrap ats-progress-table-scroll ui-workspace-scroll ui-panel-frame"><table class="ui-table list-table ats-progress-table ui-table--scroll-rows" role="table"><thead><tr><th>模块</th><th>ABI</th><th>状态</th><th class="ui-col-num">通过</th><th class="ui-col-num">失败</th><th class="ui-col-num">观测耗时</th><th>最近上报</th></tr></thead><tbody>${modules}</tbody></table></div>` : '') : empty;
    if (progressEl.dataset.markup !== progressMarkup) {
        const scrollTop = progressEl.scrollTop;
        progressEl.innerHTML = progressMarkup;
        progressEl.dataset.markup = progressMarkup;
        progressEl.scrollTop = scrollTop;
    }
    syncReportEmptyState();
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
    const badge = qs('ats-run-tab-timeline-badge');
    if (!badge) return;
    let warnings = 0;
    let errors = 0;
    for (const item of events || []) {
        const lvl = eventLevelClass(item);
        if (lvl === 'error') errors += 1;
        else if (lvl === 'warning') warnings += 1;
    }
    const total = errors + warnings;
    if (total > 0) {
        badge.textContent = String(total > 99 ? '99+' : total);
        badge.dataset.alertLevel = errors > 0 ? 'error' : 'warning';
        badge.hidden = false;
    } else {
        badge.textContent = '';
        delete badge.dataset.alertLevel;
        badge.hidden = true;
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

let runTestLogJobId = '';
let runTestLogCursor = -1;
let runTestLogArtifacts = [];
let runTestLogFallbackLoaded = false;
let runTestLogSearchTimer = null;
const runTestLogViewer = window.GmsLogViewer.create({
    maxLines: 8000,
    lineClassPrefix: 'log-entry',
    kindClassPrefix: 'log-',
});
const expandedCommandLogGroups = new Set();
const collapsedCommandLogGroups = new Set();

const TIMELINE_MESSAGE_ZH = {
    'Automation run queued': '自动化任务已进入队列',
    'Run is queued for firmware build': '已进入固件编译队列',
    'Firmware build triggered': '已触发固件编译',
    'Firmware build is still running': '固件编译进行中',
    'Firmware build completed': '固件编译完成',
    'Firmware artifact ready': '固件产物已就绪',
    'Waiting for available device': '等待可用设备',
    'Device reserved': '目标设备已锁定',
    'Firmware flash started': '开始烧写完整固件',
    'Firmware flash completed': '完整固件烧写完成',
    'Post-flash verification completed': '固件烧写校验完成',
    'AOA recovery started': '开始执行 AOA 调试恢复',
    'AOA recovery completed': 'AOA 调试恢复完成',
    'GSI flash started': '开始烧写 GSI 分区',
    'GSI flash completed': 'GSI 分区烧写完成',
    'Test execution queued': '测试任务已排队',
    'Test execution started': '开始执行测试',
    'Test execution completed': '测试执行完成',
    'Automation run completed': '自动化任务执行完成',
    'Automation run cancelled': '自动化任务已取消',
};

function localizeTimelineMessage(message) {
    const text = String(message || '').trim();
    if (!text) return '-';
    return TIMELINE_MESSAGE_ZH[text] || text;
}

function isHeartbeatEvent(event) {
    if (Number(event?.observation_count || 0) > 1) return true;
    return /still running|still building|still flashing|still testing/i.test(String(event?.message || ''));
}

function syncTimelineStageOptions() {
    const select = qs('events-stage');
    if (!select) return;
    const current = select.value;
    const stages = [...new Set(atsTimelineEvents.map(ev => ev.stage || ev.to_status || ev.to_state || ev.event_type || '').filter(Boolean))];
    const key = stages.join('|');
    if (select.dataset.stagesKey === key) return;
    select.dataset.stagesKey = key;
    select.innerHTML = '<option value="">全部阶段</option>' + stages.map(s => `<option value="${esc(s)}">${esc(statusLabel(s))}</option>`).join('');
    if (stages.includes(current)) select.value = current;
}

function filteredTimelineEvents() {
    const query = String(qs('events-search')?.value || '').trim().toLowerCase();
    const level = qs('events-level')?.value || '';
    const stageFilter = qs('events-stage')?.value || '';
    const hideHeartbeat = Boolean(qs('events-hide-heartbeat')?.checked);
    return atsTimelineEvents.filter(event => {
        if (level && eventLevelClass(event) !== level) return false;
        const stage = event.stage || event.to_status || event.to_state || event.event_type || '';
        if (stageFilter && stage !== stageFilter) return false;
        if (hideHeartbeat && isHeartbeatEvent(event)) return false;
        if (!query) return true;
        return eventLogLine(event).toLowerCase().includes(query)
            || localizeTimelineMessage(event.message).toLowerCase().includes(query);
    });
}

function formatDurationCompact(startIso, endIso) {
    const startMs = parseTimestampMillis(startIso || '');
    const endMs = parseTimestampMillis(endIso || '');
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) return '';
    const totalSec = Math.floor((endMs - startMs) / 1000);
    if (totalSec < 1) return '';
    return formatDuration(totalSec, {unit: 's', style: 'clock', fallback: ''});
}

function commandLogGroupLabel(events) {
    for (const ev of events) {
        const src = String(ev?.source || '').toLowerCase();
        const stage = String(ev?.stage || ev?.event_type || '').toLowerCase();
        const action = String(ev?.payload?.action || ev?.payload?.command_type || '').toLowerCase();
        const msg = String(ev?.message || '');
        if (src === 'aoa' || stage.includes('aoa') || action.includes('aoa')
            || /^\d+\/\d+\s+(?:running|completed|reconnecting)\s+(?:click|swipe|sleep|key|text|tap|shell)/i.test(msg)) {
            return 'AOA 执行日志';
        }
        if (stage.includes('gsi') || action.includes('gsi')) return 'GSI 烧写日志';
        if (stage.includes('bootloader') || action.includes('bootloader')) return 'Bootloader 日志';
        if (stage.includes('flash') || action.includes('flash')) return '固件烧写日志';
        if (stage.includes('wifi') || action.includes('wifi')) return 'Wi-Fi 配置日志';
    }
    const first = events[0] || {};
    const stage = first.stage || first.to_status || first.to_state || first.event_type || 'worker';
    return `${statusLabel(stage)}日志`;
}

function buildTimelineRenderItems(events) {
    const workerCommandIds = new Set();
    for (const ev of events) {
        const cmdId = String(ev?.payload?.command_id || '').trim();
        if (cmdId && String(ev?.domain || '').toLowerCase() === 'worker') {
            workerCommandIds.add(cmdId);
        }
    }
    const items = [];
    const groupsByCmd = new Map();
    for (const ev of events) {
        const cmdId = String(ev?.payload?.command_id || '').trim();
        const isWorker = String(ev?.domain || '').toLowerCase() === 'worker';
        if (cmdId && isWorker) {
            let group = groupsByCmd.get(cmdId);
            if (!group) {
                group = {kind: 'command-log', commandId: cmdId, events: [], heartbeatCount: 0};
                groupsByCmd.set(cmdId, group);
                items.push(group);
            }
            group.events.push(ev);
            continue;
        }
        if (cmdId && workerCommandIds.has(cmdId) && isHeartbeatEvent(ev)) {
            const existing = groupsByCmd.get(cmdId);
            if (existing) existing.heartbeatCount += 1;
            continue;
        }
        items.push({kind: 'event', event: ev});
    }
    return items;
}

function bindCommandLogGroupToggle(target) {
    if (!target || target.dataset.cmdLogBound === '1') return;
    target.dataset.cmdLogBound = '1';
    target.addEventListener('toggle', event => {
        const details = event.target;
        if (!(details instanceof HTMLDetailsElement)) return;
        const cmdId = details.dataset.commandLogId;
        if (!cmdId) return;
        if (details.open) {
            expandedCommandLogGroups.add(cmdId);
            collapsedCommandLogGroups.delete(cmdId);
        } else {
            expandedCommandLogGroups.delete(cmdId);
            collapsedCommandLogGroups.add(cmdId);
        }
    }, true);
}

function renderCommandLogGroup(group, hasQuery) {
    const {commandId, events} = group;
    const first = events[0] || {};
    const last = events[events.length - 1] || first;
    let level = 'info';
    for (const ev of events) {
        const lvl = eventLevelClass(ev);
        if (lvl === 'error') { level = 'error'; break; }
        if (lvl === 'warning') level = 'warning';
    }
    const label = commandLogGroupLabel(events);
    const firstTime = compactTime(first.created_at);
    const duration = formatDurationCompact(first.created_at, last.created_at);
    const shortCmd = commandId.length > 20 ? `${commandId.slice(0, 12)}…${commandId.slice(-6)}` : commandId;
    const latestMsg = localizeTimelineMessage(String(last.message || '-'));
    const isOpen = hasQuery
        || expandedCommandLogGroups.has(commandId)
        || (level === 'error' && !collapsedCommandLogGroups.has(commandId));
    const linesHtml = events.map(ev => {
        const lvl = eventLevelClass(ev);
        const tag = lvl === 'warning' ? 'WARN' : lvl.toUpperCase();
        const ts = formatRunTestTime(ev.created_at) || compactTime(ev.created_at);
        const msg = String(ev.message || '-');
        return `<div class="log-entry log-${lvl}">[${esc(ts)}] [${esc(tag)}] ${esc(msg)}</div>`;
    }).join('');
    return `<details class="ats-cmd-log-group ats-cmd-log-group--${level}" data-command-log-id="${esc(commandId)}"${isOpen ? ' open' : ''}>
        <summary class="ats-cmd-log-head">
            <span class="event-line-time">${esc(firstTime)}</span>
            <span class="event-line-level ${level}">${esc(level === 'warning' ? 'WARN' : level.toUpperCase())}</span>
            <span class="event-line-stage">${esc(label)}</span>
            <div class="ats-cmd-log-summary">
                <span class="ats-cmd-log-meta">
                    <span class="ats-cmd-log-badge">${events.length} 行日志${duration ? ` · ${esc(duration)}` : ''}</span>
                    <span title="${esc(commandId)}">${esc(shortCmd)}</span>
                </span>
                <span class="ats-cmd-log-preview" title="${esc(latestMsg)}">${esc(latestMsg)}</span>
                <span class="ats-cmd-log-toggle" aria-hidden="true"></span>
            </div>
        </summary>
        <div class="ats-cmd-log-body">
            <pre class="ats-cmd-log-terminal">${linesHtml}</pre>
        </div>
    </details>`;
}

function renderEventLog() {
    const target = qs('automation-events');
    if (!target) return;
    bindCommandLogGroupToggle(target);
    syncTimelineStageOptions();
    const events = filteredTimelineEvents();
    const hasQuery = Boolean(String(qs('events-search')?.value || '').trim());
    const autoFollow = qs('events-auto-follow')?.checked !== false;
    const renderItems = buildTimelineRenderItems(events);
    const markup = renderItems.length ? renderItems.map(item => {
        if (item.kind === 'command-log') return renderCommandLogGroup(item, hasQuery);
        const event = item.event;
        const level = eventLevelClass(event);
        const stage = event.stage || event.to_status || event.to_state || event.event_type || '-';
        const detail = [
            event.from_state && event.to_state ? `${statusLabel(event.from_state)} → ${statusLabel(event.to_state)}` : '',
            pollObservationLabel(event),
            ...eventPayloadDetail(event),
        ].filter(Boolean).join(' · ');
        const rawMsg = String(event.message || '-');
        const displayMsg = localizeTimelineMessage(rawMsg);
        const msgTitle = rawMsg !== displayMsg ? ` title="${esc(rawMsg)}"` : '';
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null;
        const meaningfulPayload = payload ? Object.fromEntries(
            Object.entries(payload).filter(([k, v]) => v !== null && v !== undefined && v !== '' && !['from_state', 'to_state'].includes(k))
        ) : {};
        const hasPayload = Object.keys(meaningfulPayload).length > 0;
        const payloadBlock = hasPayload
            ? `<details class="ats-event-payload"><summary>详情</summary><pre class="ui-log-content">${esc(JSON.stringify(meaningfulPayload, null, 2))}</pre></details>`
            : '';
        return `<div class="ats-event-row ats-event-row--${level}${isHeartbeatEvent(event) ? ' ats-event-row--heartbeat' : ''}">
            <span class="event-line-time">${esc(compactTime(event.created_at))}</span>
            <span class="event-line-level ${level}">${esc(level === 'warning' ? 'WARN' : level.toUpperCase())}</span>
            <span class="event-line-stage">${esc(statusLabel(stage))}</span>
            <div class="ats-event-main">
                <span class="event-line-message"${msgTitle}>${esc(displayMsg)}${detail ? ` <span class="event-line-detail">· ${esc(detail)}</span>` : ''}</span>
                ${payloadBlock}
            </div>
        </div>`;
    }).join('') : '<div class="event-log-empty">没有匹配当前筛选条件的执行记录。</div>';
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

function formatRunTestTime(value) {
    if (!value) return '';
    try {
        return formatLocalTimestamp(value, {precision: 'time'});
    } catch (_) {
        const text = String(value);
        const match = text.match(/(\d{2}:\d{2}:\d{2})/);
        return match ? match[1] : text;
    }
}

function classifyTestLogType(event) {
    const level = String(event?.level || '').toLowerCase();
    const source = String(event?.source || '').toLowerCase();
    const msg = String(event?.message || '');
    if (level === 'error' || source === 'stderr' || /\b(?:FAILED|ERROR|Exception)\b/.test(msg)) return 'error';
    if (level === 'warning' || level === 'warn' || /\bWARN(?:ING)?\b/.test(msg)) return 'warning';
    if (/\bPASSED\b/.test(msg)) return 'success';
    return 'info';
}

function formatRunTestLogLine(entry) {
    return entry.time ? `[${entry.time}] ${entry.message}` : entry.message;
}

function runTestLogSearchQuery() {
    return String(qs('test-log-search')?.value || '').trim().toLowerCase();
}

function renderRunTestLogNow() {
    const container = qs('ats-test-log-output');
    const bar = qs('ats-test-log-window-bar');
    if (!container) return;
    runTestLogViewer.bindScroll(container, runTestLogSearchQuery);
    const jobId = selectedRunTrace?.cluster_job_id || '';
    if (!jobId && !runTestLogViewer.hasContent()) {
        const stage = selectedRunRecord?.current_stage || selectedRunRecord?.status || '';
        const terminal = TERMINAL_STATUSES.has(selectedRunRecord?.status);
        container.classList.add('is-empty-state');
        runTestLogViewer.resetDom();
        delete container.dataset.loaded;
        container.innerHTML = renderStageWaitingCard({
            title: terminal ? '本次运行未执行集群测试' : '测试尚未开始',
            detail: terminal
                ? '任务已结束且未产生测试终端日志。'
                : '进入「执行测试」阶段后，此处将实时流式输出 Tradefed 测试终端日志。',
            stage,
            terminal,
        });
        if (bar) bar.hidden = true;
        return;
    }
    container.classList.remove('is-empty-state');
    const query = runTestLogSearchQuery();
    const autoFollow = qs('test-log-auto-follow')?.checked !== false;
    const wasLoaded = container.dataset.loaded === '1';
    const wasNearBottom = !wasLoaded || (container.scrollHeight - container.scrollTop - container.clientHeight < 48);
    const {count} = runTestLogViewer.render(container, {
        query,
        force: !wasLoaded,
        emptyText: '测试已启动，等待终端日志输出…',
        noMatchText: '没有匹配的测试日志。',
    });
    if (bar) {
        const evicted = runTestLogViewer.getEvictedLines();
        if (evicted > 0) {
            bar.hidden = false;
            bar.innerHTML = `<span class="ui-meta">环形缓冲：保留最新 <strong>${runTestLogViewer.getCount().toLocaleString()}</strong> 行（已淘汰 ${evicted.toLocaleString()} 行旧日志），下载可获取完整日志</span>`;
        } else {
            bar.hidden = true;
        }
    }
    container.dataset.loaded = '1';
    if (count && autoFollow && wasNearBottom) {
        requestAnimationFrame(() => runTestLogViewer.scrollToEdge(container, 'bottom', query));
    }
}

function renderRunTestLog() {
    if (this?.id === 'test-log-search') {
        if (runTestLogSearchTimer) { runTestLogSearchTimer(); runTestLogSearchTimer = null; }
        runTestLogSearchTimer = window.GmsResources.timeout(() => {
            runTestLogSearchTimer = null;
            renderRunTestLogNow();
        }, 160);
        return;
    }
    renderRunTestLogNow();
}

async function loadRunTestLog({signal} = {}) {
    const jobId = selectedRunTrace?.cluster_job_id || '';
    if (!jobId) {
        renderRunTestLogNow();
        return;
    }
    if (runTestLogJobId !== jobId) {
        runTestLogJobId = jobId;
        runTestLogCursor = -1;
        runTestLogViewer.reset();
        runTestLogFallbackLoaded = false;
    }
    try {
        let pages = 0;
        while (pages < 4) {
            const payload = await window.GmsApi.requestJson(
                `/api/cluster/jobs/${encodeURIComponent(jobId)}/events?after=${encodeURIComponent(String(runTestLogCursor))}&limit=500`,
                {cache: 'no-store', signal}
            );
            if (signal?.aborted || runTestLogJobId !== jobId) return;
            const events = (payload.events || []).filter(ev => Number(ev.sequence) > runTestLogCursor);
            if (!events.length) break;
            const batch = [];
            for (const ev of events) {
                runTestLogCursor = Math.max(runTestLogCursor, Number(ev.sequence));
                const cleaned = String(ev.message || '').replace(/^\[\d{2}:\d{2}:\d{2}\]\s*/, '');
                if (!cleaned) continue;
                const time = formatRunTestTime(ev.created_at);
                batch.push({
                    text: time ? `[${time}] ${cleaned}` : cleaned,
                    kind: classifyTestLogType(ev),
                });
            }
            if (batch.length) runTestLogViewer.appendEntries(batch);
            if (events.length < 500) break;
            pages += 1;
        }
        // Fallback to archived stdout.log if cluster job events were already pruned
        if (!runTestLogViewer.hasContent() && !runTestLogFallbackLoaded && runTestLogArtifacts.length) {
            const stdoutArt = runTestLogArtifacts.find(a => a.filename === 'stdout.log') || runTestLogArtifacts[0];
            if (stdoutArt) {
                runTestLogFallbackLoaded = true;
                const resp = await window.GmsApi.requestRaw(stdoutArt.url, {cache: 'no-store', credentials: 'same-origin', signal, background: true});
                if (resp.ok && !signal?.aborted && runTestLogJobId === jobId) {
                    const text = await resp.text();
                    const normalized = window.GmsLogViewer.normalizeChunk(text);
                    const batch = [];
                    for (const line of normalized.split('\n')) {
                        if (!line) continue;
                        batch.push({
                            text: line,
                            kind: /\b(?:FAILED|ERROR|Exception)\b/.test(line) ? 'error'
                                : (/\bWARN(?:ING)?\b/.test(line) ? 'warning'
                                    : (/\bPASSED\b/.test(line) ? 'success' : 'info')),
                        });
                    }
                    if (batch.length) runTestLogViewer.appendEntries(batch);
                }
            }
        }
    } catch (_) { /* 轮询失败不中断页面 */ }
    if (!signal?.aborted && runTestLogJobId === jobId) {
        renderRunTestLogNow();
    }
}

function copyRunTestLog() {
    const text = runTestLogViewer.getText(runTestLogSearchQuery());
    if (!text) { toast('当前没有可复制的测试日志'); return; }
    copyText(text, '测试日志已复制').catch(error => toast(error.message));
}

function downloadRunTestLog() {
    const stdoutArt = runTestLogArtifacts.find(a => a.filename === 'stdout.log');
    if (stdoutArt) {
        triggerDownload(stdoutArt.url, `${selectedRunId || 'ats-run'}-stdout.log`);
        return;
    }
    const text = runTestLogViewer.getText();
    if (!text) { toast('当前没有可下载的测试日志'); return; }
    downloadText(`${selectedRunId || 'ats-run'}-test.log`, text);
}

async function refreshRunTestLog() {
    if (!selectedRunId) return;
    await loadRunTestLog();
}

async function renderRunLogLinks(trace, signal) {
    const target = qs('run-log-links');
    const artifacts = [];
    if (trace?.cluster_job_id) {
        try {
            const payload = await window.GmsApi.requestJson(
                `/api/cluster/jobs/${encodeURIComponent(trace.cluster_job_id)}/artifacts`, {cache: 'no-store', signal}
            );
            (payload.artifacts || []).filter(item => ['stdout.log', 'stderr.log'].includes(item.filename)).forEach(item => {
                artifacts.push({
                    id: String(item.id),
                    filename: item.filename,
                    url: `/api/cluster/jobs/${encodeURIComponent(trace.cluster_job_id)}/artifacts/${encodeURIComponent(item.id)}/download`,
                });
            });
        } catch (_) { /* 日志产物入口是增强信息，不阻断时间线 */ }
    }
    if (signal?.aborted) return;
    runTestLogArtifacts = artifacts;
    if (target) {
        target.innerHTML = artifacts.map(item => `<a class="log-artifact-link ui-task-artifact" href="${esc(item.url)}">${esc(item.filename)}</a>`).join('');
    }
}

function copyEventLog() {
    copyText(filteredTimelineEvents().map(eventLogLine).join('\n'), '执行记录已复制')
        .catch(error => toast(error.message));
}

function downloadEventLog() {
    const content = filteredTimelineEvents().map(eventLogLine).join('\n');
    if (!content) { toast('当前没有可下载的执行记录'); return; }
    downloadText(`${selectedRunId || 'ats-run'}-events.log`, content);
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
    strip.innerHTML = `${chips.join('')}${buttons.join('')}`;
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
    window.GmsLiveClock?.sync();
    atsReads.cancel('build-log');
    selectedRunTrace = null;
    selectedRunRecord = null;
    atsTimelineEvents = [];
    runTestLogJobId = '';
    runTestLogCursor = -1;
    runTestLogViewer.reset();
    runTestLogArtifacts = [];
    runTestLogFallbackLoaded = false;
    selectedBuildJobId = '';
    clearBuildLogDisplay('正在读取构建日志…');
    syncTimelineAlertBadge([]);
    qs('events-search').value = '';
    qs('events-level').value = '';
    if (qs('events-stage')) { qs('events-stage').value = ''; delete qs('events-stage').dataset.stagesKey; }
    if (qs('events-hide-heartbeat')) qs('events-hide-heartbeat').checked = false;
    if (qs('test-log-search')) qs('test-log-search').value = '';
    if (qs('test-log-auto-follow')) qs('test-log-auto-follow').checked = true;
    if (qs('ats-test-log-window-bar')) qs('ats-test-log-window-bar').hidden = true;
    if (qs('ats-test-log-output')) {
        delete qs('ats-test-log-output').dataset.loaded;
        qs('ats-test-log-output').textContent = '当前尚未进入测试阶段，测试启动后将实时显示测试终端日志。';
    }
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
    qs('ats-run-error').title = '';
    qs('trace-report').textContent = '尚未生成报告。';
    if (qs('ats-run-report-actions')) { qs('ats-run-report-actions').innerHTML = ''; qs('ats-run-report-actions').hidden = true; }
    if (qs('ats-run-live-banner')) { qs('ats-run-live-banner').innerHTML = ''; qs('ats-run-live-banner').hidden = true; delete qs('ats-run-live-banner').dataset.markup; }
    if (qs('trace-prep-strip')) { qs('trace-prep-strip').innerHTML = ''; qs('trace-prep-strip').hidden = true; }
    if (qs('ats-run-view-report')) qs('ats-run-view-report').classList.remove('is-live-testing', 'has-report');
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
    if (buildActions && buildHome && buildActions.parentElement !== buildHome) buildHome.append(buildActions);
    if (buildHome) buildHome.hidden = false;
    const timelineActions = qs('ats-timeline-log-actions');
    const timelineHome = qs('ats-timeline-toolbar-home');
    if (timelineActions && timelineHome && timelineActions.parentElement !== timelineHome) timelineHome.append(timelineActions);
    const testlogActions = qs('ats-testlog-actions');
    const testlogHome = qs('ats-testlog-toolbar-home');
    if (testlogActions && testlogHome && testlogActions.parentElement !== testlogHome) testlogHome.append(testlogActions);
    qs('ats-run-tab-actions').hidden = true;
}

function syncRunLogActions(view, jobId) {
    const host = qs('ats-run-tab-actions');
    const buildHome = qs('ats-build-toolbar-home');
    const active = view === 'timeline' ? qs('ats-timeline-log-actions')
        : view === 'testlog' ? qs('ats-testlog-actions')
            : view === 'build' && jobId ? qs('ats-build-log-actions') : null;
    if (active?.parentElement === host && host.children.length === 1 && !host.hidden) {
        if (buildHome) buildHome.hidden = !buildHome.children.length;
        return;
    }
    restoreRunLogActions();
    if (active) {
        host.append(active);
        host.hidden = false;
    }
    if (buildHome) buildHome.hidden = !buildHome.children.length;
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
    if (resolved !== 'build') {
        atsReads.cancel('build-log');
        if (typeof closeBuildLogStream === 'function') closeBuildLogStream();
    }
    syncRunView();
    renderRunStepper(selectedRunRecord, selectedRunTrace);
    if (resolved === 'build' && selectedRunTrace?.build_job_id) {
        const jobId = selectedRunTrace.build_job_id;
        await loadBuildLog(jobId, {silent: displayedBuildLogJobId === jobId});
    }
    if (resolved === 'testlog') {
        await loadRunTestLog();
    }
}

