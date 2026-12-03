// Shared API helpers.

// Pin each document to the identity it was initialized with. Cookies are
// shared across tabs; an old document must never act with a new account.
let gmsDocumentActor = null;
let gmsIdentityReloading = false;
const gmsNativeFetch = window.fetch.bind(window);
const GMS_ACCOUNT_EVENT = 'gms_account_session_changed';
function gmsReloadIdentity() {
    if (gmsIdentityReloading) return;
    gmsIdentityReloading = true;
    window.GmsDocumentAbort?.abort();
    window.location.reload();
}
function gmsPublishIdentityChange() {
    try { localStorage.setItem(GMS_ACCOUNT_EVENT, String(Date.now()) + ':' + Math.random().toString(36).slice(2)); } catch (_) {}
    gmsReloadIdentity();
}
window.addEventListener('storage', event => {
    if (event.key === GMS_ACCOUNT_EVENT) gmsReloadIdentity();
});
window.addEventListener('pageshow', event => {
    if (event.persisted) gmsReloadIdentity();
});
window.fetch = async function(input, init = {}) {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    let actor = gmsDocumentActor;
    if (actor === null && window.parent !== window) {
        try { actor = window.parent.gmsExpectedDocumentActor?.() ?? null; } catch (_) {}
    }
    const localApi = url.origin === location.origin && url.pathname.startsWith('/api/');
    const documentSignal = localApi ? window.GmsDocumentAbort?.signal : null;
    if (localApi) {
        if (gmsIdentityReloading || documentSignal?.aborted) {
            throw new DOMException('登录页面已失效', 'AbortError');
        }
        const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
        if (actor !== null) headers.set('X-GMS-Expected-Actor', encodeURIComponent(actor));
        // Raw fetch callers and Request objects share the document lifetime
        // without losing their own cancellation signal.
        const callerSignal = init.signal ?? (input instanceof Request ? input.signal : null);
        const signal = documentSignal && callerSignal && callerSignal !== documentSignal
            ? AbortSignal.any([documentSignal, callerSignal])
            : documentSignal || callerSignal;
        init = {...init, headers, signal};
    }
    const response = await gmsNativeFetch(input, init);
    if (localApi && (gmsIdentityReloading || documentSignal?.aborted)) {
        throw new DOMException('登录页面已失效', 'AbortError');
    }
    if (localApi && response.headers.get('X-GMS-Identity-Changed') === '1') {
        gmsReloadIdentity();
        throw new DOMException('登录身份已变化', 'AbortError');
    }
    return response;
};
window.gmsExpectedDocumentActor = () => gmsDocumentActor;

// A WebSocket opened by a stale document must not silently adopt the
// replacement cookie. Pin the handshake to the same identity as fetch.
// The public actor ID is not a credential: the server still verifies Cookie.
const GmsNativeWebSocket = window.WebSocket;
window.WebSocket = class extends GmsNativeWebSocket {
    constructor(url, protocols) {
        const endpoint = new URL(url, location.href);
        if (endpoint.protocol === 'http:') endpoint.protocol = 'ws:';
        if (endpoint.protocol === 'https:') endpoint.protocol = 'wss:';
        const localApi = endpoint.host === location.host && endpoint.pathname.startsWith('/api/');
        let actor = gmsDocumentActor;
        if (actor === null && window.parent !== window) {
            try { actor = window.parent.gmsExpectedDocumentActor?.() ?? null; } catch (_) {}
        }
        if (localApi) {
            if (gmsIdentityReloading || window.GmsDocumentAbort?.signal.aborted) {
                throw new DOMException('登录页面已失效', 'AbortError');
            }
            if (actor !== null) endpoint.searchParams.set('_gms_actor', actor);
        }
        super(localApi ? endpoint.href : url, protocols);
    }
};

// Account-private browser preferences never fall back to a host or an
// unscoped legacy key. The document actor is pinned until reload.
window.gmsPrivateStorageKey = function(key) {
    if (gmsIdentityReloading || !state.authReady || !gmsDocumentActor) return null;
    return key + ':' + encodeURIComponent(gmsDocumentActor);
};
// Storage namespace is fixed by the authenticated document, never by a
// transient elevated role or a mutable host display name.
window.gmsReadPrivateStorage = function(key, session = false) {
    const scoped = window.gmsPrivateStorageKey(key);
    try { return scoped ? (session ? sessionStorage : localStorage).getItem(scoped) : null; }
    catch (_) { return null; }
};
window.gmsWritePrivateStorage = function(key, value, session = false) {
    const scoped = window.gmsPrivateStorageKey(key);
    try { if (scoped) (session ? sessionStorage : localStorage).setItem(scoped, value); } catch (_) {}
};
window.gmsRemovePrivateStorage = function(key, session = false) {
    const scoped = window.gmsPrivateStorageKey(key);
    try { if (scoped) (session ? sessionStorage : localStorage).removeItem(scoped); } catch (_) {}
};

