// Shell 模块：系统/测试日志面板。
// 依赖 state.js 的 state/debugLog；函数保持全局作用域，供 shell 内联与 pages 使用。

// ==================== Logging ====================
// 批量合并日志 + 共享虚拟滚动环形缓冲（window.GmsLogViewer），减少 DOM 更新。
const _logQueue = [];
let _logFlushScheduled = false;

function _createShellLogViewer() {
    if (!window.GmsLogViewer) return null;
    return window.GmsLogViewer.create({
        getMaxLines: getLogMaxEntries,
        lineClassPrefix: 'log-entry',
        kindClassPrefix: 'log-',
    });
}

const _shellLogViewers = {
    system: _createShellLogViewer(),
    module: _createShellLogViewer(),
};

const _workerScopePredicateCache = new Map();

function _workerScopePredicate(workerId) {
    const target = String(workerId ?? (window.workspaceWorkerId ? window.workspaceWorkerId() : ''));
    let predicate = _workerScopePredicateCache.get(target);
    if (!predicate) {
        predicate = (item) => {
            const meta = item && typeof item === 'object' ? item.meta : null;
            if (!meta || (!meta.workerId && !meta.jobId)) return true;
            return !meta.workerId || !target || meta.workerId === target;
        };
        if (_workerScopePredicateCache.size > 64) _workerScopePredicateCache.clear();
        _workerScopePredicateCache.set(target, predicate);
    }
    return predicate;
}

function _renderShellLogSource(src, {force = false, followBottom = false} = {}) {
    const viewer = _shellLogViewers[src];
    const logOutput = getLogContainer(src);
    if (!viewer || !logOutput) return;
    const scopeFilter = _workerScopePredicate();
    viewer.bindScroll(logOutput, null, () => _workerScopePredicate());
    const shouldFollow = followBottom || isLogScrolledNearBottom(logOutput);
    const {count} = viewer.render(logOutput, {
        filter: scopeFilter,
        force,
        emptyText: null,
    });
    logOutput.dataset.loaded = '1';
    if (count && shouldFollow) {
        viewer.scrollToEdge(logOutput, 'bottom', '', scopeFilter);
    }
}

function getLogText(source = 'system') {
    const key = source === 'module' ? 'module' : 'system';
    const viewer = _shellLogViewers[key];
    if (viewer) return viewer.getText('', _workerScopePredicate());
    const out = getLogContainer(key);
    return out ? out.innerText : '';
}

// 返回系统或模块日志容器。
function getLogContainer(source = 'system') {
    return document.getElementById(`${source === 'module' ? 'module' : 'system'}-log-output`);
}

const MODULE_LOG_PATTERNS = [
    /\b(?:CTS|VTS|GTS|STS|Tradefed|TradeFed|Compatibility Console|Invocation)\b/,
    /\b(?:ModuleListener|PrettyTestEventLogger|TestRunner|TestInvocation|ITestInvocationListener)\b/,
    /\b(?:testRunStarted|testRunEnded|testStarted|testEnded|testFailed|testIgnored|IGNORED|ASSUMPTION_FAILURE)\b/,
    /\b(?:PASSED|FAILED)\b/,
    /\[[0-9]+\/[0-9]+\]\s+\S+\s+\S+#\S+/
];

function inferLogSource(message, explicitSource) {
    if (explicitSource === 'module' || explicitSource === 'system') {
        return explicitSource;
    }

    const text = String(message || '');
    return MODULE_LOG_PATTERNS.some(pattern => pattern.test(text)) ? 'module' : 'system';
}

function normalizeLogEntry(log) {
    const isObject = log && typeof log === 'object';
    const message = isObject
        ? (log.msg || log.message || log.log || '')
        : String(log || '');
    const cleanedMessage = String(message).replace(/^\[\d{2}:\d{2}:\d{2}\]\s*/, '');

    return {
        message: cleanedMessage,
        type: isObject ? (log.type || log.log_type || 'info') : 'info',
        source: inferLogSource(cleanedMessage, isObject ? log.source : undefined),
        // 日志条目携带 worker/job scope，切主机按过滤条件
        // 显示，而不是共享一锅日志造成串台。
        worker_id: isObject ? String(log.worker_id || '') : '',
        job_id: isObject ? String(log.job_id || '') : '',
        timestamp: isObject ? log.created_at : undefined
    };
}

function addNormalizedLogEntry(log) {
    const entry = normalizeLogEntry(log);
    addLogEntry(entry.message, entry.type, true, entry.source, entry.worker_id, entry.job_id, entry.timestamp);
}

function getLogMaxEntries() {
    return parseInt(window.gmsReadPrivateStorage('gms-log-max-entries')) || 1000;
}

// 集群测试日志游标统一重置：全局游标与 per-job 游标（按 job 记忆，
// 避免 A→B→A 重复追加）必须同步清理，否则残留游标会吞掉后续日志。
function resetClusterEventCursor() {
    state.clusterEventSequence = -1;
    if (state.clusterEventSequenceByJob) delete state.clusterEventSequenceByJob[state.clusterJobId];
}

