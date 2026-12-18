// Run-scoped Controller/Worker system log: paginated, filtered server-side.
// Loaded by page.html after events.js; uses shared api()/qs()/toast()/esc().

const SYSTEM_EVENTS_PAGE_SIZE = 50;
let atsSystemEvents = [];
let atsSystemEventTotal = 0;
let atsSystemEventHasMore = false;
let atsSystemEventMax = 500;
let atsSystemEventRunId = '';
let systemEventsReloadTimer = null;

function systemEventLevel(level) {
    const value = String(level || 'info').toLowerCase();
    if (value.includes('error') || value.includes('fail')) return 'error';
    if (value.includes('warn')) return 'warning';
    return 'info';
}

function systemEventsQuery() {
    const params = new URLSearchParams({
        limit: String(SYSTEM_EVENTS_PAGE_SIZE),
        offset: '0',
    });
    const level = qs('system-events-level')?.value || '';
    const query = String(qs('system-events-search')?.value || '').trim();
    if (level) params.set('level', level);
    if (query) params.set('query', query);
    return params;
}

async function loadRunSystemEvents(runId, {signal, append = false, preserve = false, silent = false} = {}) {
    if (!runId || selectedRunId !== runId) return;
    return withAtsRead('system-events', signal, currentSignal =>
        readRunSystemEvents(runId, currentSignal, {append, preserve, silent}));
}

async function readRunSystemEvents(runId, signal, {append, preserve, silent}) {
    const params = systemEventsQuery();
    if (append) {
        params.set('offset', String(atsSystemEvents.length));
    } else if (preserve && atsSystemEventRunId === runId && atsSystemEvents.length > SYSTEM_EVENTS_PAGE_SIZE) {
        params.set('limit', String(Math.min(200, atsSystemEvents.length)));
    }
    if (!append && !preserve) {
        atsSystemEventRunId = runId;
        atsSystemEvents = [];
        atsSystemEventTotal = 0;
        atsSystemEventHasMore = false;
        renderSystemEvents('正在读取系统日志…');
    }
    const url = `/api/automation/runs/${encodeURIComponent(runId)}/system-events?${params.toString()}`;
    try {
        const data = await api(url, {signal});
        if (signal.aborted || selectedRunId !== runId) return;
        const items = Array.isArray(data.items) ? data.items : [];
        atsSystemEventRunId = runId;
        if (append) {
            const known = new Set(atsSystemEvents.map(item => item.id));
            atsSystemEvents = atsSystemEvents.concat(items.filter(item => !known.has(item.id)));
        } else {
            atsSystemEvents = items;
        }
        atsSystemEventTotal = Number(data.total) || 0;
        atsSystemEventHasMore = Boolean(data.has_more);
        atsSystemEventMax = Number(data.max_events) || 500;
        renderSystemEvents();
    } catch (error) {
        if (signal.aborted || selectedRunId !== runId) return;
        if ([401, 403, 404].includes(error.status)) {
            renderSystemEvents('系统日志不存在或无权访问。', true);
        } else {
            renderSystemEvents('系统日志读取失败，请刷新重试。', true);
        }
        if (!silent) toast(error.message);
    }
}

function systemEventDetail(event) {
    const payload = event.payload || {};
    const details = [];
    if (payload.command_id) details.push(`command=${payload.command_id}`);
    if (payload.operation_id) details.push(`op=${payload.operation_id}`);
    if (payload.attempts) details.push(`attempts=${payload.attempts}${payload.max_attempts ? '/' + payload.max_attempts : ''}`);
    if (payload.status) details.push(`status=${payload.status}`);
    if (payload.state) details.push(`state=${payload.state}`);
    if (payload.generation) details.push(`generation=${payload.generation}`);
    if (payload.recovery_count) details.push(`recovery=${payload.recovery_count}`);
    if (payload.lease_expired_seconds !== undefined) details.push(`expired=${payload.lease_expired_seconds}s`);
    if (payload.worker_id) details.push(`worker=${payload.worker_id}`);
    if (payload.cluster_job_id) details.push(`cluster_job=${payload.cluster_job_id}`);
    return details.join(' · ');
}

// The API pages newest-first; the panel reads like the run log, oldest first.
function orderedSystemEvents(list = atsSystemEvents) {
    return [...list].sort((first, second) => {
        const byTime = String(first.created_at || '').localeCompare(String(second.created_at || ''));
        return byTime || (Number(first.id || 0) - Number(second.id || 0));
    });
}

function systemEventLine(event) {
    const level = systemEventLevel(event.level);
    const detail = systemEventDetail(event);
    return [
        compactTime(event.created_at),
        level === 'warning' ? 'WARN' : level.toUpperCase(),
        String(event.component || 'controller'),
        String(event.stage || '-'),
        event.message || '-',
        detail ? `| ${detail}` : '',
    ].filter(Boolean).join(' ');
}

