// Single reveal controller for explicit password-input-wrap fields.
// All actions use the existing CSP-safe act-bridge; no network or storage.
(function () {
    'use strict';
    let active = null;
    let observer = null;

    function setVisible(input, button, visible) {
        input.type = visible ? 'text' : 'password';
        button.classList.toggle('is-visible', visible);
        const label = visible ? '隐藏密码' : '显示密码';
        button.setAttribute('aria-label', label);
        button.title = label;
    }

    function conceal() {
        observer = null;
        if (!active) return;
        const {input, button, release} = active;
        active = null;
        release?.();
        setVisible(input, button, false);
    }

    function concealOutside(event) {
        if (active && !active.input.parentElement?.contains(event.target)) conceal();
    }

    window.togglePasswordVisibility = function (button) {
        const wrap = button.closest('.password-input-wrap');
        const input = wrap?.querySelector(':scope > input');
        if (!input || input.disabled || input.readOnly) return;
        if (active?.input === input) {
            conceal();
            return;
        }
        conceal();
        if (input.type !== 'password') {
            setVisible(input, button, false);
            return;
        }
        setVisible(input, button, true);
        active = {input, button};
        let releaseObserver = null;
        if (observer) {
            observer.disconnect();
            observer = null;
        }
        // Observe only the revealed field's ancestor chain.
        observer = new MutationObserver(() => {
            if (!input.isConnected || !input.getClientRects().length
                    || getComputedStyle(input).visibility !== 'visible'
                    || input.disabled || input.readOnly) conceal();
        });
        observer.observe(input, {attributes: true, attributeFilter: ['disabled', 'readonly']});
        for (let node = wrap; node; node = node.parentElement) {
            observer.observe(node, {
                attributes: true, attributeFilter: ['hidden', 'style', 'class', 'open'],
                childList: true,
            });
        }
        active.release = window.GmsResources.observe(observer);
    };

    const listen = window.GmsResources.listen;
    listen(document, 'pointerdown', concealOutside, true);
    listen(document, 'focusin', concealOutside, true);
    listen(document, 'reset', event => {
        if (active && event.target.contains(active.input)) conceal();
    }, true);
    listen(document, 'submit', event => {
        if (active && event.target.contains(active.input)) conceal();
    }, true);
    listen(document, 'visibilitychange', () => {
        if (document.hidden) conceal();
    });
    listen(window, 'pagehide', conceal);
})();