window.GmsDocumentAbort = new AbortController();
window.addEventListener('pagehide', () => window.GmsDocumentAbort.abort());
window.addEventListener('pageshow', event => {
    if (event.persisted && window.GmsDocumentAbort.signal.aborted) {
        window.GmsDocumentAbort = new AbortController();
    }
});

function isApiRequestCancelled(error, signal) {
    return signal?.aborted === true || error?.name === 'AbortError';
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
    return _apiCallOnce(url, method, data, {
        _elevationRetried: false, signal: window.GmsDocumentAbort.signal, ...opts
    });
}

async function _apiCallOnce(url, method, data, opts) {
    try {
        const options = {
            method,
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
        const response = await fetch(url, options);
        const contentType = response.headers.get('content-type') || '';
        let result = null;

        if (contentType.includes('application/json')) {
            try {
                result = await response.json();
            } catch (jsonError) {
                result = { success: response.ok, error: '响应 JSON 解析失败' };
            }
        } else {
            const text = await response.text();
            result = text ? { success: response.ok, message: normalizeApiTextError(text) } : { success: response.ok };
        }

        if (!result || typeof result !== 'object') {
            result = { success: response.ok };
        }

        if (result.client_id && !state.currentUser) {
            const oldClientId = state.clientId;
            state.clientId = result.client_id;

            if (result.client_id.startsWith('unknown@')) {
                debugLog(`[apiCall] Detected unknown client: ${result.client_id}`);

                if (!state.usernameDetectShown) {
                    state.usernameDetectShown = true;
                    debugLog('[apiCall] Showing username detect modal for:', result.ip);

                    setTimeout(() => {
                        showUsernameDetectModal(result.ip);
                    }, 500);
                }
            } else if (oldClientId !== result.client_id) {
                debugLog(`[apiCall] Updated state.clientId: ${oldClientId} -> ${result.client_id}`);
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
                debugLog('[apiCall] 403 elevation_required — prompting for admin credentials');
                const granted = await (window.requestElevatedAccess
                    ? window.requestElevatedAccess('需要管理员权限执行此操作')
                    : Promise.resolve(false));
                if (granted && (opts.shouldRetry?.() ?? true)) {
                    // 保留调用方 opts（如 silentToast），仅标记已重试一次。
                    return _apiCallOnce(url, method, data, { ...opts, _elevationRetried: true });
                }
            }
            const rawMessage = (
                (typeof detail === 'string'
                    ? detail
                    : detail && (detail.message || detail.detail))
                || result.error
                || result.message
                || 'Request failed'
            );
            // 后端某些校验错误（如 FastAPI 422）的 detail 是数组/对象；
            // 直接 String() 会变成 "[object Object]"，必须先做结构化提取。
            const friendlyMessage = typeof rawMessage === 'string'
                ? rawMessage
                : (() => {
                    try {
                        if (Array.isArray(rawMessage)) {
                            return rawMessage.map(item => item?.msg || JSON.stringify(item)).join('; ');
                        }
                        return rawMessage?.message || JSON.stringify(rawMessage);
                    } catch (e) {
                        return 'Request failed';
                    }
                })();
            const error = new Error(
                normalizeApiErrorMessage(friendlyMessage, response.status)
            );
            error.status = response.status;
            const structured = detail && typeof detail === 'object' ? detail : result;
            error.code = structured?.code || structured?.error_code || '';
            error.retryable = structured?.retryable === true;
            error.remediation = structured?.next_actions || structured?.remediation || '';
            error.details = structured?.details || structured?.error_details || structured?.network_quality || {};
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
        // fetch 自身抛错（连接被拒/断网/超时）没有 HTTP 状态：标记为网络层
        // 失败，让后台轮询把它当预期的瞬态现象处理，而不是程序错误。
        // 服务重启、笔记本休眠唤醒都会短暂命中这里。
        if (!error.status && error instanceof TypeError) {
            error.network = true;
        }
        debugLog('API Error:', error);
        if (!error.suppressToast && !opts.silentToast) {
            showToast(error.message, 'error');
        }
        throw error;
    }
}

async function fetchAuthStatus() {
    const response = await fetch('/api/auth/status', { credentials: 'same-origin' });
    if (!response.ok) {
        throw new Error('认证状态检查失败');
    }
    return response.json();
}

function runAfterAuthReady(callback) {
    const invoke = () => {
        if (state.authReady) callback();
    };
    if (state.authReady) {
        invoke();
        return;
    }
    window.addEventListener('gms:auth-ready', invoke, {once: true});
}

function showAuthGate(setupRequired = false) {
    // A Shell accidentally loaded inside an iframe never owns credentials UI.
    if (window.parent !== window) {
        try {
            if (typeof window.parent.showAuthGate === 'function') {
                window.parent.showAuthGate(setupRequired);
            }
        } catch (_) { /* Cross-origin parents cannot own this Shell. */ }
        return;
    }
    setupRequired = Boolean(setupRequired || state.authSetupRequired);
    const gate = document.getElementById('auth-gate');
    if (!gate) return;
    // 用户手动关闭后仍处于未认证状态：后台轮询/初始化请求的 401 静默
    // 跳过（避免刚关掉就被弹回），只有主动操作会清除 dismissed 再弹出。
    if (!setupRequired && state.authGateDismissed) return;
    const active = document.activeElement;
    const focusInsideGate = active && gate.contains(active);
    // 登录层已显示时不重复抢占输入焦点。
    const wasVisible = gate.style.display === 'flex';
    const modeChanged = gate.classList.contains('setup-mode') !== setupRequired;
    // Publish the auth state before cancellation callbacks can request a dialog.
    gate.style.display = 'flex';
    document.body.classList.add('auth-gate-open');
    if (!wasVisible && typeof ModalManager !== 'undefined') ModalManager.closeAll();
    gate.classList.toggle('setup-mode', setupRequired);
    if (!wasVisible || modeChanged) {
        const guide = document.getElementById('auth-sshd-guide');
        if (guide) {
            guide.style.display = 'none';
            guide.setAttribute('aria-hidden', 'true');
        }
        const form = gate.querySelector('form.auth-panel');
        if (form) form.style.display = '';
    }
    const title = document.getElementById('auth-title');
    const submit = document.getElementById('auth-submit');
    const bootstrapTokenRow = document.getElementById('auth-bootstrap-token-row');
    const bootstrapTokenInput = document.getElementById('auth-bootstrap-token');
    const bootstrapTokenHelp = document.getElementById('auth-bootstrap-token-help');
    const usernameInput = document.getElementById('auth-username');
    const passwordInput = document.getElementById('auth-password');
    const usernameHelp = document.getElementById('auth-username-help');
    const passwordHelp = document.getElementById('auth-password-help');
    if (title) title.textContent = setupRequired ? '初始化管理员账户' : '登录';
    if (submit) submit.textContent = setupRequired ? '创建管理员并进入' : '登录';
    const needsBootstrapToken = setupRequired && state.authBootstrapTokenRequired !== false;
    if (bootstrapTokenRow) bootstrapTokenRow.style.display = needsBootstrapToken ? 'flex' : 'none';
    if (bootstrapTokenHelp) bootstrapTokenHelp.hidden = !needsBootstrapToken;
    if (bootstrapTokenInput) bootstrapTokenInput.required = needsBootstrapToken;
    if (usernameInput) {
        usernameInput.placeholder = setupRequired ? '管理员账号' : '管理员账号，或正在读取客户端身份…';
        usernameInput.autocomplete = setupRequired ? 'off' : 'username';
        if (setupRequired && usernameInput.dataset.setupDefaultApplied !== 'true') {
            usernameInput.value = 'gms';
            usernameInput.dataset.setupDefaultApplied = 'true';
            delete usernameInput.dataset.autoFilled;
        }
    }
    if (passwordInput) {
        passwordInput.placeholder = setupRequired ? '管理员密码' : '管理员密码或客户端 SSH 密码';
        passwordInput.autocomplete = setupRequired ? 'new-password' : 'current-password';
    }
    // Setup already identifies both fields in the title and labels.
    // Keep the distinct platform/SSH guidance available for normal login.
    const switchTarget = usernameInput?.dataset.accountSwitchTarget;
    if (usernameHelp) {
        usernameHelp.hidden = setupRequired;
        if (!setupRequired) usernameHelp.textContent = switchTarget === 'admin'
            ? '请输入管理员账号，此处不使用客户端 SSH 账号。'
            : switchTarget === 'client'
                ? '当前客户端账号固定为本机身份。'
                : '管理员账号，或 用户名@客户端IP（SSH 账号）。';
    }
    if (passwordHelp) {
        passwordHelp.hidden = setupRequired;
        if (!setupRequired) passwordHelp.textContent = switchTarget === 'admin'
            ? '请输入管理员平台密码。'
            : switchTarget === 'client'
                ? '请输入该客户端账号的 SSH 密码。'
                : '管理员用平台密码；客户端用 SSH 密码。';
    }
    if (usernameInput) {
        if (setupRequired) usernameInput.removeAttribute('aria-describedby');
        else usernameInput.setAttribute('aria-describedby', 'auth-username-help');
    }
    if (passwordInput) {
        if (setupRequired) passwordInput.removeAttribute('aria-describedby');
        else passwordInput.setAttribute('aria-describedby', 'auth-password-help');
    }
    const message = document.getElementById('auth-message');
    if (message && (!wasVisible || modeChanged)) message.textContent = '';
    // 所有模式均允许关闭登录层：关闭后以未认证状态继续，受限操作会
    // 再次弹出登录层（而非把用户困在全屏遮罩里）。
    const closeBtn = document.getElementById('auth-close');
    if (closeBtn) closeBtn.style.display = 'block';
    if (setupRequired) {
        hideClientSshWarning();
    } else {
        if (usernameInput && usernameInput.dataset.sshProbeBound !== 'true') {
            usernameInput.dataset.sshProbeBound = 'true';
            usernameInput.addEventListener('input', scheduleClientSshCheck);
        }
        // 先完成客户端身份预填，再仅对 SSH用户@来源IP 账号探测端口。
        prefillAuthUsernameFromClient().finally(checkClientSshAtGate);
    }
    if (!wasVisible && !focusInsideGate) {
        setTimeout(() => {
            if (document.activeElement && gate.contains(document.activeElement)) return;
            const usernameInput = document.getElementById('auth-username');
            const passwordInput = document.getElementById('auth-password');
            (usernameInput?.value ? passwordInput : usernameInput)?.focus();
        }, 0);
    }
}

async function prefillAuthUsernameFromClient() {
    const usernameInput = document.getElementById('auth-username');
    const usernameHelp = document.getElementById('auth-username-help');
    const defaultPlaceholder = '用户名@客户端IP，例如 gms@192.0.2.10';
    if (!usernameInput) return;
    if (usernameInput.dataset.accountSwitchTarget === 'admin') {
        usernameInput.readOnly = false;
        usernameInput.placeholder = '管理员账号';
        return;
    }
    if (usernameInput.dataset.accountSwitchTarget === 'client') {
        usernameInput.readOnly = true;
        return;
    }
    if (usernameInput.value.trim()) {
        usernameInput.placeholder = defaultPlaceholder;
        return;
    }
    try {
        const response = await fetch('/api/users/current', { credentials: 'same-origin' });
        if (!response.ok) return;
        const client = await response.json();
        // A delayed login prefill must not overwrite setup or typed input.
        if (document.getElementById('auth-gate')?.classList.contains('setup-mode')
                || usernameInput.value.trim() || usernameInput.dataset.accountSwitchTarget) return;
        const clientIp = String(client.ip || '').trim();
        const identity = String(
            client.display_client_id
            || (client.username && client.ip ? `${client.username}@${client.ip}` : '')
            || ''
        ).trim();
        if (identity.includes('@') && identity !== 'unknown@unknown') {
            usernameInput.value = identity;
            usernameInput.dataset.autoFilled = 'true';
        } else if (clientIp && clientIp !== 'unknown') {
            // placeholder 已给出完整格式示例（用户名@IP，例如 gms@IP），
            // help 不再重复同样的内容。
            usernameInput.placeholder = `用户名@${clientIp}，例如 gms@${clientIp}`;
        }
    } catch (error) {
        debugLog('[Auth] client identity prefill failed:', error);
    } finally {
        if (usernameInput.placeholder.includes('正在读取客户端身份')) {
            usernameInput.placeholder = defaultPlaceholder;
        }
    }
}

function hideAuthGate() {
    const gate = document.getElementById('auth-gate');
    if (gate) gate.style.display = 'none';
    document.body.classList.remove('auth-gate-open');
}

async function copyAuthBootstrapCommand(button) {
    try {
        const command = button.closest('.auth-bootstrap-command')?.querySelector('.auth-bootstrap-command-text')?.textContent;
        if (!command) throw new Error('缺少初始化令牌命令');
        await copyTextToClipboard(command);
        showToast('获取初始化令牌命令已复制', 'success');
    } catch (_) {
        showToast('复制失败，请检查浏览器剪贴板权限后重试', 'error');
    }
}

function closeAuthGate() {
    // 关闭只解除遮罩，不授权未认证页面启动。账号切换取消时保留已确认会话。
    state.authGateDismissed = !state.authSetupRequired;
    const usernameInput = document.getElementById('auth-username');
    if (usernameInput) {
        delete usernameInput.dataset.accountSwitchTarget;
        usernameInput.readOnly = false;
    }
    hideAuthGate();
    if (state.authReady) continueAppInitialization();
}

document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const gate = document.getElementById('auth-gate');
    if (gate && gate.style.display === 'flex') {
        // 登录层不是 ModalManager 管理的弹框；在其可见时优先关闭登录层，
        // 避免被底层弹框的 Esc 处理抢占。
        event.preventDefault();
        event.stopImmediatePropagation();
        closeAuthGate();
    }
}, true);

