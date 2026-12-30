let cachedRedmineConfig = null;
let redmineConfigFetchTime = 0;
const REDMINE_CONFIG_CACHE_TTL = 300000;

let apiDocsCache = null;
let apiDocsCacheTime = 0;
let allApiDocs = []; // 所有API文档数据（已排序）
let currentCategoryFilter = 'all';
let currentMethodFilter = 'all';
const API_DOCS_CACHE_DURATION = 5 * 60 * 1000;
const FIRMWARE_UPLOAD_TIMEOUT = 24 * 60 * 60 * 1000; // 服务端分片保留24小时

let activeUsbipSelection = null;
let usbipSourceLoadPromise = null;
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
let adbProxyDevicePolling = null;
let usbipSourceRefreshTimer = null;
let usbipSourceRefreshRunning = false;
let usbipRoutingOperationRunning = false;
const usbipPendingAssignmentKeys = new Set();
const USBIP_RECONNECT_MAX_ATTEMPTS = 30;
const USBIP_RECONNECT_INTERVAL_MS = 5000;
const USBIP_RECONNECT_INITIAL_DELAY_MS = 1500;
const USBIP_MANUAL_DISCONNECT_SUPPRESS_MS = 5 * 60 * 1000;
const DEVICE_ROUTING_REFRESH_INTERVAL_MS = 3000;

const CURL_PLACEHOLDERS = Object.freeze({
    string: 'VALUE',
    number: 123,
    array: ['Serial'],
    boolean: true,
    file: '/path/to/file.img',
    object: {}
});

