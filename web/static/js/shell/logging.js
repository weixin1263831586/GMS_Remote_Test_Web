// Shell 模块：系统/测试日志面板。
// 依赖 state.js 的 state/debugLog；函数保持全局作用域，供 shell 内联与 pages 使用。

// ==================== Logging ====================
// 批量合并日志 + 共享虚拟滚动环形缓冲（window.GmsLogViewer），减少 DOM 更新。
const _logQueue = [];
let _logFlushScheduled = false;

const LOG_SESSION_KEYS = {
    system: 'gms_system_log_entries',
    module: 'gms_module_log_entries',
};
const LOG_PERSIST_MAX_ENTRIES = 500;
const LOG_PERSIST_MAX_CHARS = 196608;
const _persistedLogs = { system: [], module: [] };
const _logPersistTimers = { system: null, module: null };
const _restoredJobKeyCounts = { system: new Map(), module: new Map() };

function _logPersistLimit() {
    return Math.max(1, Math.min(getLogMaxEntries(), LOG_PERSIST_MAX_ENTRIES));
}

function _jobReplayKey(item) {
    const jobId = item?.meta?.jobId;
    if (!jobId) return '';
    return `${jobId}\u0000${item.meta?.workerId || ''}\u0000${item.text || ''}`;
}

function _trimPersistedLogs(src) {
    const list = _persistedLogs[src];
    if (!list) return;
    const maxEntries = _logPersistLimit();
    if (list.length > maxEntries) {
        list.splice(0, list.length - maxEntries);
    }
}

function _persistLogsNow(src) {
    const key = LOG_SESSION_KEYS[src];
    const list = _persistedLogs[src];
    if (!key || !list) return;
    if (_logPersistTimers[src] !== null) {
        const release = _logPersistTimers[src];
        _logPersistTimers[src] = null;
        if (typeof release === 'function') release();
        else clearTimeout(release);
    }
    _trimPersistedLogs(src);
    if (!list.length) {
        window.gmsRemovePrivateStorage?.(key, true);
        return;
    }
    if (typeof window.gmsWritePrivateStorage !== 'function') return;
    let payload = JSON.stringify(list);
    while (payload.length > LOG_PERSIST_MAX_CHARS && list.length > 1) {
        const dropCount = Math.max(1, Math.ceil(list.length * 0.2));
        list.splice(0, dropCount);
        payload = JSON.stringify(list);
    }
    if (payload.length <= LOG_PERSIST_MAX_CHARS) {
        window.gmsWritePrivateStorage(key, payload, true);
    }
}

function _schedulePersistLogs(src) {
    if (_logPersistTimers[src] !== null) return;
    if (typeof window.GmsResources?.timeout === 'function') {
        _logPersistTimers[src] = window.GmsResources.timeout(() => _persistLogsNow(src), 150);
    } else {
        _persistLogsNow(src);
    }
}

function _consumeRestoredJobDuplicate(src, item) {
    const key = _jobReplayKey(item);
    if (!key) return false;
    const counts = _restoredJobKeyCounts[src];
    const remaining = counts?.get(key) || 0;
    if (remaining <= 0) return false;
    if (remaining === 1) counts.delete(key);
    else counts.set(key, remaining - 1);
    return true;
}

