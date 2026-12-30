// ==================== 设备主机密码输入 ====================
function showDevicePasswordModal(deviceHost, action = 'usbip', onSaved = null) {
    pendingUsbipDeviceHost = deviceHost || pendingUsbipDeviceHost || '';
    pendingDevicePasswordAction = action || 'usbip';
    pendingDevicePasswordRetry = typeof onSaved === 'function' ? onSaved : null;
    // 显示层用可读的主机地址；后端回退值若是裸 client_id（非 user@ip）则优先
    // 用配置里的 device_host/usbip_device_host，仍无可读值时给友好提示。
    const displayHost = (() => {
        if (deviceHost && deviceHost.includes('@')) return deviceHost;
        const cfg = state.config || {};
        const configured = cfg.usbip_device_host || cfg.device_host;
        if (configured && configured.includes('@')) return configured;
        return deviceHost || configured || '（未配置主机）';
    })();
    const hostInput = document.getElementById('device-host-display');
    hostInput.value = displayHost;
    hostInput.readOnly = pendingDevicePasswordAction === 'terminal';
    const title = document.getElementById('device-password-modal-title');
    if (title) title.textContent = pendingDevicePasswordAction === 'terminal'
        ? '主机终端 SSH 密码'
        : '设备主机 SSH 密码';
    document.getElementById('device-pswd').value = '';
    ModalManager.open('device-password-modal');
    document.getElementById('device-pswd').focus();
}

function closeDevicePasswordModal() {
    ModalManager.close('device-password-modal');
    pendingDevicePasswordRetry = null;
}

// ==================== Username Detection Modal ====================
function showUsernameDetectModal(clientIp) {
    // 登录层显示时不叠加客户端主机识别弹框。
    const authGate = document.getElementById('auth-gate');
    if (authGate && authGate.style.display === 'flex') {
        debugLog('[UsernameDetect] Skipped: platform auth-gate is showing');
        return;
    }
    document.getElementById('username-detect-ip').value = clientIp;
    document.getElementById('username-detect-username').value = '';
    document.getElementById('username-detect-password').value = '';
    ModalManager.open('username-detect-modal');
    document.getElementById('username-detect-username').focus();
}

function closeUsernameDetectModal() {
    ModalManager.close('username-detect-modal');
}

// 敏感操作管理员二次认证。

let _elevationExpiryTimer = null;
const _MAX_ELEVATION_TIMER_MS = 0x7fffffff;
const _ELEVATION_SYNC_CHANNEL = 'gms_auth_elevation';
const _ELEVATION_STORAGE_KEY = 'gms_auth_elevation_sync';

let _elevationBroadcastChannel = null;

function _publishElevationSync(type, elevatedUntil = null) {
    const payload = { type, elevatedUntil: elevatedUntil || null, ts: Date.now() };
    try {
        _elevationBroadcastChannel?.postMessage(payload);
    } catch (_) {
        // Ignore cross-tab channel errors in restricted contexts.
    }
    try {
        window.localStorage?.setItem(_ELEVATION_STORAGE_KEY, JSON.stringify(payload));
    } catch (_) {
        // Ignore storage quota or privacy-mode errors.
    }
}

function _applyRemoteElevationSync(payload) {
    if (!payload || typeof payload !== 'object') return;
    if (payload.type === 'elevated' && payload.elevatedUntil) {
        _markElevated(payload.elevatedUntil, { broadcast: false });
    } else if (payload.type === 'cleared') {
        _clearLocalElevation({ broadcast: false });
    }
}

function _initElevationCrossTabSync() {
    if (typeof window.BroadcastChannel === 'function') {
        try {
            _elevationBroadcastChannel = new window.BroadcastChannel(_ELEVATION_SYNC_CHANNEL);
            _elevationBroadcastChannel.onmessage = (event) => _applyRemoteElevationSync(event?.data);
        } catch (_) {
            _elevationBroadcastChannel = null;
        }
    }
    window.GmsResources?.listen?.(window, 'storage', (event) => {
        if (event.key !== _ELEVATION_STORAGE_KEY || !event.newValue) return;
        try {
            _applyRemoteElevationSync(JSON.parse(event.newValue));
        } catch (_) {
            // Ignore malformed storage payloads.
        }
    });
}
_initElevationCrossTabSync();

