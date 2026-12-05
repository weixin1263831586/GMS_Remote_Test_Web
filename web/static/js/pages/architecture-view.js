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
    const STORAGE_KEY = 'gms_architecture_view';
    const tabs = Array.from(document.querySelectorAll('.arch-tab'));
    const panes = Array.from(document.querySelectorAll('[data-arch-pane]'));
    function showArch(name, persist) {
        if (!panes.some((pane) => pane.dataset.archPane === name)) name = 'platform';
        tabs.forEach((tab) => {
            const active = tab.dataset.arch === name;
            tab.classList.toggle('active', active);
            tab.setAttribute('aria-selected', active ? 'true' : 'false');
            tab.tabIndex = active ? 0 : -1;
        });
        panes.forEach((pane) => {
            const active = pane.dataset.archPane === name;
            pane.hidden = !active;
        });
        const activeTab = tabs.find(tab => tab.dataset.arch === name);
        const strip = activeTab?.parentElement;
        if (strip && activeTab) {
            const outer = strip.getBoundingClientRect(), inner = activeTab.getBoundingClientRect();
            if (inner.left < outer.left) strip.scrollLeft -= outer.left - inner.left;
            else if (inner.right > outer.right) strip.scrollLeft += inner.right - outer.right;
        }
        if (persist === false) return;
        window.gmsPrivateSessionStorage.setItem(STORAGE_KEY, name);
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

    // ←/→ 在视图间循环切换（与其他页面的方向键页面切换习惯一致）；
    // 焦点在表单控件或可编辑区域时让位，不劫持文本编辑光标移动。
    document.addEventListener('keydown', (event) => {
        if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
        if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
        const target = event.target;
        if (target && (['input', 'textarea', 'select'].includes(String(target.tagName).toLowerCase()) || target.isContentEditable)) return;
        const order = tabs.map((tab) => tab.dataset.arch);
        const focused = target instanceof Element ? target.closest('.arch-tab') : null;
        const current = tabs.includes(focused) ? focused : tabs.find(tab => tab.classList.contains('active'));
        const index = order.indexOf(current ? current.dataset.arch : 'platform');
        const delta = event.key === 'ArrowRight' ? 1 : -1;
        const next = order[(index + delta + order.length) % order.length];
        showArch(next);
        const activeTab = tabs.find((tab) => tab.dataset.arch === next);
        if (activeTab) activeTab.focus({ preventScroll: true });
        event.preventDefault();
    });

    // The shared browser-session runtime consumes the one-shot hard-refresh
    // marker and removes arch from the URL before this deferred script runs.
    // Persist the reset so a subsequent ordinary F5 cannot restore the old tab.
    const first = tabs[0]?.dataset.arch || 'platform';
    if (window.gmsForceFirstTab) {
        showArch(first);
    } else {
        const requested = new URLSearchParams(window.location.search).get('arch');
        const saved = window.gmsPrivateSessionStorage.getItem(STORAGE_KEY);
        const valid = name => tabs.some(tab => tab.dataset.arch === name)
            && panes.some(pane => pane.dataset.archPane === name);
        showArch(valid(requested) ? requested : valid(saved) ? saved : first);
    }
    window.GmsEmbeddedWorkspace.markReady();
})();