function _restorePersistedLogsForSource(src) {
    const key = LOG_SESSION_KEYS[src];
    const list = _persistedLogs[src];
    if (!key || !list) return;
    const raw = window.gmsReadPrivateStorage?.(key, true);
    if (!raw) return;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_) {
        window.gmsRemovePrivateStorage?.(key, true);
        return;
    }
    if (!Array.isArray(parsed) || !parsed.length) return;
    const restored = [];
    for (const entry of parsed) {
        if (!entry || typeof entry !== 'object' || typeof entry.text !== 'string') continue;
        restored.push({
            text: entry.text,
            kind: typeof entry.kind === 'string' && entry.kind ? entry.kind : 'info',
            meta: {
                workerId: String(entry.meta?.workerId || ''),
                jobId: String(entry.meta?.jobId || ''),
            },
        });
    }
    if (!restored.length) return;
    list.push(...restored);
    _trimPersistedLogs(src);

    const counts = _restoredJobKeyCounts[src];
    counts.clear();
    for (const item of list) {
        const replayKey = _jobReplayKey(item);
        if (replayKey) counts.set(replayKey, (counts.get(replayKey) || 0) + 1);
    }

    const viewer = _shellLogViewers[src];
    if (viewer) {
        viewer.appendEntries(list);
        return;
    }
    const logOutput = getLogContainer(src);
    if (!logOutput) return;
    const fragment = document.createDocumentFragment();
    list.forEach(({text, kind, meta}) => {
        const logEntry = document.createElement('div');
        logEntry.className = `log-entry log-${kind}`;
        logEntry.textContent = text;
        if (meta.workerId) logEntry.dataset.workerId = meta.workerId;
        if (meta.jobId) logEntry.dataset.jobId = meta.jobId;
        if (!_entryMatchesScope(meta)) {
            logEntry.style.display = 'none';
        }
        fragment.appendChild(logEntry);
    });
    logOutput.appendChild(fragment);
}

function _restorePersistedLogs() {
    // Ctrl+Shift+R / Ctrl+F5 强制刷新清除系统日志（以及连接/自动刷新去重标记），
    // 但保留测试日志，避免误清已结束或运行中的测试结果。
    const hardRefresh = Boolean(window.GmsPageRefresh?.consume?.('system-log'));
    if (hardRefresh) {
        window.gmsRemovePrivateStorage?.(LOG_SESSION_KEYS.system, true);
        window.gmsRemovePrivateStorage?.('gms_ws_connected_display_id', true);
        window.gmsRemovePrivateStorage?.('gms_last_device_refresh_sig', true);
    } else {
        _restorePersistedLogsForSource('system');
    }
    _restorePersistedLogsForSource('module');
}

const _SHELL_LOG_LOCAL_TIME_RE = /^(\[\d{2}:\d{2}:\d{2}\]\s*)/;
const _SHELL_LOG_TRADEFED_HEAD_RE = /^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\s+[A-Z]{2,5})?\s+)([VDIWEF]\/[^:\s]+:?)/;
const _SHELL_LOG_BRACKET_TAG_RE = /^(\[[^\]]+\])/;
const _SHELL_LOG_ERROR_HEAD_RE = /^(Error:)/;
const _SHELL_LOG_BANNER_RE = /^={5,}.+={5,}$/;
const _SHELL_LOG_STACK_RE = /^(?:at\s+[\w.$<>]+\.[\w$<>]+\([^)]*\)|File\s+"[^"]+",\s+line\s+\d+.*)$/;
const _SHELL_LOG_STATUS_RE = /\b(FAILED|FAILURE|SKIPPED|IGNORED|ASSUMPTION_FAILURE|PASSED)\b/g;
const _SHELL_LOG_OLC_META_RE = /(\s*\{olc_[^}]+\})\s*$/;

function _appendLogSpan(parent, className, value) {
    const token = document.createElement('span');
    token.className = className;
    token.textContent = value;
    parent.appendChild(token);
}

function _appendLogTextWithStatus(parent, text) {
    if (!text) return;
    _SHELL_LOG_STATUS_RE.lastIndex = 0;
    let lastIndex = 0;
    let match;
    while ((match = _SHELL_LOG_STATUS_RE.exec(text)) !== null) {
        if (match.index > lastIndex) {
            parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
        }
        const word = match[1];
        const statusClass = (word === 'FAILED' || word === 'FAILURE')
            ? 'log-token-status--fail'
            : (word === 'PASSED' ? 'log-token-status--pass' : 'log-token-status--skip');
        _appendLogSpan(parent, statusClass, word);
        lastIndex = match.index + word.length;
    }
    if (lastIndex < text.length) {
        parent.appendChild(document.createTextNode(text.slice(lastIndex)));
    }
}

