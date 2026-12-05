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
        ? headerScript.previousElementSibling : null;

    let surfaceReadySent = false;
    function markReady() {
        if (surfaceReadySent) return;
        surfaceReadySent = true;
        if (earlyHeader) earlyHeader.inert = false;
        document.documentElement.dataset.layoutState = 'ready';
        send('embedded-surface-ready');
    }

    // Data settlement is observational; it never gates revealing the layout.
    // Business loaders keep their own errors, cancellation and retry semantics.
    let initialDataGeneration = 0;
    let disposed = false;
    function trackInitialData(task) {
        const generation = ++initialDataGeneration;
        const root = document.documentElement;
        if (!disposed) root.dataset.initialDataState = 'loading';
        const finish = state => {
            if (!disposed && generation === initialDataGeneration) {
                root.dataset.initialDataState = state;
            }
        };
        return Promise.resolve(task).then(value => {
            finish('settled');
            return value;
        }, error => {
            finish(error?.name === 'AbortError' ? 'cancelled' : 'error');
            throw error;
        });
    }
    window.addEventListener('pagehide', event => {
        if (event.persisted) return;
        disposed = true;
        document.documentElement.dataset.layoutState = 'disposed';
        document.documentElement.dataset.initialDataState = 'disposed';
    }, {once: false});

    let activeView = '';
    // Use the same keyed request registry as Shell report/APK workspaces.
    let viewRequests;
    function cancelViewRequests() {
        viewRequests?.cancelAll();
    }
    function activateView(view) {
        if (activeView === view) return;
        cancelViewRequests();
        activeView = view;
    }
    function beginViewRequest(view, key = view) {
        if (disposed || !isVisible() || (activeView && activeView !== view)) {
            return AbortSignal.abort();
        }
        viewRequests ??= window.gmsCreateRequestScope();
        return viewRequests.begin(key);
    }
    function finishViewRequest(key, signal) {
        viewRequests?.finish(key, signal);
    }
    window.addEventListener('pagehide', cancelViewRequests);
    window.GmsDocumentAbort?.signal.addEventListener('abort', cancelViewRequests, {once: true});

    function isVisible() {
        return parentSurfaceVisible && !document.hidden;
    }

    function dispatchVisibility() {
        if (!isVisible()) cancelViewRequests();
        window.dispatchEvent(new CustomEvent('gms:embedded-visibility', {
            detail: {visible: isVisible()}
        }));
    }

    window.addEventListener('message', event => {
        if (
            event.origin !== window.location.origin
            || event.source !== window.parent
            || !event.data
            || typeof event.data !== 'object'
        ) return;
        if (['workspace-context', 'workspace-context-navigate'].includes(event.data.type)) {
            accept(event.data.context || {}, event.data.type);
        } else if (event.data.type === 'embedded-surface-visibility') {
            const nextVisible = event.data.visible === true;
            if (nextVisible !== parentSurfaceVisible) {
                parentSurfaceVisible = nextVisible;
                dispatchVisibility();
            }
        } else if (event.data.type === 'embedded-focus-active-tab') {
            // 外层侧栏使用上下键切换到此页面时，直接进入当前页签。所有
            // 内嵌看板都以 ARIA tab 暴露当前选中页签，因此无需让各页面
            // 重复实现同一套跨 iframe 焦点逻辑。
            const activeTab = document.querySelector(
                '[role="tab"][aria-selected="true"]:not([disabled])'
            );
            activeTab?.focus({preventScroll: true});
        }
    });

    // 键盘事件不会跨 iframe 冒泡。外层侧栏将焦点交给页签后，仍须把
    // 上下键交还给父页面的侧栏导航；仅在页签自身拥有焦点时转发，避免
    // 影响子页输入框、选择器或终端的原有上下键行为。
    document.addEventListener('keydown', event => {
        if (!['ArrowUp', 'ArrowDown'].includes(event.key)) return;
        const target = event.target;
        if (!(target instanceof Element) || target.getAttribute('role') !== 'tab') return;
        event.preventDefault();
        send('embedded-sidebar-arrow', {key: event.key});
    }, true);

    document.addEventListener('visibilitychange', dispatchVisibility);

    window.GmsEmbeddedWorkspace = Object.freeze({
        ready, get: snapshot, update, navigate, markReady, trackInitialData, activateView, beginViewRequest, finishViewRequest, isVisible
    });
    if (earlyHeader) {
        if (window.gmsForceFirstTab) {
            const tabs = earlyHeader.querySelectorAll('[role="tab"]');
            tabs.forEach((tab, index) => {
                const active = index === 0;
                tab.classList.toggle('active', active);
                tab.setAttribute('aria-selected', String(active));
                tab.tabIndex = active ? 0 : -1;
            });
        }
        // Paint the parsed header while the controls await their handlers.
        earlyHeader.inert = true;
        document.documentElement.dataset.layoutState = 'painted';
        send('embedded-header-painted');
    }
    send('workspace-context-request');
    window.addEventListener('DOMContentLoaded', () => send('workspace-context-request'), {once: true});
})();
