// Shared API helpers.

function isApiRequestCancelled(error, signal) {
    return error?.name === 'AbortError' || (signal?.aborted === true && signal.reason?.name !== 'TimeoutError');
}

function normalizeApiErrorMessage(message, status) {
    const text = String(message || '').trim();
    if (status !== 409) return text || 'Request failed';
    if (
        text === 'worker capacity is exhausted'
        || text === 'worker already has the maximum number of active jobs'
    ) {
        return 'Worker 已达到最大并发任务数，请等待当前测试结束，或由管理员调整 max_jobs';
    }
    const claimed = text.match(/^device is already claimed by (.+)$/);
    if (claimed) {
        return `所选设备正被 ${claimed[1]} 占用，请等待任务结束或由管理员释放设备`;
    }
    const unavailable = text.match(/^device is not available: (.+)$/);
    if (unavailable) {
        return `设备当前不可用：${unavailable[1]}，请刷新设备状态后重试`;
    }
    if (text === 'Selected suite is not available on the Worker') {
        return '所选测试套件在目标 Worker 上不可用，请重新选择该 Worker 已安装的套件';
    }
    return text || '请求与当前资源状态冲突';
}

async function apiCall(url, method = 'GET', data = null, opts = {}) {
    let signal = opts.signal ?? window.GmsDocumentAbort.signal;
    if (opts.timeoutMs !== undefined) {
        signal = AbortSignal.any([signal, AbortSignal.timeout(opts.timeoutMs)]);
    }
    return _apiCallOnce(url, method, data, {...opts, _elevationRetried: false, signal});
}

async function _apiCallOnce(url, method, data, opts) {
    try {
        const options = {
            method,
            background: Boolean(opts.background),
            signal: opts.signal,
            headers: {}
        };

        if (data && !['GET', 'HEAD'].includes(method.toUpperCase())) {
            if (data instanceof FormData) {
                options.body = data;
            } else {
                options.headers['Content-Type'] = 'application/json';
                options.body = JSON.stringify(data);
            }
        }

        options.credentials = 'same-origin';
        if (opts.cache) options.cache = opts.cache;
        const response = await window.GmsApi.requestRaw(url, options);
        const contentType = response.headers.get('content-type') || '';
        let result = null;

        if (contentType.includes('application/json')) {
            try {
                result = await response.json();
            } catch (jsonError) {
                window.GmsApi.requireActiveRequest(opts.signal);
                if (!(jsonError instanceof SyntaxError)) throw jsonError;
                result = { success: response.ok, error: '响应 JSON 解析失败' };
            }
        } else {
            const text = await response.text();
            result = text ? { success: response.ok, message: normalizeApiTextError(text) } : { success: response.ok };
        }

        window.GmsApi.requireActiveRequest(opts.signal);
        if (!result || typeof result !== 'object') {
            result = { success: response.ok };
        }

        if (result.client_id && !state.currentUser) {
            state.clientId = result.client_id;
            if (result.client_id.startsWith('unknown@') && !state.usernameDetectShown) {
                state.usernameDetectShown = true;
                window.GmsResources.timeout(() => {
                    if (!window.GmsDocumentAbort.signal.aborted) showUsernameDetectModal(result.ip);
                }, 500);
            }
        }

        if (!response.ok) {
            const error = window.GmsApi.responseError(response, result);
            const needsElevation = error.elevationRequired;
            // Background polls never trigger interactive elevation prompts.
            if (needsElevation && !opts._elevationRetried && !opts.background && (opts.shouldRetry?.() ?? true)) {
                const granted = await (window.requestElevatedAccess
                    ? window.requestElevatedAccess('需要管理员权限执行此操作') : Promise.resolve(false));
                window.GmsApi.requireActiveRequest(opts.signal);
                if (granted && (opts.shouldRetry?.() ?? true)) {
                    return _apiCallOnce(url, method, data, { ...opts, _elevationRetried: true });
                }
            }
            error.message = normalizeApiErrorMessage(error.message, response.status);
            if (response.status === 401) {
                error.suppressToast = true;
                // Only interactive user requests reopen the auth gate (need_password is SSH auth, not session expiry).
                if (state.authRequired && !opts.background && !result.need_password) {
                    state.authGateDismissed = false;
                    showAuthGate(false);
                }
            }
            if (needsElevation) {
                error.elevationRequired = true;
                error.suppressToast = true;
            }
            if (result.need_password) {
                error.needPassword = true;
                error.suppressToast = true;
            }
            if (result.device_host) error.deviceHost = result.device_host;
            if (result.install_guide) error.installGuide = result.install_guide;
            throw error;
        }

        return result;
    } catch (error) {
        if (isApiRequestCancelled(error, opts.signal)) throw error;
        if (!error.suppressToast && !opts.silentToast && !(opts.background && error?.network && !window.GmsService?.available())) {
            showToast(error.message, 'error');
        }
        throw error;
    }
}

async function fetchAuthStatus() {
    return window.GmsService.authStatus(window.GmsDocumentAbort.signal);
}

function runAfterAuthReady(callback) {
    const invoke = () => {
        if (state.authReady) callback();
    };
    if (state.authReady) {
        invoke();
        return;
    }
    window.GmsResources.listen(window, 'gms:auth-ready', invoke, {once: true});
}

let authGateGeneration = 0;
let authGateRenderer;