function _renderShellLogLine(el, text, kind) {
    const raw = String(text ?? '');
    if (!raw) {
        el.textContent = '';
        return;
    }
    let rest = raw;
    let tailMeta = '';
    const metaMatch = _SHELL_LOG_OLC_META_RE.exec(rest);
    if (metaMatch) {
        tailMeta = metaMatch[0];
        rest = rest.slice(0, metaMatch.index);
    }

    const timeMatch = _SHELL_LOG_LOCAL_TIME_RE.exec(rest);
    if (timeMatch) {
        _appendLogSpan(el, 'log-token-time', timeMatch[1]);
        rest = rest.slice(timeMatch[1].length);
    }

    const tfMatch = _SHELL_LOG_TRADEFED_HEAD_RE.exec(rest);
    if (tfMatch) {
        _appendLogSpan(el, 'log-token-time', tfMatch[1]);
        const levelChar = tfMatch[2].charAt(0);
        const levelClass = levelChar === 'E' || levelChar === 'F'
            ? 'log-token-level--error'
            : (levelChar === 'W'
                ? 'log-token-level--warn'
                : (levelChar === 'D' || levelChar === 'V'
                    ? 'log-token-level--debug'
                    : 'log-token-level--info'));
        _appendLogSpan(el, levelClass, tfMatch[2]);
        rest = rest.slice(tfMatch[0].length);
    } else if (kind === 'info' || !kind) {
        const trimmedRest = rest.trim();
        if (_SHELL_LOG_BANNER_RE.test(trimmedRest)) {
            _appendLogSpan(el, 'log-token-tag', rest);
            rest = '';
        } else if (_SHELL_LOG_STACK_RE.test(trimmedRest)) {
            _appendLogSpan(el, 'log-token-stack', rest);
            rest = '';
        } else {
            const errMatch = _SHELL_LOG_ERROR_HEAD_RE.exec(rest);
            const tagMatch = errMatch ? null : _SHELL_LOG_BRACKET_TAG_RE.exec(rest);
            if (errMatch) {
                _appendLogSpan(el, 'log-token-level--error', errMatch[1]);
                rest = rest.slice(errMatch[1].length);
            } else if (tagMatch) {
                _appendLogSpan(el, 'log-token-tag', tagMatch[1]);
                rest = rest.slice(tagMatch[1].length);
            }
        }
    }

    if (rest) {
        _appendLogTextWithStatus(el, rest);
    }
    if (tailMeta) {
        _appendLogSpan(el, 'log-token-meta', tailMeta);
    }
}