function _clearElevationExpiryTimer() {
    _elevationExpiryTimer?.();
    _elevationExpiryTimer = null;
}

function _clearLocalElevation({ broadcast = false } = {}) {
    _clearElevationExpiryTimer();
    state.elevated = false;
    state.elevatedUntil = null;
    if (broadcast) _publishElevationSync('cleared');
}

function _syncElevationFromStatus(status) {
    if (status && status.authenticated && status.elevated) {
        _markElevated(status.elevated_until, { broadcast: false });
        return true;
    }
    _clearLocalElevation({ broadcast: false });
    return false;
}

function _markElevated(elevatedUntilIso, { broadcast = false } = {}) {
    state.elevated = true;
    state.elevatedUntil = elevatedUntilIso || null;
    _clearElevationExpiryTimer();
    if (elevatedUntilIso) {
        const expiresAt = new Date(elevatedUntilIso).getTime();
        if (!Number.isFinite(expiresAt)) {
            _clearLocalElevation({ broadcast: false });
            return;
        }
        const scheduleExpiry = () => {
            const remaining = expiresAt - Date.now();
            if (remaining <= 0) {
                _clearLocalElevation({ broadcast: false });
                debugLog('[Elevation] expired, admin elevation cleared');
                return;
            }
            // Browsers clamp delays above signed 32-bit milliseconds; passing
            // a farther expiry can otherwise fire almost immediately. Re-arm
            // long grants in bounded segments and check the absolute deadline.
            _elevationExpiryTimer = window.GmsResources.timeout(
                scheduleExpiry,
                Math.min(remaining, _MAX_ELEVATION_TIMER_MS)
            );
        };
        scheduleExpiry();
    }
    if (broadcast) _publishElevationSync('elevated', state.elevatedUntil);
}

async function resetElevatedAccess() {
    try {
        const response = await window.GmsApi.requestRaw('/api/auth/elevation/reset', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: '{}'
        });
        if (!response.ok) {
            const result = await response.json().catch(() => ({}));
            showToast(result.error || result.message || '退出提权失败', 'error');
            return false;
        }
        _clearLocalElevation({ broadcast: true });
        showToast('已退出临时提权 / Sudo 模式', 'info');
        return true;
    } catch (error) {
        showToast(error?.message || '退出提权失败', 'error');
        return false;
    }
}

/**
 * Ensure the current session has temporary admin elevation before running a
 * sensitive action. Resolves true if already elevated or after successful
 * re-authentication; false if the user cancels or fails.
 *
 * @param {string} actionLabel - what the elevation is for (shown in the modal)
 * @returns {Promise<boolean>}
 */
