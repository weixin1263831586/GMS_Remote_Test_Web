// Redmine配置缓存（减少重复API调用）
let cachedRedmineConfig = null;
let redmineConfigFetchTime = 0;
const REDMINE_CONFIG_CACHE_TTL = 300000;

// API文档缓存（全局变量，避免重复请求）
let apiDocsCache = null;
let apiDocsCacheTime = 0;
let allApiDocs = []; // 所有API文档数据（已排序）
let currentCategoryFilter = 'all';
let currentMethodFilter = 'all';
const API_DOCS_CACHE_DURATION = 5 * 60 * 1000;
const FIRMWARE_UPLOAD_TIMEOUT = 24 * 60 * 60 * 1000; // 服务端分片保留24小时

let activeUsbipSelection = null;
let usbipSourceLoadPromise = null;
// 最近一次设备主机密码弹框关联的主机（websocket-manager.js /
// vpn-control.js 共享的状态，未配置时为空字符串）。
let pendingUsbipDeviceHost = '';
const usbipSourceDeviceCache = new Map();
const usbipSourceOsByHost = new Map();
const usbipAssignedBusidsBySource = new Map();
let pendingDevicePasswordAction = 'usbip';
let pendingDevicePasswordRetry = null;
let usbipReconnectTimer = null;
let usbipReconnectAttempts = 0;
let usbipManualDisconnectUntil = 0;
let usbipReconnectWaiting = false;
let usbipOperationGeneration = 0;
let adbProxyStatus = null;
let adbProxyDeviceRefreshTimer = null;
let adbProxyDeviceRefreshRunning = false;
let usbipSourceRefreshTimer = null;
let usbipSourceRefreshRunning = false;
let usbipRoutingOperationRunning = false;
const usbipPendingAssignmentKeys = new Set();
const USBIP_RECONNECT_MAX_ATTEMPTS = 30;
const USBIP_RECONNECT_INTERVAL_MS = 5000;
const USBIP_RECONNECT_INITIAL_DELAY_MS = 1500;
const USBIP_MANUAL_DISCONNECT_SUPPRESS_MS = 5 * 60 * 1000;
const DEVICE_ROUTING_REFRESH_INTERVAL_MS = 3000;

const PARAM_TYPES = {
    STRING: 'string',
    NUMBER: 'number',
    ARRAY: 'array',
    BOOLEAN: 'boolean',
    FILE: 'file',
    OBJECT: 'object'
};

const CURL_PLACEHOLDERS = Object.freeze({
    [PARAM_TYPES.STRING]: 'VALUE',
    [PARAM_TYPES.NUMBER]: 123,
    [PARAM_TYPES.ARRAY]: ['Serial'],
    [PARAM_TYPES.BOOLEAN]: true,
    [PARAM_TYPES.FILE]: '/path/to/file.img',
    [PARAM_TYPES.OBJECT]: {}
});