function _createShellLogViewer() {
    if (!window.GmsLogViewer) return null;
    return window.GmsLogViewer.create({
        getMaxLines: getLogMaxEntries,
        lineClassPrefix: 'log-entry',
        kindClassPrefix: 'log-',
        renderLine: _renderShellLogLine,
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

function getLogEvictedLines(source = 'system') {
    const key = source === 'module' ? 'module' : 'system';
    const viewer = _shellLogViewers[key];
    return viewer && typeof viewer.getEvictedLines === 'function' ? viewer.getEvictedLines() : 0;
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
    const defaultMax = window.GmsLogViewer?.DEFAULT_MAX_LINES || 8000;
    const saved = parseInt(window.gmsReadPrivateStorage('gms-log-max-entries'), 10);
    return Number.isFinite(saved) && saved > 0 ? saved : defaultMax;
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
        const formatted = [];
        for (const {message, type, timestamp, showTimestamp, workerId, jobId} of bucket) {
            const item = {
                text: showTimestamp ? `[${timestamp}] ${message}` : String(message ?? ''),
                kind: type || 'info',
                meta: {workerId, jobId},
            };
            if (_consumeRestoredJobDuplicate(src, item)) {
                continue;
            }
            formatted.push(item);
            _persistedLogs[src].push(item);
        }
        if (!formatted.length) continue;
        _trimPersistedLogs(src);
        _schedulePersistLogs(src);
        const viewer = _shellLogViewers[src];
        if (viewer) {
            const logOutput = getLogContainer(src);
            const shouldFollow = isLogScrolledNearBottom(logOutput);
            viewer.appendEntries(formatted);
            _renderShellLogSource(src, {followBottom: shouldFollow});
            continue;
        }
        const logOutput = getLogContainer(src);
        if (!logOutput) continue;
        const shouldFollow = isLogScrolledNearBottom(logOutput);

        // Use DocumentFragment for batch DOM insertion
        const fragment = document.createDocumentFragment();
        formatted.forEach(({ text, kind, meta }) => {
            const logEntry = document.createElement('div');
            logEntry.className = `log-entry log-${kind}`;
            _renderShellLogLine(logEntry, text, kind);
            if (meta.workerId) logEntry.dataset.workerId = meta.workerId;
            if (meta.jobId) logEntry.dataset.jobId = meta.jobId;
            if (!_entryMatchesScope(meta)) {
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
function clearWorkerLogs(workerId = '', sources = ['system', 'module']) {
    const scope = String(workerId || (window.workspaceWorkerId ? window.workspaceWorkerId() : ''));
    const targetSources = Array.isArray(sources) && sources.length
        ? sources.filter(src => src === 'system' || src === 'module')
        : ['system', 'module'];
    const sourceSet = new Set(targetSources);

    // requestAnimationFrame 尚未 flush 的旧日志也要同步丢弃，否则清空后
    // 下一帧又会被补回，看起来像“清除日志无效”。
    for (let index = _logQueue.length - 1; index >= 0; index--) {
        const queuedSource = _logQueue[index].source === 'module' ? 'module' : 'system';
        if (!sourceSet.has(queuedSource)) continue;
        const queuedWorker = String(_logQueue[index].workerId || '');
        if (!scope || !queuedWorker || queuedWorker === scope) {
            _logQueue.splice(index, 1);
        }
    }

    for (const src of targetSources) {
        const list = _persistedLogs[src];
        if (!list) continue;
        for (let index = list.length - 1; index >= 0; index--) {
            const itemWorker = String(list[index]?.meta?.workerId || '');
            if (!scope || !itemWorker || itemWorker === scope) {
                list.splice(index, 1);
            }
        }
        _restoredJobKeyCounts[src]?.clear();
        _persistLogsNow(src);
    }

    for (const src of targetSources) {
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

window.GmsResources.listen(window, 'pagehide', () => {
    _stopFileProgressTimer();
    if (_logQueue.length) flushLogQueue();
    _persistLogsNow('system');
    _persistLogsNow('module');
});

// 恢复同标签页会话内缓存的系统日志与测试日志（Ctrl+Shift+R 仅清系统日志）。
_restorePersistedLogs();

// The parser has already restored and rendered this selection.
switchLogTab(state.currentLogTab, {persist: false});

// One file selector presents upload, firmware and recovery progress.
let fileProgressRevision = 0;
let fileProgressStartedAt = null;
let fileProgressTaskKey = '';
let fileProgressLastLabel = '';
let fileProgressLastTone = 'active';
let releaseFileProgressTimer = null;

function _formatFileProgressElapsed(elapsedMs) {
    const totalSeconds = Math.max(0, Math.floor((Number(elapsedMs) || 0) / 1000));
    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const seconds = totalSeconds % 60;
    const pad = value => String(value).padStart(2, '0');
    return hours > 0
        ? `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`
        : `${pad(minutes)}:${pad(seconds)}`;
}

function _formatFileProgressLabel(baseLabel, tone, elapsedMs) {
    if (!baseLabel || elapsedMs === null || elapsedMs === undefined) return baseLabel;
    const formatted = _formatFileProgressElapsed(elapsedMs);
    if (tone === 'success') return `${baseLabel} · 耗时 ${formatted}`;
    if (tone === 'warning' || tone === 'danger') return `${baseLabel} · 已用 ${formatted}`;
    return `${baseLabel} · ${formatted}`;
}

function _stopFileProgressTimer() {
    if (typeof releaseFileProgressTimer === 'function') {
        const release = releaseFileProgressTimer;
        releaseFileProgressTimer = null;
        release();
    }
}

function _startFileProgressTimer() {
    if (releaseFileProgressTimer !== null) return;
    if (typeof window.GmsResources?.interval !== 'function') {
        console.warn('[logging] GmsResources.interval unavailable; file progress timer skipped');
        return;
    }
    releaseFileProgressTimer = window.GmsResources.interval(() => {
        if (fileProgressStartedAt === null || fileProgressLastTone !== 'active' || !fileProgressLastLabel) {
            _stopFileProgressTimer();
            return;
        }
        const info = document.getElementById('progress-info');
        if (!info) {
            _stopFileProgressTimer();
            return;
        }
        const text = _formatFileProgressLabel(
            fileProgressLastLabel,
            'active',
            Date.now() - fileProgressStartedAt,
        );
        info.title = info.textContent = text;
    }, 1000);
}

function setFileProgress(percentage, label, tone = 'active', options = {}) {
    const bar = document.getElementById('upload-progress');
    const fill = document.getElementById('upload-progress-fill');
    const info = document.getElementById('progress-info');
    if (!bar || !fill || !info) return null;
    const value = Math.max(0, Math.min(100, Number(percentage) || 0));
    const baseLabel = String(label || '');
    const taskKey = typeof options?.taskKey === 'string' ? options.taskKey : '';
    let elapsedMs = null;

    if (!baseLabel) {
        _stopFileProgressTimer();
        fileProgressStartedAt = null;
        fileProgressTaskKey = '';
        fileProgressLastLabel = '';
        fileProgressLastTone = 'active';
    } else if (tone === 'active') {
        const taskSwitched = Boolean(taskKey && fileProgressTaskKey && taskKey !== fileProgressTaskKey);
        if (fileProgressStartedAt === null || fileProgressLastTone !== 'active' || taskSwitched) {
            fileProgressStartedAt = Date.now();
        }
        if (taskKey) {
            fileProgressTaskKey = taskKey;
        }
        fileProgressLastLabel = baseLabel;
        fileProgressLastTone = 'active';
        elapsedMs = Date.now() - fileProgressStartedAt;
        _startFileProgressTimer();
    } else {
        _stopFileProgressTimer();
        if (fileProgressStartedAt !== null) {
            elapsedMs = Date.now() - fileProgressStartedAt;
        }
        fileProgressStartedAt = null;
        fileProgressTaskKey = '';
        fileProgressLastLabel = baseLabel;
        fileProgressLastTone = tone;
    }

    const displayLabel = _formatFileProgressLabel(baseLabel, tone, elapsedMs);
    fill.style.width = value + '%';
    fill.dataset.tone = tone;
    info.title = info.textContent = displayLabel;
    bar.setAttribute('aria-valuenow', String(value));
    document.getElementById('drop-zone')?.setAttribute('aria-disabled', String(Boolean(baseLabel) && tone === 'active'));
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
    setFileProgress(
        percentage,
        `${title} ${percentage.toFixed(1)}%`,
        percentage >= 100 ? 'success' : 'active',
        { taskKey: title },
    );
    if (message) addLogEntry(message, 'info');
    if (percentage >= 100) {
        // 保留完成态显示，直到下次任务/选文件/刷新页面；仅重置逻辑进度以允许下次任务从 0% 开始。
        state.currentBurningProgress = 0;
    }
}

// 上传文件进度