let _elevationRequestPromise = null;
async function requestElevatedAccess(actionLabel = '需要管理员权限', options = {}) {
    if (!state.authRequired) {
        if (options.allowAnonymousDev) return true;
    }
    if (state.elevated) {
        try {
            const status = await fetchAuthStatus();
            state.defaultAdminUsername = String(status.default_admin_username || '').trim();
            if (_syncElevationFromStatus(status)) {
                debugLog('[Elevation] server confirmed the active elevation');
                return true;
            }
        } catch (error) {
            // 状态检查失败不能假定仍有提权，也不能直接返回 false 当作用户取消：
            // 清空本地状态并继续走提权弹框，让用户重新验证。
            debugLog('[Elevation] could not verify active elevation, falling back to modal', error);
            _clearLocalElevation();
        }
    }
    if (state.authRequired && !state.currentUser) {
        // 未认证时只显示登录层，不打开提权弹框：两层叠加会让 Escape 被
        // auth-gate 的捕获阶段处理器吞掉（api.js），底层弹框永远关不掉
        // （E2E 复现的 .modal.show 残留）。登录完成后页面重新加载用户
        // 列表，提权流程自然重走。
        showAuthGate(state.authSetupRequired);
        return false;
    }
    if (_elevationRequestPromise) {
        debugLog('[Elevation] sharing the active credential prompt');
        return _elevationRequestPromise;
    }
    const modal = document.getElementById('elevate-modal');
    if (!modal) {
        showToast('提权弹框未加载，无法执行此操作', 'error');
        return false;
    }
    const labelEl = document.getElementById('elevate-action-label');
    if (labelEl) {
        labelEl.value = String(actionLabel);
        labelEl.title = labelEl.value;
    }
    const userEl = document.getElementById('elevate-username');
    const pwdEl = document.getElementById('elevate-password');
    const msgEl = document.getElementById('elevate-message');
    if (userEl) userEl.value = '';
    if (pwdEl) pwdEl.value = '';
    if (msgEl) msgEl.textContent = '';
    // auth-elevation 只接受管理员凭据：优先唯一启用的平台管理员，
    // 回退当前用户；user@host 形态的 SSH 身份不是浏览器凭据，不回填。
    const adminName = String(state.defaultAdminUsername || '').trim();
    const currentName = String(state.currentUser?.username || '');
    const prefillName = [adminName, currentName].find(name => name && !name.includes('@')) || '';
    if (userEl && prefillName) {
        userEl.value = prefillName;
    }

    _elevationRequestPromise = new Promise(resolve => {
        const onGranted = (elevatedUntilIso) => {
            _markElevated(elevatedUntilIso, { broadcast: true });
            ModalManager.close('elevate-modal');
            resolve(true);
        };
        const onCancel = () => {
            ModalManager.close('elevate-modal');
            resolve(false);
        };
        // Wire one-shot handlers via onClose + submit; store for cleanup.
        window._elevateResolve = { onGranted, onCancel };
        ModalManager.onClose('elevate-modal', () => {
            if (window._elevateResolve) {
                window._elevateResolve.onCancel();
                window._elevateResolve = null;
            }
        });
        ModalManager.open('elevate-modal');
        window.GmsResources.timeout(() => {
            if (userEl && userEl.value) {
                pwdEl && pwdEl.focus();
            } else {
                userEl && userEl.focus();
            }
        }, 0);
    });
    try {
        return await _elevationRequestPromise;
    } finally {
        _elevationRequestPromise = null;
    }
}

async function submitElevateForm() {
    const username = document.getElementById('elevate-username')?.value.trim() || '';
    const password = document.getElementById('elevate-password')?.value || '';
    const msgEl = document.getElementById('elevate-message');
    const submitBtn = document.querySelector('#elevate-modal .btn-primary');
    if (msgEl) msgEl.textContent = '';
    if (!username || !password) {
        if (msgEl) msgEl.textContent = '请输入管理员账号和密码';
        return;
    }
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = '验证中...'; }
    try {
        const response = await window.GmsApi.requestRaw('/api/auth/elevate', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password })
        });
        const result = await response.json().catch(() => ({ success: false, error: '响应解析失败' }));
        if (!response.ok || result.success === false) {
            if (msgEl) msgEl.textContent = result.error || result.message || '管理员凭证无效';
            return;
        }
        if (state.currentUser) {
            // A temporary grant must never replace the active account or role.
            // Reject even a successful response if it violates this contract.
            if (!result.user || result.user.id !== state.currentUser.id
                    || result.user.role !== state.currentUser.role
                    || (result.client_id && result.client_id !== state.currentUser.id)) {
                gmsReloadIdentity();
                return;
            }
        } else if (result.user) {
            // Explicit anonymous development bootstrap is a new login, not
            // an elevation of an existing user. Pin a fresh document.
            gmsPublishIdentityChange();
            return;
        }
        const resolve = window._elevateResolve;
        if (resolve) {
            const until = result.elevated_until || null;
            window._elevateResolve = null;
            resolve.onGranted(until);
        }
    } catch (error) {
        if (msgEl) msgEl.textContent = error.message || '提权失败';
    } finally {
        if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = '提权'; }
    }
}

