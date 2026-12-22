let selectedBuildArchiveState = "";
let displayedBuildLogJobId = "";
let buildLogBufferJobId = "";
let buildLogAttemptGeneration = null;
let buildLogSourceMode = "";
let buildLogByteOffset = 0;
let buildLogDecoder = null;
let buildLogSourceComplete = false;
let buildLogJobTerminal = false;
let buildLogBufferRunId = "";
let renderedBuildLogJobId = "";
let renderedBuildLogGeneration = null;
let renderedBuildLogLength = -1;
let renderedBuildLogQuery = null;
let renderedBuildLogHasPlaceholder = false;
let buildLogFilterTimer = null;
const BUILD_LOG_PAGE_BYTES = 256 * 1024;
const BUILD_LOG_FILTER_DEBOUNCE_MS = 180;
const BUILD_LOG_DEFAULT_RENDER_LINES = 1500;
const BUILD_LOG_EXPAND_STEP = 2000;
let buildLogDisplayLines = BUILD_LOG_DEFAULT_RENDER_LINES;
let buildLogShowAll = false;
let buildLogWindowTruncated = false;
let buildLogAutoExpanding = false;
let renderedBuildLogWindowKey = "";

function normalizeBuildLogText(text) {
    if (!text || (!text.includes('\r'))) return text;
    return text.replace(/\r\n/g, '\n').split('\n').map(line => {
        if (!line.includes('\r')) return line;
        const parts = line.split('\r');
        for (let i = parts.length - 1; i >= 0; i -= 1) {
            if (parts[i]) return parts[i];
        }
        return '';
    }).join('\n');
}

function sliceTailLines(text, maxLines) {
    if (!text) return {text: '', totalLines: 0, shownLines: 0, truncated: false};
    const lines = text.split('\n');
    const totalLines = lines.length;
    if (!maxLines || totalLines <= maxLines) {
        return {text, totalLines, shownLines: totalLines, truncated: false};
    }
    return {
        text: lines.slice(totalLines - maxLines).join('\n'),
        totalLines,
        shownLines: maxLines,
        truncated: true,
    };
}

function bindBuildLogAutoExpand(logEl) {
    if (!logEl || logEl.dataset.autoExpandBound === '1') return;
    logEl.dataset.autoExpandBound = '1';
    logEl.addEventListener('scroll', () => {
        if (buildLogAutoExpanding || !buildLogWindowTruncated || buildLogShowAll) return;
        if (logEl.scrollTop > 48) return;
        buildLogAutoExpanding = true;
        const prevHeight = logEl.scrollHeight;
        const prevTop = logEl.scrollTop;
        buildLogDisplayLines += BUILD_LOG_EXPAND_STEP;
        renderedBuildLogWindowKey = '';
        renderBuildLogNow({preserveAnchor: {prevHeight, prevTop}});
        requestAnimationFrame(() => { buildLogAutoExpanding = false; });
    }, {passive: true});
}

function jumpBuildLogEdge(edge) {
    const logEl = qs('build-log');
    if (!logEl) return;
    if (edge === 'top') {
        const follow = qs('build-log-auto-follow');
        if (follow) follow.checked = false;
        if (buildLogWindowTruncated && !buildLogShowAll) {
            buildLogShowAll = true;
            renderedBuildLogWindowKey = '';
            renderBuildLogNow({scrollEdge: 'top'});
            return;
        }
        logEl.scrollTop = 0;
        return;
    }
    if (edge === 'bottom') {
        logEl.scrollTop = logEl.scrollHeight;
    }
}

function cancelScheduledBuildLogRender() {
    if (buildLogFilterTimer) {
        buildLogFilterTimer();
        buildLogFilterTimer = null;
    }
}

