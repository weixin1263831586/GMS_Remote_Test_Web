// One browser identity and request lifetime for the Shell and its workspaces.
(function () {
    const parent = (() => {
        try {
            return window.parent !== window && window.parent.location.origin === location.origin
                ? window.parent : null;
        } catch (_) {
            return null;
        }
    })();
    const documentActor = document.querySelector('meta[name="gms-document-actor"]').content;
    const actor = parent?.gmsExpectedDocumentActor?.() ?? documentActor;
    const encodedActor = encodeURIComponent(actor);
    const accountEvent = 'gms_account_session_changed';
    const lifetime = new AbortController();
    window.GmsDocumentAbort = lifetime;
    window.gmsExpectedDocumentActor = () => actor;

    function reloadIdentity() {
        if (lifetime.signal.aborted) return;
        lifetime.abort();
        if (typeof parent?.gmsReloadIdentity === 'function') {
            parent.gmsReloadIdentity();
        } else {
            window.location.reload();
        }
    }

    window.gmsReloadIdentity = reloadIdentity;
    window.gmsPublishIdentityChange = () => {
        try { localStorage.setItem(accountEvent, String(Date.now()) + ':' + Math.random()); } catch (_) {}
        reloadIdentity();
    };
    window.addEventListener('storage', event => {
        if (event.key === accountEvent) reloadIdentity();
    });
    window.addEventListener('pagehide', () => lifetime.abort());
    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
    });

    function requireActiveDocument() {
        if (lifetime.signal.aborted) throw new DOMException('登录页面已失效', 'AbortError');
    }

    function sameOriginApi(url) {
        return url.origin === location.origin && url.pathname.startsWith('/api/');
    }

    const nativeFetch = window.fetch.bind(window);
    window.fetch = async function (input, init = {}) {
        const url = new URL(input instanceof Request ? input.url : input, location.href);
        if (!sameOriginApi(url)) return nativeFetch(input, init);
        requireActiveDocument();

        const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
        headers.set('X-GMS-Expected-Actor', encodedActor);
        const callerSignal = init.signal ?? (input instanceof Request ? input.signal : null);
        const signal = callerSignal && callerSignal !== lifetime.signal
            ? AbortSignal.any([lifetime.signal, callerSignal]) : lifetime.signal;
        const response = await nativeFetch(input, {...init, headers, signal});
        if (response.headers.get('X-GMS-Identity-Changed') === '1') reloadIdentity();
        requireActiveDocument();
        return response;
    };

    window.gmsOpenApiXhr = function (xhr, method, url) {
        const local = sameOriginApi(new URL(url, location.href));
        if (local) requireActiveDocument();
        xhr.open(method, url);
        if (local) {
            xhr.setRequestHeader('X-GMS-Expected-Actor', encodedActor);
            xhr.addEventListener('readystatechange', () => {
                if (xhr.readyState === XMLHttpRequest.HEADERS_RECEIVED
                        && xhr.getResponseHeader('X-GMS-Identity-Changed') === '1') reloadIdentity();
            });
        }
    };

    const NativeWebSocket = window.WebSocket;
    const documentSockets = new Set();
    const reconnectTimers = new Set();
    window.gmsSocketSessionActive = () => !lifetime.signal.aborted;
    window.gmsSocketCanReconnect = code => !lifetime.signal.aborted && ![1000, 4401, 4403, 4404].includes(code);
    window.gmsScheduleSocketReconnect = (callback, delay) => {
        if (lifetime.signal.aborted) return null;
        const id = setTimeout(() => {
            reconnectTimers.delete(id);
            if (!lifetime.signal.aborted) callback();
        }, delay);
        reconnectTimers.add(id);
        return id;
    };
    window.gmsCancelSocketReconnect = id => {
        clearTimeout(id);
        reconnectTimers.delete(id);
    };
    lifetime.signal.addEventListener('abort', () => {
        for (const socket of documentSockets) {
            if (socket.readyState < NativeWebSocket.CLOSING) socket.close(1000, 'Document session ended');
        }
        documentSockets.clear();
        for (const timer of reconnectTimers) clearTimeout(timer);
        reconnectTimers.clear();
    }, {once: true});
    window.WebSocket = class extends NativeWebSocket {
        constructor(url, protocols) {
            const endpoint = new URL(url, location.href);
            if (endpoint.protocol === 'http:') endpoint.protocol = 'ws:';
            if (endpoint.protocol === 'https:') endpoint.protocol = 'wss:';
            const local = endpoint.host === location.host;
            if (local) {
                requireActiveDocument();
                endpoint.searchParams.set('_gms_actor', actor);
            }
            super(endpoint.href, protocols);
            if (local) {
                documentSockets.add(this);
                this.addEventListener('close', () => documentSockets.delete(this), {once: true});
            }
        }
    };

    window.gmsPrivateStorageKey = key => lifetime.signal.aborted ? null : key + ':' + encodedActor;
    window.gmsReadPrivateStorage = (key, session = false) => {
        const scoped = window.gmsPrivateStorageKey(key);
        try { return scoped ? (session ? sessionStorage : localStorage).getItem(scoped) : null; }
        catch (_) { return null; }
    };
    window.gmsWritePrivateStorage = (key, value, session = false) => {
        const scoped = window.gmsPrivateStorageKey(key);
        try { if (scoped) (session ? sessionStorage : localStorage).setItem(scoped, value); } catch (_) {}
    };
    window.gmsRemovePrivateStorage = (key, session = false) => {
        const scoped = window.gmsPrivateStorageKey(key);
        try { if (scoped) (session ? sessionStorage : localStorage).removeItem(scoped); } catch (_) {}
    };
    window.gmsPrivateSessionStorage = Object.freeze({
        getItem: key => window.gmsReadPrivateStorage(key, true),
        setItem: (key, value) => window.gmsWritePrivateStorage(key, value, true),
        removeItem: key => window.gmsRemovePrivateStorage(key, true),
    });

    if (actor !== documentActor) reloadIdentity();
})();
