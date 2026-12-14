// Ops panel: advancement safety switch, incident list and acknowledgement.
// Loaded by page.html before page.js; uses the shared api()/qs()/toast()/esc()
// helpers and the data-click delegation contract. Status is a read-only poll
// (like loadWorkerStatus); POSTs happen only on real user actions.

let opsStatusCache = null;
let opsEventsCache = [];

function opsConfirm(title, message) {
    return typeof window.parent?.showConfirmDialog === 'function'
        ? window.parent.showConfirmDialog(title, message) : GmsDialogs.confirm(title, message);
}

// 受阻横幅：排队/等设备/烧写前的运行依赖平台健康度。自动化 Worker 停止
// 或推进被暂停时，不在这里的运行会一直"卡住"，用户通常去运行列表猜——
// 把根因直接顶到运行监控页首，跳转到同级运行告警 Tab。
function renderBlockedRunsBanner() {
    const host = qs('runs-blocker-banner');
    if (!host) return;
    const data = opsStatusCache;
    if (!data || (!data.advancement_paused && data.worker?.running)) {
        host.innerHTML = '';
        return;
    }
    const reasons = [];
    if (data.worker && !data.worker.running) {
        reasons.push('自动化 Worker 未运行，队列不会推进');
    }
    if (data.advancement_paused) {
        reasons.push('自动化推进已被暂停（kill-switch）');
    }
    const alertCount = Number(data.open_alerts || 0);
    host.innerHTML = `
        <div class="run-value ats-blocker-banner">
            <strong>⚠ 新运行受阻：${esc(reasons.join('；'))}</strong>
            <span class="muted">排队 / 等待设备 / 烧写前的运行将保持等待，直到恢复推进。</span>
            <button type="button" class="primary" data-click="switchWorkflowPane" data-a0="ops">查看运行告警${alertCount > 0 ? `（${alertCount}）` : ''}</button>
        </div>`;
}

async function loadOpsStatus({signal} = {}) {
    return withAtsRead('ops-status', signal, readOpsStatus);
}

async function readOpsStatus(signal) {
    try {
        const data = await api('/api/ops/status', {signal});
        if (signal.aborted) return;
        opsStatusCache = data;
        renderOpsStatus(data);
        // 平台健康变化即时反映到运行监控的受阻横幅。
        if (typeof renderBlockedRunsBanner === 'function') renderBlockedRunsBanner();
    } catch { /* ops status is informational; next tick retries */ }
}

function renderOpsStatus(data) {
    // The tab label stays stable; the Worker indicator already owns health.
    // Ops status is still needed for the safe advancement switch and blocked-run banner.
    const button = qs('ops-kill-switch');
    if (!button) return;
    const paused = Boolean(data.advancement_paused);
    button.textContent = paused ? '恢复推进' : '暂停推进';
    button.title = paused
        ? '恢复认领队列中的自动化运行及计划调度'
        : '仅暂停新任务认领与计划调度；当前步骤结束后停止推进';
    button.classList.toggle('primary', !paused);
}

async function refreshOpsPanel() {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', () => refreshOpsPanel());
    }
    await Promise.all([loadOpsStatus(), loadOpsEvents()]);
}

async function toggleKillSwitch() {
    const current = Boolean(opsStatusCache?.advancement_paused);
    const target = !current;
    const message = target
        ? '暂停后：不再认领新的自动化运行，正在执行的步骤完成后停止；超时清理与告警照常运行。确定暂停推进？'
        : '恢复后：自动化 Worker 继续推进队列中的运行（含暂停期间排队的计划）。确定恢复推进？';
    if (!await opsConfirm('自动化停机开关', message)) return;
    try {
        await api('/api/ops/kill-switch', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({paused: target, reason: 'automation page kill-switch'}),
        });
        toast(target ? '已暂停自动化推进' : '已恢复自动化推进');
        await loadOpsStatus();
        if (activeWorkflowPane === 'ops') await loadOpsEvents();
    } catch (error) { toast(error.message); }
}

async function loadOpsEvents({signal} = {}) {
    return withAtsRead('ops-events', signal, readOpsEvents);
}

async function readOpsEvents(signal) {
    try {
        const data = await api('/api/ops/events?limit=100', {signal});
        if (signal.aborted) return;
        opsEventsCache = data.items || [];
        renderOpsEvents();
    } catch { /* events refresh is background-only */ }
}