function resetBuildLogBuffer(jobId = "", generation = null, sourceMode = "") {
    cancelScheduledBuildLogRender();
    buildLogRaw = "";
    displayedBuildLogJobId = "";
    buildLogBufferJobId = jobId;
    buildLogAttemptGeneration = generation;
    buildLogSourceMode = sourceMode;
    buildLogByteOffset = 0;
    buildLogDecoder = new TextDecoder("utf-8");
    buildLogSourceComplete = false;
    buildLogJobTerminal = false;
    buildLogBufferRunId = "";
    renderedBuildLogJobId = "";
    renderedBuildLogGeneration = null;
    renderedBuildLogLength = -1;
    renderedBuildLogQuery = null;
    renderedBuildLogHasPlaceholder = false;
    renderedBuildLogWindowKey = "";
    buildLogDisplayLines = BUILD_LOG_DEFAULT_RENDER_LINES;
    buildLogShowAll = false;
    buildLogWindowTruncated = false;
    buildLogAutoExpanding = false;
    const log = qs("build-log");
    if (log) delete log.dataset.loaded;
}

function clearBuildLogDisplay(message) {
    selectedBuildArchiveState = "";
    resetBuildLogBuffer();
    const log = qs("build-log");
    log.textContent = message;
}

async function loadBuildJobs({signal} = {}) {
    return withAtsRead('build-jobs', signal, readBuildJobs);
}

async function readBuildJobs(signal) {
    const data = await api('/api/build/jobs?limit=20', {signal});
    if (signal.aborted) return;
    buildJobs = data.items || [];
    const listEl = qs('build-jobs');
    if (!listEl) return;
    const markup = buildJobs.length
        ? buildJobs.map(job => {
            const terminal = TERMINAL_STATUSES.has(job.status);
            return `<div class="build-job ${job.id === selectedBuildJobId ? 'active' : ''}" data-click="loadBuildLog" data-a0="${esc(job.id)}">
                <div class="build-job-head"><span class="badge ui-status ${automationStatusTone(job.status)} ${esc(job.status)}" title="${esc(job.status)}">${esc(statusLabel(job.status))}</span><strong>${esc(job.template_id)}</strong>
                ${terminal ? `<button type="button" class="build-job-delete" title="删除历史任务" data-click="deleteBuildJob" data-a0="${esc(job.id)}" data-stop data-busy-size="short">删除</button>` : ''}</div>
                <div class="muted">${esc(job.id)} / ${esc(job.remote_workspace || '')}</div>
                <div class="build-job-source">${job.automation_run_id ? `ATS ${esc(job.automation_run_id)}` : '独立调试构建'}</div>
                <div>${esc((job.artifacts || [])[0]?.path || job.error || '')}</div></div>`;
        }).join('')
        : '<div class="muted">暂无构建任务。</div>';
    if (listEl.dataset.markup !== markup) {
        const scrollTop = listEl.scrollTop;
        listEl.innerHTML = markup;
        listEl.dataset.markup = markup;
        listEl.scrollTop = scrollTop;
    }
}

async function deleteBuildJob(jobId) {
    const confirmed = await GmsDialogs.confirm('删除构建任务', {
        confirmLabel: '删除任务',
        sections: [{fields: [{label: '构建任务', value: jobId, fullWidth: true}]}],
        message: '仅删除平台历史记录，不删除远端源码和构建产物。',
        risks: ['该构建任务的历史记录将被删除。'],
    });
    if (!confirmed) return;
    try {
        await api(`/api/build/jobs/${encodeURIComponent(jobId)}`, {method: 'DELETE'});
        if (selectedBuildJobId === jobId) {
            atsReads.cancel('build-log');
            selectedBuildJobId = '';
            clearBuildLogDisplay('选择构建任务查看日志。');
        }
        toast(`已删除历史构建任务 ${jobId}`);
        await loadBuildJobs();
    } catch (err) { toast(err.message); }
}

async function compileAndJump() {
    if (gerritPatchActive()) {
        toast('已开启 Gerrit 补丁：独立编译不检出补丁，请用「预检并启动」创建任务');
        return;
    }
    try {
        const build = collectBuildPlan({forceBuild: true});
        if (!build) throw new Error('请填写编译服务器、模板、源码目录和 lunch target');
        const serverPassword = await getBuildPassword(build.server_id);
        const job = await api('/api/build/jobs', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                server_id: build.server_id,
                template_id: build.template_id,
                server_password: serverPassword,
                parameters: build.parameters,
                source_type: 'manual-ui',
            }),
        });
        toast(`已创建独立构建任务 ${job.id}；该任务不会自动进入烧写和测试`);
        switchWorkflowPane('build');
        await loadBuildJobs();
        await loadBuildLog(job.id);
    } catch (err) { toast(err.message); }
}