// 页面生命周期内不变的服务端信息。
const BASE_URL = window.location.origin;
const WS_BASE_URL = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}`;

const STATUS_POLL_INTERVAL = 5000;
const REPORTS_REFRESH_INTERVAL = 15000;
let wakeTestStatusPolling = () => {};
let stopTestStatusPolling = () => {};

function validateSelectedDevices(predicate, formatMessage) {
    if (state.selectedDevices.size === 0) {
        showToast('请先选择设备', 'warning');
        return false;
    }
    const unavailable = Array.from(state.selectedDevices).filter(deviceId => {
        const device = state.devices.find(item => (typeof item === 'string' ? item : item.device_id) === deviceId);
        return !device || !predicate(device);
    });
    if (unavailable.length > 0) {
        showToast(formatMessage(unavailable), 'warning');
        return false;
    }
    return true;
}

const validateDeviceSelection = () => validateSelectedDevices(
    isSelectableTestDevice,
    ids => `所选设备当前不可执行 ADB/测试操作: ${ids.join(', ')}`
);

const validateRebootDeviceSelection = () => validateSelectedDevices(
    isSelectableRebootDevice,
    ids => `所选设备当前不可执行重启操作: ${ids.join(', ')}`
);

const validateFactoryResetDeviceSelection = () => validateSelectedDevices(
    isSelectableFactoryResetDevice,
    ids => `所选设备当前不可执行恢复出厂操作: ${ids.join(', ')}`
);

const validateBootloaderDeviceSelection = () => validateSelectedDevices(
    isSelectableBootloaderDevice,
    ids => {
        const proxyDevices = selectedAdbProxyDeviceIds();
        return proxyDevices.length
            ? `ADB Proxy远程设备没有本地USB/Fastboot通道，不能锁定或解锁: ${proxyDevices.join(', ')}`
            : `所选设备当前不可执行 Bootloader 锁定/解锁: ${ids.join(', ')}`;
    }
);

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

    const configResult = await window.GmsApi.requestJson('/api/config/redmine', {requireSuccess: true});

    if (!configResult.data?.domain) {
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

let _appInitStarted = false;

function scheduleDeferredPagePreload(initialPage) {
    const preload = () => {
        if (initialPage !== 'terminal' && typeof loadXTermScripts === 'function') {
            loadXTermScripts().catch(() => {});
        }
        if (typeof window.loadClusterHostDirectory === 'function') {
            window.loadClusterHostDirectory().catch(() => {});
        }
        if (initialPage !== 'reports' && typeof window.preloadTestReports === 'function') {
            window.preloadTestReports(false).catch(() => {});
        }
    };
    window.GmsResources.timeout(() => {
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
    const configReady = loadConfig();
    window.dispatchEvent(new CustomEvent('gms:auth-ready'));

    initEventListeners();
    initDragDrop();
    renderNotificationList();

    const clusterModeReady = initializeClusterMode();

    try {
        const userData = await window.GmsApi.requestJson('/api/users/current');
        if (userData.client_id) {
            state.clientId = userData.client_id;
            state.clientDisplayId = userData.display_client_id || userData.client_id;
            if (userData.user) state.currentUser = userData.user;

            if (!userData.client_id.startsWith('unknown@')) {
                loadNotifications();
                window.GmsResources.timeout(() => {
                    Promise.all([checkUsbipStatus(), checkVpnStatus()]).catch(() => {});
                }, 3000);
            }
        }
    } catch (error) {
    }

    initWebSocket();

    await Promise.all([clusterModeReady, configReady]);

    startStatusPolling();
    scheduleDeferredPagePreload(initialPage);

    checkPendingFirmwareUpload();

    const urlParams = new URLSearchParams(window.location.search);
    if (urlParams.get('refresh') === 'true') {
        if (window.loadApiDocs) {
            await window.loadApiDocs(true);
        }
    }
    // 用户列表需要管理员提权，只在进入用户管理页时加载。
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

        if (elapsed > FIRMWARE_UPLOAD_TIMEOUT) {
            clearFirmwareUploadState();
            return;
        }

        if (!warningShown) {
            const message = `⚠️ 固件上传已中断: ${fileName}\n` +
                           `上次进度: ${progress.toFixed(1)}% (${formatBytes(uploadedSize)}/${formatBytes(totalSize)})\n` +
                           `中断时间: ${formatRelativeTime(new Date(Date.now() - elapsed), {fallback: '刚刚'})}\n\n` +
                           `重新选择同一文件后会自动从已上传分片继续。`;

            addLogEntry(message, 'warning');
            showToast('固件上传已暂停，请重新选择同一文件续传', 'warning');
            createLocalNotification('固件上传中断', `${fileName} 上传中断于 ${progress.toFixed(1)}%`, 'warning', 'firmware-upload', {
                filename: fileName,
                progress
            });
            window.gmsPrivateSessionStorage.setItem(warningKey, 'true');
        }

        if (progress > 0 && totalSize > 0) {
            const revision = setFileProgress(progress, `⚠️ ${fileName} 上传中断于 ${progress.toFixed(1)}%`, 'warning');
            window.GmsResources.timeout(() => {
                if (window.gmsPrivateSessionStorage.getItem('firmwareUploadInterrupted') === 'true') clearFileProgress(revision);
            }, 10000);
        }

        window.gmsPrivateSessionStorage.setItem('firmwareUploadInterrupted', 'true');
    }
}

async function loadConfig() {
    try {
        const config = await apiCall('/api/config/client', 'GET', null, {background: true});
        state.config = config;
    } catch (error) {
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

function initEventListeners() {
    $('test-type').addEventListener('change', onTestTypeChange);
    $('test-suite')?.addEventListener('change', event => {
        const suitePath = String(event.target.value || '');
        window.GmsWorkspace?.update({suite_path: suitePath, suite_key: suitePath}, {
            source: 'test', persist: event.detail?.persist !== false,
        });
    });

    $('test-module').addEventListener('input', onInputChange);
    $('test-case').addEventListener('input', onInputChange);
    $('retry-result').addEventListener('input', onInputChange);

    $('local-server').addEventListener('keypress', (e) => {
        if (e.key === 'Enter') onLocalServerConfirm();
    });

    initReportAnalysis();
}

/** 转义字符串用于双引号 HTML 属性内单引号 JS 字符串上下文 */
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

/** @param {'module_case' | 'retry'} mode 当前保留的测试范围 */
function enforceFieldExclusion(mode) {
    clearOpposingTestScope(mode, {
        moduleField: $('test-module'), caseField: $('test-case'), reportField: $('retry-result'),
    });
}

function onInputChange(event) {
    // 测试模块、用例和重试报告互斥；用触发控件判断，避免焦点离开后两边都留下。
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

    renderTestSuitesDropdown({persistSelection: true});
}

// Keep a manual suite selection only while it matches the requested test type.
function currentTestSuiteStillValid(selectedPath, testType) {
    if (!selectedPath || typeof testSuitesCache === 'undefined') return false;
    const selected = testSuitesCache.find(suite => suite.tools_path === selectedPath);
    if (!selected) return false;
    if (!testType) return true;
    const selectedType = String(selected.test_type || '').toLowerCase();
    const requested = String(testType || '').toLowerCase();
    // CTS-ON-GSI (and legacy GSI) rides CTS suites; GTS-ROOT/GTS-INTERACTIVE/APTS ride GTS suites.
    if (requested === 'cts-on-gsi' || requested === 'gsi') return selectedType === 'cts';
    if (requested === 'gts-root' || requested === 'gts-interactive' || requested === 'apts') return selectedType === 'gts';
    return selectedType === requested;
}

function autoSelectTestSuite(testType, {persist = true} = {}) {
    const selectElement = document.getElementById('test-suite');
    const currentSelection = selectElement?.value || '';
    if (currentTestSuiteStillValid(currentSelection, testType)) return;
    const testTypeLower = testType.toLowerCase();
    let targetType = testTypeLower;
    if (testTypeLower === 'cts-on-gsi' || testTypeLower === 'gsi') {
        targetType = 'cts';
        addLogEntry('CTS-ON-GSI使用CTS测试套件', 'info');
    } else if (testTypeLower === 'gts-root') {
        targetType = 'gts';
        addLogEntry('GTS-ROOT使用GTS测试套件', 'info');
    } else if (testTypeLower === 'gts-interactive') {
        targetType = 'gts';
        addLogEntry('GTS-INTERACTIVE使用GTS测试套件', 'info');
    } else if (testTypeLower === 'apts') {
        targetType = 'gts';
        addLogEntry('APTS使用GTS测试套件', 'info');
    }
    const matchingSuites = testSuitesCache.filter(suite => suite.test_type.toLowerCase() === targetType);

    if (matchingSuites.length > 0) {
        const extractVersion = version => {
            const versionStr = (version || '').replace(/^[^-]+-[^-]+-/, '');
            const marker = versionStr.includes('_r') ? '_r' : (versionStr.includes('-R') ? '-R' : '');
            const [mainVersion, revText] = marker ? versionStr.split(marker) : [versionStr, ''];
            const revision = parseInt(revText, 10) || 0;
            const main = mainVersion.includes('.')
                ? mainVersion.split('.').map(Number)
                : [parseInt(mainVersion, 10) || 0];
            return {main, revision};
        };
        matchingSuites.sort((a, b) => {
            const versionA = extractVersion(a.version);
            const versionB = extractVersion(b.version);
            const maxMainLength = Math.max(versionA.main.length, versionB.main.length);
            for (let i = 0; i < maxMainLength; i++) {
                const numA = versionA.main[i] || 0;
                const numB = versionB.main[i] || 0;
                if (numA !== numB) return numB - numA;
            }
            return versionB.revision - versionA.revision;
        });
        publishSelectedSuite(matchingSuites[0].tools_path, persist);
    } else {
        addLogEntry(`未找到 ${testType} 类型的测试套件`, 'warning');
        publishSelectedSuite('', persist);
    }
}

function publishSelectedSuite(suitePath, persist) {
    const selectElement = document.getElementById('test-suite');
    if (!selectElement) return;
    selectElement.value = suitePath;
    selectElement.dispatchEvent(new CustomEvent('change', {bubbles: true, detail: {persist}}));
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

function initDragDrop() {
    const dropZone = document.getElementById('drop-zone');
    const fileInput = document.getElementById('local-file');
    const dropZoneText = document.getElementById('drop-zone-text');
    const dropZoneFilename = document.getElementById('drop-zone-filename');

    const selectLocalFile = file => {
        clearFileProgress();
        dropZoneText.style.display = 'none';
        dropZoneFilename.title = dropZoneFilename.textContent = `📄 ${file.name}`;
        dropZoneFilename.style.display = 'block';
        addLogEntry(`已选择文件: ${file.name}`, 'info');
    };

    dropZone.addEventListener('click', (event) => {
        if (!isFileProgressBusy() && event.target !== fileInput) fileInput.click();
    });
    dropZone.addEventListener('keydown', (event) => {
        if (event.target !== dropZone || !['Enter', ' '].includes(event.key)) return;
        event.preventDefault();
        if (!isFileProgressBusy()) fileInput.click();
    });

    fileInput.addEventListener('change', (e) => {
        const file = e.target.files[0];
        if (file && !isFileProgressBusy()) selectLocalFile(file);
    });

    dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (!isFileProgressBusy()) dropZone.classList.add('drag-over');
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
        if (!isFileProgressBusy() && files.length > 0) {
            const dataTransfer = new DataTransfer();
            dataTransfer.items.add(files[0]);
            fileInput.files = dataTransfer.files;
            selectLocalFile(files[0]);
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
        return `<button class="btn-xxs btn-danger user-remove-button" data-remove-user="${escapeHtml(user.ip || '')}">移除</button>`;
    }
    return `<button class="btn-xxs btn-danger user-remove-button" type="button" disabled aria-disabled="true" title="${escapeHtml(reason)}">移除</button>`;
}

Object.assign(window, {
    refreshDevices, refreshTestSuites, selectAllDevices, rebootDevices, wakeDevices, remountDevices,
    connectWifi, setupUsbipForward, closeUsbipAttachModal, submitUsbipAttach, loadUsbipSourceDevices,
    openDeviceAoaModal, closeDeviceAoaModal, onDeviceAoaProfileChange, submitDeviceAoa,
    checkSshd, checkRouting, connectVpn, checkVpnStatus, closeVpnCredentialModal,
    handleVpnCredentialKeyPress, submitVpnCredential, startTest,
    wakeTestStatusPolling: () => wakeTestStatusPolling(),
    stopTest, selectReportSource, deleteReport, downloadReport, retryReportWithSuite, analyzeReport,
    handleReportDataTransfer, loadTestReports, showSshdInstallGuide, closeSshdInstallGuide,
    autoInstallUsbipd, resetReportAnalysis, sendReportAnalysisEmail, openReportDiagnosisModal,
    closeReportDiagnosisWorkbench, minimizeReportDiagnosisWorkbench, restoreReportDiagnosisWorkbench,
    requestElevatedAccess, submitElevateForm, cancelElevate, rerunReportDiagnosis, copyReportDiagnosis,
    saveDiagnosisToWiki, openReportDiagnosisSourcePreview, openReportDiagnosisSuiteBrowser,
    openReportDiagnosisArtifactCandidate, openReportDiagnosisSourceFile, openReportDiagnosisApkAnalysis,
    openRedmineReplyModal, initAgentPage, sendAgentMessage, sendAgentAction, confirmAgentPlan,
    newAgentSession, cancelAgentSession, openAgentReportAnalysis, openAgentApkAnalysis,
    showTailscaleInfoModal, copyDeployCommand, copyTailscaleAccessUrl,
});

window.GmsNavigationReady = true;