let clientSshCheckTimer = null;
let clientSshCheckGeneration = 0;

function hideClientSshWarning() {
    const banner = document.getElementById('auth-ssh-warning');
    if (banner) banner.style.display = 'none';
}

function scheduleClientSshCheck() {
    clientSshCheckGeneration += 1;
    hideClientSshWarning();
    if (clientSshCheckTimer) clearTimeout(clientSshCheckTimer);
    clientSshCheckTimer = setTimeout(() => {
        clientSshCheckTimer = null;
        checkClientSshAtGate();
    }, 350);
}

async function checkClientSshAtGate() {
    const banner = document.getElementById('auth-ssh-warning');
    const username = document.getElementById('auth-username')?.value.trim() || '';
    const at = username.lastIndexOf('@');
    const loginHost = at > 0 ? username.slice(at + 1).trim() : '';
    const looksLikeIp = /^(?:\d{1,3}\.){3}\d{1,3}$/.test(loginHost) || loginHost.includes(':');
    if (!banner || !looksLikeIp) {
        hideClientSshWarning();
        return;
    }
    const generation = ++clientSshCheckGeneration;
    let result = null;
    try {
        const response = await fetch('/api/auth/client-ssh-status', { credentials: 'same-origin' });
        if (response.ok) result = await response.json();
    } catch (error) {
        debugLog('[Auth] client SSH probe failed:', error);
    }
    if (generation !== clientSshCheckGeneration) return;
    // 只解释“当前浏览器来源主机”的客户端 SSH 登录。管理员账号或
    // 显式填写其他主机时不展示无关警告。
    if (!result || result.ssh_reachable || loginHost !== String(result.client_ip || '')) {
        hideClientSshWarning();
        return;
    }
    const textEl = document.getElementById('auth-ssh-warning-text');
    if (textEl) textEl.textContent = result.hint || '未检测到本机 SSH 服务（端口 22），登录验证需要它。';
    const link = document.getElementById('auth-ssh-warning-link');
    if (link) {
        link.onclick = () => showAuthSshdGuide(
            result.hint || '无法通过 SSH 连接到客户端主机',
            result.install_guide || ''
        );
    }
    banner.style.display = 'block';
}