function addLogEntry(message, type = 'info', showTimestamp = true, source = 'system', workerId = '', jobId = '', observedAt) {
    // Queue the log entry
    _logQueue.push({
        message,
        type,
        showTimestamp,
        source: source === 'module' ? 'module' : 'system',
        workerId: String(workerId || ''),
        jobId: String(jobId || ''),
        timestamp: formatLocalTimestamp(observedAt || new Date(), {precision: 'time'})
    });

    // Keep burst queue bounded to DOM capacity so multi-page job drains are not truncated before rAF flush.
    const maxQueued = Math.max(500, getLogMaxEntries());
    if (_logQueue.length > maxQueued) _logQueue.splice(0, _logQueue.length - maxQueued);

    // Schedule a flush if not already scheduled
    if (!_logFlushScheduled) {
        _logFlushScheduled = true;
        requestAnimationFrame(flushLogQueue);
    }
}

// 针对特定 Worker 的操作日志统一入口：强制携带 worker scope，
// 避免调用方只把 Worker 写进文字而漏传 metadata 导致跨主机串台。
function addWorkerLog(workerId, message, type = 'info', source = 'system', jobId = '') {
    addLogEntry(message, type, true, source, workerId, jobId);
}

// 日志 scope 过滤。scope 信息随条目保存（data-* 属性），
// 切换测试主机时只需换过滤条件，不删除历史。
// - 无 scope 条目（本地 Controller 操作）：任何 Worker 下都显示；
// - worker scope 条目：只在对应 Worker（或未标记时）显示；
// - job scope 条目（module 日志）：跟随 job 所属 Worker 显示。
function _entryMatchesScope(entry) {
    const currentWorker = window.workspaceWorkerId ? window.workspaceWorkerId() : '';
    if (!entry.workerId && !entry.jobId) return true;
    return !entry.workerId || !currentWorker || entry.workerId === currentWorker;
}

function applyLogScopeFilter() {
    for (const src of ['system', 'module']) {
        if (_shellLogViewers[src]) {
            _renderShellLogSource(src, {force: true});
            continue;
        }
        const currentWorker = window.workspaceWorkerId ? window.workspaceWorkerId() : '';
        const logOutput = getLogContainer(src);
        if (!logOutput) continue;
        let shouldFollow = isLogScrolledNearBottom(logOutput);
        for (const node of logOutput.children) {
            if (node.nodeType !== Node.ELEMENT_NODE) continue;
            const matches = !node.dataset.workerId
                || !currentWorker
                || node.dataset.workerId === currentWorker;
            node.style.display = matches ? '' : 'none';
        }
        if (shouldFollow) logOutput.scrollTop = logOutput.scrollHeight;
    }
}

function flushLogQueue() {
    _logFlushScheduled = false;

    // Take all queued entries
    const entries = _logQueue.splice(0, _logQueue.length);
    if (entries.length === 0) return;

    // Route each entry to its log container by source
    const maxLogs = getLogMaxEntries();
    const buckets = { system: [], module: [] };
    entries.forEach(entry => (buckets[entry.source] || buckets.system).push(entry));

    for (const src of ['system', 'module']) {
        const bucket = buckets[src];
        if (!bucket.length) continue;
        const viewer = _shellLogViewers[src];
        if (viewer) {
            const logOutput = getLogContainer(src);
            const shouldFollow = isLogScrolledNearBottom(logOutput);
            viewer.appendEntries(bucket.map(({message, type, timestamp, showTimestamp, workerId, jobId}) => ({
                text: showTimestamp ? `[${timestamp}] ${message}` : String(message ?? ''),
                kind: type || 'info',
                meta: {workerId, jobId},
            })));
            _renderShellLogSource(src, {followBottom: shouldFollow});
            continue;
        }
        const logOutput = getLogContainer(src);
        if (!logOutput) continue;
        const shouldFollow = isLogScrolledNearBottom(logOutput);

        // Use DocumentFragment for batch DOM insertion
        const fragment = document.createDocumentFragment();
        bucket.forEach(({ message, type, timestamp, showTimestamp, workerId, jobId }) => {
            const logEntry = document.createElement('div');
            logEntry.className = `log-entry log-${type}`;
            logEntry.textContent = showTimestamp ? `[${timestamp}] ${message}` : message;
            if (workerId) logEntry.dataset.workerId = workerId;
            if (jobId) logEntry.dataset.jobId = jobId;
            if (!_entryMatchesScope({ workerId, jobId })) {
                logEntry.style.display = 'none';
            }
            fragment.appendChild(logEntry);
        });

        logOutput.appendChild(fragment);

        // Batch trim old log entries (keep max getLogMaxEntries() — default 1000 — per container)
        if (logOutput.children.length > maxLogs) {
            const removeCount = logOutput.children.length - maxLogs;
            const range = document.createRange();
            range.setStartBefore(logOutput.firstChild);
            range.setEndBefore(logOutput.children[removeCount]);
            range.deleteContents();
        }

        if (shouldFollow) {
            logOutput.scrollTop = logOutput.scrollHeight;
        }
    }
}

