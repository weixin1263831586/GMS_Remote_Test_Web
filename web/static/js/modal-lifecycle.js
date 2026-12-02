// Shared lifecycle policy; each document keeps exactly one visibility owner.
(function () {
    'use strict';
    let sequence = 0;
    const queues = new Map();
    const requests = new WeakMap();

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

    function isVisibleFocusTarget(element) {
        if (!element || element.disabled || element.hidden
            || element.getAttribute('tabindex') === '-1'
            || element.getAttribute('aria-hidden') === 'true'
            || element.getAttribute('aria-disabled') === 'true'
            || element.closest('[hidden], [inert]')) return false;
        const style = window.getComputedStyle(element);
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

    function initialFocusTarget(modal, selector) {
        const first = query => Array.from(modal.querySelectorAll(query)).find(isVisibleFocusTarget);
        return first('[data-modal-initial-focus]') || first('[autofocus]')
            || first('input:not([type="hidden"]), select, textarea, [contenteditable="true"]')
            || Array.from(modal.querySelectorAll(selector)).find(el => isVisibleFocusTarget(el) && !isCloseControl(el))
            || null;
    }

    function trapFocus(event, modal, selector, fallback = () => modal.focus({preventScroll: true})) {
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

    // Keep custom workspaces' original classes and dimensions; only select the active pane.
    function selectExclusive(panes, active) {
        for (const pane of panes) {
            const visible = pane === active;
            if (!visible && pane.classList.contains('show')) invalidateRequests(pane);
            pane.classList.toggle('show', visible);
            pane.setAttribute('aria-hidden', String(!visible));
        }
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

    window.ModalLifecycle = Object.freeze({
        nextId, findGroup, mount, applyStack, serialize,
        beginRequest, requestToken, isCurrentRequest, invalidateRequests,
        syncBackgroundInert, isVisibleFocusTarget, initialFocusTarget, isCloseControl,
        trapFocus, selectExclusive, openNative, closeNative
    });
})();