async function showAuthGate(setupRequired = false) {
    if (window.parent !== window) {
        try {
            await window.parent.showAuthGate?.(setupRequired);
        } catch (_) { /* A cross-origin parent cannot render this gate. */ }
        return;
    }
    const generation = ++authGateGeneration;
    try {
        if (!authGateRenderer) {
            ({renderAuthGate: authGateRenderer} = await import(window.gmsDeploymentAssetUrl('/static/js/shell/auth-gate.js')));
        }
        if (generation === authGateGeneration && !window.GmsDocumentAbort.signal.aborted) {
            authGateRenderer(setupRequired);
        }
    } catch (error) {
        if (!window.GmsDocumentAbort.signal.aborted) {
            console.error('Auth gate could not load', error);
            showToast('登录界面加载失败，请刷新后重试', 'error');
        }
    }
}

function hideAuthGate() {
    authGateGeneration++;
    const gate = document.getElementById('auth-gate');
    if (gate) gate.style.display = 'none';
    document.body.classList.remove('auth-gate-open');
}

async function logoutCurrentUser() {
    const response = await window.GmsApi.requestRaw('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
    if (!response.ok) throw new Error('退出登录失败');
    gmsPublishIdentityChange();
}

function updateLoginAccountDisplay() {
    const target = document.getElementById('client-account-switch-label');
    if (!target) return;
    const user = state.currentUser;
    if (!user) {
        // Keep last confirmed identity until the new account login succeeds.
        if (target.dataset.lastConfirmedRole) {
            target.textContent = target.dataset.lastConfirmedRole;
            target.title = '等待登录新账号；当前登录身份尚未变更';
            target.setAttribute('aria-label', target.title);
            return;
        }
        target.textContent = '👤 登录中…';
        target.title = '当前网页登录账号正在确认';
        target.removeAttribute('aria-label');
        return;
    }
    const isAdmin = user.role === 'admin';
    target.textContent = isAdmin ? '👑 管理员' : '👤 普通用户';
    target.dataset.lastConfirmedRole = target.textContent;
    target.title = `当前登录：${user.username}（${isAdmin ? '管理员' : '普通用户'}）`;
    target.setAttribute('aria-label', target.title);
}

function restoreAccountPreferences() {
    state.groupView = window.gmsReadPrivateStorage('gms_group_view') === '1';
    state.followFilter = window.gmsReadPrivateStorage('gms_follow_filter') !== '0';
    try {
        const groups = JSON.parse(window.gmsReadPrivateStorage('gms_collapsed_groups') || '[]');
        state.collapsedGroups = new Set(Array.isArray(groups) ? groups : []);
    } catch (_) { state.collapsedGroups = new Set(); }
    state.browserNotificationsEnabled = window.gmsReadPrivateStorage('gms_browser_notifications') === 'true'
        && typeof Notification !== 'undefined' && Notification.permission === 'granted';
}

async function ensureAuthenticatedBeforeAppStart() {
    // Tab restore keeps effective role/elevation grants untouched.
    const status = await fetchAuthStatus();
    state.authRequired = status.auth_required !== false;
    state.defaultAdminUsername = String(status.default_admin_username || '').trim();
    state.authSetupRequired = Boolean(status.setup_required);
    state.authBootstrapTokenRequired = typeof status.bootstrap_token_required === 'boolean'
        ? status.bootstrap_token_required
        : null;
    if (!status.authenticated) {
        state.currentUser = null;
        state.clientId = null;
        updateLoginAccountDisplay();
        state.authReady = !state.authRequired;
        if (state.authReady) restoreAccountPreferences();
        state.elevated = false;
        state.elevatedUntil = null;
        if (state.authRequired) {
            await showAuthGate(Boolean(status.setup_required));
            return false;
        }
        hideAuthGate();
        applyRoleBasedUiAccess();
        return true;
    }
    state.currentUser = status.user || null;
    state.lastConfirmedUser = state.currentUser;
    state.clientId = status.user?.id || null;
    updateLoginAccountDisplay();
    state.authReady = true;
    restoreAccountPreferences();
    _clearElevationExpiryTimer();
    if (status.elevated) {
        _markElevated(status.elevated_until);
    } else {
        state.elevated = false;
        state.elevatedUntil = null;
    }
    hideAuthGate();
    applyRoleBasedUiAccess();
    return true;
}

function applyRoleBasedUiAccess() {
    const isAdmin = isPlatformAdmin();
    document.querySelectorAll('[data-admin-only]').forEach(element => {
        if (!isAdmin && element.contains(document.activeElement)) {
            document.activeElement.blur();
        }
        element.hidden = !isAdmin;
        element.setAttribute('aria-hidden', isAdmin ? 'false' : 'true');
    });
}

function isPlatformAdmin() {
    return state.currentUser ? state.currentUser.role === 'admin' : !state.authRequired;
}

// /api/config/read returns deployment topology and needs a live elevation. A
// caller that already knows the session cannot read it must not issue the
// request: the browser reports every refusal as a console error and the caller
// gets no value back. Endpoints stay authoritative — a stale "yes" here only
// means the caller's own 403 handling runs as before.
function canReadDeploymentConfig() {
    return !state.authRequired || isPlatformAdmin() || state.elevated === true;
}

window.gmsCanReadDeploymentConfig = canReadDeploymentConfig;

window.apiCall = apiCall;
window.ensureAuthenticatedBeforeAppStart = ensureAuthenticatedBeforeAppStart;
window.showAuthGate = showAuthGate;
window.hideAuthGate = hideAuthGate;
window.runAfterAuthReady = runAfterAuthReady;
window.logoutCurrentUser = logoutCurrentUser;
window.applyRoleBasedUiAccess = applyRoleBasedUiAccess;
window.isPlatformAdmin = isPlatformAdmin;
