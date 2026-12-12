/* Shared multi-pane reconciliation: layout owns DOM, adapters own sessions. */
const HOST_WORKSPACE_COUNTS = Object.freeze({single: 1, horizontal: 2, vertical: 2, quad: 4});

function setHostWorkspaceSurfaceReady(pageName, ready) {
    const surface = document.getElementById(`page-${pageName}`);
    if (!surface) return;
    surface.classList.toggle('host-workspace-ready', Boolean(ready));
    surface.querySelectorAll('.host-workspace-layouts, .host-workspace-grid').forEach(element => {
        element.inert = !ready;
    });
}

// Shared pane recovery: one scope per target, across transport replacements.
const hostPaneRecoveries = new Set();
function cancelHostPaneRecovery(state, index) {
    state.recoveries?.get(index)?.scope.dispose();
}
function scheduleHostPaneRecovery(entry, immediate = false) {
    if (entry.scope.disposed || entry.running || !entry.pending || entry.page !== currentPage || document.hidden || !window.GmsService.available()) return;
    if (entry.timer && !immediate) return;
    entry.timer?.();
    const delay = immediate ? 0 : Math.min(1000 * 2 ** Math.min(entry.attempt, 6), 60000);
    entry.timer = entry.scope.timeout(async () => {
        entry.timer = null;
        if (entry.scope.disposed || entry.page !== currentPage || document.hidden || !window.GmsService.available()) return;
        entry.running = true;
        entry.pending = false;
        entry.attempt++;
        const controller = entry.scope.abortController();
        entry.controller = controller;
        const signal = controller.signal;
        try {
            const auth = await window.GmsService.authStatus(signal, {reuseRecovery: true});
            if (signal.aborted) return;
            if (!auth.authenticated || !auth.elevated) {
                entry.blocked(!auth.authenticated ? 401 : 403);
                entry.scope.dispose();
                return;
            }
            await entry.reconnect({signal});
        } catch (error) {
            if (entry.scope.disposed) return;
            if (signal.aborted || GmsHostWorkspace.retryable(error)) entry.pending = true;
            else {
                entry.blocked(error?.status || 0);
                entry.scope.dispose();
            }
        } finally {
            entry.running = false;
            entry.controller = null;
            controller.abort();
            scheduleHostPaneRecovery(entry);
        }
    }, delay);
}
function syncHostPaneRecoveries(immediate = false) {
    for (const entry of hostPaneRecoveries) {
        if (entry.page !== currentPage || document.hidden) {
            entry.timer?.();
            entry.timer = null;
            if (entry.running) {
                entry.pending = true;
                entry.controller?.abort();
            }
        } else {
            scheduleHostPaneRecovery(entry, immediate);
        }
    }
}
window.GmsService.subscribe(phase => {
    if (phase === 'online') syncHostPaneRecoveries(true);
    else for (const entry of hostPaneRecoveries) { entry.timer?.(); entry.timer = null; }
}, window.GmsDocumentAbort.signal);
window.GmsResources.listen(document, 'visibilitychange', () => syncHostPaneRecoveries(true));