function renderSystemEvents(message = '', isError = false) {
    const target = qs('system-events');
    if (!target) return;
    if (message) {
        target.innerHTML = `<div class="empty-message ui-empty-state${isError ? ' is-error' : ''}">${esc(message)}</div>`;
    } else if (!atsSystemEvents.length) {
        const filtered = Boolean(qs('system-events-search')?.value.trim() || qs('system-events-level')?.value);
        target.innerHTML = `<div class="empty-message ui-empty-state">${filtered ? '没有匹配当前筛选条件的系统日志。' : '暂无系统日志。'}</div>`;
    } else {
        target.innerHTML = orderedSystemEvents().map(event => {
            const level = systemEventLevel(event.level);
            const detail = systemEventDetail(event);
            return `<div class="event-line">
                <span class="event-line-time">${esc(compactTime(event.created_at))}</span>
                <span class="event-line-level ${level}">${esc(level === 'warning' ? 'WARN' : level.toUpperCase())}</span>
                <span class="event-line-domain">${esc(event.component || 'controller')}</span>
                <span class="event-line-stage">${esc(statusLabel(event.stage || '-'))}</span>
                <span class="event-line-message">${esc(event.message || '-')}${detail ? ` <span class="event-line-detail">| ${esc(detail)}</span>` : ''}</span>
            </div>`;
        }).join('');
    }
    const count = qs('system-events-count');
    if (count) {
        count.textContent = atsSystemEvents.length || atsSystemEventTotal
            ? `已加载 ${atsSystemEvents.length} / 共 ${atsSystemEventTotal} 条（单次运行最多保留 ${atsSystemEventMax} 条）`
            : '';
    }
    const more = qs('system-events-more');
    if (more) more.hidden = !atsSystemEventHasMore;
    const jumpBuild = qs('system-events-jump-build');
    if (jumpBuild) jumpBuild.hidden = !selectedRunTrace?.build_job_id;
    const filtered = Boolean(qs('system-events-search')?.value.trim() || qs('system-events-level')?.value);
    if (!filtered && !message) {
        syncSystemTabAlertBadge(atsSystemEvents);
    }
    target.dataset.loaded = '1';
}

function syncSystemTabAlertBadge(items) {
    const tab = qs('ats-run-tab-system');
    if (!tab) return;
    let warnings = 0;
    let errors = 0;
    for (const item of items || []) {
        const lvl = systemEventLevel(item.level);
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

function updateSystemTabBadgeFromTimeline(timelineItems) {
    if (atsSystemEventRunId === selectedRunId && atsSystemEvents.length) return;
    syncSystemTabAlertBadge(timelineItems);
}

function resetSystemEvents() {
    const tab = qs('ats-run-tab-system');
    if (tab) {
        delete tab.dataset.alertCount;
        delete tab.dataset.alertLevel;
    }
    if (systemEventsReloadTimer) systemEventsReloadTimer();
    systemEventsReloadTimer = null;
    atsSystemEvents = [];
    atsSystemEventTotal = 0;
    atsSystemEventHasMore = false;
    atsSystemEventMax = 500;
    atsSystemEventRunId = '';
    const search = qs('system-events-search');
    if (search) search.value = '';
    const level = qs('system-events-level');
    if (level) level.value = '';
    const list = qs('system-events');
    if (list) delete list.dataset.loaded;
    renderSystemEvents('正在读取系统日志…');
}

function renderSystemEventsIfActive() {
    if (selectedRunView === 'system' && selectedRunId && atsSystemEventRunId === selectedRunId) {
        renderSystemEvents();
    }
}

function applySystemEventFilters() {
    if (selectedRunView !== 'system' || !selectedRunId) return;
    if (systemEventsReloadTimer) systemEventsReloadTimer();
    systemEventsReloadTimer = window.GmsResources.timeout(() => {
        systemEventsReloadTimer = null;
        if (selectedRunView !== 'system' || !selectedRunId) return;
        loadRunSystemEvents(selectedRunId, {silent: true});
    }, 200);
}

async function loadMoreSystemEvents() {
    if (!selectedRunId || !atsSystemEventHasMore || selectedRunView !== 'system') return;
    await loadRunSystemEvents(selectedRunId, {append: true, silent: true});
}

async function collectSystemEventLines() {
    const params = systemEventsQuery();
    params.set('limit', '200');
    const rows = [];
    let offset = 0;
    let total = 0;
    do {
        params.set('offset', String(offset));
        const page = await api(`/api/automation/runs/${encodeURIComponent(selectedRunId)}/system-events?${params.toString()}`);
        const items = Array.isArray(page.items) ? page.items : [];
        rows.push(...items);
        total = Number(page.total) || 0;
        offset += items.length;
        if (!page.has_more || !items.length) break;
    } while (offset < total && rows.length < 500);
    return rows;
}

async function copySystemEventLog() {
    if (!selectedRunId) return;
    try {
        const rows = await collectSystemEventLines();
        if (!rows.length) { toast('当前没有可复制的系统日志'); return; }
        await copyText(orderedSystemEvents(rows).map(systemEventLine).join('\n'), `系统日志已复制（${rows.length} 条）`);
    } catch (error) {
        toast('复制系统日志失败：' + error.message);
    }
}

async function downloadSystemEventLog() {
    if (!selectedRunId) return;
    try {
        const rows = await collectSystemEventLines();
        if (!rows.length) { toast('当前没有可下载的系统日志'); return; }
        downloadText(`${selectedRunId}-system.log`, orderedSystemEvents(rows).map(systemEventLine).join('\n'));
    } catch (error) {
        toast('下载系统日志失败：' + error.message);
    }
}

function jumpToRunBuildFromSystem() {
    if (selectedRunTrace?.build_job_id) return selectRunView('build');
}