function cancelElevate() {
    const resolve = window._elevateResolve;
    if (resolve) {
        window._elevateResolve = null;
        resolve.onCancel();
    } else {
        ModalManager.close('elevate-modal');
    }
}

window.AuthElevation = Object.freeze({
    request: requestElevatedAccess,
    reset: resetElevatedAccess,
    syncFromStatus: _syncElevationFromStatus,
    clearLocal: _clearLocalElevation,
    isElevated: () => Boolean(state.elevated),
});
window.resetElevatedAccess = resetElevatedAccess;

function handleUsernameDetectKeyPress(event) {
    if (event.key === 'Enter') {
        event.preventDefault();
        submitUsernameDetect();
    }
}

async function postJson(url, payload) {
    const response = await window.GmsApi.requestRaw(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });

    let data = {};
    try {
        data = await response.json();
    } catch (e) {
        data = {};
    }

    if (!response.ok) {
        const error = new Error(data.error || data.detail || `HTTP ${response.status}`);
        error.status = response.status;
        error.data = data;
        throw error;
    }

    return data;
}

function isUsernameManualFallbackError(errorOrMessage) {
    const message = String(errorOrMessage?.message || errorOrMessage || '').toLowerCase();
    return [
        'network is unreachable',
        'no route to host',
        'connection refused',
        'timed out',
        'timeout',
        '连接超时',
        '连接被拒绝',
        '网络不可达',
        '无法访问',
        'authentication',
        '认证失败'
    ].some(keyword => message.includes(keyword));
}

function updateUsernameDisplay(clientIp, username) {
    const display = `${username}@${clientIp}`;
    const identityEl = document.getElementById('client-identity');
    if (identityEl) {
        identityEl.textContent = display;
    }

    const deviceHostInput = document.getElementById('device-host');
    if (deviceHostInput) {
        deviceHostInput.value = display;
        deviceHostInput.placeholder = '设备主机';
    }
    const localServerInput = document.getElementById('local-server');
    if (localServerInput) {
        localServerInput.value = display;
    }
}

async function saveUsernameManually(clientIp, username) {
    const response = await postJson('/api/users/set-username', {
        ip: clientIp,
        username
    });

    const savedUsername = response.username || username;
    const clientId = response.client_id || `${savedUsername}@${clientIp}`;
    state.clientDisplayId = response.display_client_id || `${savedUsername}@${clientIp}`;
    state.clientId = clientId;
    localStorage.setItem(`gms_username_${clientIp}`, savedUsername);
    updateUsernameDisplay(clientIp, savedUsername);
    debugLog('[UsernameDetect] Saved username:', clientId);

    return savedUsername;
}

async function submitUsernameDetect() {
    const clientIp = document.getElementById('username-detect-ip').value;
    const username = document.getElementById('username-detect-username').value.trim();
    const password = document.getElementById('username-detect-password').value;

    if (!username) {
        showToast('请输入用户名', 'error');
        return;
    }

    const submitBtn = document.querySelector('#username-detect-modal .btn-primary');
    const originalText = submitBtn.textContent;
    try {
        submitBtn.textContent = password ? '验证中...' : '保存中...';
        submitBtn.disabled = true;

        let verifiedUsername = username;
        let verifiedBySsh = false;

        if (password) {
            const response = await postJson('/api/users/detect', {
                ip: clientIp,
                username,
                password
            });

            if (response.success) {
                verifiedUsername = response.username || username;
                verifiedBySsh = true;
            } else if (!response.manual_allowed) {
                showToast(`❌ 用户名验证失败: ${response.error || '未知错误'}`, 'error');
                return;
            } else {
                addLogEntry(`SSH 无法回连客户端，按手动用户名保存: ${username}@${clientIp}`, 'warning');
            }
        }

        const savedUsername = await saveUsernameManually(clientIp, verifiedUsername);
        showToast(verifiedBySsh ? `✅ 用户名验证成功: ${savedUsername}` : `✅ 已保存用户名: ${savedUsername}`, 'success');
        addLogEntry(`客户端识别成功: ${savedUsername}@${clientIp}`, 'success');

        closeUsernameDetectModal();
    } catch (error) {
        console.error('[UsernameDetect] Error:', error);
        if (password && isUsernameManualFallbackError(error)) {
            try {
                const savedUsername = await saveUsernameManually(clientIp, username);
                showToast(`✅ SSH 不可达，已保存用户名: ${savedUsername}`, 'success');
                addLogEntry(`SSH 无法回连客户端，已手动保存: ${savedUsername}@${clientIp}`, 'warning');
                closeUsernameDetectModal();
                return;
            } catch (saveError) {
                console.error('[UsernameDetect] Manual save failed:', saveError);
                showToast(`❌ 保存失败: ${saveError.message}`, 'error');
                return;
            }
        }
        showToast(`❌ 验证失败: ${error.message}`, 'error');
    } finally {
        submitBtn.textContent = originalText;
        submitBtn.disabled = false;
    }
}

