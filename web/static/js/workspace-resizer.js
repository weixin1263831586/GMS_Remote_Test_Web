/* Shared navigation splitter. Width is scoped to each workspace and never persisted. */
(() => {
    const widthToken = '--ui-workspace-navigation-width';
    const initialized = new WeakSet();

    function bind(layout) {
        const handle = layout.querySelector(':scope > .ui-workspace-resizer');
        const navigation = layout.querySelector(':scope > .ui-workspace-panel');
        if (!handle || !navigation || initialized.has(layout)) return;
        initialized.add(layout);
        const defaultWidth = parseFloat(getComputedStyle(layout).getPropertyValue(widthToken)) || 250;
        const maximumWidth = () => Math.max(defaultWidth, Math.min(620, Math.floor(layout.clientWidth * .5)));
        let requestedWidth = null;
        let drag = null;

        function apply() {
            const maximum = maximumWidth();
            const width = requestedWidth === null ? defaultWidth
                : Math.round(Math.max(defaultWidth, Math.min(maximum, requestedWidth)));
            if (requestedWidth === null) layout.style.removeProperty(widthToken);
            else layout.style.setProperty(widthToken, width + 'px');
            handle.setAttribute('aria-valuemin', String(defaultWidth));
            handle.setAttribute('aria-valuemax', String(maximum));
            handle.setAttribute('aria-valuenow', String(width));
        }
        function setWidth(width) {
            requestedWidth = width === null ? null : Math.max(defaultWidth, Math.min(maximumWidth(), width));
            apply();
        }
        function stop(pointerId) {
            if (!drag || drag.id !== pointerId) return;
            drag = null;
            layout.classList.remove('is-resizing');
            if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId);
        }
        const visible = () => handle.getClientRects().length > 0 && layout.clientWidth > 0;

        handle.addEventListener('pointerdown', event => {
            if (event.button !== 0 || drag || !visible()) return;
            event.preventDefault();
            handle.focus({preventScroll: true});
            drag = {id: event.pointerId, x: event.clientX, width: navigation.getBoundingClientRect().width};
            handle.setPointerCapture(event.pointerId);
            layout.classList.add('is-resizing');
        });
        handle.addEventListener('pointermove', event => {
            if (drag?.id === event.pointerId) setWidth(drag.width + event.clientX - drag.x);
        });
        for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
            handle.addEventListener(type, event => stop(event.pointerId));
        }
        handle.addEventListener('dblclick', () => setWidth(null));
        handle.addEventListener('keydown', event => {
            if (!visible()) return;
            const width = navigation.getBoundingClientRect().width;
            if (event.key === 'ArrowRight') setWidth(width + 16);
            else if (event.key === 'ArrowLeft') setWidth(width - 16);
            else if (event.key === 'Home') setWidth(null);
            else if (event.key === 'End') setWidth(maximumWidth());
            else return;
            event.preventDefault();
        });
        const ro = new ResizeObserver(() => {
            if (!visible()) {
                if (drag) stop(drag.id);
                return;
            }
            apply();
        });
        window.GmsResources.observe(ro, layout);
        apply();
    }

    // The shell includes all workspace templates before this deferred script runs.
    document.querySelectorAll('.ui-workspace-resizable').forEach(bind);
})();
