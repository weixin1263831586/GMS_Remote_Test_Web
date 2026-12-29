// Shared lifecycle policy; each document keeps exactly one visibility owner.
(function () {
    'use strict';
    let sequence = 0;
    const queues = new Map();
    const requests = new WeakMap();
    const minimizedWindows = new Map();

    function nextId(prefix) {
        let id;
        do { id = prefix + '-' + (++sequence); } while (document.getElementById(id));
        return id;
    }

    function findGroup(group) {
        return Array.from(document.querySelectorAll('[data-modal-group]'))
            .find(modal => modal.dataset.modalGroup === group) || null;
    }

    function mount(modal, {group, close} = {}) {
        if (!modal.id) throw new Error('Dynamic modal must have an id');
        const existing = document.getElementById(modal.id);
        if (existing && existing !== modal) throw new Error('Duplicate modal id: ' + modal.id);
        if (group) {
            for (const previous of document.querySelectorAll('[data-modal-group]')) {
                if (previous !== modal && previous.dataset.modalGroup === group) close(previous.id);
            }
            modal.dataset.modalGroup = group;
        }
        if (!modal.isConnected) document.body.appendChild(modal);
        return modal;
    }

    function applyStack(modals, base, step) {
        const top = modals.length - 1;
        modals.forEach((modal, index) => {
            modal.style.zIndex = String(base + index * step);
            if (index !== top && document.activeElement && modal.contains(document.activeElement)) {
                document.activeElement.blur?.();
            }
            modal.inert = index !== top;
            modal.setAttribute('role', modal.getAttribute('role') || 'dialog');
            modal.setAttribute('aria-hidden', index === top ? 'false' : 'true');
            if (index === top) modal.setAttribute('aria-modal', 'true');
            else modal.removeAttribute('aria-modal');
        });
    }

    // Each async reader captures its own generation. Closing or reopening
    // a static dialog invalidates the previous generation, even for the same record.
    function beginRequest(modal) {
        const token = Symbol();
        requests.set(modal, token);
        return token;
    }

    function requestToken(modal) {
        return requests.get(modal);
    }

    function isCurrentRequest(modal, token) {
        return Boolean(token && modal && modal.isConnected && requests.get(modal) === token);
    }

    function invalidateRequests(modal) {
        if (modal) requests.delete(modal);
    }

    function syncBackgroundInert(modals, owned, exempt = () => false) {
        const roots = new Set();
        for (const modal of modals) {
            let node = modal;
            while (node?.parentElement && node.parentElement !== document.body) node = node.parentElement;
            if (node?.parentElement === document.body) roots.add(node);
        }
        for (const node of owned) {
            if (!modals.length || roots.has(node) || !node.isConnected) {
                node.inert = false;
                owned.delete(node);
            }
        }
        if (!modals.length) return;
        for (const child of document.body.children) {
            if (roots.has(child) || owned.has(child) || child.inert || exempt(child)
                || ['SCRIPT', 'STYLE', 'LINK', 'TEMPLATE', 'NOSCRIPT'].includes(child.tagName)) continue;
            child.inert = true;
            owned.add(child);
        }
    }

    const FOCUSABLE_SELECTOR = [
        '[autofocus]',
        'input:not([disabled]):not([type="hidden"])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        'button:not([disabled])',
        '[href]',
        '[contenteditable="true"]',
        '[tabindex]:not([tabindex="-1"])'
    ].join(', ');

    function isVisibleFocusTarget(element) {
        if (!element || element.disabled || element.hidden
            || element.getAttribute('tabindex') === '-1'
            || element.getAttribute('aria-hidden') === 'true'
            || element.getAttribute('aria-disabled') === 'true'
            || element.closest('[hidden], [inert]')) return false;
        const view = element.ownerDocument?.defaultView || window;
        const style = view.getComputedStyle(element);
        return style.display !== 'none' && style.visibility !== 'hidden'
            && element.getClientRects().length > 0;
    }

    function isCloseControl(element) {
        const action = (element.getAttribute('data-click') || '') + ' ' + (element.getAttribute('data-action') || '');
        const text = String(element.textContent || '').trim();
        return element.classList.contains('modal-close')
            || element.getAttribute('aria-label') === '关闭'
            || text === '×' || text === '关闭' || /close|hide|remove/i.test(action);
    }

    function initialFocusTarget(modal, selector = FOCUSABLE_SELECTOR) {
        const first = query => Array.from(modal.querySelectorAll(query)).find(isVisibleFocusTarget);
        return first('[data-modal-initial-focus]') || first('[autofocus]')
            || first('input:not([type="hidden"]), select, textarea, [contenteditable="true"]')
            || Array.from(modal.querySelectorAll(selector)).find(el => isVisibleFocusTarget(el) && !isCloseControl(el))
            || null;
    }

    function trapFocus(event, modal, selector = FOCUSABLE_SELECTOR, fallback = () => modal.focus({preventScroll: true})) {
        if (event.key !== 'Tab' || event.defaultPrevented || !modal) return;
        const controls = Array.from(modal.querySelectorAll(selector)).filter(isVisibleFocusTarget);
        if (!controls.length) {
            event.preventDefault();
            fallback();
            return;
        }
        const active = document.activeElement;
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && (!modal.contains(active) || active === first)) {
            event.preventDefault();
            last.focus({preventScroll: true});
        } else if (!event.shiftKey && (!modal.contains(active) || active === last)) {
            event.preventDefault();
            first.focus({preventScroll: true});
        }
    }

    // The document owner controls visibility; the shared lifecycle retains window state.
    function hostMinimizedDock() {
        try {
            if (window.parent && window.parent !== window && window.parent.document) {
                return window.parent.document.querySelector('.modal-minimized-dock') || null;
            }
        } catch (_) {}
        return null;
    }

    function activateEmbeddedHostPage() {
        try {
            const page = window.frameElement?.closest?.('.page-content[id^="page-"]');
            if (page && !page.classList.contains('active') && typeof window.parent?.switchPage === 'function') {
                window.parent.switchPage(page.id.slice('page-'.length));
            }
        } catch (_) {}
    }

    let hostUnloadCleanupBound = false;

    function cleanupHostMinimizedProxiesOnUnload() {
        for (const state of minimizedWindows.values()) {
            try { state?.proxy?.remove(); } catch (_) {}
        }
        minimizedWindows.clear();
    }

    function mountHostMinimizedChip(id, chip) {
        const hostDock = hostMinimizedDock();
        if (!hostDock || hostDock.ownerDocument === document) return null;
        if (!hostUnloadCleanupBound) {
            hostUnloadCleanupBound = true;
            window.addEventListener('pagehide', cleanupHostMinimizedProxiesOnUnload);
        }
        const hostDoc = hostDock.ownerDocument;
        hostDock.querySelectorAll(`[data-embedded-minimized-for="${id}"]`).forEach(node => node.remove());
        const proxy = hostDoc.importNode(chip, true);
        proxy.removeAttribute('id');
        proxy.setAttribute('data-embedded-minimized-for', id);
        proxy.querySelectorAll('[id]').forEach(el => el.removeAttribute('id'));
        const localButtons = Array.from(chip.querySelectorAll('button'));
        const proxyButtons = Array.from(proxy.querySelectorAll('button'));
        proxyButtons.forEach((button, index) => {
            button.removeAttribute('data-click');
            const localButton = localButtons[index];
            if (!localButton) return;
            button.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                if (!isCloseControl(localButton)) activateEmbeddedHostPage();
                localButton.click();
            });
        });
        proxy.__dismissEmbeddedMinimized = () => {
            const closeButton = localButtons.find(isCloseControl);
            if (closeButton) closeButton.click();
            else clearMinimized(id);
        };
        proxy.style.display = 'flex';
        hostDock.appendChild(proxy);
        return proxy;
    }

    function dismissHostMinimizedProxies() {
        document.querySelectorAll('.modal-minimized-dock > .modal-minimized-chip[data-embedded-minimized-for]')
            .forEach(proxy => {
                try {
                    if (typeof proxy.__dismissEmbeddedMinimized === 'function') {
                        proxy.__dismissEmbeddedMinimized();
                    } else {
                        proxy.remove();
                    }
                } catch (_) {
                    proxy.remove();
                }
            });
    }

    function minimizedChip(id) {
        return Array.from(document.querySelectorAll('.modal-minimized-chip[data-modal-for]'))
            .find(chip => chip.dataset.modalFor === id) || null;
    }

    function setMinimizedTitle(id, message) {
        const targets = [minimizedChip(id), minimizedWindows.get(id)?.proxy].filter(Boolean);
        for (const target of targets) {
            const title = target.querySelector('.modal-minimized-title');
            if (title) {
                title.textContent = message || '';
                title.title = message || '';
            }
        }
    }

    function isMinimized(id) {
        return minimizedWindows.has(id);
    }

    function minimizedIds() {
        return Array.from(minimizedWindows.keys());
    }

    function minimizedOrigin(id) {
        return minimizedWindows.get(id)?.origin || null;
    }

    function clearMinimized(id) {
        const state = minimizedWindows.get(id);
        const chip = minimizedChip(id);
        const proxy = state?.proxy || null;
        if (state) {
            state.dockHadFocus = Boolean(
                chip?.contains(document.activeElement)
                || proxy?.contains(proxy.ownerDocument?.activeElement)
            );
        }
        if (chip) chip.style.display = 'none';
        if (proxy) proxy.remove();
        minimizedWindows.delete(id);
        return state;
    }

    // Call after the owner shows the DOM: Chromium ignores scroll writes on
    // display:none descendants. Only explicit restore keeps the old snapshot.
    function prepareWindowOpen(id, restoring = false) {
        if (!isMinimized(id)) return false;
        if (restoring) return true;
        const state = clearMinimized(id);
        const modal = document.getElementById(id);
        invalidateRequests(modal);
        for (const {el} of state.scroll) {
            if (el.isConnected && (el === modal || modal?.contains(el))) {
                el.scrollTop = 0;
                el.scrollLeft = 0;
            }
        }
        return false;
    }

    // A background completion must not steal focus from another window
    // or a form the user is editing. Only a focused dock may return focus.
    function shouldRestoreClosedWindowFocus(minimized) {
        return !minimized || minimized.dockHadFocus;
    }

    function hasVisibleDialog() {
        return Boolean(document.querySelector('.modal.show, .modal-backdrop.show, .password-backdrop, dialog[open]'));
    }

    function minimizeWindow(id, {hide, message, origin = null} = {}) {
        const modal = document.getElementById(id);
        const chip = minimizedChip(id);
        if (!modal?.classList.contains('show') || !chip || isMinimized(id) || typeof hide !== 'function') return false;
        const focus = modal.contains(document.activeElement) ? document.activeElement : null;
        const scroll = [modal, ...modal.querySelectorAll('*')]
            .filter(el => el.scrollTop || el.scrollLeft)
            .map(el => ({el, top: el.scrollTop, left: el.scrollLeft}));
        const state = {focus, scroll, origin, proxy: null};
        minimizedWindows.set(id, state);
        if (message !== undefined) setMinimizedTitle(id, message);
        try {
            hide();
        } catch (error) {
            clearMinimized(id);
            throw error;
        }
        if (modal.classList.contains('show') || !isMinimized(id)) {
            clearMinimized(id);
            return false;
        }
        const proxy = mountHostMinimizedChip(id, chip);
        if (proxy) {
            state.proxy = proxy;
            chip.style.display = 'none';
        } else {
            chip.style.display = 'flex';
        }
        const visibleChip = proxy || chip;
        if (!hasVisibleDialog()) {
            const control = Array.from(visibleChip.querySelectorAll('button')).find(isVisibleFocusTarget);
            control?.focus({preventScroll: true});
        }
        return true;
    }

    // Restore only after the owner reopens the original DOM. No close callback runs on minimize.
    function finishMinimizedRestore(id) {
        const modal = document.getElementById(id);
        if (!modal?.classList.contains('show')) return false;
        const state = clearMinimized(id);
        if (!state) return false;
        for (const {el, top, left} of state.scroll) {
            if (el.isConnected && (el === modal || modal.contains(el))) {
                el.scrollTop = top;
                el.scrollLeft = left;
            }
        }
        if (state.focus && modal.contains(state.focus) && isVisibleFocusTarget(state.focus)) {
            state.focus.focus({preventScroll: true});
            return true;
        }
        return false;
    }

    function openNative(dialog) {
        if (!dialog.open) dialog.showModal();
    }

    function closeNative(dialog) {
        if (dialog.open) dialog.close();
    }

    // Duplicate requests cancel rather than sharing one answer or credential.
    // Independent requests are presented in order.
    function serialize(channel, key, start, duplicateValue, onDuplicate) {
        let state = queues.get(channel);
        if (!state) {
            state = {active: false, keys: new Set(), pending: []};
            queues.set(channel, state);
        }
        if (state.keys.has(key)) {
            if (onDuplicate) onDuplicate();
            return Promise.resolve(duplicateValue);
        }
        state.keys.add(key);
        return new Promise((resolve, reject) => {
            state.pending.push({key, start, resolve, reject});
            function pump() {
                if (state.active) return;
                const item = state.pending.shift();
                if (!item) { queues.delete(channel); return; }
                state.active = true;
                Promise.resolve().then(item.start).then(
                    value => settle(true, value),
                    error => settle(false, error)
                );
                function settle(ok, value) {
                    state.keys.delete(item.key);
                    state.active = false;
                    if (ok) item.resolve(value); else item.reject(value);
                    pump();
                }
            }
            pump();
        });
    }

    window.addEventListener('pagehide', () => {
        for (const state of minimizedWindows.values()) {
            try { state.proxy?.remove(); } catch (_) {}
        }
    });

    window.ModalLifecycle = Object.freeze({
        FOCUSABLE_SELECTOR,
        nextId, findGroup, mount, applyStack, serialize,
        beginRequest, requestToken, isCurrentRequest, invalidateRequests,
        syncBackgroundInert, isVisibleFocusTarget, initialFocusTarget, isCloseControl,
        trapFocus, openNative, closeNative,
        setMinimizedTitle, isMinimized, minimizedIds, minimizedOrigin, clearMinimized,
        prepareWindowOpen, minimizeWindow, finishMinimizedRestore,
        dismissHostMinimizedProxies, shouldRestoreClosedWindowFocus
    });
})();