async function loadBuildLog(jobId, {silent = false, signal} = {}) {
    return withAtsRead('build-log', signal, currentSignal =>
        readBuildLog(jobId, silent, currentSignal));
}

function buildLogGeneration(job) {
    const value = job?.attempt_generation;
    return value !== null && value !== undefined && value !== ""
        && Number.isSafeInteger(Number(value)) ? Number(value) : null;
}

function buildLogSource(job) {
    const state = String(job?.log_archive?.state || "");
    return ["archived", "cleaned", "local"].includes(state) ? "controller" : "remote";
}

function decodeBuildLogPage(content) {
    const binary = atob(String(content || ""));
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) {
        bytes[index] = binary.charCodeAt(index);
    }
    return bytes;
}

async function appendBuildLogPages(jobId, signal) {
    while (!buildLogSourceComplete) {
        if (signal.aborted || selectedBuildJobId !== jobId) return;
        const params = new URLSearchParams({
            byte_offset: String(buildLogByteOffset),
            byte_limit: String(BUILD_LOG_PAGE_BYTES),
        });
        if (buildLogAttemptGeneration !== null) {
            params.set("expected_generation", String(buildLogAttemptGeneration));
        }
        const pageUrl = "/api/build/jobs/" + encodeURIComponent(jobId) + "/log?" + params.toString();
        const page = await api(pageUrl, {signal});
        if (signal.aborted || selectedBuildJobId !== jobId) return;
        const coverage = page?.coverage;
        if (!coverage) throw new Error("构建日志分页缺少覆盖范围，无法安全拼接");
        const start = Number(coverage.start);
        const end = Number(coverage.end);
        const total = Number(coverage.total);
        if (![start, end, total].every(Number.isSafeInteger)
            || start !== buildLogByteOffset || end < start || end > total) {
            throw new Error("构建日志分页游标无效，请刷新重试");
        }
        const bytes = decodeBuildLogPage(page.content);
        if (bytes.byteLength !== end - start) {
            throw new Error("构建日志分页长度不一致，请刷新重试");
        }
        if (buildLogAttemptGeneration === null && buildLogGeneration(page) !== null) {
            buildLogAttemptGeneration = buildLogGeneration(page);
        }
        if (bytes.byteLength) {
            buildLogRaw += normalizeBuildLogText(buildLogDecoder.decode(bytes, {stream: true}));
        }
        buildLogByteOffset = end;
        // source_complete means the writer has closed the source, not that
        // this byte window contains the whole file. Keep paging until EOF.
        if (end === total) {
            if (coverage.source_complete === true) {
                buildLogRaw += normalizeBuildLogText(buildLogDecoder.decode());
                buildLogSourceComplete = true;
            }
            // A running log is complete only up to its current EOF. Resume at
            // this exact byte offset on the next refresh.
            break;
        }
        const next = Number(coverage.next_offset);
        if (!Number.isSafeInteger(next) || next !== end || next <= start) {
            throw new Error("构建日志分页没有连续前进，请刷新重试");
        }
        buildLogByteOffset = next;
    }
}

