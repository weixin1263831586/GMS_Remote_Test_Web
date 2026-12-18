(function workspaceContextBootstrap() {
    'use strict';

    const DEFAULT_CONTEXT = Object.freeze({
        scope_mode: null, worker_id: '', device_ids: [],
        suite_key: '', suite_path: '', cluster_job_id: '', attempt_id: '',
        automation_run_id: '', report_id: '', report_timestamp: '', artifact_id: '',
        gerrit_change_id: '', gerrit_patchset: '', redmine_issue_id: '', origin_page: 'test'
    });
    const EMBEDDED_FRAMES = Object.freeze({
        automation: 'automation-frame', cluster: 'cluster-frame',
        'devices-console': 'devices-console-frame',
        'redmine-agent': 'redmine-agent-frame', 'gerrit-dashboard': 'gerrit-dashboard-frame'
    });
    let persistTimer = null;
    let persistPromise = null;
    let persistQueued = false;
    let revision = 0;
    let pendingNavigation = null;
    // Single truth: Shell template injects real localWorkerId; DEFAULT is bootstrap-less fallback only.
    let localWorkerId = String(window.__GMS_BOOTSTRAP__?.localWorkerId || 'ats-worker-controller');
    // Populated from Cluster Status to strip cross-worker prefixes without clobbering serials containing ":" (e.g. ip:5555).
    const knownWorkerIds = new Set();
    let context = {...DEFAULT_CONTEXT};
    let initialized = false;
    const pendingUpdates = [];
    let activePage = String(window.__targetPage || 'test');
    let resolveReady;
    let rejectReady;
    const ready = new Promise((resolve, reject) => { resolveReady = resolve; rejectReady = reject; });
    ready.catch(() => {});
    let resolveClusterStatusReady;
    const clusterStatusReady = new Promise(resolve => { resolveClusterStatusReady = resolve; });
    let initializePromise = null;

    function normalize(raw) {
        const next = {...DEFAULT_CONTEXT, ...(raw || {})};
        if (!['single', 'cluster'].includes(next.scope_mode)) {
            throw new Error('工作区模式尚未确认，请刷新后重试');
        }
        if (String(next.automation_run_id || '').startsWith('agent-op:')) next.automation_run_id = '';
        const requestedWorker = String(raw?.worker_id || '');
        next.worker_id = requestedWorker || localWorkerId;
        next.device_ids = Array.from(new Set((Array.isArray(next.device_ids) ? next.device_ids : [])
            .map(value => String(value || '').trim()).filter(Boolean))).slice(0, 32);
        if (next.scope_mode === 'single') {
            next.worker_id = localWorkerId;
            next.device_ids = next.device_ids.filter(value => {
                const sep = value.indexOf(':');
                if (sep <= 0) return true;
                const prefix = value.slice(0, sep);
                return !(prefix && prefix !== localWorkerId && knownWorkerIds.has(prefix));
            });
        }
        return next;
    }

    const snapshot = () => ({...context, device_ids: [...context.device_ids], revision});
    const frameForPage = page => EMBEDDED_FRAMES[page] ? document.getElementById(EMBEDDED_FRAMES[page]) : null;
    const postFrameMessage = (page, payload) => frameForPage(page)?.contentWindow?.postMessage(payload, window.location.origin);

    function postToFrame(page, type = 'workspace-context', targetContext = snapshot()) {
        if (initialized) postFrameMessage(page, {type, context: targetContext});
    }
    const postVisibilityToFrame = page =>
        postFrameMessage(page, {type: 'embedded-surface-visibility', visible: page === activePage});

    function setActivePage(page) {
        activePage = String(page || 'test');
        if (pendingNavigation && pendingNavigation.page !== activePage) pendingNavigation = null;
        Object.keys(EMBEDDED_FRAMES).forEach(postVisibilityToFrame);
    }
    const broadcast = () => Object.keys(EMBEDDED_FRAMES).forEach(page => postToFrame(page));

    async function persist() {
        persistTimer = null;
        if (persistPromise) {
            persistQueued = true;
            return persistPromise;
        }

        const persistedRevision = revision;
        const persistedContext = {...context, device_ids: [...context.device_ids]};
        persistPromise = (async () => {
            try {
                const payload = await window.GmsApi.requestJson('/api/users/workspace-context', {
                    page: 'main', method: 'PATCH', cache: 'no-store',
                    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(persistedContext),
                });
                const serverContext = payload?.data?.context;
                // Ignore stale host ACK if another worker was selected in-flight.
                if (serverContext && revision === persistedRevision) context = normalize(serverContext);
            } catch (error) {
                console.debug('[WorkspaceContext] persist failed:', error);
            }
        })();

        try {
            await persistPromise;
        } finally {
            persistPromise = null;
            if (persistQueued || revision !== persistedRevision) { persistQueued = false; schedulePersist(); }
        }
    }

    function schedulePersist() {
        persistTimer?.();
        persistTimer = window.GmsResources.timeout(persist, 120);
    }

    function update(patch, options = {}) {
        // Background polling/recovery never overwrites another workspace's selected ATS/Cluster/report object.
        if (activePage !== 'agent' && options.source === 'agent') return snapshot();
        if (activePage !== 'test' && ['test-poll', 'test-complete',
            'test-durable-recovery', 'test-initial-durable-recovery',
            'test-recovery-missing', 'test-recovery-terminal'].includes(options.source)) return snapshot();
        if (!initialized) { pendingUpdates.push({patch: {...patch}, options: {...options}}); return snapshot(); }
        const previous = snapshot();
        const next = normalize({...context, ...(patch || {})});
        const changed = Object.keys(DEFAULT_CONTEXT).some(key => key === 'device_ids'
            ? JSON.stringify(next.device_ids) !== JSON.stringify(context.device_ids) : next[key] !== context[key]);
        if (!changed) {
            if (options.source === 'navigate' && patch?.origin_page === 'test' && patch.cluster_job_id && !next.automation_run_id) {
                window.dispatchEvent(new CustomEvent('gms:workspace-context', {detail: {context: snapshot(), previous, source: 'navigate'}}));
            }
            return previous;
        }
        context = next;
        revision += 1;
        window.dispatchEvent(new CustomEvent('gms:workspace-context', {detail: {context: snapshot(), previous, source: options.source || 'shell'}}));
        if (options.persist !== false) schedulePersist();
        if (options.broadcast !== false) broadcast();
        return snapshot();
    }

    // Explicit business anchors reset prior Run/Job/Attempt/report IDs; draft/tab switches keep them.
    function navigationPatch(patch) {
        const anchors = ['cluster_job_id', 'attempt_id', 'automation_run_id',
            'report_id', 'report_timestamp', 'artifact_id',
            'gerrit_change_id', 'gerrit_patchset', 'redmine_issue_id'];
        if (!anchors.some(key => Object.hasOwn(patch, key))) return patch;
        return {...Object.fromEntries(anchors.map(key => [key, ''])), ...patch};
    }

    function deliverPendingNavigation(page) {
        const intent = pendingNavigation;
        if (!initialized || !intent || intent.page !== page || activePage !== page) return;
        const frame = frameForPage(page);
        if (!frame || frame.dataset.surfaceReadyReceived !== 'true') return;
        pendingNavigation = null;
        // One ready delivery per captured intent anchor.
        const target = intent.target || normalize({...context, ...intent.patch});
        postToFrame(page, 'workspace-context-navigate', {...target, revision});
    }

    function navigate(page, patch = {}) {
        const next = {...navigationPatch(patch), origin_page: page};
        const target = update(next, {source: 'navigate'});
        pendingNavigation = EMBEDDED_FRAMES[page] ? {page, patch: next, target: initialized ? target : null} : null;
        if (typeof window.switchPage === 'function') window.switchPage(page, null);
        deliverPendingNavigation(page);
    }

    const fetchClusterJson = (path, extra = {}) =>
        window.GmsApi.requestJson(path, {cache: 'no-store', page: 'main', ...extra});

    async function loadClusterStatus() {
        return (await clusterStatusReady) || fetchClusterJson('/api/cluster/status');
    }

    async function loadClusterWorkers(forceRefresh = false) {
        const cached = window.clusterWorkersSnapshot;
        if (!forceRefresh && Array.isArray(cached?.workers) && Date.now() - Number(cached.loadedAt || 0) < 5000) {
            return cached.workers;
        }
        const payload = await fetchClusterJson('/api/cluster/workers');
        const workers = Array.isArray(payload.workers) ? payload.workers : [];
        window.clusterWorkersSnapshot = {workers, loadedAt: Date.now()};
        return workers;
    }

    function initialize() {
        return initializePromise || (initializePromise = initializeFromServer());
    }

    async function readInitialContext() {
        const read = () => fetchClusterJson('/api/users/workspace-context', {timeoutMs: 10000});
        try { return await read(); }
        catch (error) {
            if (!window.GmsApi.isTemporarilyUnavailable(error)) throw error;
            return read();
        }
    }

    async function initializeFromServer() {
        let clusterStatus = null;
        if (window.state?.authRequired && !window.state?.authReady) {
            await new Promise(resolve => window.GmsResources.listen(window, 'gms:auth-ready', resolve, {once: true}));
        }
        try {
            let payload;
            [payload, clusterStatus] = await Promise.all([
                readInitialContext(),
                fetchClusterJson('/api/cluster/status', {timeoutMs: 10000}).catch(() => null),
            ]);
            if (clusterStatus) {
                localWorkerId = String(clusterStatus.local_worker_id || localWorkerId);
                knownWorkerIds.clear();
                knownWorkerIds.add(localWorkerId);
                if (Array.isArray(clusterStatus.workers)) {
                    clusterStatus.workers.forEach(w => { const id = String(w?.id || '').trim(); if (id) knownWorkerIds.add(id); });
                    window.clusterWorkersSnapshot = {workers: clusterStatus.workers, loadedAt: Date.now()};
                }
            }
            if (!payload?.data?.context) throw new Error('服务端未返回已保存的工作区模式');
            context = normalize(payload.data.context);
        } catch (error) {
            // 401 while loading context opens the auth gate before reporting mode unavailability.
            if (error?.status === 401 && typeof window.showAuthGate === 'function') window.showAuthGate(false);
            rejectReady(error);
            const label = document.getElementById('cluster-mode-label');
            if (label) label.textContent = '模式读取失败，请刷新';
            console.error('[WorkspaceContext] Mode unavailable; device requests remain blocked:', error);
            throw error;
        } finally {
            resolveClusterStatusReady(clusterStatus);
        }
        initialized = true;
        revision += 1;
        for (const item of pendingUpdates.splice(0)) update(item.patch, item.options);
        resolveReady(snapshot());
        window.dispatchEvent(new CustomEvent('gms:workspace-context-ready', {detail: {context: snapshot(), clusterStatus}}));
        broadcast();
        if (pendingNavigation) deliverPendingNavigation(pendingNavigation.page);
        return snapshot();
    }

    const sourcePageForWindow = source => Object.keys(EMBEDDED_FRAMES).find(p => frameForPage(p)?.contentWindow === source) || '';

    window.GmsResources.listen(window, 'message', event => {
        if (event.origin !== window.location.origin || !event.data || typeof event.data !== 'object') return;
        // Static architecture and Assistant boot shells report readiness only; keep private context isolated.
        const layoutOnlyFrame = ['architecture-iframe', 'gms-assistant-frame']
            .map(id => document.getElementById(id)).find(f => f && f.contentWindow === event.source);
        if (layoutOnlyFrame) {
            if (event.data.type === 'embedded-surface-ready') window.markLazyFrameReady?.(layoutOnlyFrame);
            return;
        }
        const page = sourcePageForWindow(event.source);
        if (!page) return;
        if (event.data.type === 'embedded-header-painted') window.markLazyFrameHeaderPainted?.(frameForPage(page));
        else if (event.data.type === 'embedded-surface-ready') {
            window.markLazyFrameReady?.(frameForPage(page));
            deliverPendingNavigation(page);
        } else if (event.data.type === 'workspace-context-request') {
            postToFrame(page); postVisibilityToFrame(page);
        } else if (event.data.type === 'workspace-context-update') {
            update(event.data.context || {}, {source: page});
        } else if (event.data.type === 'workspace-navigate' && event.data.page) {
            navigate(String(event.data.page), event.data.context || {});
        }
    });

    Object.entries(EMBEDDED_FRAMES).forEach(([page, id]) => {
        window.GmsResources.listen(window, 'DOMContentLoaded', () => {
            document.getElementById(id)?.addEventListener('load', () => { postToFrame(page); postVisibilityToFrame(page); });
        }, {once: true});
    });

    window.GmsWorkspace = Object.freeze({
        ready, get: snapshot, update, navigate, postToFrame,
        get initialized() { return initialized; },
        initialize, setActivePage, loadClusterStatus, loadClusterWorkers,
        localWorkerId: () => localWorkerId,
        // Set by Cluster Status loader; other callers must not hardcode Worker IDs.
        setLocalWorkerId: workerId => {
            const next = String(workerId || '').trim();
            if (next) localWorkerId = next;
            return localWorkerId;
        }
    });
    if (window.state?.authReady) {
        initialize().catch(() => {});
    } else {
        window.GmsResources.listen(window, 'gms:auth-ready', () => initialize().catch(() => {}), {once: true});
    }
})();