// 清空当前 Worker 可见的日志条目。
// 日志面板是跨主机共用的（隐藏而非删除）：其他 Worker 的隐藏历史保留；
// 没有 worker scope 的 Controller/本机操作日志在所有主机下都可见，因此
// 也必须清掉，否则按钮会提示成功但烧写/上传日志仍原样留在页面。
function clearWorkerLogs(workerId = '') {
    const scope = String(workerId || (window.workspaceWorkerId ? window.workspaceWorkerId() : ''));

    // requestAnimationFrame 尚未 flush 的旧日志也要同步丢弃，否则清空后
    // 下一帧又会被补回，看起来像“清除日志无效”。
    for (let index = _logQueue.length - 1; index >= 0; index--) {
        const queuedWorker = String(_logQueue[index].workerId || '');
        if (!scope || !queuedWorker || queuedWorker === scope) {
            _logQueue.splice(index, 1);
        }
    }

    for (const src of ['system', 'module']) {
        const viewer = _shellLogViewers[src];
        if (viewer) {
            viewer.clearWhere((item) => {
                const nodeWorker = String(item?.meta?.workerId || '');
                return !scope || !nodeWorker || nodeWorker === scope;
            });
            _renderShellLogSource(src, {force: true});
            continue;
        }
        const logOutput = getLogContainer(src);
        if (!logOutput) continue;
        for (const node of Array.from(logOutput.children)) {
            if (node.nodeType !== Node.ELEMENT_NODE) continue;
            const nodeWorker = String(node.dataset.workerId || '');
            if (!scope || !nodeWorker || nodeWorker === scope) {
                node.remove();
            }
        }
    }
}

function isLogScrolledNearBottom(logOutput) {
    if (!logOutput) return true;
    const distance = logOutput.scrollHeight - logOutput.clientHeight - logOutput.scrollTop;
    return distance <= 24;
}

// 切换系统操作和模块测试日志。
function switchLogTab(tabName, {persist = true} = {}) {
    const target = tabName === 'module' ? 'module' : 'system';
    state.currentLogTab = target;
    if (persist) window.GmsPageRefresh.tabs.write('gms_test_log_tab', target);

    window.GmsPageRefresh.tabs.selectMarkup(document.getElementById('test-log-workspace'), target);

    const out = getLogContainer(target);
    if (_shellLogViewers[target] && out) {
        _renderShellLogSource(target, {force: true, followBottom: true});
    } else if (out) {
        out.scrollTop = out.scrollHeight;
    }
}

// 用户主动发起设备、烧写、VNC、VPN 或上传操作时显示系统日志。
// 只绑定操作按钮点击，避免后台系统消息在测试运行时抢走“测试日志”页签。
// 注意不要检查 button.disabled：浏览器本就不为 disabled <button> 派发
// click 事件；而 act-bridge 的 data-click 处理器（先注册）会在自己的
// 监听器里同步 disable 按钮（防重复点击），同一事件的这个监听器随后
// 运行——若在这里看 disabled 就会把「刚点下的按钮」误杀，页签永远
// 不切换（锁定/解锁/锁定状态/设备信息等处理器全部同步 disable）。
window.GmsResources.listen(document, 'click', (event) => {
    const button = event.target?.closest?.(
        '#page-test [data-operation-log-tab="system"] button'
    );
    if (!button) return;
    switchLogTab('system');
});

// The parser has already restored and rendered this selection.
switchLogTab(state.currentLogTab, {persist: false});

// One file selector presents upload, firmware and recovery progress.
let fileProgressRevision = 0;
function setFileProgress(percentage, label, tone = 'active') {
    const bar = document.getElementById('upload-progress');
    const fill = document.getElementById('upload-progress-fill');
    const info = document.getElementById('progress-info');
    if (!bar || !fill || !info) return null;
    const value = Math.max(0, Math.min(100, Number(percentage) || 0));
    fill.style.width = value + '%';
    fill.dataset.tone = tone;
    info.title = info.textContent = label;
    bar.setAttribute('aria-valuenow', String(value));
    document.getElementById('drop-zone')?.setAttribute('aria-disabled', String(Boolean(label) && tone === 'active'));
    return ++fileProgressRevision;
}
function clearFileProgress(revision = fileProgressRevision) {
    if (revision === null || revision !== fileProgressRevision) return false;
    return setFileProgress(0, '') !== null;
}
function isFileProgressBusy() {
    return document.getElementById('drop-zone')?.getAttribute('aria-disabled') === 'true';
}
function updateProgressBar(percentage, message = '', title = '进度') {
    debugLog('[Progress] updateProgressBar called:', percentage, message, title);
    const revision = setFileProgress(percentage, `${title} ${percentage.toFixed(1)}%`, percentage >= 100 ? 'success' : 'active');
    if (message) addLogEntry(message, 'info');
    if (percentage >= 100) {
        window.GmsResources.timeout(() => {
            if (clearFileProgress(revision)) state.currentBurningProgress = 0;
        }, 3000);
    }
}

// 上传文件进度