let opsTableGutterObserver = null;

function alignOpsTableHeader(host) {
    if (opsTableGutterObserver) opsTableGutterObserver.disconnect();
    opsTableGutterObserver = null;
    const table = host.querySelector('table.ui-table--scroll-rows');
    if (!table) return;
    const head = table.tHead;
    const body = table.tBodies[0];
    if (!head || !body) return;
    const align = () => {
        // The row group's scrollbar starts below the header. Keep all seven
        // column boundaries aligned without assuming OS scrollbar width.
        const gutter = Math.max(0, body.offsetWidth - body.clientWidth);
        head.style.paddingInlineEnd = gutter ? gutter + 'px' : '';
    };
    align();
    if (typeof ResizeObserver === 'function') {
        opsTableGutterObserver = new ResizeObserver(align);
        opsTableGutterObserver.observe(body);
        // Register the observer with the page's shared lifecycle owner.
        if (window.GmsResources && typeof window.GmsResources.observe === 'function') {
            window.GmsResources.observe(opsTableGutterObserver);
        }
    }
}

function renderOpsEvents() {
    const host = qs('ops-events');
    if (!host) return;
    if (opsTableGutterObserver) {
        opsTableGutterObserver.disconnect();
        opsTableGutterObserver = null;
    }
    if (!opsEventsCache.length) {
        host.innerHTML = '<div class="ui-empty-state">暂无运维事件</div>';
        return;
    }
    const rows = opsEventsCache.map(event => {
        const severity = event.severity === 'critical' ? 'failed is-danger'
            : event.severity === 'warning' ? 'cancelled is-warning' : 'completed is-success';
        const subject = String(event.subject || '-');
        const message = String(event.message || '-');
        const kind = String(event.kind || '-');
        const time = String(compactTime(event.created_at));
        const status = event.status === 'open' ? '未确认' : '已确认';
        const ack = event.status === 'open'
            ? `<button type="button" data-click="ackOpsEvent" data-a0="${esc(event.id)}" data-busy-size="short">确认</button>` : '';
        return `<tr>
            <td><span class="badge ui-status ${severity}">${esc(event.severity)}</span></td>
            <td title="${esc(kind)}">${esc(kind)}</td>
            <td title="${esc(subject)}">${esc(subject)}</td>
            <td title="${esc(message)}">${esc(message)}</td>
            <td title="${esc(time)}">${esc(time)}</td>
            <td title="${event.status === 'open' ? '未确认' : esc('由 ' + (event.acknowledged_by || '-') + ' 确认')}">${status}</td>
            <td class="ui-table-cell--compact"><div class="ui-table-actions ui-table-actions--end">${ack}</div></td>
        </tr>`;
    }).join('');
    host.innerHTML = `<table class="ui-table list-table ats-ops-table ui-table--scroll-rows" role="table">
        <thead><tr><th>级别</th><th>事件类型</th><th>对象</th><th>告警内容</th><th>发生时间</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    alignOpsTableHeader(host);
}

async function ackOpsEvent(eventId) {
    try {
        await api(`/api/ops/events/${encodeURIComponent(eventId)}/ack`, {method: 'POST'});
        await loadOpsEvents();
        await loadOpsStatus();
    } catch (error) { toast(error.message); }
}

async function pollGerrit() {
    try {
        const data = await api('/api/automation/gerrit/poll', {method: 'POST'});
        const rejected = data.rejected_count || 0;
        const suffix = rejected ? `，预检拒绝 ${rejected} 条：${data.rejected?.[0]?.error || '资源未就绪'}` : '';
        toast(`Gerrit poll 创建 ${data.created_count || 0} 条，已存在 ${data.existing_count || 0} 条${suffix}`);
        await loadRuns();
    } catch (err) { toast(err.message); }
}

async function tickWorker(executor) {
    try {
        const run = await api(`/api/automation/worker/tick?executor=${encodeURIComponent(executor)}`, {method: 'POST'});
        toast(run
            ? `推进到 ${statusLabel(run.status)}：${run.id}`
            : '没有可推进的运行');
        await loadRuns();
        if (run && run.id) await loadEvents(run.id);
    } catch (err) { toast(err.message); }
}
