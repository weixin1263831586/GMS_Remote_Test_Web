// Notification center and browser notification integration.

const VALID_LEVELS = ['success', 'warning', 'error', 'info'];
let notificationPanelEscHandler = null;
let clearNotificationsPromise = null;
let notificationLoadGeneration = 0;

function normalizeNotification(notification) {
    const now = new Date().toISOString();
    return {
        id: notification?.id || `local-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        timestamp: notification?.timestamp || now,
        title: notification?.title || '通知',
        message: notification?.message || '',
        level: VALID_LEVELS.includes(notification?.level) ? notification.level : 'info',
        category: notification?.category || 'system',
        read: Boolean(notification?.read),
        data: notification?.data || {}
    };
}

function formatNotificationTime(timestamp) {
    return formatLocalTimestamp(timestamp);
}

function updateNotificationBadge() {
    const badge = $('notification-badge');
    if (!badge) return;
    const count = state.unreadNotifications || 0;
    badge.textContent = count > 99 ? '99+' : String(count);
    badge.style.display = count > 0 ? 'inline-block' : 'none';
}

function renderNotificationList() {
    const list = $('notification-list');
    if (!list) return;

    if (!state.notifications.length) {
        list.innerHTML = '<div class="notification-empty ui-empty-state">暂无通知</div>';
        updateNotificationBadge();
        return;
    }

    list.innerHTML = state.notifications.map(item => `
        <div class="notification-item ${escapeHtml(item.level)} ${item.read ? '' : 'unread'}"
             data-notification-id="${escapeHtml(item.id)}"
             data-click="openNotification" data-a0="${escapeHtml(item.id)}"
             role="button" tabindex="0" aria-label="查看通知：${escapeHtml(item.title)}">
            <div class="notification-level-dot"></div>
            <div>
                <div class="notification-title">${escapeHtml(item.title)}</div>
                <div class="notification-message">${escapeHtml(item.message || '')}</div>
                <div class="notification-time">${escapeHtml(formatNotificationTime(item.timestamp))}</div>
            </div>
        </div>
    `).join('');
    updateNotificationBadge();
}

function syncUnreadNotifications() {
    state.unreadNotifications = state.notifications.filter(item => !item.read).length;
    renderNotificationList();
}

async function postNotificationOp(path, body, label) {
    try {
        await apiCall(path, 'POST', body);
    } catch (error) {
        debugLog(`[Notification] ${label} failed:`, error);
    }
}

function mergeNotification(notification) {
    const normalized = normalizeNotification(notification);
    const existingIndex = state.notifications.findIndex(item => item.id === normalized.id);
    if (existingIndex >= 0) {
        state.notifications[existingIndex] = normalized;
    } else {
        state.notifications.unshift(normalized);
        state.notifications = state.notifications.slice(0, 200);
    }
    syncUnreadNotifications();
    return normalized;
}

function shouldShowBrowserNotification(force = false) {
    return 'Notification' in window &&
        Notification.permission === 'granted' &&
        (force || document.visibilityState !== 'visible');
}

function showBrowserNotification(notification, force = false) {
    if (!shouldShowBrowserNotification(force)) return;
    try {
        const browserNotification = new Notification(notification.title, {
            body: notification.message || '',
            tag: notification.id,
            silent: false
        });
        browserNotification.onclick = () => {
            window.focus();
            void openNotification(notification.id);
        };
    } catch (error) {
        debugLog('[Notification] Browser notification failed:', error);
    }
}

function handleRealtimeNotification(notification, options = {}) {
    if (!notification) return;
    const item = mergeNotification(notification);
    if (options.toast !== false) {
        showToast(`${item.title}${item.message ? ': ' + item.message : ''}`, item.level);
    }
    if (options.browser !== false) {
        showBrowserNotification(item, options.forceBrowser === true);
    }
    if (!options.skipSync) {
        void postNotificationOp('/api/notifications', {
            title: item.title, message: item.message, level: item.level, category: item.category,
            data: { ...item.data, _synced_id: item.id, _synced_read: item.read }
        }, 'Sync to backend');
    }
}

function notifyOperationResult(title, message, level = 'info', category = 'system', data = {}) {
    const runId = data.gms_scan_run_id;
    const id = Number.isSafeInteger(runId) && runId > 0
        ? `gms-scan-${runId}-${data.gms_scan_started_at || ''}` : undefined;
    if (id && state.notifications.some(item => item.id === id)) return;
    handleRealtimeNotification(
        { id, title, message, level, category, data },
        { toast: false, browser: true, forceBrowser: true }
    );
}

async function loadNotifications() {
    const generation = ++notificationLoadGeneration;
    try {
        const result = await apiCall('/api/notifications?limit=100', 'GET', null, {
            timeoutMs: 10000, silentToast: true
        });
        if (generation !== notificationLoadGeneration || clearNotificationsPromise) return;
        const serverRecords = ((result.data || {}).records || []).map(normalizeNotification);
        const serverIds = new Set(serverRecords.map(r => r.id));
        state.notifications = [...serverRecords, ...state.notifications.filter(item => !serverIds.has(item.id))];
        syncUnreadNotifications();
    } catch (error) {
        debugLog('[Notification] Load failed:', error);
    }
}

function toggleNotificationPanel() {
    const panel = $('notification-panel');
    if (!panel) return;
    if (panel.classList.contains('show')) { closeNotificationPanel(); return; }
    panel.classList.add('show');
    $('notification-dismiss-layer')?.classList.add('show');
    loadNotifications();
    notificationPanelEscHandler?.();
    notificationPanelEscHandler = window.GmsResources.listen(document, 'keydown', e => {
        if (e.key === 'Escape') closeNotificationPanel();
    });
}

function closeNotificationPanel() {
    $('notification-panel')?.classList.remove('show');
    $('notification-dismiss-layer')?.classList.remove('show');
    notificationPanelEscHandler?.();
    notificationPanelEscHandler = null;
}

function dismissNotificationPanelFromPointer(event) {
    if (!$('notification-panel')?.classList.contains('show')) return;
    if (event.target?.closest?.('#notification-toggle, #notification-panel')) return;
    closeNotificationPanel();
}

const notificationToggle = $('notification-toggle');
if (notificationToggle) {
    notificationToggle.addEventListener('click', toggleNotificationPanel);
    notificationToggle.disabled = false;
}
['click', 'auxclick', 'contextmenu'].forEach(type => window.GmsResources.listen(document, type, dismissNotificationPanelFromPointer));

async function requestBrowserNotificationPermission() {
    if (!('Notification' in window)) {
        showToast('当前浏览器不支持系统通知', 'warning');
        return;
    }
    if (!window.isSecureContext && window.location.hostname !== 'localhost' && window.location.hostname !== '127.0.0.1') {
        showToast('浏览器通知需要 HTTPS 或 localhost', 'warning');
        return;
    }

    const permission = Notification.permission === 'default'
        ? await Notification.requestPermission()
        : Notification.permission;

    if (permission === 'granted') {
        state.browserNotificationsEnabled = true;
        window.gmsWritePrivateStorage('gms_browser_notifications', 'true');
        showToast('浏览器通知已开启', 'success');
    } else {
        state.browserNotificationsEnabled = false;
        window.gmsWritePrivateStorage('gms_browser_notifications', 'false');
        showToast('浏览器通知未授权', 'warning');
    }
}

// notificationDestination / navigateFromNotification live in shell/notification-nav.js.

async function openNotification(id) {
    const item = state.notifications.find(record => record.id === id);
    if (!item) return;
    // Do not block navigation on the read acknowledgment.
    void markNotificationRead(id);
    const target = notificationDestination(item);
    if (!target) {
        showToast('通知已读；该历史消息没有可定位的业务对象', 'info');
        return;
    }
    closeNotificationPanel();
    try {
        await navigateFromNotification(target);
    } catch (error) {
        debugLog('[Notification] Navigation failed:', error);
        showToast('通知定位失败：' + (error?.message || '请稍后重试'), 'warning');
    }
}

document.getElementById('notification-list')?.addEventListener('keydown', event => {
    if (!['Enter', ' '].includes(event.key)) return;
    const item = event.target.closest?.('.notification-item[data-notification-id]');
    if (!item) return;
    event.preventDefault();
    void openNotification(item.dataset.notificationId);
});

async function markNotificationRead(id) {
    const item = state.notifications.find(notification => notification.id === id);
    if (item && !item.read) { item.read = true; syncUnreadNotifications(); }
    await postNotificationOp('/api/notifications/mark-read', { ids: [id] }, 'Mark read');
}

async function markAllNotificationsRead() {
    state.notifications.forEach(item => { item.read = true; });
    syncUnreadNotifications();
    await postNotificationOp('/api/notifications/mark-read', {}, 'Mark all read');
}

function clearNotifications() {
    if (clearNotificationsPromise) return clearNotificationsPromise;
    const visibleIds = new Set(state.notifications.map(item => item.id));
    clearNotificationsPromise = (async () => {
        try {
            await apiCall('/api/notifications/clear', 'POST', {}, {
                timeoutMs: 10000, silentToast: true
            });
            notificationLoadGeneration++;
            state.notifications = state.notifications.filter(item => !visibleIds.has(item.id));
            syncUnreadNotifications();
        } catch (error) {
            if (!isApiRequestCancelled(error)) showToast('清空通知失败：' + error.message, 'error');
        } finally {
            clearNotificationsPromise = null;
        }
    })();
    return clearNotificationsPromise;
}


async function createLocalNotification(title, message = '', level = 'info', category = 'system', data = {}) {
    try {
        const result = await apiCall('/api/notifications', 'POST', { title, message, level, category, data });
        const notification = result.data?.notification;
        // skipSync: already POSTed to backend above
        handleRealtimeNotification(notification || { title, message, level, category, data }, { skipSync: true });
    } catch (error) {
        handleRealtimeNotification({ title, message, level, category, data }, { skipSync: true });
    }
}

window.toggleNotificationPanel = toggleNotificationPanel;
window.closeNotificationPanel = closeNotificationPanel;
window.requestBrowserNotificationPermission = requestBrowserNotificationPermission;
window.markNotificationRead = markNotificationRead;
window.openNotification = openNotification;
window.markAllNotificationsRead = markAllNotificationsRead;
window.clearNotifications = clearNotifications;
window.renderNotificationList = renderNotificationList;
window.handleRealtimeNotification = handleRealtimeNotification;
window.notifyOperationResult = notifyOperationResult;
window.createLocalNotification = createLocalNotification;
