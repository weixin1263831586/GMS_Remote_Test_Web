// One browser identity and request lifetime for Shell and workspaces.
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
    const deployment = document.querySelector('meta[name="gms-browser-generation"]')?.content || '';
    window.gmsExpectedBrowserGeneration = () => deployment;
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

    function checkDeployment(observed) {
        if (deployment && observed && observed !== deployment) {
            reloadIdentity();
            return false;
        }
        return !lifetime.signal.aborted;
    }

    // A child opened after an upgrade cannot join the old Shell lifetime.
    if (deployment && parent?.gmsExpectedBrowserGeneration?.()
            && parent.gmsExpectedBrowserGeneration() !== deployment) {
        reloadIdentity();
        return;
    }

    window.gmsDeploymentAssetUrl = function (input) {
        requireActiveDocument();
        const url = new URL(input, location.href);
        if (deployment && url.origin === location.origin && url.pathname.startsWith('/static/')) {
            url.searchParams.set('gms_generation', deployment);
        }
        return url.href;
    };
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

    function requireActiveRequest(signal) {
        requireActiveDocument();
        signal?.throwIfAborted();
    }

    function sameOriginApi(url) {
        return url.origin === location.origin && url.pathname.startsWith('/api/');
    }

    const nativeFetch = window.fetch.bind(window);
    // Same-origin workspaces share one reachability owner per actor; dependency failure, HTTP denial or WebSocket close is not a Controller transport outage.
    function unavailableError() {
        return Object.assign(new Error('服务暂时不可用，正在等待恢复'), {
            name: 'GmsServiceUnavailable', network: true, code: 'CONTROLLER_UNAVAILABLE'
        });
    }

    function createServiceAvailability() {
        let phase = 'online';
        let generation = 0;
        let attempt = 0;
        let cancelTimer = null;
        let authFlight = null;
        let recoveryAuth = null;
        let recoveryAuthUntil = 0;
        let outageLogged = false;
        let backgroundActive = 0;
        const backgroundLimit = 3;
        let softSuspect = false;
        const backgroundQueue = new Set();
        const events = new EventTarget();
        const available = () => phase === 'online' && !lifetime.signal.aborted;
        // Socket failure hints reachability only: pause background reads, keep explicit HTTP actions until transport fails.
        const canRequest = (background = false) => available() ||
            (!background && softSuspect && !lifetime.signal.aborted);
        function publish(next) {
            if (phase === next) return;
            phase = next;
            if (next === 'online' || next === 'unavailable') softSuspect = false;
            generation++;
            if (next !== 'online') {
                recoveryAuth = null;
                for (const entry of backgroundQueue) entry.reject(unavailableError());
            }
            if (next === 'unavailable' && !outageLogged) {
                outageLogged = true;
                console.info('[Service] 服务暂时不可用，等待自动恢复');
            } else if (next === 'online' && outageLogged) {
                outageLogged = false;
                console.info('[Service] 服务已恢复，正在恢复业务连接');
            }
            events.dispatchEvent(new Event('change'));
        }
        function clearProbe() {
            cancelTimer?.();
            cancelTimer = null;
        }
        function scheduleProbe(immediate = false) {
            if (lifetime.signal.aborted || phase === 'online' || cancelTimer || phase === 'probing') return;
            const delay = immediate ? 0 : Math.min(1000 * 2 ** Math.min(attempt++, 6), 60000);
            const callback = async () => {
                cancelTimer = null;
                if (lifetime.signal.aborted || phase === 'online') return;
                publish('probing');
                try {
                    // Wait for any previous auth read, then probe the current generation, never a stale result.
                    if (authFlight) await authFlight.catch(() => {});
                    requireActiveDocument();
                    const auth = await loadAuthStatus();
                    requireActiveDocument();
                    recoveryAuth = Object.freeze({...auth});
                    recoveryAuthUntil = performance.now() + 1000;
                    attempt = 0;
                    publish('online');
                } catch (error) {
                    if (lifetime.signal.aborted) return;
                    // HTTP auth denial confirms transport reachability only.
                    if ([401, 403].includes(error?.status)) {
                        attempt = 0;
                        publish('online');
                        return;
                    }
                    publish('unavailable');
                    scheduleProbe();
                }
            };
            if (window.GmsResources?.document) {
                cancelTimer = window.GmsResources.document.timeout(callback, delay);
            } else {
                const timer = setTimeout(callback, delay);
                cancelTimer = () => clearTimeout(timer);
            }
        }
        function loadAuthStatus() {
            if (!authFlight) {
                authFlight = (async () => {
                    const response = await performRaw('/api/auth/status', {
                        credentials: 'same-origin', cache: 'no-store',
                        signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(10000)])
                    }, true);
                    if (!response.ok) throw responseError(response, null);
                    const result = await response.json();
                    if (typeof result?.authenticated !== 'boolean') {
                        throw new Error('服务认证状态响应无效');
                    }
                    requireActiveDocument();
                    return {...result, elevated: result.elevated === true};
                })().finally(() => { authFlight = null; });
            }
            return authFlight;
        }
        function authStatus(signal, {reuseRecovery = false} = {}) {
            signal?.throwIfAborted();
            if (!available()) return Promise.reject(unavailableError());
            const pending = reuseRecovery && recoveryAuth && performance.now() < recoveryAuthUntil
                ? Promise.resolve(recoveryAuth) : loadAuthStatus();
            if (!signal) return pending;
            // A cancelled pane stops alone; other consumers of the same identity check are unaffected.
            return new Promise((resolve, reject) => {
                const abort = () => reject(signal.reason);
                signal.addEventListener('abort', abort, {once: true});
                if (signal.aborted) abort();
                pending.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
            });
        }
        // Background GET/HEAD admission lane; release at response headers, reject queued reads on outage.
        function drainBackground() {
            while (backgroundActive < backgroundLimit && available()) {
                const entry = backgroundQueue.values().next().value;
                if (!entry) return;
                backgroundActive++;
                let released = false;
                entry.start(() => {
                    if (released) return;
                    released = true;
                    backgroundActive--;
                    drainBackground();
                });
            }
        }
        function admitBackground(signal) {
            signal?.throwIfAborted();
            if (!available()) return Promise.reject(unavailableError());
            return new Promise((resolve, reject) => {
                const cleanup = () => {
                    backgroundQueue.delete(entry);
                    signal?.removeEventListener('abort', abort);
                };
                const entry = {
                    start(release) { cleanup(); resolve(release); },
                    reject(error) { cleanup(); reject(error); },
                };
                const abort = () => entry.reject(signal.reason);
                backgroundQueue.add(entry);
                signal?.addEventListener('abort', abort, {once: true});
                if (signal?.aborted) abort();
                drainBackground();
            });
        }
        lifetime.signal.addEventListener('abort', () => {
            clearProbe();
            for (const entry of backgroundQueue) entry.reject(lifetime.signal.reason);
        }, {once: true});
        return Object.freeze({
            available,
            canRequest,
            state: () => phase,
            generation: () => generation,
            authStatus,
            admitBackground,
            suspect() {
                if (!available()) return;
                attempt = 0;
                softSuspect = true;
                publish('suspect');
                scheduleProbe(true);
            },
            subscribe(callback, signal) {
                if (signal?.aborted || lifetime.signal.aborted) return;
                const ownerSignal = signal ? AbortSignal.any([signal, lifetime.signal]) : lifetime.signal;
                events.addEventListener('change', () => callback(phase), {signal: ownerSignal});
            },
            transportFailed() {
                if (lifetime.signal.aborted) return;
                if (phase === 'probing') {
                    // The single in-flight probe will settle the outage.
                    softSuspect = false;
                    return;
                }
                if (!['online', 'suspect'].includes(phase)) return;
                attempt = 0;
                publish('unavailable');
                scheduleProbe();
            },
        });
    }

    const service = parent?.GmsService && parent.gmsExpectedDocumentActor?.() === actor
        ? parent.GmsService : createServiceAvailability();
    window.GmsService = service;

    // A rejected parser-loaded asset has no fetch response: reuse the one auth/deployment probe, never independent retries or a reload on ordinary asset errors.
    let deploymentAssetProbe = false;
    window.addEventListener('error', event => {
        const source = event.target?.src || event.target?.href;
        if (!source || !deployment || deploymentAssetProbe || lifetime.signal.aborted) return;
        const url = new URL(source, location.href);
        if (url.origin !== location.origin || url.searchParams.get('gms_generation') !== deployment) return;
        deploymentAssetProbe = true;
        void service.authStatus(lifetime.signal).catch(() => {});
    }, true);

    const backgroundReads = new Map();

    async function requestRaw(input, init = {}) {
        // Only plain background GETs share a response; per-caller headers, signals and fetch options keep their own transport and lifetime.
        if (typeof input !== 'string' || init.background !== true
            || Object.keys(init).some(key => key !== 'background')) return performRaw(input, init);
        const url = new URL(input, location.href);
        if (!sameOriginApi(url)) return performRaw(input, init);
        requireActiveDocument();
        if (!service.canRequest(true)) throw unavailableError();
        const key = url.origin + url.pathname + url.search;
        const pending = backgroundReads.get(key);
        if (pending) {
            const response = await pending;
            requireActiveDocument();
            return response.clone();
        }
        const read = performRaw(input, init);
        backgroundReads.set(key, read);
        try {
            return await read;
        } finally {
            backgroundReads.delete(key);
        }
    }

    async function performRaw(input, init = {}, recoveryProbe = false) {
        const url = new URL(input instanceof Request ? input.url : input, location.href);
        if (!sameOriginApi(url)) return nativeFetch(input, init);
        requireActiveDocument();
        if (!recoveryProbe && !service.canRequest(Boolean(init.background))) throw unavailableError();

        const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
        headers.set('X-GMS-Expected-Actor', encodedActor);
        if (deployment) headers.set('X-GMS-Expected-Generation', deployment);
        const callerSignal = init.signal ?? (input instanceof Request ? input.signal : null);
        const signal = callerSignal && callerSignal !== lifetime.signal
            ? AbortSignal.any([lifetime.signal, callerSignal]) : lifetime.signal;
        const {background, ...fetchInit} = init;
        const method = String(init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
        const release = !recoveryProbe && background && ['GET', 'HEAD'].includes(method)
            ? await service.admitBackground(signal) : null;
        const generation = service.generation();
        let response;
        try {
            requireActiveRequest(signal);
            if (!recoveryProbe && !service.canRequest(Boolean(background))) throw unavailableError();
            response = await nativeFetch(input, {...fetchInit, headers, signal});
        } catch (error) {
            if (error instanceof TypeError && !signal.aborted) {
                error.network = true;
                if (generation === service.generation() || (service.canRequest() && !service.available())) service.transportFailed();
            }
            throw error;
        } finally {
            release?.();
        }
        window.GmsLiveClock?.calibrateFromHeader?.(response.headers.get('date'));
        checkDeployment(response.headers.get('X-GMS-Browser-Generation'));
        if (response.headers.get('X-GMS-Identity-Changed') === '1'
                || response.headers.get('X-GMS-Deployment-Changed') === '1') reloadIdentity();
        requireActiveRequest(signal);
        return response;
    }

    function responseError(response, result, fallback = 'Request failed') {
        const detail = result?.detail;
        const structured = detail && typeof detail === 'object' && !Array.isArray(detail)
            ? detail : result;
        const message = (typeof detail === 'string' || Array.isArray(detail)
            ? detail : detail?.message || detail?.detail)
            || result?.error || result?.message || fallback;
        const text = Array.isArray(message)
            ? message.map(item => item?.msg || JSON.stringify(item)).join('; ')
            : (typeof message === 'string' ? message : message?.message || JSON.stringify(message));
        const error = new Error(text);
        error.status = response.status;
        error.code = structured?.code || structured?.error_code || '';
        error.retryable = structured?.retryable === true;
        error.remediation = structured?.next_actions || structured?.remediation || '';
        error.details = structured?.details || structured?.error_details || structured?.network_quality
            || (structured !== result ? structured : {});
        error.elevationRequired = response.status === 403
            && (detail?.elevation_required === true || error.details?.elevation_required === true);
        error.actionLabel = detail?.action_label || error.details?.action_label || '';
        error.requestId = response.headers.get('X-Request-ID') || '';
        error.traceId = response.headers.get('X-Trace-ID') || '';
        return error;
    }

    window.GmsApi = {
        requireActiveRequest,
        requestRaw,
        responseError,
        taskError(task, fallback = '任务执行失败') {
            const info = task?.error_info;
            if (info?.success === false && Number.isInteger(info.status)) {
                return responseError({status: info.status, headers: new Headers()}, info, fallback);
            }
            return new Error(task?.error || fallback);
        },
        async requestElevation(label, signal) {
            requireActiveRequest(signal);
            const owner = parent || window;
            if (typeof owner.requestElevatedAccess !== 'function') {
                throw new Error('请从系统主页面发起管理员验证');
            }
            const granted = await owner.requestElevatedAccess(label);
            requireActiveRequest(signal);
            return granted;
        },
        async handleElevationChallenge(error, {
            elevation,
            elevationLabel,
            autoElevate = true,
            retried = false,
            background = false,
            shouldRetry,
            signal,
            throwOnCancel = false,
        } = {}) {
            const owner = parent || window;
            const shouldAutoElevate = autoElevate !== false && elevation !== false && !retried && !background;
            if (!error?.elevationRequired || !shouldAutoElevate || typeof owner.requestElevatedAccess !== 'function') {
                return false;
            }
            if (shouldRetry?.() === false) {
                if (throwOnCancel) throw new DOMException('原操作已取消', 'AbortError');
                return false;
            }
            const label = (typeof elevationLabel === 'string' && elevationLabel.trim())
                || (typeof elevation === 'string' && elevation.trim())
                || error.actionLabel
                || '需要管理员权限执行此操作';
            const granted = await window.GmsApi.requestElevation(label, signal);
            if (granted && shouldRetry?.() === false) {
                if (throwOnCancel) throw new DOMException('原操作已取消', 'AbortError');
                return false;
            }
            if (!granted) {
                error.elevationDeclined = true;
            }
            return Boolean(granted);
        },
        isTemporarilyUnavailable(error) {
            return error?.name === 'TimeoutError' || error?.network
                || ['DEPENDENCY_UNAVAILABLE', 'DEPENDENCY_TIMEOUT', 'UPSTREAM_FAILURE'].includes(error?.code);
        },
        // Page-scoped reads die on the next page switch instead of landing in a page already left; callers that must outlive a switch (identity, elevation) keep document scope by omitting `page`.
        async requestJson(url, {timeoutMs, requireSuccess = false, elevation, autoElevate = true, _elevationRetried = false, shouldRetry, preserveUnauthorizedMessage = false, page, view, transport = window.GmsApi.requestRaw, ...init} = {}) {
            if (page !== undefined) {
                const lifecycle = window.GmsPageLifecycle;
                const scopeSignal = view !== undefined && typeof lifecycle?.viewSignalFor === 'function'
                    ? lifecycle.viewSignalFor(page, view)
                    : (typeof lifecycle?.signalFor === 'function' ? lifecycle.signalFor(page) : null);
                if (scopeSignal && scopeSignal !== init.signal) {
                    init.signal = init.signal ? AbortSignal.any([init.signal, scopeSignal]) : scopeSignal;
                }
            }
            if (timeoutMs !== undefined) {
                const timeout = AbortSignal.timeout(timeoutMs);
                init.signal = init.signal ? AbortSignal.any([init.signal, timeout]) : timeout;
            }
            requireActiveRequest(init.signal);
            const response = await transport(url, init);
            let result;
            try {
                result = await response.json();
            } catch (error) {
                requireActiveRequest(init.signal);
                if (!(error instanceof SyntaxError)) throw error;
                throw responseError(response, null, response.ok ? '响应 JSON 解析失败' : 'HTTP ' + response.status);
            }
            requireActiveRequest(init.signal);
            if (!response.ok || result?.success === false || (requireSuccess && result?.success !== true)) {
                const error = responseError(response, result, 'HTTP ' + response.status);
                const retryAfterElevation = await window.GmsApi.handleElevationChallenge(error, {
                    elevation,
                    autoElevate,
                    retried: _elevationRetried,
                    background: Boolean(init.background),
                    shouldRetry,
                    signal: init.signal,
                    throwOnCancel: true,
                });
                if (retryAfterElevation) {
                    return window.GmsApi.requestJson(url, {...init, requireSuccess, preserveUnauthorizedMessage, transport, autoElevate: false, _elevationRetried: true});
                }
                if (response.status === 401 && !result?.need_password && !preserveUnauthorizedMessage) {
                    error.message = '登录状态已失效，请刷新后重新登录';
                }
                throw error;
            }
            return result;
        }
    };

    // Latest-wins request registry: distinct keys run concurrently; a late finally never removes a replacement's registration.
    window.gmsCreateRequestScope = function () {
        const pending = new Map();
        function cancel(key) {
            const entry = pending.get(key);
            pending.delete(key);
            entry?.controller.abort();
        }
        return Object.freeze({
            begin(key, parentSignal) {
                cancel(key);
                const controller = new AbortController();
                const signals = [controller.signal, lifetime.signal];
                if (parentSignal) signals.push(parentSignal);
                const signal = AbortSignal.any(signals);
                pending.set(key, {controller, signal});
                return signal;
            },
            finish(key, signal) {
                if (pending.get(key)?.signal === signal) pending.delete(key);
            },
            cancel,
            cancelAll() {
                for (const key of pending.keys()) cancel(key);
            },
        });
    };

    window.gmsStartPolling = function (tick, {interval, signal, immediate = false} = {}) {
        const controller = new AbortController();
        let timer = null;
        let running = false;
        let recoveryWake = false;
        const clearTimer = () => {
            clearTimeout(timer);
            timer = null;
        };
        const stop = () => controller.abort();
        const stopSignal = controller.signal;
        const schedule = delay => {
            clearTimer();
            if (!stopSignal.aborted && !document.hidden && !running && service.available()) {
                timer = setTimeout(run, delay);
            }
        };
        async function run() {
            timer = null;
            if (stopSignal.aborted || document.hidden || !service.available()) return;
            running = true;
            try {
                await tick(stopSignal);
            } catch (error) {
                if (!stopSignal.aborted && error?.name !== 'AbortError' && !(error?.network && !service.available())) console.error('Polling failed:', error);
            } finally {
                running = false;
                const delay = recoveryWake ? 0 : (typeof interval === 'function' ? interval() : interval);
                recoveryWake = false;
                schedule(delay);
            }
        }
        if (signal?.aborted || lifetime.signal.aborted) stop();
        stopSignal.addEventListener('abort', clearTimer, {once: true});
        lifetime.signal.addEventListener('abort', stop, {once: true, signal: stopSignal});
        signal?.addEventListener('abort', stop, {once: true, signal: stopSignal});
        document.addEventListener('visibilitychange', () => schedule(0), {signal: stopSignal});
        service.subscribe(phase => {
            if (phase === 'online') { if (running) recoveryWake = true; else schedule(0); }
            else { recoveryWake = false; clearTimer(); }
        }, stopSignal);
        schedule(immediate ? 0 : (typeof interval === 'function' ? interval() : interval));
        // wake() during an in-flight tick coalesces into that tick's completion, never dropped.
        return {stop, wake: () => { if (running) recoveryWake = true; else schedule(0); }, signal: stopSignal};
    };

    // In-flight XHRs join the document lifetime like fetch: an account switch or page teardown aborts them, and a late response never lands in the next identity.
    const documentRequests = new Set();
    lifetime.signal.addEventListener('abort', () => {
        for (const request of documentRequests) request.abort();
        documentRequests.clear();
    }, {once: true});

    function trackApiXhr(xhr, method, url) {
        const local = sameOriginApi(new URL(url, location.href));
        requireActiveDocument();
        xhr.open(method, url);
        documentRequests.add(xhr);
        xhr.addEventListener('loadend', () => documentRequests.delete(xhr), {once: true});
        if (!local) return;
        xhr.setRequestHeader('X-GMS-Expected-Actor', encodedActor);
        if (deployment) xhr.setRequestHeader('X-GMS-Expected-Generation', deployment);
        xhr.addEventListener('readystatechange', () => {
            if (xhr.readyState !== XMLHttpRequest.HEADERS_RECEIVED) return;
            checkDeployment(xhr.getResponseHeader('X-GMS-Browser-Generation'));
            if (xhr.getResponseHeader('X-GMS-Identity-Changed') === '1'
                    || xhr.getResponseHeader('X-GMS-Deployment-Changed') === '1') reloadIdentity();
        });
    }

    // No transfer progress this long while still sending means a dead connection (the peer's TCP timeout can be far longer); abort early so the caller retries instead of waiting it out.
    const UPLOAD_IDLE_TIMEOUT_MS = 5 * 60 * 1000;

    // Allocate native XHRs only here, so callers attach view-specific listeners before the shared sender opens the request.
    window.gmsCreateXhr = function () {
        requireActiveDocument();
        return new XMLHttpRequest();
    };

    // Caller-owned XHR settles once while active; drops late responses, cuts idle uploads (0=off), leaves silent response phases open by default.
    window.gmsSendXhr = function (xhr, method, url, body, {
        signal, headers, idleTimeoutMs = UPLOAD_IDLE_TIMEOUT_MS, responseTimeoutMs = 0, onUploadProgress, onUploadComplete,
    } = {}) {
        return new Promise((resolve, reject) => {
            let timer = null;
            let phase = '';
            let timedOut = false;
            let uploading = body !== undefined && body !== null;
            const cancel = () => xhr.abort();
            const cleanup = () => {
                clearTimeout(timer);
                signal?.removeEventListener('abort', cancel);
            };
            const fail = error => {
                cleanup();
                reject(error);
            };
            const arm = (delay, name) => {
                clearTimeout(timer);
                phase = name;
                if (delay > 0) {
                    timer = setTimeout(() => {
                        timedOut = true;
                        xhr.abort();
                    }, delay);
                }
            };
            const uploaded = () => {
                if (!uploading) return;
                uploading = false;
                arm(responseTimeoutMs, 'response');
                onUploadComplete?.();
            };
            try {
                requireActiveRequest(signal);
                const local = sameOriginApi(new URL(url, location.href));
                if (local && !service.canRequest()) throw unavailableError();
                const generation = service.generation();
                trackApiXhr(xhr, method, url);
                for (const [name, value] of Object.entries(headers || {})) {
                    if (value !== undefined && value !== null) xhr.setRequestHeader(name, value);
                }
                signal?.addEventListener('abort', cancel, {once: true});
                xhr.upload.addEventListener('progress', event => {
                    if (uploading) arm(idleTimeoutMs, 'upload');
                    onUploadProgress?.(event);
                    if (event.lengthComputable && event.loaded >= event.total) uploaded();
                });
                xhr.upload.addEventListener('load', uploaded, {once: true});
                xhr.addEventListener('readystatechange', () => {
                    if (xhr.readyState >= XMLHttpRequest.HEADERS_RECEIVED) uploaded();
                });
                xhr.addEventListener('load', () => {
                    try {
                        requireActiveRequest(signal);
                    } catch (error) {
                        fail(error);
                        return;
                    }
                    cleanup();
                    resolve(xhr);
                });
                xhr.addEventListener('error', () => {
                    if (local && !lifetime.signal.aborted && !signal?.aborted && (generation === service.generation() || (service.canRequest() && !service.available()))) service.transportFailed();
                    fail(Object.assign(new Error('网络错误'), {network: true}));
                });
                xhr.addEventListener('abort', () => fail(new DOMException(
                    timedOut ? (phase === 'upload' ? '上传长时间无进展' : '等待响应超时') : '请求已取消',
                    timedOut ? 'TimeoutError' : 'AbortError',
                )));
                if (uploading) arm(idleTimeoutMs, 'upload'); else arm(responseTimeoutMs, 'response');
                xhr.send(body);
            } catch (error) {
                documentRequests.delete(xhr);
                fail(error);
            }
        });
    };

    const NativeWebSocket = window.WebSocket;
    const documentSockets = new Set();
    const reconnectTimers = new Map();
    let reconnectSeq = 0;
    window.gmsSocketSessionActive = () => !lifetime.signal.aborted;
    window.gmsSocketCanReconnect = code => !lifetime.signal.aborted && ![1000, 4401, 4403, 4404].includes(code);
    function cancelSocketReconnect(token) {
        const entry = reconnectTimers.get(token);
        if (!entry) return;
        reconnectTimers.delete(token);
        entry.cancelTimer?.();
        entry.owner?.signal.removeEventListener('abort', entry.cancel);
    }
    function armSocketReconnect(token, entry) {
        if (entry.cancelTimer || !service.available() || lifetime.signal.aborted || entry.owner?.disposed) return;
        const run = () => {
            entry.cancelTimer = null;
            if (!service.available()) return;
            cancelSocketReconnect(token);
            if (!lifetime.signal.aborted && !entry.owner?.disposed) entry.callback();
        };
        if (entry.owner) entry.cancelTimer = entry.owner.timeout(run, entry.delay);
        else {
            const timer = setTimeout(run, entry.delay);
            entry.cancelTimer = () => clearTimeout(timer);
        }
    }
    window.gmsScheduleSocketReconnect = (callback, delay, scope) => {
        const owner = scope || window.GmsResources?.document;
        if (lifetime.signal.aborted || owner?.disposed || owner?.signal.aborted) return null;
        const token = ++reconnectSeq;
        const entry = {callback, delay, owner, cancelTimer: null, cancel: () => cancelSocketReconnect(token)};
        reconnectTimers.set(token, entry);
        owner?.signal.addEventListener('abort', entry.cancel, {once: true});
        armSocketReconnect(token, entry);
        return token;
    };
    window.gmsCancelSocketReconnect = cancelSocketReconnect;
    service.subscribe(phase => {
        for (const [token, entry] of reconnectTimers) {
            if (phase === 'online') armSocketReconnect(token, entry);
            else {
                entry.cancelTimer?.();
                entry.cancelTimer = null;
            }
        }
    }, lifetime.signal);
    lifetime.signal.addEventListener('abort', () => {
        for (const socket of documentSockets) {
            if (socket.readyState < NativeWebSocket.CLOSING) socket.close(1000, 'Document session ended');
        }
        documentSockets.clear();
        for (const token of reconnectTimers.keys()) cancelSocketReconnect(token);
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

    // Explicit construction boundary for first-party callers; the patched constructor keeps third-party embedded libraries session-scoped.
    window.gmsCreateSocket = (url, protocols) => new window.WebSocket(url, protocols);

    const PRIVATE_ACTOR_INDEX_KEY = 'gms_private_storage_actors';
    const MAX_RETAINED_ACTORS = 8;

    function pruneActorLocalStorage(evictedActor) {
        if (!evictedActor || evictedActor === encodedActor) return;
        const suffix = ':' + evictedActor;
        try {
            const doomed = [];
            for (let i = 0; i < localStorage.length; i++) {
                const k = localStorage.key(i);
                if (k && k.endsWith(suffix)) doomed.push(k);
            }
            for (const k of doomed) localStorage.removeItem(k);
        } catch (_) { /* ignore storage access errors */ }
    }

    function touchPrivateStorageActor(forceEvictOne = false) {
        if (!encodedActor) return false;
        try {
            const raw = JSON.parse(localStorage.getItem(PRIVATE_ACTOR_INDEX_KEY) || '[]');
            const list = Array.isArray(raw) ? raw.filter(item => typeof item === 'string' && item && item !== encodedActor) : [];
            list.push(encodedActor);
            const limit = forceEvictOne ? Math.max(1, list.length - 1) : MAX_RETAINED_ACTORS;
            let evicted = false;
            while (list.length > limit) {
                const oldest = list.shift();
                if (oldest && oldest !== encodedActor) {
                    pruneActorLocalStorage(oldest);
                    evicted = true;
                }
            }
            localStorage.setItem(PRIVATE_ACTOR_INDEX_KEY, JSON.stringify(list));
            return evicted;
        } catch (_) {
            return false;
        }
    }

    touchPrivateStorageActor(false);

    function withPrivateStore(session, fn, fallback) {
        const scoped = window.gmsPrivateStorageKey;
        return (key, ...rest) => {
            const name = scoped(key);
            if (!name) return fallback;
            const store = session ? sessionStorage : localStorage;
            try { return fn(store, name, ...rest); }
            catch (err) {
                if (!session && err && err.name === 'QuotaExceededError' && touchPrivateStorageActor(true)) {
                    try { return fn(store, name, ...rest); }
                    catch (_) { return fallback; }
                }
                return fallback;
            }
        };
    }
    window.gmsPrivateStorageKey = key => lifetime.signal.aborted ? null : key + ':' + encodedActor;
    window.gmsReadPrivateStorage = (key, session = false) => withPrivateStore(session, (s, k) => s.getItem(k), null)(key);
    window.gmsWritePrivateStorage = (key, value, session = false) => withPrivateStore(session, (s, k, v) => s.setItem(k, v))(key, value);
    window.gmsRemovePrivateStorage = (key, session = false) => withPrivateStore(session, (s, k) => s.removeItem(k))(key);
    window.gmsPrivateSessionStorage = Object.freeze({
        getItem: key => window.gmsReadPrivateStorage(key, true),
        setItem: (key, value) => window.gmsWritePrivateStorage(key, value, true),
        removeItem: key => window.gmsRemovePrivateStorage(key, true),
    });

    // A refresh generation is shared by the Shell and its lazy workspaces; only navigation state resets, never task or business data.
    const refreshStorage = window.gmsPrivateSessionStorage;
    const generationKey = 'gms_page_refresh_generation';
    const refreshGeneration = () => refreshStorage.getItem(generationKey) || '';
    const seenKey = workspace => 'gms_page_refresh_seen:' + workspace;
    function consumeRefresh(workspace) {
        const generation = refreshGeneration();
        if (!generation || refreshStorage.getItem(seenKey(workspace)) === generation) return false;
        refreshStorage.setItem(seenKey(workspace), generation);
        return true;
    }
    function requestGlobalRefresh() {
        if (lifetime.signal.aborted) return;
        // Each workspace acknowledges this generation independently.
        const next = (Number(refreshGeneration().split(':')[1]) || 0) + 1;
        refreshStorage.setItem(generationKey, String(Date.now()) + ':' + next);
    }
    // Selection state belongs to this document's refresh generation; a lazy tab acknowledges its own key on first read, so invalidating tabs needs no page or storage key registry.
    const refreshDeclaration = document.documentElement.dataset;
    const exclusion = new URLSearchParams(refreshDeclaration.refreshExcludeQuery || '');
    const query = new URLSearchParams(location.search);
    const excludedDocument = Array.from(exclusion).some(([key, value]) => query.get(key) === value);
    const documentGeneration = excludedDocument ? '' : refreshGeneration();
    const tabSeenKey = key => seenKey('tab:' + key);
    function tabNeedsReset(key) {
        return Boolean(documentGeneration && refreshStorage.getItem(tabSeenKey(key)) !== documentGeneration);
    }
    function acknowledgeTab(key) {
        if (documentGeneration) refreshStorage.setItem(tabSeenKey(key), documentGeneration);
    }
    function writeTab(key, value) {
        if (excludedDocument) return;
        window.gmsWritePrivateStorage(key, value, true);
        acknowledgeTab(key);
    }
    function readTab(key, first = null) {
        if (tabNeedsReset(key)) {
            if (first === null) {
                window.gmsRemovePrivateStorage(key, true);
                acknowledgeTab(key);
            } else writeTab(key, first);
            return first;
        }
        return window.gmsReadPrivateStorage(key, true);
    }
    // Composite state may hold non-navigation data (pane assignments, serial sessions); reset only the fields its owner declares.
    function writeTabState(key, value, {session = false} = {}) {
        if (excludedDocument) return;
        window.gmsWritePrivateStorage(key, JSON.stringify(value), session);
        acknowledgeTab(key);
    }
    function readTabState(key, {session = false, reset = {}} = {}) {
        let value = {};
        try {
            const saved = JSON.parse(window.gmsReadPrivateStorage(key, session) || 'null');
            if (saved && typeof saved === 'object' && !Array.isArray(saved)) value = saved;
        } catch (_) { /* Invalid persisted state starts from defaults. */ }
        if (tabNeedsReset(key)) {
            value = {...value, ...reset};
            writeTabState(key, value, {session});
        }
        return value;
    }
    // Static tab groups declare their persisted selection in markup; restore it while the parser builds the DOM, before deferred business code or its network requests, so initialization never paints an intermediate default tab. The owner reuses the same renderer later.
    const markupTabGroup = '[data-tab-state-key]';
    function markupTabs(group) {
        const selector = group.dataset.tabStateField ? 'button' : '[role="tab"]';
        return Array.from(group.querySelectorAll(selector))
            .filter(tab => tab.closest(markupTabGroup) === group && markupTabValue(group, tab) !== undefined);
    }
    function markupTabValue(group, tab) {
        return tab.dataset[group.dataset.tabStateValue || 'tabValue'];
    }
    function selectMarkup(group, value) {
        if (!group) return;
        group.dataset.tabStateSelected = value;
        for (const tab of markupTabs(group)) {
            const selected = markupTabValue(group, tab) === value;
            tab.classList.toggle('active', selected);
            if (group.dataset.tabStateField) {
                tab.setAttribute('aria-pressed', String(selected));
            } else {
                tab.setAttribute('aria-selected', String(selected));
                tab.tabIndex = selected ? 0 : -1;
            }
            const panelId = tab.getAttribute('aria-controls');
            const panel = panelId ? document.getElementById(panelId) : null;
            if (panel && group.dataset.tabStatePanel === 'hidden') {
                panel.hidden = !selected;
            } else if (panel && group.contains(panel)) {
                panel.classList.toggle('active', selected);
            }
        }
    }
    // Keep the header visible during authorization/data initialization; only the owning view may commit an authorized selection and enable it.
    function commitMarkup(group, value) {
        if (!group || lifetime.signal.aborted) return;
        selectMarkup(group, value);
        group.inert = false;
    }
    function restoreMarkup(group, complete = false) {
        const fallback = group.dataset.tabStateDefault;
        if (!fallback) return;
        const field = group.dataset.tabStateField;
        let value = group.dataset.tabStateSelected;
        if (value === undefined) {
            const saved = field
                ? readTabState(group.dataset.tabStateKey, {reset: {[field]: fallback}})[field]
                : readTab(group.dataset.tabStateKey, fallback);
            const requested = group.dataset.tabStateQuery
                ? new URLSearchParams(location.search).get(group.dataset.tabStateQuery) : null;
            value = requested || saved || fallback;
        }
        // During parsing the saved tab may not be inserted yet; validate only when the complete static group is available.
        if (complete && !markupTabs(group).some(tab => markupTabValue(group, tab) === value)) {
            value = fallback;
        }
        selectMarkup(group, value);
    }
    function restoreParsedTabs() {
        const finish = () => {
            observer.disconnect();
            document.querySelectorAll(markupTabGroup).forEach(group => restoreMarkup(group, true));
        };
        const observer = new MutationObserver(records => {
            const groups = new Set();
            for (const record of records) {
                const group = record.target.closest?.(markupTabGroup);
                if (group) groups.add(group);
                for (const node of record.addedNodes) {
                    if (node.nodeType !== 1) continue;
                    if (node.matches(markupTabGroup)) groups.add(node);
                    node.querySelectorAll(markupTabGroup).forEach(item => groups.add(item));
                }
            }
            groups.forEach(group => restoreMarkup(group));
        });
        if (document.readyState !== 'loading') {
            finish();
            return;
        }
        observer.observe(document.documentElement, {childList: true, subtree: true});
        document.querySelectorAll(markupTabGroup).forEach(group => restoreMarkup(group));
        document.addEventListener('readystatechange', finish, {once: true});
        lifetime.signal.addEventListener('abort', () => observer.disconnect(), {once: true});
    }
    window.GmsPageRefresh = Object.freeze({
        generation: refreshGeneration,
        consume: consumeRefresh,
        tabs: Object.freeze({read: readTab, write: writeTab, readState: readTabState, writeState: writeTabState, selectMarkup, commitMarkup}),
    });
    const workspaceName = refreshDeclaration.refreshWorkspace;
    const isWorkspace = Boolean(workspaceName) && !excludedDocument;
    const isShell = document.documentElement.dataset.uiTypeRoot === 'shell';
    if (isShell) {
        // Paint only: the last confirmed visual mode survives document reload; no workspace identity, request target or permission is restored here.
        const last = window.gmsReadPrivateStorage('gms_workspace_paint_scope', true);
        const hint = refreshDeclaration.initialWorkspaceScope;
        refreshDeclaration.workspacePaintScope = ['single', 'cluster'].includes(last) ? last : hint || 'pending';
    }
    const forceFirstTab = isWorkspace && consumeRefresh(workspaceName);
    window.gmsForceFirstTab = forceFirstTab;
    if (forceFirstTab) {
        const url = new URL(location.href);
        for (const parameter of (refreshDeclaration.refreshQuery || '').split(/\s+/).filter(Boolean)) {
            url.searchParams.delete(parameter);
        }
        history.replaceState(history.state, '', url);
    }
    if (isShell || isWorkspace) restoreParsedTabs();
    if (isShell || isWorkspace) window.addEventListener('keydown', event => {
        const key = String(event.key || '').toLowerCase();
        const hardRefresh = ((event.ctrlKey || event.metaKey) && event.shiftKey && key === 'r')
            || (event.ctrlKey && key === 'f5');
        if (hardRefresh && !event.repeat) requestGlobalRefresh();
    }, true);

    if (actor !== documentActor) reloadIdentity();
})();