const GmsHostWorkspace = Object.freeze({
    // One status presentation for both transports and the legacy title mirror.
    setStatus(prefix, index, text, connected = false, detail = text) {
        const ids = [prefix + index];
        if (index === 0) ids.push(prefix + 'single');
        for (const id of ids) {
            const node = document.getElementById(id);
            if (!node) continue;
            node.textContent = text;
            node.title = detail;
            node.classList.toggle('is-connected', connected);
            node.classList.toggle('is-pending', !connected && /正在|准备中|按需|等待/.test(text));
            node.classList.toggle('is-error', !connected && /失败|离线|错误|断开|无效/.test(text));
            node.style.color = connected ? 'var(--success-color)' : 'var(--text-secondary)';
        }
    },
    retryable(error) {
        if ([401, 403].includes(error?.status) || error?.name === 'AbortError') return false;
        return Boolean(error?.network || error?.name === 'TimeoutError' || error?.retryable
            || [502, 503, 504].includes(error?.status) || window.GmsApi?.isTemporarilyUnavailable?.(error));
    },
    recover(state, index, page, reconnect, blocked) {
        state.recoveries ||= new Map();
        let entry = state.recoveries.get(index);
        if (!entry) {
            const scope = window.GmsResources.scope('host-recovery:' + page + ':' + index);
            entry = {page, reconnect, blocked, scope, attempt: 0, pending: false, running: false, timer: null, controller: null};
            state.recoveries.set(index, entry);
            hostPaneRecoveries.add(entry);
            scope.onDispose(() => {
                if (state.recoveries.get(index) === entry) state.recoveries.delete(index);
                hostPaneRecoveries.delete(entry);
            });
        }
        entry.pending = true;
        scheduleHostPaneRecovery(entry);
    },
    cancelRecovery: cancelHostPaneRecovery,
    syncRecovery: syncHostPaneRecoveries,
    signature(state) {
        return JSON.stringify({layout: state.layout, panes: state.panes, maximized: state.maximized});
    },
    invalidatePane(state, index, preserveRecovery = false) {
        if (!preserveRecovery) cancelHostPaneRecovery(state, index);
        state.mountingPanes?.get(index)?.scope?.dispose();
        const generation = (state.paneGenerations.get(index) || 0) + 1;
        state.paneGenerations.set(index, generation);
        state.mountingPanes?.delete(index);
        return generation;
    },
    resetMarkup(gridId, state) {
        document.getElementById(gridId)?.querySelectorAll(':scope > .host-workspace-pane')
            .forEach(section => { delete section.dataset.hostKey; });
        state.renderedSignature = null;
    },
    reconcile({page, gridId, tabsId, paneAttribute, state, keyFor, markup,
               dispose, syncPane, refreshSelectors, save, afterRender, focusLabel}) {
        const grid = document.getElementById(gridId);
        if (!grid) return;
        if (state.maximized !== null && state.maximized >= state.panes.length) state.maximized = null;
        const signature = this.signature(state);
        const changed = state.renderedSignature !== signature;
        state.renderedSignature = signature;
        if (changed) save();
        grid.className = 'host-workspace-grid layout-' + state.layout;
        grid.classList.toggle('pane-maximized', state.maximized !== null);
        window.GmsPageRefresh.tabs.selectMarkup(document.getElementById(tabsId), state.layout);
        // Do not move retained nodes: reparenting iframe nodes restarts their browsing contexts.
        const existing = new Map([...grid.querySelectorAll(':scope > [' + paneAttribute + ']')]
            .map(section => [Number(section.getAttribute(paneAttribute)), section]));
        for (const [index, section] of existing) {
            if (index >= state.panes.length) {
                dispose(index);
                section.remove();
                existing.delete(index);
            }
        }
        let replaced = false;
        const entries = state.panes.map((pane, index) => {
            const key = keyFor(pane);
            let section = existing.get(index);
            if (!section || section.dataset.hostKey !== key) {
                if (section || state.instances.has(index) || state.mountingPanes?.has(index)) dispose(index);
                const template = document.createElement('template');
                template.innerHTML = markup(pane, index).trim();
                const next = template.content.firstElementChild;
                next.dataset.hostKey = key;
                if (section) section.replaceWith(next);
                else grid.append(next);
                section = next;
                replaced = true;
            }
            const focused = state.maximized === index;
            section.classList.toggle('maximized', focused);
            const maximize = section.querySelector('[data-click^="maximize"]');
            maximize.title = focused ? '恢复多屏布局' : '聚焦当前' + focusLabel;
            maximize.setAttribute('aria-label', focused ? '恢复多屏布局' : '聚焦' + focusLabel + ' ' + (index + 1));
            return {pane, index, section};
        });
        if (changed || replaced) refreshSelectors();
        entries.forEach(syncPane);
        setHostWorkspaceSurfaceReady(page, true);
        afterRender?.();
    },
});
