// The single frontend resource registry. Timers, observers, sockets, frames,
// event listeners and abort controllers are owned by a scope; disposing a scope
// (page switch, sub-tab switch, document hide) releases everything it owns and
// every child scope. Business code never calls setInterval/addEventListener on
// long-lived targets directly.
(function () {
    'use strict';

    const KINDS = ['timers', 'intervals', 'observers', 'sockets', 'frames', 'listeners', 'controllers'];
    const live = Object.fromEntries(KINDS.map(kind => [kind, 0]));
    const scopes = new Set();

    function createScope(name, parent = null) {
        const controller = new AbortController();
        const parentSignal = parent ? parent.signal : null;
        const signal = parentSignal ? AbortSignal.any([controller.signal, parentSignal]) : controller.signal;
        const releasers = new Set();
        const children = new Set();
        let disposed = false;

        function own(kind, release) {
            if (disposed) {
                release();
                return () => {};
            }
            live[kind] += 1;
            let released = false;
            const entry = () => {
                if (released) return;
                released = true;
                live[kind] -= 1;
                releasers.delete(entry);
                release();
            };
            releasers.add(entry);
            return entry;
        }

        const scope = {
            name,
            signal,
            get disposed() { return disposed; },
            timeout(callback, delay, ...args) {
                if (disposed) return () => {};
                let release = () => {};
                const id = setTimeout(() => {
                    release();
                    callback(...args);
                }, delay);
                release = own('timers', () => clearTimeout(id));
                return release;
            },
            interval(callback, delay, ...args) {
                if (disposed) return () => {};
                const id = setInterval(callback, delay, ...args);
                return own('intervals', () => clearInterval(id));
            },
            listen(target, type, handler, options) {
                if (disposed || !target || typeof target.addEventListener !== 'function' || typeof handler !== 'function') {
                    return () => {};
                }
                const optSignal = options && typeof options === 'object' ? options.signal : null;
                if (optSignal?.aborted) return () => {};
                let bound = handler;
                let release = () => {};
                if (options && typeof options === 'object' && options.once) {
                    bound = function (...args) {
                        release();
                        return handler.apply(this, args);
                    };
                }
                target.addEventListener(type, bound, options);
                const onAbort = () => release();
                optSignal?.addEventListener('abort', onAbort, {once: true});
                release = own('listeners', () => {
                    optSignal?.removeEventListener('abort', onAbort);
                    target.removeEventListener(type, bound, options);
                });
                return release;
            },
            observe(observer, ...targets) {
                if (!observer) return () => {};
                if (disposed) {
                    try { observer.disconnect?.(); } catch (_) {}
                    return () => {};
                }
                for (const target of targets) {
                    if (target) observer.observe(target);
                }
                return own('observers', () => observer.disconnect?.());
            },
            resizeObserver(callback, ...targets) {
                if (disposed || typeof ResizeObserver !== 'function') return null;
                const observer = new ResizeObserver(callback);
                scope.observe(observer, ...targets);
                return observer;
            },
            mutationObserver(callback, target, options) {
                if (disposed || typeof MutationObserver !== 'function') return null;
                const observer = new MutationObserver(callback);
                if (target) observer.observe(target, options);
                scope.observe(observer);
                return observer;
            },
            intersectionObserver(callback, options, ...targets) {
                if (disposed || typeof IntersectionObserver !== 'function') return null;
                const observer = new IntersectionObserver(callback, options);
                scope.observe(observer, ...targets);
                return observer;
            },
            socket(socket) {
                if (!socket || disposed || socket.readyState >= 2) {
                    if (socket && socket.readyState < 2) {
                        try { socket.close(); } catch (_) { /* already closed */ }
                    }
                    return () => {};
                }
                let release = () => {};
                const onClose = () => release();
                release = own('sockets', () => {
                    socket.removeEventListener?.('close', onClose);
                    if (socket.readyState === 0 || socket.readyState === 1) {
                        try { socket.close(); } catch (_) { /* already closed */ }
                    }
                });
                socket.addEventListener?.('close', onClose, {once: true});
                return release;
            },
            iframe(frame) {
                if (!frame) return () => {};
                if (disposed) {
                    frame.removeAttribute?.('src');
                    frame.remove?.();
                    return () => {};
                }
                return own('frames', () => {
                    frame.removeAttribute?.('src');
                    frame.remove?.();
                });
            },
            abortController() {
                if (disposed) {
                    const child = new AbortController();
                    child.abort();
                    return child;
                }
                const child = new AbortController();
                let release = () => {};
                const onAbort = () => release();
                release = own('controllers', () => {
                    signal.removeEventListener('abort', onAbort);
                    child.signal.removeEventListener('abort', onAbort);
                    if (!child.signal.aborted) child.abort();
                });
                signal.addEventListener('abort', onAbort, {once: true});
                child.signal.addEventListener('abort', onAbort, {once: true});
                return child;
            },
            onDispose(callback) {
                if (typeof callback !== 'function') return () => {};
                return own('listeners', callback);
            },
            child(childName) {
                const next = createScope(`${name}/${childName}`, scope);
                if (disposed) {
                    next.dispose();
                    return next;
                }
                children.add(next);
                next.onDispose(() => children.delete(next));
                return next;
            },
            dispose() {
                if (disposed) return;
                disposed = true;
                scopes.delete(scope);
                for (const child of [...children]) child.dispose();
                for (const release of [...releasers].reverse()) {
                    try { release(); } catch (error) { console.error('[GmsResources]', error); }
                }
                controller.abort();
            }
        };
        scopes.add(scope);
        return scope;
    }

    const documentScope = createScope('document');
    window.addEventListener('pagehide', () => documentScope.dispose());
    const docAbortSignal = window.GmsDocumentAbort?.signal;
    docAbortSignal?.addEventListener('abort', () => documentScope.dispose(), {once: true});

    window.gmsCreateRequestScope = function (ownerScope = null) {
        const pending = new Map();
        const cancel = key => {
            const entry = pending.get(key);
            pending.delete(key);
            entry?.controller.abort();
        };
        const cancelAll = () => {
            for (const key of pending.keys()) cancel(key);
        };
        ownerScope?.onDispose?.(cancelAll);
        return Object.freeze({
            begin(key, parentSignal) {
                cancel(key);
                if (ownerScope?.disposed) return AbortSignal.abort();
                const controller = new AbortController();
                const signals = [controller.signal];
                if (docAbortSignal) signals.push(docAbortSignal);
                if (parentSignal) signals.push(parentSignal);
                const signal = AbortSignal.any(signals);
                pending.set(key, {controller, signal});
                return signal;
            },
            finish(key, signal) {
                if (pending.get(key)?.signal === signal) pending.delete(key);
            },
            cancel,
            cancelAll,
        });
    };

    window.gmsStartPolling = function (tick, {interval, signal, scope, immediate = false} = {}) {
        const owner = scope || documentScope;
        const controller = new AbortController();
        let cancelTimer = null;
        let running = false;
        const clearTimer = () => { if (cancelTimer) { cancelTimer(); cancelTimer = null; } };
        const stop = () => controller.abort();
        const stopSignal = controller.signal;
        const schedule = delay => {
            clearTimer();
            if (!stopSignal.aborted && !document.hidden && !running && !owner.disposed) {
                cancelTimer = owner.timeout(run, delay);
            }
        };
        async function run() {
            cancelTimer = null;
            if (stopSignal.aborted || document.hidden || owner.disposed) return;
            running = true;
            try { await tick(stopSignal); }
            catch (error) { if (!stopSignal.aborted && error?.name !== 'AbortError') console.error('Polling failed:', error); }
            finally { running = false; schedule(typeof interval === 'function' ? interval() : interval); }
        }
        if (signal?.aborted || owner.disposed || docAbortSignal?.aborted) stop();
        stopSignal.addEventListener('abort', clearTimer, {once: true});
        docAbortSignal?.addEventListener('abort', stop, {once: true, signal: stopSignal});
        owner.signal.addEventListener('abort', stop, {once: true, signal: stopSignal});
        signal?.addEventListener('abort', stop, {once: true, signal: stopSignal});
        owner.listen(document, 'visibilitychange', () => schedule(0), {signal: stopSignal});
        schedule(immediate ? 0 : (typeof interval === 'function' ? interval() : interval));
        return {stop, wake: () => schedule(0), signal: stopSignal};
    };

    const reconnectTimers = new Map();
    let reconnectSeq = 0;
    window.gmsScheduleSocketReconnect = (callback, delay, scope) => {
        const owner = scope || documentScope;
        if (docAbortSignal?.aborted || owner.disposed) return null;
        const token = ++reconnectSeq;
        reconnectTimers.set(token, owner.timeout(() => {
            reconnectTimers.delete(token);
            if (!docAbortSignal?.aborted && !owner.disposed) callback();
        }, delay));
        return token;
    };
    window.gmsCancelSocketReconnect = token => {
        const cancel = reconnectTimers.get(token);
        if (cancel) {
            reconnectTimers.delete(token);
            cancel();
        }
    };

    let singletonDownloadFrame = null;

    window.GmsResources = {
        document: documentScope,
        scope: name => documentScope.child(name),
        listen: (target, type, handler, options) => documentScope.listen(target, type, handler, options),
        timeout: (callback, delay, ...args) => documentScope.timeout(callback, delay, ...args),
        interval: (callback, delay, ...args) => documentScope.interval(callback, delay, ...args),
        observe: (observer, ...targets) => documentScope.observe(observer, ...targets),
        viewHost(name) {
            const hostScope = documentScope.child(name);
            let activeView = '';
            let currentViewScope = null;
            return {
                scope: hostScope,
                get activeView() { return activeView; },
                viewScope(view) {
                    if (hostScope.disposed) return window.GmsResources.disposedScope();
                    if (view === undefined || view === activeView) {
                        if (!currentViewScope || currentViewScope.disposed) {
                            currentViewScope = hostScope.child('view:' + (activeView || 'default'));
                        }
                        return currentViewScope;
                    }
                    return window.GmsResources.disposedScope();
                },
                activateView(view) {
                    const nextView = String(view || '');
                    if (hostScope.disposed || activeView === nextView) return;
                    currentViewScope?.dispose();
                    activeView = nextView;
                    currentViewScope = nextView ? hostScope.child('view:' + nextView) : null;
                },
                disposeViews() {
                    currentViewScope?.dispose();
                    currentViewScope = null;
                },
                dispose() {
                    currentViewScope = null;
                    activeView = '';
                    hostScope.dispose();
                },
            };
        },
        sleep(ms, {signal, scope} = {}) {
            const owner = scope || documentScope;
            if (owner.disposed || signal?.aborted) return Promise.resolve(false);
            return new Promise(resolve => {
                let releaseTimer = () => {};
                let releaseAbort = () => {};
                const done = settled => {
                    releaseAbort();
                    releaseTimer();
                    resolve(settled);
                };
                releaseTimer = owner.timeout(() => done(true), ms);
                if (signal) {
                    releaseAbort = owner.listen(signal, 'abort', () => done(false), {once: true});
                }
            });
        },
        download(url, {id = 'gms-download-frame', filename = ''} = {}) {
            let frame = document.getElementById(id) || singletonDownloadFrame;
            if (!frame || !frame.isConnected) {
                frame = document.createElement('iframe');
                frame.id = id;
                frame.name = id;
                frame.hidden = true;
                frame.setAttribute('aria-hidden', 'true');
                document.body.appendChild(frame);
                singletonDownloadFrame = frame;
                documentScope.iframe(frame);
            }
            const link = document.createElement('a');
            link.href = url;
            if (filename) link.download = filename;
            link.target = frame.name;
            link.hidden = true;
            document.body.appendChild(link);
            link.click();
            link.remove();
            return frame;
        },
        // A scope that is already disposed: registrations release at once.
        // Returned for stale page/view names so late callers fail closed.
        disposedScope() {
            const scope = documentScope.child('stale');
            scope.dispose();
            return scope;
        },
        // Live resource counts; runtime tests assert they stay flat across loops.
        counts() {
            return {...live, scopes: scopes.size};
        }
    };
})();
