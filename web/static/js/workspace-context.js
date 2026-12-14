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
    // 单一真值：local worker ID 由 shell 模板启动注入（真实 cluster 配置），
    // Cluster Status 仅作校验回填；DEFAULT 仅在无 bootstrap 的极端环境兜底。
    let localWorkerId = String(
        (window.__GMS_BOOTSTRAP__ && window.__GMS_BOOTSTRAP__.localWorkerId)
        || 'ats-worker-controller'
    );
    // 已知 Worker ID 集合（Cluster Status 加载后回填）：用于区分
    // "worker:serial" 前缀与本身就含 ":" 的 serial（ip:5555 等）。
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
            // 只剥离已知 localWorkerId 前缀；serial 本身可能含 ":"
            // （ADB TCP "ip:5555"、ADB Proxy "localhost:port"），不能按
            // "包含冒号" 判断为跨 Worker 设备而误删——只有以其它已知
            // Worker ID 前缀开头的条目才是跨 Worker 残留。
            const knownWorkerPrefix = prefix => prefix
                && prefix !== localWorkerId
                && knownWorkerIds.has(prefix);
            next.device_ids = next.device_ids.filter(value => {
                const separator = value.indexOf(':');
                if (separator <= 0) return true;
                return !knownWorkerPrefix(value.slice(0, separator));
            });
        }
        return next;
    }

    function snapshot() {
        return {...context, device_ids: [...context.device_ids], revision};
    }

    function frameForPage(page) {
        const id = EMBEDDED_FRAMES[page];
        return id ? document.getElementById(id) : null;
    }

    function postToFrame(page, type = 'workspace-context', targetContext = snapshot()) {
        if (!initialized) return;
        const frame = frameForPage(page);
        if (!frame?.contentWindow) return;
        frame.contentWindow.postMessage({type, context: targetContext}, window.location.origin);
    }

    function postVisibilityToFrame(page) {
        const frame = frameForPage(page);
        if (!frame?.contentWindow) return;
        frame.contentWindow.postMessage({
            type: 'embedded-surface-visibility',
            visible: page === activePage
        }, window.location.origin);
    }

    function setActivePage(page) {
        activePage = String(page || 'test');
        if (pendingNavigation && pendingNavigation.page !== activePage) pendingNavigation = null;
        Object.keys(EMBEDDED_FRAMES).forEach(postVisibilityToFrame);
    }

    function broadcast() {
        Object.keys(EMBEDDED_FRAMES).forEach(page => postToFrame(page));
    }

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
                // A response for an older host selection is only an ACK. It
                // must never roll the browser context back after another
                // Worker has already been selected.
                if (serverContext && revision === persistedRevision) {
                    context = normalize(serverContext);
                }
            } catch (error) {
                console.debug('[WorkspaceContext] persist failed:', error);
            }
        })();

        try {
            await persistPromise;
        } finally {
            persistPromise = null;
            if (persistQueued || revision !== persistedRevision) {
                persistQueued = false;
                schedulePersist();
            }
        }
    }

    function schedulePersist() {
        persistTimer?.();
        persistTimer = window.GmsResources.timeout(persist, 120);
    }

    function update(patch, options = {}) {
        // A test's private monitoring state is not a navigation intent.
        // Keep polling alive, but never let background recovery overwrite
        // an ATS/Cluster/report object selected in a different workspace.
        if (activePage !== 'agent' && options.source === 'agent') return snapshot();
        if (activePage !== 'test' && ['test-poll', 'test-complete',
            'test-durable-recovery', 'test-initial-durable-recovery',
            'test-recovery-missing', 'test-recovery-terminal'].includes(options.source)) return snapshot();
        if (!initialized) {
            pendingUpdates.push({patch: {...patch}, options: {...options}});
            return snapshot();
        }
        const previous = snapshot();
        const next = normalize({...context, ...(patch || {})});
        const changed = Object.keys(DEFAULT_CONTEXT).some(key =>
            key === 'device_ids'
                ? JSON.stringify(next.device_ids) !== JSON.stringify(context.device_ids)
                : next[key] !== context[key]
        );
        if (!changed) return previous;
        context = next;
        revision += 1;
        const detail = {context: snapshot(), previous, source: options.source || 'shell'};
        window.dispatchEvent(new CustomEvent('gms:workspace-context', {detail}));
        if (options.persist !== false) schedulePersist();
        if (options.broadcast !== false) broadcast();
        return snapshot();
    }

    // Explicit business anchors describe a new destination. Never inherit
    // unrelated Run/Job/Attempt/report IDs from the previous workspace.
    // Draft-only updates and ordinary page switches keep their existing state.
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
        // The intent captures its own anchor rather than reading mutable
        // context at iframe load time. Exactly one ready delivery per intent.
        const target = intent.target || normalize({...context, ...intent.patch});
        postToFrame(page, 'workspace-context-navigate', {...target, revision});
    }

    function navigate(page, patch = {}) {
        const next = {...navigationPatch(patch), origin_page: page};
        const target = update(next, {source: 'navigate'});
        pendingNavigation = EMBEDDED_FRAMES[page]
            ? {page, patch:next, target:initialized ? target : null} : null;
        if (typeof window.switchPage === 'function') window.switchPage(page, null);
        deliverPendingNavigation(page);
    }

    async function loadClusterStatus() {
        const status = await clusterStatusReady;
        if (status) return status;
        return window.GmsApi.requestJson('/api/cluster/status', {cache: 'no-store', page: 'main'});
    }

    async function loadClusterWorkers(forceRefresh = false) {
        const cached = window.clusterWorkersSnapshot;
        if (!forceRefresh && Array.isArray(cached?.workers)
                && Date.now() - Number(cached.loadedAt || 0) < 5000) {
            return cached.workers;
        }
        const payload = await window.GmsApi.requestJson('/api/cluster/workers', {cache: 'no-store', page: 'main'});
        const workers = Array.isArray(payload.workers) ? payload.workers : [];
        window.clusterWorkersSnapshot = {workers, loadedAt: Date.now()};
        return workers;
    }

    async function initialize() {
        if (initializePromise) return initializePromise;
        initializePromise = initializeFromServer();
        return initializePromise;
    }

    async function readInitialContext() {
        const read = () => window.GmsApi.requestJson('/api/users/workspace-context', {
            page: 'main', cache: 'no-store', timeoutMs: 10000,
        });
        try {
            return await read();
        } catch (error) {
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
                window.GmsApi.requestJson('/api/cluster/status', {cache: 'no-store', timeoutMs: 10000, page: 'main'}).catch(() => null),
            ]);
            if (clusterStatus) {
                localWorkerId = String(clusterStatus.local_worker_id || localWorkerId);
                knownWorkerIds.clear();
                knownWorkerIds.add(localWorkerId);
                if (Array.isArray(clusterStatus.workers)) {
                    clusterStatus.workers.forEach(worker => {
                        const id = String(worker?.id || '').trim();
                        if (id) knownWorkerIds.add(id);
                    });
                    window.clusterWorkersSnapshot = {
                        workers: clusterStatus.workers,
                        loadedAt: Date.now(),
                    };
                }
            }
            if (!payload?.data?.context) throw new Error('服务端未返回已保存的工作区模式');
            context = normalize(payload.data.context);
        } catch (error) {
            // The context load is what decides whether a 401 is a lapsed
            // session: surface the login layer before the mode is reported
            // unavailable, so the page does not settle on the error label.
            if (error?.status === 401 && typeof window.showAuthGate === 'function') {
                window.showAuthGate(false);
            }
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

    function sourcePageForWindow(source) {
        return Object.keys(EMBEDDED_FRAMES).find(page => frameForPage(page)?.contentWindow === source) || '';
    }

    window.GmsResources.listen(window, 'message', event => {
        if (event.origin !== window.location.origin || !event.data || typeof event.data !== 'object') return;
        // Static architecture and the external Assistant boot shell only
        // report layout readiness; do not expose private business context.
        const layoutOnlyFrame = ['architecture-iframe', 'gms-assistant-frame']
            .map(id => document.getElementById(id))
            .find(frame => frame && frame.contentWindow === event.source);
        if (layoutOnlyFrame) {
            if (event.data.type === 'embedded-surface-ready') window.markLazyFrameReady?.(layoutOnlyFrame);
            return;
        }
        const page = sourcePageForWindow(event.source);
        if (!page) return;
        if (event.data.type === 'embedded-header-painted') {
            window.markLazyFrameHeaderPainted?.(frameForPage(page));
        } else if (event.data.type === 'embedded-surface-ready') {
            window.markLazyFrameReady?.(frameForPage(page));
            deliverPendingNavigation(page);
        } else if (event.data.type === 'workspace-context-request') {
            postToFrame(page);
            postVisibilityToFrame(page);
        } else if (event.data.type === 'workspace-context-update') {
            update(event.data.context || {}, {source: page});
        } else if (event.data.type === 'workspace-navigate' && event.data.page) {
            navigate(String(event.data.page), event.data.context || {});
        }
    });

    Object.entries(EMBEDDED_FRAMES).forEach(([page, id]) => {
        window.GmsResources.listen(window, 'DOMContentLoaded', () => {
            document.getElementById(id)?.addEventListener('load', () => {
                postToFrame(page);
                postVisibilityToFrame(page);
            });
        }, {once: true});
    });

    window.GmsWorkspace = Object.freeze({
        ready, get: snapshot, update, navigate, postToFrame,
        get initialized() { return initialized; },
        initialize, setActivePage, loadClusterStatus,
        loadClusterWorkers,
        localWorkerId: () => localWorkerId,
        // 供 Cluster Status 加载方在拿到真实 local_worker_id 后回填；
        // 传入空值时保留当前值（初始默认仅作为 Cluster Status 加载前的
        // fallback，不允许其它调用点硬编码具体 Worker ID）。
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
