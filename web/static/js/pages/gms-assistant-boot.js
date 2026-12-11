/* Local GMS Assistant layout is independent of its upstream SPA. */
(function () {
    'use strict';
    const boot = document.getElementById('assistant-boot');
    const text = document.getElementById('assistant-boot-text');
    const retry = document.getElementById('assistant-boot-retry');
    let frame = document.getElementById('assistant-upstream-frame');
    let controller = null;

    function start() {
        controller?.abort();
        controller = new AbortController();
        const signal = controller.signal;
        const next = frame.cloneNode(false);
        next.removeAttribute('src');
        frame.replaceWith(next);
        frame = next;
        boot.classList.remove('done', 'error');
        retry.hidden = true;
        text.textContent = '正在连接 GMS 助手…';
        const task = new Promise((resolve, reject) => {
            let timer = null;
            function finish(error) {
                clearTimeout(timer);
                next.removeEventListener('load', loaded);
                next.removeEventListener('error', failed);
                signal.removeEventListener('abort', cancelled);
                if (error) reject(error);
                else resolve();
            }
            function failed() { finish(new Error('GMS 助手服务暂不可用（未配置或上游无响应）')); }
            function cancelled() { finish(new DOMException('Cancelled', 'AbortError')); }
            function loaded() {
                try {
                    const doc = next.contentDocument;
                    if (!doc || doc.URL === 'about:blank') return;
                    const raw = doc.body?.textContent || '';
                    let payload = null;
                    try { payload = JSON.parse(raw); } catch (_) {}
                    if (payload?.boot_error === true) { failed(); return; }
                    // The upstream document loaded; this is not a guarantee
                    // that every SPA API request or model is ready.
                    finish();
                } catch (_) { failed(); }
            }
            next.addEventListener('load', loaded);
            next.addEventListener('error', failed);
            signal.addEventListener('abort', cancelled, {once: true});
            timer = setTimeout(failed, 20000);
            next.src = next.dataset.src;
        });
        const tracked = window.GmsEmbeddedWorkspace?.trackInitialData?.(task) || task;
        tracked.then(() => {
            if (!signal.aborted) boot.classList.add('done');
        }, error => {
            if (signal.aborted) return;
            next.removeAttribute('src');
            boot.classList.add('error');
            text.textContent = error.message;
            retry.hidden = false;
        });
    }

    retry.addEventListener('click', start);
    window.addEventListener('pagehide', () => controller?.abort());
    // embedded-workspace.js owns the ready handshake; run standalone when it failed to load.
    window.GmsEmbeddedWorkspace?.markReady?.();
    start();
})();
