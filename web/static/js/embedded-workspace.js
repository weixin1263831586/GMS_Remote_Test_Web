(function embeddedWorkspaceBootstrap() {
    'use strict';

    // Only Shell navigation frames already have an outer page perimeter.
    // Dialog frames and standalone documents retain their own content inset.
    const shellOwnsPerimeter = !!window.frameElement?.closest('.embedded-frame-shell');
    document.documentElement.classList.toggle('ui-embedded-workspace', shellOwnsPerimeter);

    let context = {};
    let resolveReady;
    const ready = new Promise(resolve => { resolveReady = resolve; });
    let initialized = false;
    let parentSurfaceVisible = true;

    function snapshot() {
        return {
            ...context,
            device_ids: Array.isArray(context.device_ids) ? [...context.device_ids] : []
        };
    }

    function accept(next, type) {
        context = {...context, ...(next || {})};
        if (!initialized) {
            initialized = true;
            resolveReady(snapshot());
        }
        window.dispatchEvent(new CustomEvent('gms:embedded-workspace', {
            detail: {context: snapshot(), type}
        }));
    }

    function send(type, payload = {}) {
        if (window.parent === window) return;
        window.parent.postMessage({type, ...payload}, window.location.origin);
    }

    function update(patch) {
        context = {...context, ...(patch || {})};
        send('workspace-context-update', {context: patch || {}});
        return snapshot();
    }

    function navigate(page, patch = {}) {
        context = {...context, ...patch};
        send('workspace-navigate', {page, context: patch});
    }

    const headerScript = document.currentScript;
    const earlyHeader = headerScript?.hasAttribute('data-embedded-header')
        ? document.querySelector('.workspace-header') : null;

    let surfaceReadySent = false;
    let pendingTabFocus = false;

    // Surface paint and keyboard readiness stay decoupled; flush focus once the active tab is interactive.
    function flushTabFocus() {
        if (!pendingTabFocus || disposed || !surfaceReadySent || !isVisible()) return;
        const frame = window.frameElement;
        if (frame && (!frame.getClientRects().length || parent.getComputedStyle(frame).visibility !== 'visible')) return;
        const outerFocus = frame?.ownerDocument.activeElement;
        const outerPage = frame?.closest('.page-content');
        // Never steal focus from another page, dialog or explicit control.
        if (outerFocus && outerFocus !== frame && outerFocus !== outerPage
                && outerFocus !== frame.ownerDocument.body
                && outerFocus !== frame.ownerDocument.documentElement
                && !outerFocus.closest('.sidebar-item.active')) {
            pendingTabFocus = false; return;
        }
        if (window.GmsWorkspaceTabs?.hasModal()) return;
        const activeTab = window.GmsWorkspaceTabs?.activePrimaryTab();
        if (!activeTab) return;
        const focused = document.activeElement;
        if ((!frame || outerFocus === frame) && focused
                && focused !== document.body && focused !== document.documentElement
                && focused !== activeTab && !focused.matches('[role="tab"]')) {
            pendingTabFocus = false; return;
        }
        activeTab.focus({preventScroll: true});
        if (document.activeElement === activeTab) pendingTabFocus = false;
    }

    function commitTabInteraction(group) {
        if (!group || disposed || window.GmsDocumentAbort?.signal.aborted) return;
        group.inert = false;
        window.GmsWorkspaceTabs?.reconcileSelection();
        flushTabFocus();
    }

    function markReady() {
        if (surfaceReadySent) return;
        surfaceReadySent = true;
        if (earlyHeader) commitTabInteraction(earlyHeader);
        document.documentElement.dataset.layoutState = 'ready';
        send('embedded-surface-ready');
    }

    // Observational only; never gates layout paint or swallows loader retries.
    let initialDataGeneration = 0;
    let disposed = false;
    function trackInitialData(task) {
        const generation = ++initialDataGeneration;
        const root = document.documentElement;
        if (!disposed) root.dataset.initialDataState = 'loading';
        const finish = state => {
            if (!disposed && generation === initialDataGeneration) root.dataset.initialDataState = state;
        };
        return Promise.resolve(task).then(value => { finish('settled'); return value; }, error => {
            finish(error?.name === 'AbortError' ? 'cancelled' : 'error');
            throw error;
        });
    }
    const resources = window.GmsResources;
    const host = resources?.viewHost?.('embedded') || null;
    const listen = (target, type, handler, options) => !target?.addEventListener
        ? () => {} : (resources ? resources.listen(target, type, handler, options) : target.addEventListener(type, handler, options));
    let activeView = '';
    let viewRequests = null;
    function cancelViewRequests() { viewRequests?.cancelAll(); }
    function activateView(view) {
        const nextView = String(view || '');
        if (activeView === nextView) return;
        cancelViewRequests();
        viewRequests = null;
        host?.activateView(nextView);
        activeView = nextView;
    }
    function beginViewRequest(view, key = view) {
        if (disposed || !isVisible() || (activeView && activeView !== view)) return AbortSignal.abort();
        viewRequests ??= window.gmsCreateRequestScope(host?.viewScope(view));
        return viewRequests.begin(key);
    }
    function finishViewRequest(key, signal) { viewRequests?.finish(key, signal); }
    listen(window, 'pagehide', event => {
        cancelViewRequests();
        if (event.persisted) return;
        disposed = true;
        host?.dispose();
        document.documentElement.dataset.layoutState = 'disposed';
        document.documentElement.dataset.initialDataState = 'disposed';
    });
    listen(window.GmsDocumentAbort?.signal, 'abort', cancelViewRequests, {once: true});

    function isVisible() {
        return parentSurfaceVisible && !document.hidden;
    }

    function dispatchVisibility() {
        if (!isVisible()) {
            pendingTabFocus = false;
            cancelViewRequests();
        } else {
            flushTabFocus();
        }
        window.dispatchEvent(new CustomEvent('gms:embedded-visibility', {
            detail: {visible: isVisible()}
        }));
    }

    listen(window, 'message', event => {
        if (event.origin !== window.location.origin || event.source !== window.parent
                || !event.data || typeof event.data !== 'object') return;
        if (['workspace-context', 'workspace-context-navigate'].includes(event.data.type)) {
            accept(event.data.context || {}, event.data.type);
        } else if (event.data.type === 'embedded-surface-visibility') {
            const nextVisible = event.data.visible === true;
            if (nextVisible !== parentSurfaceVisible) { parentSurfaceVisible = nextVisible; dispatchVisibility(); }
        } else if (event.data.type === 'embedded-focus-active-tab') {
            pendingTabFocus = true; flushTabFocus();
        }
    });

    const canNavigatePrimary = () => !disposed && surfaceReadySent && isVisible() && !window.GmsDocumentAbort?.signal.aborted;
    const navigatePrimaryTab = (key, fromShell = false) =>
        canNavigatePrimary() && window.GmsWorkspaceTabs?.navigatePrimary(key, {fromShell}) === true;
    // Public tab module owns key policy; standalone workspaces do not route Shell sidebar keys.
    listen(document, 'keydown', event => {
        if (!canNavigatePrimary()) return;
        window.GmsWorkspaceTabs?.handlePrimaryKeydown(event, shellOwnsPerimeter
            ? key => send('embedded-sidebar-arrow', {key}) : null);
    });

    listen(document, 'pointerdown', () => { pendingTabFocus = false; }, true);
    listen(document, 'visibilitychange', dispatchVisibility);

    window.GmsEmbeddedWorkspace = Object.freeze({
        ready, get: snapshot, update, navigate, markReady, commitTabInteraction, navigatePrimaryTab, trackInitialData, activateView, beginViewRequest, finishViewRequest, isVisible,
        get scope() { return host?.scope || window.GmsResources?.document; },
        viewScope(view) { return host?.viewScope(view) || window.GmsResources?.disposedScope?.(); }
    });
    if (earlyHeader) {
        // Refresh generation / boot script owns initial tab; never overwrite here.
        earlyHeader.inert = true;
        document.documentElement.dataset.layoutState = 'painted';
        send('embedded-header-painted');
    }
    if (window.parent === window) {
        initialized = true;
        resolveReady(snapshot());
    } else {
        send('workspace-context-request');
        listen(window, 'DOMContentLoaded', () => send('workspace-context-request'), {once: true});
    }
})();