function handleDevicePasswordKeyPress(event) {
    if (event.key === 'Enter') {
        event.preventDefault();
        submitDevicePassword();
    }
}

async function submitDevicePassword() {
    const password = document.getElementById('device-pswd').value;
    const deviceHost = document.getElementById('device-host-display').value.trim() || pendingUsbipDeviceHost;
    if (!password) {
        showToast('请输入密码', 'warning');
        return;
    }

    if (
        pendingDevicePasswordAction === 'sshd'
        || pendingDevicePasswordAction === 'terminal'
        || pendingDevicePasswordAction === 'usbip-list'
    ) {
        const action = pendingDevicePasswordAction;
        const retry = pendingDevicePasswordRetry;
        try {
            await apiCall('/api/config/client-ssh-credentials', 'POST', {
                device_host: deviceHost,
                password
            });
            closeDevicePasswordModal();
            showToast('SSH 凭据已保存', 'success');
            addLogEntry(`已保存 ${deviceHost} 的 SSH 凭据`, 'success');
            pendingDevicePasswordAction = 'usbip';
            if (action === 'terminal' || action === 'usbip-list') {
                if (retry) await retry();
            } else {
                addLogEntry('正在重新检查 SSHD...', 'info');
                await checkSshd();
            }
        } catch (error) {
            addLogEntry('保存 SSH 凭据失败: ' + error.message, 'error');
            showToast('保存失败: ' + error.message, 'error');
        }
        return;
    }

    try {
        addLogEntry('正在连接 USB/IP...', 'info');
        showToast('正在连接...', 'info');

        closeDevicePasswordModal();

        const result = await apiCall('/api/usbip/connect', 'POST', {
            device_host: deviceHost,
            worker_id: activeUsbipSelection?.worker_id || '',
            busids: activeUsbipSelection?.busids || [],
            device_password: password,
            manual_connect: true
        });
        if (!isUsbipAdbReady(result)) {
            throw new Error(result.error || result.message || 'USB/IP 连接后尚未识别到 ADB 设备');
        }

        // 状态由主按钮处理。
        addLogEntry(result.message || 'USB/IP 连接已启动', 'success');
        showToast('USB/IP 连接成功', 'success');

        // 刷新设备列表（使用防抖版本；强制刷新以便立即看到新接入的设备）
        window.GmsResources.timeout(() => debouncedRefreshDevices(true), 3500);

        const btn = $('usbip-btn');
        if (btn) {
            state.usbipConnected = true;
            pendingUsbipDeviceHost = result.device_host || deviceHost || pendingUsbipDeviceHost;
            btn.innerHTML = GmsUi.testEmoji('📱') + ' 断开设备';
            btn.disabled = false;
        }
    } catch (error) {
        addLogEntry('启动 USB/IP 失败: ' + error.message, 'error');
        showToast('连接失败: ' + error.message, 'error');

        const btn = $('usbip-btn');
        if (btn) {
            btn.innerHTML = GmsUi.testEmoji('📱') + ' USB/IP';
            btn.disabled = false;
        }
    }
}