async function readBuildLog(jobId, silent, signal) {
    try {
        if (activeWorkflowPane === 'events' && selectedRunTrace?.build_job_id !== jobId) return;
        const runId = activeWorkflowPane === 'events' ? selectedRunId : '';
        if (silent
            && selectedBuildJobId === jobId
            && displayedBuildLogJobId === jobId
            && buildLogBufferJobId === jobId
            && buildLogSourceComplete
            && buildLogJobTerminal
            && ['archived', 'cleaned', 'local'].includes(selectedBuildArchiveState)
            && (!runId || (selectedRunTrace?.build_job_id === jobId && (!buildLogBufferRunId || buildLogBufferRunId === runId)))
            && qs('build-log')?.dataset.loaded === '1') {
            return;
        }
        if (selectedBuildJobId !== jobId) {
            clearBuildLogDisplay('正在读取构建日志…');
        }
        selectedBuildJobId = jobId;
        const jobUrl = "/api/build/jobs/" + encodeURIComponent(jobId);
        let job = await api(jobUrl, {signal});
        if (selectedBuildJobId !== jobId || signal.aborted) return;
        const runMatches = candidate => !runId || (
            candidate.id === jobId && selectedRunId === runId
            && selectedRunTrace?.build_job_id === jobId
            && (!candidate.automation_run_id || candidate.automation_run_id === runId)
        );
        if (!runMatches(job)) {
            clearBuildLogDisplay('构建任务关联不匹配，无法读取日志。');
            return;
        }
        let archiveState = job.log_archive?.state || '';
        selectedBuildArchiveState = archiveState;
        // A verified Controller archive never needs remote SSH credentials to read.
        if (!silent && job.can_execute && job.server_id
            && !['archived', 'cleaned', 'local'].includes(archiveState)
            && (['queued', 'running'].includes(job.status) || archiveState === 'pending')) {
            const password = await getBuildPassword(job.server_id);
            if (selectedBuildJobId !== jobId || signal.aborted) return;
            if (password) {
                await api("/api/build/jobs/" + encodeURIComponent(jobId) + "/password", {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({server_password: password}),
                    signal,
                });
            }
        }
        if (selectedBuildJobId !== jobId || signal.aborted) return;
        let generation = buildLogGeneration(job);
        let sourceMode = buildLogSource(job);
        if (buildLogBufferJobId !== jobId
            || buildLogAttemptGeneration !== generation
            || buildLogSourceMode !== sourceMode) {
            resetBuildLogBuffer(jobId, generation, sourceMode);
        }
        buildLogJobTerminal = TERMINAL_STATUSES.has(job.status);
        buildLogBufferRunId = job.automation_run_id || runId || '';
        try {
            await appendBuildLogPages(jobId, signal);
        } catch (error) {
            if (error.status !== 409 || signal.aborted || selectedBuildJobId !== jobId) throw error;
            // A generation switch, log replacement, or archive handoff invalidates
            // the old cursor. Re-read job metadata and restart once from byte 0.
            job = await api(jobUrl, {signal});
            if (selectedBuildJobId !== jobId || signal.aborted) return;
            if (!runMatches(job)) {
                clearBuildLogDisplay('构建任务关联不匹配，无法读取日志。');
                return;
            }
            archiveState = job.log_archive?.state || '';
            selectedBuildArchiveState = archiveState;
            generation = buildLogGeneration(job);
            sourceMode = buildLogSource(job);
            resetBuildLogBuffer(jobId, generation, sourceMode);
            buildLogJobTerminal = TERMINAL_STATUSES.has(job.status);
            buildLogBufferRunId = job.automation_run_id || runId || '';
            await appendBuildLogPages(jobId, signal);
        }
        if (selectedBuildJobId !== jobId || signal.aborted) return;
        displayedBuildLogJobId = jobId;
        renderBuildLogNow();
        if (!silent && !runId) toast('构建任务 ' + job.id + '：' + statusLabel(job.status));
        if (!silent && !runId) await loadBuildJobs();
    } catch (err) {
        if (signal.aborted || selectedBuildJobId !== jobId) return;
        if ([401,403,404].includes(err.status)) {
            clearBuildLogDisplay('构建日志不存在或无权访问。');
        } else if (displayedBuildLogJobId !== jobId) {
            qs('build-log').textContent = '构建日志读取失败，请刷新重试。';
        }
        if (!silent) toast(err.message);
    }
}

function currentBuildLogIsBound() {
    return Boolean(selectedBuildJobId && displayedBuildLogJobId === selectedBuildJobId &&
        (activeWorkflowPane !== 'events' || selectedRunTrace?.build_job_id === selectedBuildJobId));
}

function buildLogSearchQuery() {
    return String(qs('build-log-search')?.value || '').trim().toLowerCase();
}

