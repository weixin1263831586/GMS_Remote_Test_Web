/* Shared xterm font, character-grid initialization and FitAddon mount.
 * Callers own connection, input, scrollback, visibility and disposal. */
(() => {
    'use strict';

    function isAvailable() {
        return typeof window.Terminal === 'function'
            && typeof window.FitAddon?.FitAddon === 'function';
    }

    // xterm 5.3's DOM renderer can cache zero-width glyphs during hidden
    // iframe/viewport measurement. A subsequent render can add an entire
    // cell of spacing even though the configured letterSpacing is zero.
    // Keep this version-specific adapter here, not in business modules.
    function metricRecoveryAddon(mount, fitAddon, scope) {
        let terminal, observer, releaseObserver, renderListener, frame = 0, disposed = false;
        let lastRepair = -Infinity;
        const owner = scope || window.GmsResources.document;
        const events = owner.abortController();
        const {signal} = events;

        function visible() {
            return !document.hidden && mount.isConnected
                && mount.clientWidth > 0 && mount.clientHeight > 0;
        }

        function repair() {
            frame = 0;
            if (disposed || !visible()) return;
            const measure = terminal.element?.querySelector('.xterm-char-measure-element');
            if (!measure?.offsetWidth || !measure.offsetHeight) return;
            // The bundled 5.3 renderer's resize handler remeasures characters,
            // invalidates WidthCache (even if cell dimensions did not change),
            // and refreshes visible rows. It does not reset the terminal buffer.
            const renderService = terminal._core?._renderService;
            if (typeof renderService?.handleDevicePixelRatioChange !== 'function') return;
            lastRepair = performance.now();
            renderService.handleDevicePixelRatioChange();
            fitAddon.fit();
            terminal.refresh(0, terminal.rows - 1);
        }

        function schedule() {
            if (!disposed && !frame) frame = requestAnimationFrame(repair);
        }

        function inspectRender() {
            // Read the DOM renderer's inline compensation (not the requested
            // option). No layout measurement or polling on the normal path.
            const rows = terminal.element?.querySelector('.xterm-rows');
            if (!rows || performance.now() - lastRepair < 500) return;
            const cell = terminal._core?._renderService?.dimensions?.css?.cell?.width;
            if (!(cell > 0)) return;
            const limit = Math.max(1.5, cell * 0.25);
            if (Math.abs(parseFloat(rows.style.letterSpacing) || 0) > limit) {
                schedule();
            }
        }

        return {
            activate(instance) {
                terminal = instance;
                renderListener = terminal.onRender(inspectRender);
                observer = new IntersectionObserver(entries => {
                    if (entries.some(entry => entry.isIntersecting)) schedule();
                });
                releaseObserver = owner.observe(observer, mount);
                const on = (t, e) => owner.listen(t, e, schedule, {signal});
                on(document, 'visibilitychange');
                on(window, 'focus');
                on(window, 'resize');
                on(window, 'gms:embedded-visibility');
                if (document.fonts) on(document.fonts, 'loadingdone');
            },
            dispose() {
                disposed = true;
                events.abort();
                releaseObserver?.();
                releaseObserver = null;
                renderListener?.dispose();
                if (frame) cancelAnimationFrame(frame);
                frame = 0;
            },
        };
    }

    const TERM_THEME_TOKENS = (() => {
        const map = {
            background: '--ui-term-bg',
            foreground: '--ui-term-fg',
            cursor: '--ui-term-cursor',
            cursorAccent: '--ui-term-bg',
            selectionBackground: '--ui-term-selection-bg',
            selectionForeground: '--ui-term-selection-fg',
            selectionInactiveBackground: '--ui-term-selection-inactive-bg',
        };
        for (const name of ['Black', 'Red', 'Green', 'Yellow', 'Blue', 'Magenta', 'Cyan', 'White']) {
            const lower = name.toLowerCase();
            map[lower] = `--ui-ansi-${lower}`;
            map[`bright${name}`] = `--ui-ansi-bright-${lower}`;
        }
        return Object.freeze(map);
    })();

    function theme(overrides = {}) {
        const helper = window.GmsThemeColor;
        if (!helper || typeof helper.resolve !== 'function') {
            throw new Error('GmsThemeColor is unavailable');
        }
        const resolved = {};
        for (const [key, token] of Object.entries(TERM_THEME_TOKENS)) {
            resolved[key] = helper.resolve(token);
        }
        return {...resolved, ...overrides};
    }

    function create(container, options = {}) {
        if (!isAvailable()) throw new Error('xterm or FitAddon is unavailable');
        const {scope, theme: customTheme, ...terminalOptions} = options;
        const fontFamily = getComputedStyle(document.documentElement)
            .getPropertyValue('--ui-type-font-terminal').trim() || 'monospace';
        // Shared settings take precedence over business options.
        const terminal = new window.Terminal({
            ...terminalOptions,
            theme: theme(customTheme || {}),
            fontFamily,
            fontSize: 13,
            fontWeight: '400',
            fontWeightBold: '700',
            letterSpacing: 0,
            lineHeight: 1,
        });
        const mount = document.createElement('div');
        mount.className = 'ui-terminal-mount';
        container.replaceChildren(mount);
        const fitAddon = new window.FitAddon.FitAddon();
        try {
            terminal.loadAddon(fitAddon);
            terminal.open(mount);
            fitAddon.fit();
            terminal.loadAddon(metricRecoveryAddon(mount, fitAddon, scope));
        } catch (error) {
            terminal.dispose();
            mount.remove();
            throw error;
        }
        return {terminal, fitAddon};
    }

    window.GmsTerminalRuntime = Object.freeze({isAvailable, create, theme});
})();
