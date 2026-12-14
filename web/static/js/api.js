// Shared API helpers.

function isApiRequestCancelled(error, signal) {
    return error?.name === 'AbortError' || (signal?.aborted === true && signal.reason?.name !== 'TimeoutError');
}

const AnalysisMode = {
    UPLOAD: 'upload',
    SAVED: 'saved',
    AI: 'ai'
};

function createFormData(mode, params = {}, files = {}) {
    const formData = new FormData();
    formData.append('mode', mode);

    for (const [key, value] of Object.entries(params)) {
        if (value !== undefined && value !== null) {
            formData.append(key, value);
        }
    }

    for (const [key, file] of Object.entries(files)) {
        if (file instanceof File) {
            formData.append(key, file);
        }
    }

    return formData;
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
            const oldClientId = state.clientId;
            state.clientId = result.client_id;

            if (result.client_id.startsWith('unknown@')) {

                if (!state.usernameDetectShown) {
                    state.usernameDetectShown = true;

                    window.GmsResources.timeout(() => {
                        if (!window.GmsDocumentAbort.signal.aborted) showUsernameDetectModal(result.ip);
                    }, 500);
                }
            } else if (oldClientId !== result.client_id) {
            }
        }

        if (!response.ok) {
            const detail = result && typeof result === 'object' ? result.detail : null;
            const needsElevation = response.status === 403
                && detail
                && (detail.elevation_required || (typeof detail === 'object' && detail.elevation_required));
            // 后台轮询（options.background）不允许触发提权弹框：否则轮询
            // 周期性 403 会在用户关闭后立刻再次弹出，形成死循环。
            if (
                needsElevation
                && !opts._elevationRetried
                && !opts.background
                && (opts.shouldRetry?.() ?? true)
            ) {
                const granted = await (window.requestElevatedAccess
                    ? window.requestElevatedAccess('需要管理员权限执行此操作')
                    : Promise.resolve(false));
                window.GmsApi.requireActiveRequest(opts.signal);
                if (granted && (opts.shouldRetry?.() ?? true)) {
                    // 保留调用方 opts（如 silentToast），仅标记已重试一次。
                    return _apiCallOnce(url, method, data, { ...opts, _elevationRetried: true });
                }
            }
            const error = window.GmsApi.responseError(response, result);
            error.message = normalizeApiErrorMessage(error.message, response.status);
            if (response.status === 401) {
                error.suppressToast = true;
                // 用户主动发起的请求失败才重新弹出登录层；后台轮询
                // （options.background）保持静默，尊重用户手动关闭的选择。
                // need_password 表示是来源主机缺少 SSH 凭据（调用方会弹
                // 设备密码框），不是平台会话失效，不应弹全局登录层。
                if (
                    state.authRequired
                    && !opts.background
                    && !result.need_password
                ) {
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
        // 切换弹框/登录层只是“准备切换”，不是切换成功。保留上一次
        // 已确认身份，避免用户误以为实际会话已变更。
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

function clientAccountIdentity() {
    return String(document.getElementById('client-identity')?.textContent || '').trim();
}

function isClientAccountIdentity(identity) {
    return /^[^@\s]+@[^@\s]+$/.test(String(identity || ''));
}

async function resolveClientAccountIdentity() {
    const displayed = clientAccountIdentity();
    if (isClientAccountIdentity(displayed)) return displayed;
    try {
        const response = await window.GmsApi.requestRaw('/api/users/current', {credentials: 'same-origin'});
        if (!response.ok) return '';
        const client = await response.json();
        const ip = String(client.ip || '').trim();
        const storedUsername = ip ? String(localStorage.getItem(`gms_username_${ip}`) || '').trim() : '';
        const identity = storedUsername && ip ? `${storedUsername}@${ip}` : '';
        if (isClientAccountIdentity(identity)) {
            const identityLine = document.getElementById('client-identity');
            if (identityLine) identityLine.textContent = identity;
            return identity;
        }
    } catch (error) {
    }
    return '';
}

function renderClientAccountSwitchIdentity(identity) {
    const identityEl = document.getElementById('client-account-switch-identity');
    const clientLabel = document.getElementById('client-account-switch-client-label');
    const clientOption = document.getElementById('client-account-switch-client-option');
    const adminOption = document.getElementById('client-account-switch-admin-option');
    const status = document.getElementById('client-account-switch-status');
    if (identityEl) identityEl.textContent = identity || '正在识别客户端身份…';
    if (clientLabel) clientLabel.textContent = identity || '当前客户端账号';
    if (clientOption) clientOption.disabled = !identity;
    const user = state.currentUser || state.lastConfirmedUser || {};
    const isAdmin = user.role === 'admin';
    const isClient = !!identity && !isAdmin && user.username === identity;
    [
        [adminOption, isAdmin],
        [clientOption, isClient],
    ].forEach(function ([option, current]) {
        if (!option) return;
        option.classList.toggle('is-current', current);
        option.setAttribute('aria-current', current ? 'true' : 'false');
    });
    if (status) status.textContent = identity
        ? '仅切换网页登录账号，需输入目标账号密码。'
        : '仅切换网页登录账号，需输入目标账号密码；客户端身份识别中。';
}

async function openClientAccountSwitchModal() {
    renderClientAccountSwitchIdentity('');
    ModalManager.open('client-account-switch-modal');
    renderClientAccountSwitchIdentity(await resolveClientAccountIdentity());
}

function closeClientAccountSwitchModal() {
    ModalManager.close('client-account-switch-modal');
}

async function selectClientAccountSwitch(target) {
    if (target !== 'admin' && target !== 'client') return;
    const identity = target === 'client' ? await resolveClientAccountIdentity() : '';
    if (target === 'client' && !identity) {
        renderClientAccountSwitchIdentity('');
        ModalManager.open('client-account-switch-modal');
        return;
    }
    // Keep the existing authenticated session until the replacement succeeds.
    closeClientAccountSwitchModal();
    const usernameInput = document.getElementById('auth-username');
    if (usernameInput) {
        usernameInput.dataset.accountSwitchTarget = target;
        usernameInput.readOnly = target === 'client';
        const adminUsername = String(state.defaultAdminUsername || '').trim();
        usernameInput.value = target === 'client' ? identity : adminUsername;
        usernameInput.placeholder = target === 'client' ? identity : '管理员账号';
    }
    state.authGateDismissed = false;
    await showAuthGate(false);
    document.getElementById('auth-password')?.focus();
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
    // Admin role authority and temporary user grants share the effective status.
    // Restoring a browser tab must not revoke another tab's session grant.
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

window.AnalysisMode = AnalysisMode;
window.createFormData = createFormData;
window.apiCall = apiCall;
window.ensureAuthenticatedBeforeAppStart = ensureAuthenticatedBeforeAppStart;
window.showAuthGate = showAuthGate;
window.hideAuthGate = hideAuthGate;
window.runAfterAuthReady = runAfterAuthReady;
window.logoutCurrentUser = logoutCurrentUser;
window.openClientAccountSwitchModal = openClientAccountSwitchModal;
window.closeClientAccountSwitchModal = closeClientAccountSwitchModal;
window.selectClientAccountSwitch = selectClientAccountSwitch;
window.applyRoleBasedUiAccess = applyRoleBasedUiAccess;
window.isPlatformAdmin = isPlatformAdmin;