function filteredBuildLog(precomputedQuery = null) {
    if (!currentBuildLogIsBound()) return '';
    const query = precomputedQuery ?? buildLogSearchQuery();
    if (!query) return buildLogRaw;
    const raw = buildLogRaw;
    const len = raw.length;
    const matched = [];
    let pos = 0;
    while (pos < len) {
        const nl = raw.indexOf('\n', pos);
        const end = nl === -1 ? len : nl;
        const line = raw.slice(pos, end);
        if (line.toLowerCase().includes(query)) matched.push(line);
        if (nl === -1) break;
        pos = nl + 1;
    }
    return matched.join('\n');
}

function renderBuildLogNow({preserveAnchor = null, scrollEdge = ''} = {}) {
    const logEl = qs('build-log');
    if (!logEl || !selectedBuildJobId || displayedBuildLogJobId !== selectedBuildJobId) return;
    bindBuildLogAutoExpand(logEl);
    const query = buildLogSearchQuery();
    const rawLength = buildLogRaw.length;
    const windowKey = `${buildLogShowAll ? 'all' : buildLogDisplayLines}`;
    if (logEl.dataset.loaded === '1'
        && renderedBuildLogJobId === selectedBuildJobId
        && renderedBuildLogGeneration === buildLogAttemptGeneration
        && renderedBuildLogQuery === query
        && renderedBuildLogLength === rawLength
        && renderedBuildLogWindowKey === windowKey) {
        if (scrollEdge === 'top') logEl.scrollTop = 0;
        else if (scrollEdge === 'bottom') logEl.scrollTop = logEl.scrollHeight;
        return;
    }
    const autoFollow = qs('build-log-auto-follow')?.checked !== false;
    const wasNearBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 48;
    const previousTop = logEl.scrollTop;
    const fullText = filteredBuildLog(query);
    const limit = buildLogShowAll ? 0 : buildLogDisplayLines;
    const windowed = sliceTailLines(fullText, limit);
    buildLogWindowTruncated = windowed.truncated;
    const displayText = windowed.text;
    renderedBuildLogHasPlaceholder = !displayText;
    logEl.textContent = displayText || (buildLogRaw ? '没有匹配的日志。' : '暂无日志。');

    renderedBuildLogJobId = selectedBuildJobId;
    renderedBuildLogGeneration = buildLogAttemptGeneration;
    renderedBuildLogLength = rawLength;
    renderedBuildLogQuery = query;
    renderedBuildLogWindowKey = windowKey;
    if (preserveAnchor) {
        logEl.scrollTop = Math.max(0, logEl.scrollHeight - preserveAnchor.prevHeight + preserveAnchor.prevTop);
    } else if (scrollEdge === 'top') {
        logEl.scrollTop = 0;
    } else if (scrollEdge === 'bottom' || (autoFollow && (wasNearBottom || !logEl.dataset.loaded))) {
        requestAnimationFrame(() => { logEl.scrollTop = logEl.scrollHeight; });
    } else {
        logEl.scrollTop = previousTop;
    }
    logEl.dataset.loaded = '1';
}

function renderBuildLog() {
    if (this?.id === 'build-log-search') {
        cancelScheduledBuildLogRender();
        buildLogFilterTimer = window.GmsResources.timeout(() => {
            buildLogFilterTimer = null;
            renderBuildLogNow();
        }, BUILD_LOG_FILTER_DEBOUNCE_MS);
        return;
    }
    cancelScheduledBuildLogRender();
    renderBuildLogNow();
}

function copyBuildLog() {
    copyText(filteredBuildLog(), '构建日志已复制').catch(error => toast(error.message));
}

function downloadBuildLog() {
    if (currentBuildLogIsBound() && ['archived', 'cleaned'].includes(selectedBuildArchiveState)) {
        triggerDownload(`/api/build/jobs/${encodeURIComponent(selectedBuildJobId)}/log/download`,
            `${selectedBuildJobId}.log`);
        return;
    }
    const content = filteredBuildLog();
    if (!content) { toast('当前没有可下载的日志'); return; }
    // Before final archival, the displayed text is only a snapshot.
    downloadText(`${selectedBuildJobId || 'build'}-snapshot.log`, content);
}

function refreshSelectedBuildLog() {
    if (!selectedBuildJobId) {
        toast('请先选择一个构建任务');
        return;
    }
    loadBuildLog(selectedBuildJobId).catch(err => toast(err.message));
}