function showAuthSshdGuide(reason, guide) {
    const panel = document.getElementById('auth-sshd-guide');
    const form = document.getElementById('auth-gate')?.querySelector('form.auth-panel');
    if (!panel || !form) return;
    const reasonEl = document.getElementById('auth-sshd-guide-reason');
    const guideEl = document.getElementById('auth-sshd-guide-content');
    if (reasonEl) reasonEl.textContent = reason;
    if (guideEl) guideEl.textContent = guide || '未获取到安装指南，请在 Windows 上以管理员身份安装 OpenSSH Server 并启动 sshd 服务。';
    form.style.display = 'none';
    panel.style.display = 'flex';
    panel.setAttribute('aria-hidden', 'false');
}

function closeAuthSshdGuide() {
    const panel = document.getElementById('auth-sshd-guide');
    const form = document.getElementById('auth-gate')?.querySelector('form.auth-panel');
    if (panel) {
        panel.style.display = 'none';
        panel.setAttribute('aria-hidden', 'true');
    }
    if (form) form.style.display = '';
    const message = document.getElementById('auth-message');
    if (message) message.textContent = '';
    const passwordInput = document.getElementById('auth-password');
    if (passwordInput) passwordInput.focus();
}

async function submitAuthForm() {
    const username = document.getElementById('auth-username')?.value.trim() || '';
    const password = document.getElementById('auth-password')?.value || '';
    const bootstrapToken = document.getElementById('auth-bootstrap-token')?.value || '';
    const accountSwitchTarget = document.getElementById('auth-username')?.dataset.accountSwitchTarget || '';
    const setupRequired = document.getElementById('auth-gate')?.classList.contains('setup-mode');
    const message = document.getElementById('auth-message');
    const submit = document.getElementById('auth-submit');
    if (submit?.disabled) return;
    if (message) message.textContent = '';
    if (submit) submit.disabled = true;
    try {
        const headers = { 'Content-Type': 'application/json' };
        if (setupRequired && bootstrapToken) {
            headers['X-GMS-Bootstrap-Token'] = bootstrapToken;
        }
        const response = await fetch(setupRequired ? '/api/auth/setup' : '/api/auth/login', {
            method: 'POST',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({
                username, password, display_name: setupRequired ? username : '',
                account_switch_target: accountSwitchTarget,
            })
        });
        const result = await response.json().catch(() => ({ success: false, error: '认证响应解析失败' }));
        if (!response.ok || result.success === false) {
            // 客户端 SSH 服务不可达（未安装 SSHD 等）：登录验证依赖回连客户端
            // 的 SSH，此时在登录层内直接展示安装指南，用户装好后返回重试即可。
            if (result.error_code === 'client_ssh_unavailable') {
                showAuthSshdGuide(result.error || '无法通过 SSH 连接到客户端主机', result.install_guide || '');
                return;
            }
            throw new Error(result.error || result.message || '认证失败');
        }
        // A successful login replaces the prior cookie. Rebuild all modules
        // and embedded pages; never re-use the previous account's state.
        gmsPublishIdentityChange();
    } catch (error) {
        if (message) message.textContent = error.message;
    } finally {
        if (submit) submit.disabled = false;
    }
}

