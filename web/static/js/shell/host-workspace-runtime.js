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

const GmsHostWorkspace = Object.freeze({
    signature(state) {
        return JSON.stringify({layout: state.layout, panes: state.panes, maximized: state.maximized});
    },
    invalidatePane(state, index) {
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
