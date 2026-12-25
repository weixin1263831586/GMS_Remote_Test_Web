// Shared application state and lightweight global helpers.

const state = {
    connected: false,
    testing: false,
    // 过渡态在 await 发请求前同步置位，防双击重复提交 start/stop。
    testStarting: false,
    testStopping: false,
    devices: [],
    selectedDevices: new Set(),
    socket: null,
    sshConnected: false,
    vpnConnected: null,
    adbForwardRunning: false,
    usbipConnected: false,
    clientId: null,
    clientDisplayId: null,
    currentUser: null,
    // 切换账号未完成前仅作左下角展示兜底，不参与权限判断。
    lastConfirmedUser: null,
    defaultAdminUsername: '',
    authRequired: false,
    authSetupRequired: false,
    authBootstrapTokenRequired: null,
    authReady: false,
    // 手动关闭登录层后置 true：后台轮询 401 保持静默，主动请求 401 清除后重弹。
    authGateDismissed: false,
    usernameDetectShown: false,
    elevated: false,
    elevatedUntil: null,
    config: null,
    fileBrowser: { currentPath: '', selectedFile: null, targetInputId: null, mode: null },
    gsiVendorFile: null,
    suiteBrowser: { selectedSuitePath: '', currentPath: '', highlightPath: '', suiteRoot: '' },
    deviceGroups: [],
    deviceGroupsLoaded: false,
    groupView: false,
    groupFilter: '',
    followFilter: true,
    collapsedGroups: new Set(),
    domCache: {},
    currentLogTab: document.getElementById('test-log-workspace')?.dataset.tabStateSelected || 'system',
    pendingDeviceRefresh: null,
    deviceRefreshPromise: null,
    isRefreshingDevices: false,
    notifications: [],
    unreadNotifications: 0,
    browserNotificationsEnabled: false
};

const DEBUG = false;
// ADB Proxy 互斥标志：供先于 navigation.js 加载的模块提前声明读写。
let adbProxyOperationRunning = false;

const DOM_CACHE_MAX_ENTRIES = 128;

function pruneDisconnectedDomCache() {
    for (const [key, node] of Object.entries(state.domCache)) {
        if (!node || !node.isConnected) delete state.domCache[key];
    }
}

function $(id) {
    const cached = state.domCache[id];
    if (cached) {
        if (cached.isConnected) return cached;
        delete state.domCache[id];
    }
    const el = document.getElementById(id);
    if (el) {
        const keys = Object.keys(state.domCache);
        if (keys.length >= DOM_CACHE_MAX_ENTRIES) {
            pruneDisconnectedDomCache();
            const remaining = Object.keys(state.domCache);
            if (remaining.length >= DOM_CACHE_MAX_ENTRIES) {
                delete state.domCache[remaining[0]];
            }
        }
        state.domCache[id] = el;
    }
    return el;
}

function clearDomCache() {
    state.domCache = {};
}

function debugLog(...args) {
    if (DEBUG) {
        console.log(...args);
    }
}

window.state = state;
window.$ = $;
window.clearDomCache = clearDomCache;
window.debugLog = debugLog;
