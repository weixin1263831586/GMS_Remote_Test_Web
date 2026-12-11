/* Shared workspace tab keyboard navigation and focused-tab visibility. */
(() => {
    function isTabNavigationKey(key) {
        return ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(key);
    }
    function hasModal() {
        return Array.from(document.querySelectorAll('dialog[open], [role="dialog"][aria-modal="true"]'))
            .some(node => {
                // Animated drawers may retain a layout box while closed.
                // Respect the modal lifecycle's semantic visibility, including
                // inactive dialogs in a stack, before checking rendered geometry.
                if (node.closest('[hidden], [inert], [aria-hidden="true"]')) return false;
                return node.getClientRects().length > 0 && getComputedStyle(node).visibility === 'visible';
            });
    }
    const primarySelector = '.workspace-header .workspace-tabs[role="tablist"]';
    function primaryRow() { return document.querySelector(primarySelector); }
    function available(tab) {
        return !tab.disabled && !tab.closest('[hidden], [inert], [aria-hidden="true"]')
            && tab.getAttribute('aria-disabled') !== 'true' && tab.getClientRects().length > 0
            && getComputedStyle(tab).visibility === 'visible';
    }
    function activePrimaryTab() {
        return Array.from(primaryRow()?.querySelectorAll(':scope > [role="tab"][aria-selected="true"]') || [])
            .find(available) || null;
    }
    function navigationEvent(event) {
        return !event.defaultPrevented && !event.altKey && !event.ctrlKey && !event.metaKey
            && !event.shiftKey && !event.isComposing && !hasModal()
            && !event.target?.closest?.('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="separator"], [inert]');
    }
    function step(key, candidates, activate, {fallbackToActive = false, beforeActivate, preferActive = false} = {}) {
        if (!isTabNavigationKey(key)) return false;
        const tabs = Array.from(candidates).filter(available);
        if (!tabs.length) return false;
        let index = preferActive ? -1 : tabs.indexOf(document.activeElement);
        if (index < 0 && fallbackToActive) index = tabs.findIndex(tab => tab.getAttribute('aria-selected') === 'true' || tab.classList.contains('active'));
        if (index < 0) return false;
        const next = tabs[key === 'Home' ? 0 : key === 'End' ? tabs.length - 1 : (index + (key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
        beforeActivate?.();
        next.focus({preventScroll: true});
        const replacement = activate(next);
        if (replacement instanceof HTMLElement && replacement.isConnected) replacement.focus({preventScroll: true});
        return true;
    }
    function navigate(event, candidates, activate, {fallbackToActive = false} = {}) {
        if (!navigationEvent(event)) return false;
        return step(event.key, candidates, activate, {fallbackToActive, beforeActivate: () => event.preventDefault()});
    }

    function primaryTarget(target, row = primaryRow()) {
        return target === document.body || target === document.documentElement
            || !!(row && target?.matches?.('[role="tab"]') && target.parentElement === row && available(target));
    }
    // One policy for all primary workspace tabs, including dynamic sessions.
    // Keyboard activation follows the same click path as pointer activation.
    function navigatePrimary(key, {fromShell = false} = {}) {
        if (!isTabNavigationKey(key) || hasModal()) return false;
        const row = primaryRow();
        if (!row || row.closest('[inert]')) return false;
        const focused = document.activeElement;
        const externalFocus = fromShell && !document.hasFocus();
        if (!externalFocus && !primaryTarget(focused, row)) return false;
        const focusedTab = focused?.parentElement === row && focused.matches('[role="tab"]');
        if ((key === 'Home' || key === 'End') && !focusedTab) return false;
        const tabs = row.querySelectorAll(':scope > [role="tab"]');
        if (Array.from(tabs).filter(available).length < 2) return false;
        return step(key, tabs, tab => tab.click(), {fallbackToActive: true, preferActive: externalFocus});
    }
    function handlePrimaryKeydown(event, onSidebarArrow) {
        if (!navigationEvent(event) || !primaryTarget(event.target)) return false;
        if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
            if (!onSidebarArrow) return false;
            event.preventDefault();
            onSidebarArrow(event.key);
            return true;
        }
        if (!navigatePrimary(event.key)) return false;
        event.preventDefault();
        return true;
    }
    function revealTab(tab) {
        const row = tab?.parentElement;
        if (!row || !available(tab)) return;
        const bounds = row.getBoundingClientRect();
        const target = tab.getBoundingClientRect();
        if (target.left < bounds.left) row.scrollLeft += target.left - bounds.left;
        else if (target.right > bounds.right) row.scrollLeft += target.right - bounds.right;
    }
    // Programmatic selection (e.g. profile restore) may update the selected
    // tab, but may only transfer focus if the tab row already owns it.
    function reconcileSelection(row = primaryRow()) {
        if (!row) return;
        const tabs = Array.from(row.querySelectorAll(':scope > [role="tab"]'));
        const selected = tabs.find(tab => tab.getAttribute('aria-selected') === 'true');
        tabs.forEach(tab => { tab.tabIndex = tab === selected ? 0 : -1; });
        if (!selected || !available(selected) || hasModal()) return;
        if (tabs.includes(document.activeElement) && document.activeElement !== selected) {
            selected.focus({preventScroll: true});
        }
        revealTab(selected);
    }
    function bind(row, activate = tab => tab.click()) {
        if (!row || row.dataset.workspaceKeyboardBound === 'true') return;
        row.dataset.workspaceKeyboardBound = 'true';
        row.addEventListener('keydown', event => navigate(event, row.querySelectorAll(':scope > [role="tab"]'), activate));
    }
    window.GmsResources.listen(document, 'focusin', event => {
        const tab = event.target.closest('.workspace-tabs > .workspace-tab');
        if (!tab) return;
        revealTab(tab);
    });
    /* Use one close target and Delete behavior for file and console sessions.
       The caller owns session disposal and returns the live focus target. */
    function appendClosable(tab, {label, title, onClose}) {
        const caption = tab.querySelector('.workspace-file-tab-label') || document.createElement('span');
        caption.className = 'workspace-file-tab-label';
        caption.textContent = label;
        const close = tab.querySelector('.workspace-file-tab-close') || document.createElement('span');
        close.className = 'workspace-file-tab-close';
        close.textContent = '×';
        close.title = title + '（Delete）';
        close.setAttribute('aria-hidden', 'true');
        tab.setAttribute('aria-keyshortcuts', 'Delete');
        const requestClose = event => {
            event.preventDefault();
            event.stopPropagation();
            onClose()?.focus({preventScroll: true});
        };
        close.addEventListener('click', requestClose);
        tab.addEventListener('keydown', event => {
            if (event.key === 'Delete' && !event.defaultPrevented && !event.altKey &&
                !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.isComposing) requestClose(event);
        });
        if (!caption.parentElement) tab.append(caption);
        if (!close.parentElement) tab.append(close);
        return {caption, close};
    }
    // Rehydrate a declared dynamic collection without opening resources. The
    // owner later reconciles these nodes with authorized server results.
    function restoreCollection(group) {
        const data = group.dataset;
        const saved = window.GmsPageRefresh.tabs.readState(data.collectionStateKey, {
            session: true, reset: {[data.collectionViewField]: data.collectionDefaultView}
        });
        const keys = Array.isArray(saved[data.collectionKeysField])
            ? [...new Set(saved[data.collectionKeysField].filter(key => typeof key === 'string' && key).slice(0, Number(data.collectionLimit) || 12))]
            : [];
        const activeKey = saved[data.collectionActiveField];
        const active = saved[data.collectionViewField] === data.collectionItemView && keys.includes(activeKey);
        const template = group.querySelector('template');
        const first = group.querySelector('[role="tab"]');
        const choose = (tab, selected) => {
            tab.classList.toggle('active', selected);
            tab.setAttribute('aria-selected', String(selected));
            tab.tabIndex = selected ? 0 : -1;
        };
        choose(first, !active);
        keys.forEach((key, index) => {
            const tab = template.content.firstElementChild.cloneNode(true);
            tab.dataset[data.collectionKeyAttribute || 'collectionKey'] = key;
            tab.dataset.collectionPending = 'true';
            tab.querySelector('.workspace-file-tab-label').textContent = data.collectionLabel + (index + 1);
            choose(tab, active && key === activeKey);
            template.before(tab);
        });
        const view = active ? data.collectionItemView : data.collectionDefaultView;
        const surface = group.closest('main');
        surface?.querySelectorAll('[data-collection-view]').forEach(node => {
            node.hidden = node.dataset.collectionView !== view;
        });
        group.inert = keys.length > 0;
        surface?.querySelectorAll('[data-collection-actions]').forEach(node => { node.inert = keys.length > 0; });
        return {keys, view, activeKey: active ? activeKey : ''};
    }
    const initialCollections = new WeakMap();
    document.querySelectorAll('[data-collection-state-key]').forEach(group => {
        initialCollections.set(group, restoreCollection(group));
    });
    window.GmsWorkspaceTabs = Object.freeze({navigate, bind, appendClosable, navigatePrimary, handlePrimaryKeydown, activePrimaryTab, reconcileSelection, hasModal,
        initialCollection: group => initialCollections.get(group)});
})();
