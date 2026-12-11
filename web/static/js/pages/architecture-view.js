/**
 * architecture-view —— 系统架构页多视图切换（平台总览 / USB/IP / AOA / 固件烧写 / 测试闭环 / Agent 诊断 / 统一身份 / 知识协同）。
 *
 * 全站页面 CSP 为 script-src 'self'（bootstrap/application.py 的
 * _STRICT_CSP），架构页脚本必须外置为静态文件加载，不允许 inline <script>。
 * 交互约定与 ATS 页 workflow-tab 一致：tab 行 + active 底线、aria tab 语义、
 * ?arch= URL 参数与公共账号隔离会话存储记忆当前视图；强刷遵循公共首 Tab 标记。
 */
(function () {
    'use strict';
    const group = document.querySelector('.arch-tabs');
    const STORAGE_KEY = group.dataset.tabStateKey;
    const tabs = Array.from(document.querySelectorAll('.arch-tab'));
    const panes = Array.from(document.querySelectorAll('[data-arch-pane]'));
    function showArch(name, persist) {
        if (!panes.some((pane) => pane.dataset.archPane === name)) name = 'platform';
        window.GmsEmbeddedWorkspace?.activateView?.(name);
        window.GmsPageRefresh.tabs.selectMarkup(group, name);
        window.GmsWorkspaceTabs.reconcileSelection(group);
        if (persist === false) return;
        window.GmsPageRefresh.tabs.write(STORAGE_KEY, name);
        try {
            const url = new URL(window.location.href);
            if (name === 'platform') url.searchParams.delete('arch');
            else url.searchParams.set('arch', name);
            window.history.replaceState({}, '', url.toString());
        } catch (_error) {}
    }

    tabs.forEach((tab) => {
        tab.addEventListener('click', () => showArch(tab.dataset.arch));
    });

    // The shared browser-session runtime consumes the one-shot hard-refresh
    // marker and removes arch from the URL before this deferred script runs.
    // Persist the reset so a subsequent ordinary F5 cannot restore the old tab.
    const first = tabs[0]?.dataset.arch || 'platform';
    showArch(group.dataset.tabStateSelected || first);
    window.GmsEmbeddedWorkspace.markReady();
})();