async function logoutCurrentUser() {
    const response = await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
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
        const response = await fetch('/api/users/current', {credentials: 'same-origin'});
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
        debugLog('[Auth] client identity resolution failed:', error);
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
    showAuthGate(false);
    document.getElementById('auth-password')?.focus();
}

function restoreAccountPreferences() {
    state.groupView = window.gmsReadPrivateStorage('gms_group_view') === '1';
    state.followFilter = window.gmsReadPrivateStorage('gms_follow_filter') !== '0';
    try {
        const groups = JSON.parse(window.gmsReadPrivateStorage('gms_collapsed_groups') || '[]');
        state.collapsedGroups = new Set(Array.isArray(groups) ? groups : []);
    } catch (_) { state.collapsedGroups = new Set(); }
    state.currentLogTab = window.gmsReadPrivateStorage('gms_test_log_tab', true) === 'module' ? 'module' : 'system';
    state.browserNotificationsEnabled = window.gmsReadPrivateStorage('gms_browser_notifications') === 'true'
        && typeof Notification !== 'undefined' && Notification.permission === 'granted';
}

async function ensureAuthenticatedBeforeAppStart() {
    // Admin role authority and temporary user grants share the effective status.
    // Restoring a browser tab must not revoke another tab's session grant.
    const status = await fetchAuthStatus();
    gmsDocumentActor = status.authenticated && status.user?.id ? 'user:' + status.user.id : 'anonymous';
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
            showAuthGate(Boolean(status.setup_required));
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

window.AnalysisMode = AnalysisMode;
window.createFormData = createFormData;
window.apiCall = apiCall;
window.ensureAuthenticatedBeforeAppStart = ensureAuthenticatedBeforeAppStart;
window.showAuthGate = showAuthGate;
window.hideAuthGate = hideAuthGate;
window.closeAuthGate = closeAuthGate;
window.showAuthSshdGuide = showAuthSshdGuide;
window.closeAuthSshdGuide = closeAuthSshdGuide;
window.submitAuthForm = submitAuthForm;
window.prefillAuthUsernameFromClient = prefillAuthUsernameFromClient;
window.runAfterAuthReady = runAfterAuthReady;
window.logoutCurrentUser = logoutCurrentUser;
window.openClientAccountSwitchModal = openClientAccountSwitchModal;
window.closeClientAccountSwitchModal = closeClientAccountSwitchModal;
window.selectClientAccountSwitch = selectClientAccountSwitch;
window.applyRoleBasedUiAccess = applyRoleBasedUiAccess;
window.isPlatformAdmin = isPlatformAdmin;