// 页面生命周期内不变的服务端信息。
const BASE_URL = window.location.origin;
const WS_BASE_URL = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}`;

// ==================== 轮询间隔配置 ====================
// APK 分析任务状态轮询间隔（毫秒）
const STATUS_POLL_INTERVAL = 5000;
// 报告列表刷新间隔（毫秒）
const REPORTS_REFRESH_INTERVAL = 15000;
let wakeTestStatusPolling = () => {};
let stopTestStatusPolling = () => {};

function validateDeviceSelection() {
    if (state.selectedDevices.size === 0) {
        showToast('请先选择设备', 'warning');
        return false;
    }
    const unavailable = Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => {
            const id = typeof item === 'string' ? item : item.device_id;
            return id === deviceId;
        });
        return device && !isSelectableTestDevice(device);
    });
    if (unavailable.length > 0) {
        showToast(`所选设备当前不可执行 ADB/测试操作: ${unavailable.join(', ')}`, 'warning');
        return false;
    }
    return true;
}

function validateRebootDeviceSelection() {
    if (state.selectedDevices.size === 0) {
        showToast('请先选择设备', 'warning');
        return false;
    }
    const unavailable = Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => {
            const id = typeof item === 'string' ? item : item.device_id;
            return id === deviceId;
        });
        return device && !isSelectableRebootDevice(device);
    });
    if (unavailable.length > 0) {
        showToast(`所选设备当前不可执行重启操作: ${unavailable.join(', ')}`, 'warning');
        return false;
    }
    return true;
}

function validateBootloaderDeviceSelection() {
    if (state.selectedDevices.size === 0) {
        showToast('请先选择设备', 'warning');
        return false;
    }
    const unavailable = Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => {
            const id = typeof item === 'string' ? item : item.device_id;
            return id === deviceId;
        });
        return device && !isSelectableBootloaderDevice(device);
    });
    if (unavailable.length > 0) {
        const proxyDevices = selectedAdbProxyDeviceIds();
        showToast(proxyDevices.length
            ? `ADB Proxy远程设备没有本地USB/Fastboot通道，不能锁定或解锁: ${proxyDevices.join(', ')}`
            : `所选设备当前不可执行 Bootloader 锁定/解锁: ${unavailable.join(', ')}`, 'warning');
        return false;
    }
    return true;
}

function selectedAdbProxyDeviceIds() {
    return Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => (
            (typeof item === 'string' ? item : item.device_id) === deviceId
        ));
        return typeof device === 'object' && device?.transport === 'adb_proxy';
    });
}

function validateLocalUsbDeviceSelection(operationName) {
    const proxyDevices = selectedAdbProxyDeviceIds();
    if (!proxyDevices.length) return true;
    showToast(
        `ADB Proxy远程设备不支持${operationName}，请在设备来源主机操作: ${proxyDevices.join(', ')}`,
        'warning'
    );
    return false;
}

function syncLocalUsbActionButtons() {
    const blocked = selectedAdbProxyDeviceIds().length > 0;
    [
        ['btn-lock-device', '锁定设备'],
        ['btn-unlock-device', '解锁设备'],
        ['btn-burn-firmware', '烧写固件'],
        ['btn-burn-gsi', '烧写GSI']
    ].forEach(([buttonId, operationName]) => {
        const button = document.getElementById(buttonId);
        if (!button) return;
        if (blocked && button.dataset.adbProxyBlocked !== 'true') {
            button.dataset.adbProxyBlocked = 'true';
            button.dataset.adbProxyPreviousDisabled = String(button.disabled);
            button.dataset.adbProxyPreviousTitle = button.title || '';
            button.disabled = true;
            button.title = `ADB Proxy远程设备不支持${operationName}，请在设备来源主机操作`;
        } else if (!blocked && button.dataset.adbProxyBlocked === 'true') {
            button.disabled = button.dataset.adbProxyPreviousDisabled === 'true';
            button.title = button.dataset.adbProxyPreviousTitle || '';
            delete button.dataset.adbProxyBlocked;
            delete button.dataset.adbProxyPreviousDisabled;
            delete button.dataset.adbProxyPreviousTitle;
        }
    });
}

async function getRedmineConfig() {
    const now = Date.now();

    if (cachedRedmineConfig && (now - redmineConfigFetchTime) < REDMINE_CONFIG_CACHE_TTL) {
        return cachedRedmineConfig;
    }

    const configResponse = await fetch('/api/config/redmine');
    const configResult = await configResponse.json();

    if (!configResult.success || !configResult.data || !configResult.data.domain) {
        throw new Error(configResult.error || 'Redmine 未配置或配置不完整');
    }

    cachedRedmineConfig = configResult.data;
    redmineConfigFetchTime = now;

    return cachedRedmineConfig;
}

function selectedClusterWorker() {
    const selected = Array.from(state.selectedDevices);
    if (!selected.length) return '';
    const workspaceWorker = workspaceWorkerId();
    if (workspaceWorker && !isLocalWorkspaceWorker(workspaceWorker)) {
        return workspaceWorker;
    }
    const workers = new Set(selected.map(deviceId => {
        const device = state.devices.find(item => typeof item !== 'string' &&
            (item.device_id === deviceId || item.serial === deviceId));
        return device && device.cluster_worker_id;
    }).filter(Boolean));
    return workers.size === 1 ? Array.from(workers)[0] : '';
}

// ==================== Initialization ====================
// 认证完成或匿名进入后执行一次应用初始化。
let _appInitStarted = false;

function scheduleDeferredPagePreload(initialPage) {
    const preload = () => {
        if (initialPage !== 'terminal' && typeof loadXTermScripts === 'function') {
            loadXTermScripts().catch(error =>
                debugLog('[Preload] xterm assets unavailable:', error));
        }
        if (typeof window.loadClusterHostDirectory === 'function') {
            window.loadClusterHostDirectory().catch(error =>
                debugLog('[Preload] host directory unavailable:', error));
        }
        if (initialPage !== 'reports' && typeof window.preloadTestReports === 'function') {
            window.preloadTestReports(false).catch(error =>
                debugLog('[Preload] reports unavailable:', error));
        }
    };
    setTimeout(() => {
        if (typeof window.requestIdleCallback === 'function') {
            window.requestIdleCallback(preload, {timeout: 3000});
        } else {
            preload();
        }
    }, 1000);
}

async function continueAppInitialization() {
    if (!state.authReady || _appInitStarted) return;
    _appInitStarted = true;
    const initialPage = window.__targetPage || 'test';
    const needsTestWorkspace = initialPage === 'test';
    const latencySensitivePage = ['test', 'desktop', 'terminal', 'reports'].includes(initialPage);
    // 文件浏览和传输功能依赖服务端路径配置。
    const configReady = loadConfig();
    // 首屏敏感页面只依赖模板中的主机配置，可与完整配置读取并行初始化。
    if (!latencySensitivePage) await configReady;
    // 通知页面恢复逻辑认证状态已就绪。
    window.dispatchEvent(new CustomEvent('gms:auth-ready'));

    initEventListeners();
    initDragDrop();
    renderNotificationList();

    const clusterModeReady = initializeClusterMode();
    if (needsTestWorkspace) {
        void window.GmsWorkspace.loadInitialTestData(clusterModeReady);
    }

    // 🚀 优先加载客户端信息，确保所有API调用都有正确的clientId
    try {
        const currentUserResponse = await fetch('/api/users/current');
        if (currentUserResponse.ok) {
            const userData = await currentUserResponse.json();
            if (userData.client_id) {
                state.clientId = userData.client_id;
                state.clientDisplayId = userData.display_client_id || userData.client_id;
                if (userData.user) state.currentUser = userData.user;
                debugLog('[Init] ✅ Set state.clientId from /api/users/current:', state.clientId);

                // 检查是否是 unknown 用户（apiCall 中会统一处理弹框）
                if (userData.client_id.startsWith('unknown@')) {
                    debugLog('[Init] Detected unknown client, will show username modal via apiCall');
                } else {
                    loadNotifications();
                    // 已获取到正确的用户名，延迟检查 USB/IP 和 VPN 状态（避免阻塞关键请求）
                    setTimeout(() => {
                        const statusChecks = [checkUsbipStatus(), checkVpnStatus()];
                        Promise.all(statusChecks).catch(error => {
                            debugLog('[Init] Background status check failed:', error);
                        });
                    }, 3000);
                }
            }
        } else {
            debugLog('[Init] Failed to call /api/users/current');
        }
    } catch (error) {
        debugLog('[Init] Error getting current user:', error);
    }

    // 🔌 现在初始化WebSocket（需要clientId）
    initWebSocket();

    await Promise.all([clusterModeReady, configReady]);

    // ⚙️ 延迟加载非关键数据（避免阻塞关键请求）
    setTimeout(() => {
        if (needsTestWorkspace) {
            loadTestSuites();
            checkInitialTestStatus().catch(error => {
                console.warn('[Init] Test status check failed:', error);
            });
        }
    }, 1000);

    startStatusPolling();
    scheduleDeferredPagePreload(initialPage);

    checkPendingFirmwareUpload();

    const urlParams = new URLSearchParams(window.location.search);
    if (urlParams.get('refresh') === 'true') {
        debugLog('[Init] Force refresh API docs due to URL parameter');
        if (window.loadApiDocs) {
            await window.loadApiDocs(true);
        }
    }

    // 用户列表仅在用户管理页按需加载（shell-user-management.js loadUsersList）；
    // /api/users/list 需要管理员提权，启动时后台预取只会在每个新
    // 标签页触发一次 403 和提权弹框，因此不做启动预取。
}

document.addEventListener('DOMContentLoaded', async () => {
    const authenticated = await ensureAuthenticatedBeforeAppStart().catch(error => {
        console.error('[Auth] Failed to check auth status:', error);
        showAuthGate(false);
        return false;
    });
    if (!authenticated) {
        return;
    }
    await continueAppInitialization();
});

// ==================== Firmware Upload Recovery ====================
function checkPendingFirmwareUpload() {
    const uploadInProgress = window.gmsPrivateSessionStorage.getItem('firmwareUploadInProgress');
    if (uploadInProgress === 'true') {
        const fileName = window.gmsPrivateSessionStorage.getItem('firmwareUploadFileName');
        const fileSize = window.gmsPrivateSessionStorage.getItem('firmwareUploadFileSize');
        const uploadId = window.gmsPrivateSessionStorage.getItem('firmwareUploadId') || `${fileName || ''}:${fileSize || ''}`;
        const warningKey = `firmwareUploadWarningShown:${uploadId}`;
        const warningShown = window.gmsPrivateSessionStorage.getItem(warningKey) === 'true';
        const startTime = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadStartTime') || '0');
        const elapsed = Date.now() - startTime;

        const progress = parseFloat(window.gmsPrivateSessionStorage.getItem('firmwareUploadProgress') || '0');
        const uploadedSize = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadedSize') || '0');
        const totalSize = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareTotalSize') || '0');

        // 如果超过超时时间，认为上传已失败/过期
        if (elapsed > FIRMWARE_UPLOAD_TIMEOUT) {
            clearFirmwareUploadState();
            return;
        }

        if (!warningShown) {
            const message = `⚠️ 固件上传已中断: ${fileName}\n` +
                           `上次进度: ${progress.toFixed(1)}% (${formatBytes(uploadedSize)}/${formatBytes(totalSize)})\n` +
                           `中断时间: ${Math.floor(elapsed / 1000)}秒前\n\n` +
                           `重新选择同一文件后会自动从已上传分片继续。`;

            addLogEntry(message, 'warning');
            showToast('固件上传已暂停，请重新选择同一文件续传', 'warning');
            createLocalNotification('固件上传中断', `${fileName} 上传中断于 ${progress.toFixed(1)}%`, 'warning', 'firmware-upload', {
                filename: fileName,
                progress
            });
            window.gmsPrivateSessionStorage.setItem(warningKey, 'true');
        }

        // 显示进度条为警告状态（黄色）
        if (progress > 0 && totalSize > 0) {
            const progressFill = document.getElementById('upload-progress-fill');
            const progressInfo = document.getElementById('progress-info');

            if (progressFill && progressInfo) {
                progressFill.style.width = progress + '%';
                progressFill.style.background = 'var(--warning-color)';
                progressInfo.textContent = `⚠️ ${fileName} 上传中断于 ${progress.toFixed(1)}%`;

                setTimeout(() => {
                    if (window.gmsPrivateSessionStorage.getItem('firmwareUploadInterrupted') !== 'true') return;
                    progressFill.style.width = '0%';
                    progressFill.style.background = '';
                    progressInfo.textContent = '';
                }, 10000);
            }
        }

        window.gmsPrivateSessionStorage.setItem('firmwareUploadInterrupted', 'true');
    }
}

// ==================== Configuration ====================
async function loadConfig() {
    try {
        // 初始化链路读取配置：未登录时静默失败，不弹登录层。
        const config = await apiCall('/api/config/client', 'GET', null, {background: true});
        state.config = config;
    } catch (error) {
        debugLog('Failed to load config:', error);
        state.config = {};
    }
}

function getDefaultUbuntuUser() {
    return state.config?.effective_ubuntu_user || state.config?.ubuntu_user || 'gms';
}

function getDefaultSuitesPath() {
    const configured = String(
        state.config?.effective_suites_path || state.config?.suites_path || ''
    ).trim();
    if (configured === '~') return `/home/${getDefaultUbuntuUser()}`;
    if (configured.startsWith('~/')) {
        return `/home/${getDefaultUbuntuUser()}/${configured.slice(2)}`;
    }
    const resolved = configured || `/home/${getDefaultUbuntuUser()}/GMS-Suite`;
    return resolved === '/' ? resolved : resolved.replace(/\/+$/, '');
}

// WebSocket lifecycle lives in shell/websocket-manager.js.
// ==================== Event Listeners ====================
function initEventListeners() {
    $('test-type').addEventListener('change', onTestTypeChange);
    $('test-suite')?.addEventListener('change', event => {
        const suitePath = String(event.target.value || '');
        window.GmsWorkspace?.update({suite_path: suitePath, suite_key: suitePath}, {source: 'test'});
    });

    $('test-module').addEventListener('input', onInputChange);
    $('test-case').addEventListener('input', onInputChange);
    $('retry-result').addEventListener('input', onInputChange);

    // Device host 输入框为 readonly（配置在 config.json），无需确认处理；
    // local server 仍支持 Enter 确认更新。
    $('local-server').addEventListener('keypress', (e) => {
        if (e.key === 'Enter') onLocalServerConfirm();
    });

    initReportAnalysis();
}

// ==================== Input Change Handlers ====================
/**
 * 转义字符串用于双引号 HTML 属性里的单引号 JS 字符串上下文
 */
function escapeJsAttr(str) {
    return String(str ?? '')
        .replace(/\\/g, '\\\\')
        .replace(/\r/g, '\\r')
        .replace(/\n/g, '\\n')
        .replace(/\u2028/g, '\\u2028')
        .replace(/\u2029/g, '\\u2029')
        .replace(/'/g, "\\'")
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

/**
 * 测试模块/用例 与 测试报告 互斥处理
 * @param {'module_case' | 'retry'} mode - 'module_case' 表示填入了模块/用例，清空报告；'retry' 表示填入了报告，清空模块/用例
 */
function enforceFieldExclusion(mode) {
    if (mode === 'module_case') {
        const retryInput = $('retry-result');
        if (retryInput) retryInput.value = '';
    } else if (mode === 'retry') {
        const moduleInput = $('test-module');
        const caseInput = $('test-case');
        if (moduleInput) moduleInput.value = '';
        if (caseInput) caseInput.value = '';
    }
}

function onInputChange(event) {
    // 测试模块、用例和重试报告互斥。用触发控件判断，避免焦点已经离开后两边都留下。
    const targetId = event?.target?.id || '';
    const testModule = $('test-module').value.trim();
    const testCase = $('test-case').value.trim();
    const retryResult = $('retry-result').value.trim();

    if (targetId === 'retry-result' && retryResult) {
        enforceFieldExclusion('retry');
    }
    else if ((targetId === 'test-module' || targetId === 'test-case') && (testModule || testCase)) {
        enforceFieldExclusion('module_case');
    }
}

function onTestTypeChange() {
    const testType = $('test-type').value;
    addLogEntry(`测试类型已更改为: ${testType}`, 'info');

    const retryResultInput = $('retry-result');
    if (retryResultInput) {
        retryResultInput.value = '';
        addLogEntry('测试类型已更改，清空测试报告', 'info');
    }

    renderTestSuitesDropdown();
}

// Whether the currently selected suite still exists in the fresh list.
// A refresh must not override the user's manual version pick — but an
// explicit test-TYPE change must still re-select (the old suite belongs to
// the previous type), so validity is checked against the requested type.
function currentTestSuiteStillValid(selectedPath, testType) {
    if (!selectedPath || typeof testSuitesCache === 'undefined') return false;
    const selected = testSuitesCache.find(suite => suite.tools_path === selectedPath);
    if (!selected) return false;
    if (!testType) return true;
    const selectedType = String(selected.test_type || '').toLowerCase();
    const requested = String(testType || '').toLowerCase();
    // GSI rides CTS suites; GTS-ROOT/GTS-INTERACTIVE/APTS ride GTS suites.
    if (requested === 'gsi') return selectedType === 'cts';
    if (requested === 'gts-root' || requested === 'gts-interactive' || requested === 'apts') return selectedType === 'gts';
    return selectedType === requested;
}

function autoSelectTestSuite(testType) {
    // 手动选择保持不变；首次进入或类型变更才自动选最新
    // （有效性判定见 currentTestSuiteStillValid）。
    const selectElement = document.getElementById('test-suite');
    const currentSelection = selectElement?.value || '';
    if (currentTestSuiteStillValid(currentSelection, testType)) {
        debugLog('[autoSelectTestSuite] keeping user selection:', currentSelection);
        return;
    }
    // 特殊处理：GSI使用CTS的测试套件，GTS-ROOT/GTS-INTERACTIVE和APTS使用GTS的测试套件
    let matchingSuites;
    const testTypeLower = testType.toLowerCase();

    if (testTypeLower === 'gsi') {
        matchingSuites = testSuitesCache.filter(suite =>
            suite.test_type.toLowerCase() === 'cts'
        );
        addLogEntry('GSI使用CTS测试套件', 'info');
    } else if (testTypeLower === 'gts-root') {
        matchingSuites = testSuitesCache.filter(suite =>
            suite.test_type.toLowerCase() === 'gts'
        );
        addLogEntry('GTS-ROOT使用GTS测试套件', 'info');
    } else if (testTypeLower === 'gts-interactive') {
        // GTS-INTERACTIVE 通过 gts-tradefed run gts-interactive 执行，使用 GTS 套件
        matchingSuites = testSuitesCache.filter(suite =>
            suite.test_type.toLowerCase() === 'gts'
        );
        addLogEntry('GTS-INTERACTIVE使用GTS测试套件', 'info');
    } else if (testTypeLower === 'apts') {
        // APTS使用GTS套件（APTS测试通过gts-tradefed执行）
        matchingSuites = testSuitesCache.filter(suite =>
            suite.test_type.toLowerCase() === 'gts'
        );
        addLogEntry('APTS使用GTS测试套件', 'info');
    } else {
        matchingSuites = testSuitesCache.filter(suite =>
            suite.test_type.toLowerCase() === testTypeLower
        );
    }

    debugLog(`[autoSelectTestSuite] 测试类型: ${testType}, 找到 ${matchingSuites.length} 个匹配套件`);

    if (matchingSuites.length > 0) {
        // 按版本号排序，选择版本号最大的
        matchingSuites.sort((a, b) => {
            // 更精确的版本号提取和比较
            // 支持多种格式:
            // android-cts-16.1_r2 -> 主版本: 16.1, 修订版: 2
            // android-gts-13.1-R1 -> 主版本: 13.1, 修订版: 1
            const extractVersion = (version) => {
                // 移除前缀，保留版本部分
                let versionStr = (version || '').replace(/^[^-]+-[^-]+-/, '');

                let mainVersion = versionStr;
                let revision = 0;

                // 分离主版本和修订版 (支持 _r 和 -R 格式)
                // 先尝试 _r 格式 (CTS格式)
                if (versionStr.includes('_r')) {
                    const parts = versionStr.split('_r');
                    mainVersion = parts[0];
                    revision = parseInt(parts[1]) || 0;
                }
                // 再尝试 -R 格式 (GTS格式)
                else if (versionStr.includes('-R')) {
                    const parts = versionStr.split('-R');
                    mainVersion = parts[0];
                    revision = parseInt(parts[1]) || 0;
                }

                // 解析主版本号 (支持 "16.1", "16" 等格式)
                let mainParts;
                if (mainVersion.includes('.')) {
                    mainParts = mainVersion.split('.').map(Number);
                } else {
                    const num = parseInt(mainVersion);
                    mainParts = isNaN(num) ? [0] : [num];
                }

                return {
                    main: mainParts,
                    revision: revision
                };
            };

            const versionA = extractVersion(a.version);
            const versionB = extractVersion(b.version);

            debugLog(`[版本比较] ${a.version} ->`, versionA, `vs ${b.version} ->`, versionB);

            // 先比较主版本号
            const maxMainLength = Math.max(versionA.main.length, versionB.main.length);
            for (let i = 0; i < maxMainLength; i++) {
                const numA = versionA.main[i] || 0;
                const numB = versionB.main[i] || 0;
                if (numA !== numB) {
                    return numB - numA; // 降序排列
                }
            }

            // 主版本相同，比较修订版
            return versionB.revision - versionA.revision; // 降序排列
        });

        const latestSuite = matchingSuites[0];
        publishSelectedSuite(latestSuite.tools_path);

        debugLog(`[autoSelectTestSuite] 已选择套件:`, {
            version: latestSuite.version,
            path: latestSuite.tools_path,
            all_suites: matchingSuites.map(s => ({ version: s.version, path: s.tools_path }))
        });
    } else {
        addLogEntry(`未找到 ${testType} 类型的测试套件`, 'warning');
        publishSelectedSuite('');
    }
}

function publishSelectedSuite(suitePath) {
    const selectElement = document.getElementById('test-suite');
    if (!selectElement) return;
    selectElement.value = suitePath;
    selectElement.dispatchEvent(new Event('change', { bubbles: true }));
}

async function saveLocalServer(value) {
    const localServer = value.trim();
    await apiCall('/api/config/update', 'POST', {local_server: localServer}, {silentToast: true});
    if (!state.config || typeof state.config !== 'object') state.config = {};
    state.config.local_server = localServer;
    for (const id of ['local-server', 'config-local-server']) {
        const input = document.getElementById(id);
        if (input && input !== document.activeElement) input.value = localServer;
    }
}

async function onLocalServerConfirm() {
    const input = document.getElementById('local-server');
    try {
        await saveLocalServer(input.value);
        addLogEntry('本地主机地址已更新', 'info');
        showToast('本地主机地址已更新', 'success');
    } catch (error) {
        addLogEntry('本地主机地址更新失败: ' + error.message, 'error');
        showToast('本地主机地址更新失败：' + error.message, 'error');
    }
}

// ==================== Drag and Drop ====================
function initDragDrop() {
    const dropZone = document.getElementById('drop-zone');
    const fileInput = document.getElementById('local-file');
    const dropZoneText = document.getElementById('drop-zone-text');
    const dropZoneFilename = document.getElementById('drop-zone-filename');

    dropZone.addEventListener('click', (event) => {
        if (event.target !== fileInput) fileInput.click();
    });
    dropZone.addEventListener('keydown', (event) => {
        if (event.target !== dropZone || !['Enter', ' '].includes(event.key)) return;
        event.preventDefault();
        fileInput.click();
    });

    fileInput.addEventListener('change', (e) => {
        const file = e.target.files[0];
        if (file) {
            dropZoneText.style.display = 'none';
            dropZoneFilename.textContent = `📄 ${file.name}`;
            dropZoneFilename.style.display = 'block';
            addLogEntry(`已选择文件: ${file.name}`, 'info');
        }
    });

    dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropZone.classList.add('drag-over');
    });

    dropZone.addEventListener('dragleave', (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropZone.classList.remove('drag-over');
    });

    dropZone.addEventListener('drop', (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropZone.classList.remove('drag-over');

        const files = e.dataTransfer.files;
        if (files.length > 0) {
            const dataTransfer = new DataTransfer();
            dataTransfer.items.add(files[0]);
            fileInput.files = dataTransfer.files;

            dropZoneText.style.display = 'none';
            dropZoneFilename.textContent = `📄 ${files[0].name}`;
            dropZoneFilename.style.display = 'block';
            addLogEntry(`已选择文件: ${files[0].name}`, 'info');
        }
    });
}

function renderUserRemoveCell(user, normalizedStatus) {
    const removable = user.removable !== undefined
        ? Boolean(user.removable)
        : Boolean(user.configured && normalizedStatus !== 'testing');
    const reason = user.removal_reason || (normalizedStatus === 'testing'
        ? '用户正在测试中，结束测试后才能移除'
        : (user.source === 'cluster'
            ? '集群任务所有者不是客户端配置，不能在此移除'
            : '临时在线会话没有持久配置，断开后会自动清理'));
    if (removable) {
        return `<button class="btn-xxs user-remove-button" data-remove-user="${escapeHtml(user.ip || '')}">移除</button>`;
    }
    return `<button class="btn-xxs user-remove-button" type="button" disabled aria-disabled="true" title="${escapeHtml(reason)}">移除</button>`;
}

// Cluster workspace/device inventory lives in shell/workspace-devices.js.
// ==================== 全局函数暴露 ====================
// 将 HTML onclick 需要的函数暴露到 window 对象
window.refreshDevices = refreshDevices;
window.refreshTestSuites = refreshTestSuites;
window.selectAllDevices = selectAllDevices;
window.rebootDevices = rebootDevices;
window.wakeDevices = wakeDevices;
window.remountDevices = remountDevices;
window.connectWifi = connectWifi;
window.setupUsbipForward = setupUsbipForward;
window.closeUsbipAttachModal = closeUsbipAttachModal;
window.submitUsbipAttach = submitUsbipAttach;
window.loadUsbipSourceDevices = loadUsbipSourceDevices;
window.checkSshd = checkSshd;
window.checkRouting = checkRouting;
window.connectVpn = connectVpn;
window.checkVpnStatus = checkVpnStatus;
window.closeVpnCredentialModal = closeVpnCredentialModal;
window.handleVpnCredentialKeyPress = handleVpnCredentialKeyPress;
window.submitVpnCredential = submitVpnCredential;
window.startTest = startTest;
window.wakeTestStatusPolling = () => wakeTestStatusPolling();
window.stopTest = stopTest;
window.selectReportSource = selectReportSource;
window.deleteReport = deleteReport;
window.downloadReport = downloadReport;
window.retryReportWithSuite = retryReportWithSuite;
window.analyzeReport = analyzeReport;
window.handleReportDataTransfer = handleReportDataTransfer;
window.loadTestReports = loadTestReports;
window.showSshdInstallGuide = showSshdInstallGuide;
window.closeSshdInstallGuide = closeSshdInstallGuide;
window.autoInstallUsbipd = autoInstallUsbipd;
window.resetReportAnalysis = resetReportAnalysis;
window.sendReportAnalysisEmail = sendReportAnalysisEmail;
window.openReportDiagnosisModal = openReportDiagnosisModal;
window.closeReportDiagnosisWorkbench = closeReportDiagnosisWorkbench;
window.minimizeReportDiagnosisWorkbench = minimizeReportDiagnosisWorkbench;
window.restoreReportDiagnosisWorkbench = restoreReportDiagnosisWorkbench;
window.requestElevatedAccess = requestElevatedAccess;
window.submitElevateForm = submitElevateForm;
window.cancelElevate = cancelElevate;
window.rerunReportDiagnosis = rerunReportDiagnosis;
window.copyReportDiagnosis = copyReportDiagnosis;
window.saveDiagnosisToWiki = saveDiagnosisToWiki;
window.openReportDiagnosisSourcePreview = openReportDiagnosisSourcePreview;
window.openReportDiagnosisSuiteBrowser = openReportDiagnosisSuiteBrowser;
window.openReportDiagnosisArtifactCandidate = openReportDiagnosisArtifactCandidate;
window.openReportDiagnosisSourceFile = openReportDiagnosisSourceFile;
window.openReportDiagnosisApkAnalysis = openReportDiagnosisApkAnalysis;
window.openRedmineReplyModal = openRedmineReplyModal;
window.initAgentPage = initAgentPage;
window.sendAgentMessage = sendAgentMessage;
window.sendAgentAction = sendAgentAction;
window.confirmAgentPlan = confirmAgentPlan;
window.newAgentSession = newAgentSession;
window.cancelAgentSession = cancelAgentSession;
window.openAgentReportAnalysis = openAgentReportAnalysis;
window.openAgentApkAnalysis = openAgentApkAnalysis;
window.showTailscaleInfoModal = showTailscaleInfoModal;
window.copyDeployCommand = copyDeployCommand;
window.copyTailscaleAccessUrl = copyTailscaleAccessUrl;

// Set only after the complete navigation bundle has evaluated successfully.
window.GmsNavigationReady = true;
