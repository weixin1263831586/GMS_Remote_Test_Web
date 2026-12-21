// ==================== File Upload ====================
async function handleUploadFile() {
    if (isFileProgressBusy()) return;
    const fileInput = document.getElementById('local-file');
    const file = fileInput.files[0];

    if (!file) {
        showToast('请先选择要上传的文件', 'warning');
        return;
    }
    const granted = await requestElevatedAccess('上传文件到测试主机');
    if (!granted || isFileProgressBusy() || fileInput.files[0] !== file) return;
    setFileProgress(0, '准备上传');
    const failProgress = () => {
        const revision = setFileProgress(0, '上传失败，请重试', 'danger');
        window.GmsResources.timeout(() => clearFileProgress(revision), 3000);
    };

    try {
        await apiCall('/api/terminal/open');
        const workerId = workspaceWorkerId();
        addWorkerLog(workerId, `正在上传文件: ${file.name}`, 'info');
        const startTime = Date.now();

        const formData = new FormData();
        formData.append('file', file);
        if (!isLocalWorkspaceWorker(workerId)) {
            const host = await resolveClusterHost(workerId);
            formData.append('worker_id', workerId);
            formData.append('host', host.address);
            formData.append('user', host.ssh_user);
            addWorkerLog(workerId, `上传目标: ${workerId} (${host.ssh_user}@${host.address})`, 'info');
        }

        // Use XMLHttpRequest for upload progress
        const xhr = window.gmsCreateXhr();
        try {
            await window.gmsSendXhr(xhr, 'POST', '/api/terminal/push', formData, {
                onUploadProgress: (e) => {
                    if (e.lengthComputable) {
                        const percentage = Math.round((e.loaded / e.total) * 100);
                        const transferred = formatBytes(e.loaded);
                        const total = formatBytes(e.total);
                        const elapsed = (Date.now() - startTime) / 1000;
                        const speed = elapsed > 0 ? formatBytes(e.loaded / elapsed) + '/s' : '';

                        setFileProgress(percentage, `上传中... ${percentage.toFixed(1)}% (${transferred}/${total}) ${speed}`);
                    }
                },
            });
        } catch (error) {
            if (error?.name === 'AbortError') clearFileProgress();
            else {
                addWorkerLog(workerId, '上传失败: ' + error.message, 'error');
                failProgress();
            }
            return;
        }

        let response;
        try {
            response = JSON.parse(xhr.responseText);
        } catch (e) {
            addWorkerLog(workerId, '上传失败: 服务端返回非 JSON 响应', 'error');
            failProgress();
            return;
        }
        if (xhr.status !== 200) {
            addWorkerLog(workerId, `上传失败: HTTP ${xhr.status}`, 'error');
            failProgress();
            return;
        }
        if (!response.success) {
            addWorkerLog(workerId, '上传失败: ' + (response.error || '未知错误'), 'error');
            failProgress();
            return;
        }

        const revision = setFileProgress(100, `上传完成 (${formatBytes(file.size)})`, 'success');
        addWorkerLog(workerId, `文件上传成功: ${response.remote_path || file.name}`, 'success');
        showToast('文件上传成功', 'success');

        window.GmsResources.timeout(() => {
            if (!clearFileProgress(revision) || fileInput.files[0] !== file) return;
            fileInput.value = '';
            document.getElementById('drop-zone-text').style.display = 'block';
            document.getElementById('drop-zone-filename').style.display = 'none';
            const filename = document.getElementById('drop-zone-filename');
            filename.title = filename.textContent = '';
        }, 3000);
    } catch (error) {
        addLogEntry('文件上传失败: ' + error.message, 'error');
        failProgress();
    }
}

// 固件上传状态管理。

/**
 * 保存固件上传状态到 sessionStorage
 */
async function getReusableFirmwareUploadId(file) {
    const fingerprint = await getFirmwareUploadFingerprint(file);
    const savedName = window.gmsPrivateSessionStorage.getItem('firmwareUploadFileName');
    const savedSize = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadFileSize') || '0');
    const savedLastModified = parseInt(window.gmsPrivateSessionStorage.getItem('firmwareUploadLastModified') || '-1');
    const savedFingerprint = window.gmsPrivateSessionStorage.getItem('firmwareUploadFingerprint') || '';
    const savedId = window.gmsPrivateSessionStorage.getItem('firmwareUploadId');
    if (
        savedId
        && savedName === file.name
        && savedSize === file.size
        && savedLastModified === (file.lastModified || 0)
        && savedFingerprint === fingerprint
    ) {
        return {uploadId: savedId, fingerprint};
    }
    return {uploadId: `fw-v2-${fingerprint}`, fingerprint};
}

function saveFirmwareUploadState(fileName, fileSize, startTime, progress = 0, uploadedSize = 0, totalSize = 0, uploadId = '', lastModified = 0, fingerprint = '') {
    window.gmsPrivateSessionStorage.setItem('firmwareUploadInProgress', 'true');
    window.gmsPrivateSessionStorage.setItem('firmwareUploadFileName', fileName);
    window.gmsPrivateSessionStorage.setItem('firmwareUploadFileSize', fileSize);
    window.gmsPrivateSessionStorage.setItem('firmwareUploadLastModified', String(lastModified || 0));
    window.gmsPrivateSessionStorage.setItem('firmwareUploadFingerprint', fingerprint || '');
    window.gmsPrivateSessionStorage.setItem('firmwareUploadStartTime', startTime.toString());
    if (uploadId) {
        window.gmsPrivateSessionStorage.setItem('firmwareUploadId', uploadId);
        window.gmsPrivateSessionStorage.removeItem(`firmwareUploadWarningShown:${uploadId}`);
    }
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadInterrupted');
    if (progress > 0) {
        window.gmsPrivateSessionStorage.setItem('firmwareUploadProgress', progress.toString());
        window.gmsPrivateSessionStorage.setItem('firmwareUploadedSize', uploadedSize.toString());
        window.gmsPrivateSessionStorage.setItem('firmwareTotalSize', totalSize.toString());
    }
}

/**
 * 清理固件上传状态
 */
function clearFirmwareUploadState() {
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadInProgress');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadFileName');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadFileSize');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadLastModified');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadFingerprint');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadStartTime');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadProgress');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadedSize');
    window.gmsPrivateSessionStorage.removeItem('firmwareTotalSize');
    const uploadId = window.gmsPrivateSessionStorage.getItem('firmwareUploadId');
    if (uploadId) {
        window.gmsPrivateSessionStorage.removeItem(`firmwareUploadWarningShown:${uploadId}`);
    }
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadId');
    window.gmsPrivateSessionStorage.removeItem('firmwareUploadInterrupted');
}

window.saveFirmwareUploadState = saveFirmwareUploadState;
window.clearFirmwareUploadState = clearFirmwareUploadState;

// 通用上传进度更新函数（用于固件上传等）
function updateUploadProgress(percentage, filename, uploadedSize, totalSize) {
    const transferred = formatBytes(uploadedSize);
    const total = formatBytes(totalSize);
    if (percentage >= 100) {
        const revision = setFileProgress(percentage, `✅ ${filename} 上传完成 (${total})`, 'success');
        window.GmsResources.timeout(() => clearFileProgress(revision), 3000);
    } else {
        setFileProgress(percentage, `📤 ${filename} 上传中... ${percentage.toFixed(1)}% (${transferred}/${total})`);
    }
}

// ==================== Browse Remote File ====================
// Controller firmware selection uses the existing shell file browser. The
// optional consumer callback avoids changing firmware-burn form state for ATS.
let serverFileSelection = null;
let scopedReportPickerCleanup = null;
let fileBrowserRead = null;
let fileBrowserReadRevision = 0;
let fileBrowserEntries = [];
let fileBrowserSort = null;
let fileBrowserListedContext = '';
let fileBrowserRequestedPath = '';
let fileBrowserRoot = '';
let fileBrowserRememberScope = '';
const fileBrowserModes = Object.freeze({
    firmware: {suffix: '.img', label: '镜像文件 (*.img)'},
    'firmware-share': {label: '固件文件'},
    gsi: {suffix: '.img', label: '镜像文件 (*.img)'},
    'gsi-system': {suffix: '.img', label: '镜像文件 (*.img)'},
    'gsi-system-worker': {suffix: '.img', label: '镜像文件 (*.img)'},
    'gsi-vendor': {suffix: '.img', label: '镜像文件 (*.img)'},
    'gsi-script': {suffix: '.sh', label: '脚本文件 (*.sh)'},
    'local-suite': {directory: true, label: '目录'},
    retry: {label: '原始测试报告'},
    'suite-retry': {label: '原始测试报告目录', directory: true},
    'utility-tool': {label: '可下载工具'},
});
function fileBrowserPolicy() {
    return fileBrowserModes[state.fileBrowser.mode] || {label: '全部文件'};
}
function fileBrowserContext() {
    const s = state.fileBrowser;
    return JSON.stringify([s.mode, s.targetInputId, fileBrowserRememberScope,
        s.mode === 'gsi-system-worker' ? s.workerBrowseId : '',
        ['retry', 'suite-retry'].includes(s.mode) ? [s.clusterWorkerId, s.clusterSuitePath] : '',
        s.mode === 'firmware-share' ? [s.remoteHost, s.remoteUser] : '']);
}
function fileBrowserCanSelect(file) {
    if (!file) return false;
    const policy = fileBrowserPolicy();
    if (state.fileBrowser.mode === 'suite-retry') return file.type === 'directory'
        && /^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+)?(?:_\d+)?$/.test(file.name);
    if (file.type === 'directory') return policy.directory === true || state.fileBrowser.mode === 'retry';
    return file.type === 'file' && !policy.directory &&
        (!policy.suffix || file.name.toLowerCase().endsWith(policy.suffix));
}
function fileBrowserPath(name) {
    const path = String(state.fileBrowser.currentPath || '').replace(/\/+$/, '');
    return path ? path + '/' + name :
        (state.fileBrowser.mode === 'utility-tool' || (state.fileBrowser.mode === 'retry' && state.fileBrowser.clusterWorkerId) ? name : '/' + name);
}
function syncFileBrowserSelection() {
    const file = state.fileBrowser.selectedFile;
    const valid = fileBrowserListedContext === fileBrowserContext() &&
        !fileBrowserRead && fileBrowserCanSelect(file) && fileBrowserEntries.includes(file);
    const button = document.querySelector('#file-browser-modal [data-click="confirmFileSelection"]');
    if (button) button.disabled = !valid;
}
function cancelFileBrowserRead() {
    fileBrowserReadRevision += 1;
    fileBrowserRead?.abort();
    fileBrowserRead = null;
}

function rememberedFileBrowserPath(fallback) {
    if (!fileBrowserRememberScope) return fallback;
    return window.gmsPrivateSessionStorage.getItem('file-picker-directory:' + fileBrowserContext()) || fallback;
}
function rememberFileBrowserPath() {
    if (fileBrowserRememberScope && state.fileBrowser.currentPath) {
        window.gmsPrivateSessionStorage.setItem('file-picker-directory:' + fileBrowserContext(),
            state.fileBrowser.currentPath);
    }
}
function resetServerFileBrowser() {
    cancelFileBrowserRead();
    const cleanup = scopedReportPickerCleanup;
    scopedReportPickerCleanup = null;
    cleanup?.();
    serverFileSelection = null;
    fileBrowserSort = null;
    fileBrowserEntries = [];
    fileBrowserListedContext = '';
    fileBrowserRememberScope = '';
    fileBrowserRoot = '';
    fileBrowserRequestedPath = '';
    state.fileBrowser.selectedFile = null;
    document.getElementById('file-browser-worker-row').style.display = 'none';
    document.getElementById('file-browser-list').removeAttribute('aria-busy');
    document.getElementById('file-browser-modal')?.classList.remove('modal--workspace-centered');
    syncFileBrowserSelection();
}
async function openServerFileBrowser({mode, title, targetInputId = '', path = '', workerId = '',
        suiteWorkerId = '', suitePath = '', remoteHost = '', remoteUser = '', onSelect = null,
        rememberScope = '', alignToWorkspace = false}) {
    resetServerFileBrowser();
    document.getElementById('file-browser-modal')?.classList.toggle('modal--workspace-centered', Boolean(alignToWorkspace));
    Object.assign(state.fileBrowser, {mode, targetInputId, currentPath: '', selectedFile: null,
        workerBrowseId: workerId, clusterWorkerId: suiteWorkerId, clusterSuitePath: suitePath,
        remoteHost, remoteUser});
    syncFileBrowserSortHeading();
    serverFileSelection = typeof onSelect === 'function' ? onSelect : null;
    fileBrowserRememberScope = rememberScope;
    fileBrowserRoot = path;
    document.getElementById('file-browser-title').textContent = title;
    ModalManager.onClose('file-browser-modal', resetServerFileBrowser);
    ModalManager.open('file-browser-modal');
    const revision = fileBrowserReadRevision;
    const context = fileBrowserContext();
    if (mode === 'gsi-system-worker') {
        renderFileBrowserStatus('正在加载主机…');
        await populateFileBrowserWorkerSelect(workerId);
        if (revision !== fileBrowserReadRevision || context !== fileBrowserContext() ||
                !ModalManager.isOpen('file-browser-modal')) return;
    }
    await loadFileDirectory(rememberedFileBrowserPath(path));
}
async function browseControllerFirmware({onSelect = null, scope = 'firmware'} = {}) {
    return openServerFileBrowser({mode: 'firmware', title: '选择 Controller 固件',
        targetInputId: onSelect ? '' : 'firmware-path', path: getDefaultSuitesPath(),
        onSelect, rememberScope: scope, alignToWorkspace: Boolean(onSelect)});
}
// Use the existing shell file browser, but restrict selection to immediate
// report folders under the authorized Worker/suite results root.
async function browseSuiteRetryReport({workerId, suitePath, local = false, signal, isCurrent, onSelect}) {
    if (!workerId || !suitePath || typeof onSelect !== 'function' || signal?.aborted ||
            (isCurrent && !isCurrent())) return;
    let settle;
    const closed = new Promise(resolve => { settle = resolve; });
    const abort = () => {
        if (scopedReportPickerCleanup === cleanup) closeFileBrowserModal();
    };
    const cleanup = () => {
        signal?.removeEventListener('abort', abort);
        settle();
    };
    const opening = openServerFileBrowser({mode: 'suite-retry', title: '选择测试报告',
        path: 'results', suiteWorkerId: local ? '' : workerId, suitePath,
        alignToWorkspace: true,
        onSelect: name => {
            if (!signal?.aborted && (!isCurrent || isCurrent())) onSelect(name);
        }});
    scopedReportPickerCleanup = cleanup;
    signal?.addEventListener('abort', abort, {once: true});
    try {
        await opening;
        if (signal?.aborted || (isCurrent && !isCurrent())) abort();
        await closed;
    } catch (error) {
        abort();
        throw error;
    }
}

async function browseRemoteFile(mode) {
    if (mode !== 'retry') {
        showToast('该功能暂不支持', 'warning');
        return;
    }
    const toolsPath = document.getElementById('test-suite')?.value || '';
    const workerId = workspaceWorkerId();
    const remote = !isLocalWorkspaceWorker(workerId);
    if (!toolsPath && remote) {
        showToast('请先选择当前 Worker 上的测试套件', 'warning');
        return;
    }
    const path = remote ? 'results' : toolsPath.includes('/tools')
        ? toolsPath.replace('/tools', '/results') : getDefaultSuitesPath();
    return openServerFileBrowser({mode, title: '选择测试报告', targetInputId: 'retry-result', path,
        suiteWorkerId: remote ? workerId : '', suitePath: toolsPath});
}

async function loadFileDirectory(path) {
    if (state.fileBrowser.mode === 'suite-retry') path = 'results';
    cancelFileBrowserRead();
    fileBrowserRequestedPath = path;
    const controller = new AbortController();
    fileBrowserRead = controller;
    const signal = AbortSignal.any([controller.signal, window.GmsDocumentAbort.signal]);
    const revision = fileBrowserReadRevision;
    const browser = state.fileBrowser;
    const mode = browser.mode;
    const context = fileBrowserContext();
    const active = () => revision === fileBrowserReadRevision && !signal.aborted &&
        ModalManager.isOpen('file-browser-modal') && fileBrowserContext() === context;
    const options = {signal, silentToast: true};
    browser.selectedFile = null;
    fileBrowserEntries = [];
    fileBrowserListedContext = '';
    syncFileBrowserSelection();
    const filter = document.getElementById('file-browser-filter');
    if (filter) filter.value = '';
    const type = document.getElementById('file-browser-type');
    if (type) type.textContent = fileBrowserPolicy().label;
    const list = document.getElementById('file-browser-list');
    list.setAttribute('aria-busy', 'true');
    window.GmsFileNavigation.renderPath(document.getElementById('file-browser-current-path'), path);
    renderFileBrowserStatus('正在加载目录…');
    let routeHost = '';
    try {
        let data;
        if (mode === 'firmware-share') {
            const defaults = firmwareShareDefaults();
            const host = browser.remoteHost || defaults.host;
            const user = browser.remoteUser || defaults.user;
            routeHost = host;
            if (!host || !user) throw new Error('未配置共享固件主机');
            const result = await firmwareShareApiWithAuth('/api/firmware-shares/browse', {host, user, path}, host, signal);
            data = result.data || {};
            if (!active()) return;
            browser.remoteHost = data.host || host;
            browser.remoteUser = data.user || user;
        } else if (mode === 'utility-tool') {
            data = await apiCall('/api/tools/browse', 'POST', {path}, options);
        } else if (mode === 'suite-retry') {
            const params = new URLSearchParams({suite_path: browser.clusterSuitePath, path: 'results'});
            if (browser.clusterWorkerId) params.set('worker_id', browser.clusterWorkerId);
            const endpoint = browser.clusterWorkerId ? '/api/cluster/suites/files' : '/api/test/suites/files';
            data = (await apiCall(endpoint + '?' + params, 'GET', null, options)).data || {};
        } else if (mode === 'retry' && browser.clusterWorkerId) {
            const params = new URLSearchParams({worker_id: browser.clusterWorkerId,
                suite_path: browser.clusterSuitePath, path: path || ''});
            data = (await apiCall('/api/cluster/suites/files?' + params, 'GET', null, options)).data || {};
        } else if (mode === 'gsi-system-worker' && !isLocalWorkspaceWorker(browser.workerBrowseId)) {
            const params = new URLSearchParams({worker_id: browser.workerBrowseId, path: path || ''});
            data = (await apiCall('/api/cluster/files/browse?' + params, 'GET', null, options)).data || {};
        } else {
            data = await apiCall('/api/files/list', 'POST', {path}, options);
        }
        if (revision !== fileBrowserReadRevision || signal.aborted || !ModalManager.isOpen('file-browser-modal') ||
                (mode !== 'firmware-share' && !active())) return;
        if (data.success === false) throw new Error(data.error || '加载目录失败');
        browser.currentPath = data.path ?? path ?? '';
        fileBrowserRead = null;
        renderFileList(data.files || data.items || []);
    } catch (error) {
        if (!active()) return;
        fileBrowserRead = null;
        if (routeHost) renderFirmwareShareBrowseError(routeHost, error.message);
        else renderFileBrowserStatus('无法加载目录：' + error.message);
    } finally {
        if (revision === fileBrowserReadRevision) {
            fileBrowserRead = null;
            list.removeAttribute('aria-busy');
            syncFileBrowserSelection();
        }
    }
}

// ---- Worker 主机目录浏览（集群 GSI System 镜像选择） ----
async function populateFileBrowserWorkerSelect(selectedWorkerId) {
    const row = document.getElementById('file-browser-worker-row');
    const select = document.getElementById('file-browser-worker-select');
    if (!row || !select) return;
    const revision = fileBrowserReadRevision;
    const context = fileBrowserContext();
    row.style.display = 'flex';
    select.disabled = true;
    select.replaceChildren();
    let workers = [];
    try {
        if (typeof window.GmsWorkspace?.loadClusterWorkers === 'function') {
            workers = await window.GmsWorkspace.loadClusterWorkers();
        } else if (typeof window.loadClusterWorkers === 'function') {
            workers = await window.loadClusterWorkers();
        }
    } catch (error) {
        console.warn('[FileBrowser] Worker list unavailable:', error);
    }
    if (revision !== fileBrowserReadRevision || context !== fileBrowserContext() || !ModalManager.isOpen('file-browser-modal')) return;
    const localId = workspaceLocalWorkerId();
    const options = [{value: localId, label: `${localId} (Controller)`}];
    for (const worker of workers || []) {
        if (worker.id === localId || worker.status === 'offline') continue;
        options.push({value: worker.id, label: worker.status ? `${worker.id} (${worker.status})` : worker.id});
    }
    if (!options.some(option => option.value === selectedWorkerId)) {
        options.unshift({value: selectedWorkerId, label: selectedWorkerId});
    }
    const fragment = document.createDocumentFragment();
    for (const option of options) {
        const element = document.createElement('option');
        element.value = option.value;
        element.textContent = option.label;
        element.selected = option.value === selectedWorkerId;
        fragment.appendChild(element);
    }
    select.replaceChildren(fragment);
    select.disabled = false;
}

async function onFileBrowserWorkerChange() {
    const select = document.getElementById('file-browser-worker-select');
    if (!select || !select.value) return;
    state.fileBrowser.workerBrowseId = select.value;
    state.fileBrowser.currentPath = '';
    state.fileBrowser.selectedFile = null;
    await loadFileDirectory(rememberedFileBrowserPath(''));
}

function renderFileBrowserStatus(message, host = '') {
    const list = document.getElementById('file-browser-list');
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.className = 'file-browser-status';
    cell.colSpan = 3;
    row.append(cell);
    cell.textContent = message;
    if (host) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn-xxs file-browser-route-action';
        button.textContent = '📡 检查路由';
        button.addEventListener('click', () => checkRouting(host));
        cell.append(' ', button);
    }
    list.replaceChildren(row);
}
function renderFirmwareShareBrowseError(host, message) {
    renderFileBrowserStatus('无法加载远端固件目录：' + (host || '') + ' ' + message, host);
}

function fileBrowserTimestamp(timestamp) {
    if (timestamp == null || (typeof timestamp !== 'number' && typeof timestamp !== 'string') ||
        String(timestamp).trim() === '') return null;
    const ts = Number(timestamp);
    return Number.isFinite(ts) && Number.isFinite(new Date(ts * 1000).getTime()) ? ts : null;
}

function formatFileBrowserDate(timestamp) {
    const ts = fileBrowserTimestamp(timestamp);
    if (ts === null) return '';
    return formatLocalTimestamp(new Date(ts * 1000), {precision: 'minute', fallback: ''});
}

function currentFileBrowserSort() {
    return fileBrowserSort || {key: 'name', direction: state.fileBrowser.mode === 'suite-retry' ? -1 : 1};
}

function syncFileBrowserSortHeading() {
    const {key, direction} = currentFileBrowserSort();
    document.querySelectorAll('#file-browser-modal [data-file-sort]').forEach(th => {
        const active = th.dataset.fileSort === key;
        if (active) th.setAttribute('aria-sort', direction === 1 ? 'ascending' : 'descending');
        else th.removeAttribute('aria-sort');
        th.querySelector('[data-sort-indicator]').textContent = active ? (direction === 1 ? '↑' : '↓') : '↕';
    });
}

function sortFileBrowser(key) {
    if (!['name', 'modified'].includes(key) || fileBrowserRead ||
        fileBrowserListedContext !== fileBrowserContext() || !ModalManager.isOpen('file-browser-modal')) return;
    const current = currentFileBrowserSort();
    fileBrowserSort = {key, direction: current.key === key ? -current.direction : (key === 'modified' ? -1 : 1)};
    syncFileBrowserSortHeading();
    filterFileBrowser({preserveSelection: true});
}

function compareFileBrowserEntries(a, b) {
    const {key, direction} = currentFileBrowserSort();
    if ((a.type === 'directory') !== (b.type === 'directory')) return a.type === 'directory' ? -1 : 1;
    const nameOrder = a.name.localeCompare(b.name, undefined, {numeric: true}) ||
        (a.name < b.name ? -1 : a.name > b.name ? 1 : 0);
    if (key === 'modified') {
        const left = fileBrowserTimestamp(a.modified ?? a.mtime);
        const right = fileBrowserTimestamp(b.modified ?? b.mtime);
        if ((left === null) !== (right === null)) return left === null ? 1 : -1;
        if (left !== null && left !== right) return direction * (left - right);
        return nameOrder;
    }
    return direction * nameOrder;
}

function renderFileList(files) {
    fileBrowserEntries = files.filter(file => file && typeof file.name === 'string' &&
        (state.fileBrowser.mode === 'suite-retry' ? fileBrowserCanSelect(file) :
            (file.type === 'directory' || fileBrowserCanSelect(file))));
    syncFileBrowserSortHeading();
    fileBrowserListedContext = fileBrowserContext();
    window.GmsFileNavigation.renderPath(document.getElementById('file-browser-current-path'),
        state.fileBrowser.mode === 'utility-tool' ? '可下载工具清单' : state.fileBrowser.currentPath);
    const filter = document.getElementById('file-browser-filter');
    if (filter) filter.value = '';
    const type = document.getElementById('file-browser-type');
    if (type) type.textContent = fileBrowserPolicy().label;
    filterFileBrowser();
}
function filterFileBrowser({preserveSelection = false} = {}) {
    if (fileBrowserRead || fileBrowserListedContext !== fileBrowserContext()) return;
    const query = (document.getElementById('file-browser-filter')?.value || '').trim().toLowerCase();
    const list = document.getElementById('file-browser-list');
    const files = fileBrowserEntries.filter(file => file.name.toLowerCase().includes(query))
        .sort(compareFileBrowserEntries);
    const selected = preserveSelection && files.includes(state.fileBrowser.selectedFile)
        ? state.fileBrowser.selectedFile : null;
    state.fileBrowser.selectedFile = selected;
    syncFileBrowserSelection();
    if (!files.length) {
        renderFileBrowserStatus(query ? '没有匹配文件' : '空目录或没有符合类型的文件');
        return;
    }
    const fragment = document.createDocumentFragment();
    for (const file of files) {
        const item = document.createElement('tr');
        item.className = 'file-browser-item';
        item.tabIndex = file === selected ? 0 : -1;
        item.setAttribute('aria-selected', String(file === selected));
        item.addEventListener('click', () => selectFileBrowserEntry(file, item));
        item.addEventListener('dblclick', () => openFileBrowserEntry(file, item));
        item.addEventListener('keydown', event => {
            const rows = Array.from(list.querySelectorAll('.file-browser-item'));
            const index = rows.indexOf(item);
            let next;
            if (event.key === 'ArrowDown') next = rows[Math.min(index + 1, rows.length - 1)];
            else if (event.key === 'ArrowUp') next = rows[Math.max(index - 1, 0)];
            else if (event.key === 'Home') next = rows[0];
            else if (event.key === 'End') next = rows.at(-1);
            else if (event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); openFileBrowserEntry(file, item); return; }
            else if (event.key === ' ') { event.preventDefault(); selectFileBrowserEntry(file, item); return; }
            else return;
            event.preventDefault();
            event.stopPropagation();
            rows.forEach(row => { row.tabIndex = row === next ? 0 : -1; });
            next?.focus();
        });
        const nameCell = document.createElement('td');
        nameCell.className = 'file-browser-name-cell';
        const icon = document.createElement('span');
        icon.className = 'file-browser-icon';
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = file.type === 'directory' ? '📁' : '📄';
        const name = document.createElement('span');
        name.className = 'file-browser-name';
        name.textContent = name.title = file.name;
        nameCell.append(icon, name);
        const size = document.createElement('td');
        size.className = 'file-browser-meta';
        size.textContent = file.type === 'directory' ? '未统计' :
            file.size != null && Number.isFinite(Number(file.size)) && Number(file.size) >= 0
                ? formatBytes(Number(file.size), true) : '—';
        if (file.type === 'directory') size.title = '目录容量未递归统计，避免扫描大型工程或套件';
        const mtime = document.createElement('td');
        mtime.className = 'file-browser-meta';
        mtime.textContent = formatFileBrowserDate(file.modified ?? file.mtime) || '—';
        item.append(nameCell, size, mtime);
        fragment.append(item);
    }
    list.replaceChildren(fragment);
    if (!selected) list.firstElementChild.tabIndex = 0;
}
function selectFileBrowserEntry(file, row) {
    if (fileBrowserRead || fileBrowserListedContext !== fileBrowserContext() || !ModalManager.isOpen('file-browser-modal')) return;
    state.fileBrowser.selectedFile = file;
    document.querySelectorAll('#file-browser-list .file-browser-item').forEach(item => {
        item.setAttribute('aria-selected', String(item === row));
        item.tabIndex = item === row ? 0 : -1;
    });
    syncFileBrowserSelection();
}
function openFileBrowserEntry(file, row) {
    selectFileBrowserEntry(file, row);
    if (state.fileBrowser.selectedFile !== file) return;
    if (state.fileBrowser.mode === 'suite-retry') confirmFileSelection();
    else if (file.type === 'directory') loadFileDirectory(fileBrowserPath(file.name));
    else if (fileBrowserCanSelect(file)) confirmFileSelection();
}

function closeFileBrowserModal() {
    // ModalManager also calls this reset on Escape, closeAll and page teardown.
    ModalManager.close('file-browser-modal');
    resetServerFileBrowser();
}

function confirmFileSelection() {
    const targetInput = document.getElementById(state.fileBrowser.targetInputId);

    if (!ModalManager.isOpen('file-browser-modal') || fileBrowserRead || fileBrowserListedContext !== fileBrowserContext() ||
            !fileBrowserCanSelect(state.fileBrowser.selectedFile) ||
            !fileBrowserEntries.includes(state.fileBrowser.selectedFile)) {
        showToast('请先选择一个文件', 'warning');
        return;
    }

    const selectedItem = state.fileBrowser.selectedFile;
    const isDirectory = selectedItem.type === 'directory';
    rememberFileBrowserPath();

    let fullPath;
    if (state.fileBrowser.mode === 'suite-retry') {
        const onSelect = serverFileSelection;
        closeFileBrowserModal();
        onSelect?.(selectedItem.name);
    } else if (state.fileBrowser.mode === 'retry') {
        fullPath = fileBrowserPath(selectedItem.name);

        if (targetInput) {
            targetInput.value = fullPath;
            addLogEntry(`已选择测试报告: ${fullPath}`, 'info');
        }

        // 选择重试报告后清空模块和用例。
        const testModuleInput = $('test-module');
        const testCaseInput = $('test-case');
        if (testModuleInput) {
            testModuleInput.value = '';
        }
        if (testCaseInput) {
            testCaseInput.value = '';
        }
        addLogEntry('已清空测试模块和测试用例', 'info');

        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'gsi' || state.fileBrowser.mode === 'gsi-system') {
        if (isDirectory) {
            showToast('请选择一个镜像文件，而非文件夹', 'warning');
            return;
        }
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            targetInput.value = fullPath;
            state.gsiSystemFile = null;
            state.gsiSystemWorkerSource = null;
            addLogEntry(`已选择System镜像: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'gsi-system-worker') {
        // 集群模式：选择 Worker 主机上的 System 镜像，记录来源 Worker。
        if (isDirectory) {
            showToast('请选择一个镜像文件，而非文件夹', 'warning');
            return;
        }
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            targetInput.value = fullPath;
            state.gsiSystemWorkerSource = {
                worker_id: state.fileBrowser.workerBrowseId,
                path: fullPath,
            };
            state.gsiSystemFile = null;
            addWorkerLog(
                state.fileBrowser.workerBrowseId,
                `已选择 Worker ${state.fileBrowser.workerBrowseId} 上的System镜像: ${fullPath}`,
                'info'
            );
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'gsi-script') {
        // For GSI script, use the selected path directly
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            targetInput.value = fullPath;
            addLogEntry(`已选择GSI脚本: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'gsi-vendor') {
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            targetInput.value = fullPath;
            state.gsiVendorFile = null;
            const localVendorInput = document.getElementById('gsi-vendor-file-input');
            if (localVendorInput) {
                localVendorInput.value = '';
            }
            addLogEntry(`已选择Vendor镜像: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'firmware') {
        if (isDirectory || !/\.img$/i.test(selectedItem.name)) {
            showToast('请选择 .img 固件文件，而非文件夹', 'warning');
            return;
        }
        fullPath = String(state.fileBrowser.currentPath || '').replace(/\/+$/, '') + '/' + selectedItem.name;
        const onSelect = serverFileSelection;
        if (onSelect) {
            closeFileBrowserModal();
            onSelect(fullPath);
            return;
        }
        if (targetInput) {
            targetInput.value = fullPath;
            // Preserve input notifications for any other path consumers.
            targetInput.dispatchEvent(new Event('input', { bubbles: true }));
            const localFirmwareInput = document.getElementById('firmware-file-input');
            if (localFirmwareInput) {
                localFirmwareInput.value = '';
            }
            addLogEntry(`已选择固件文件: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'firmware-share') {
        if (isDirectory) {
            showToast('请选择一个固件文件，而非文件夹', 'warning');
            return;
        }
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            const defaults = firmwareShareDefaults();
            const user = state.fileBrowser.remoteUser || defaults.user;
            const host = state.fileBrowser.remoteHost || defaults.host;
            if (!user || !host) {
                showToast('共享固件主机配置不完整', 'error');
                return;
            }
            targetInput.value = `${user}@${host}:${fullPath}`;
            addLogEntry(`已选择共享固件: ${targetInput.value}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'local-suite') {
        // 添加本地测试套件：必须是已解压的目录
        if (!isDirectory) {
            showToast('请选择一个目录（已解压的测试套件），而非文件', 'warning');
            return;
        }
        const suiteBase = String(state.fileBrowser.currentPath || '').replace(/\/+$/, '');
        fullPath = `${suiteBase}/${selectedItem.name}/`;
        if (targetInput) {
            targetInput.value = fullPath;
            addLogEntry(`已选择测试套件目录: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    } else if (state.fileBrowser.mode === 'utility-tool') {
        if (isDirectory) {
            showToast('请选择一个文件，而非文件夹', 'warning');
            return;
        }
        // 稳定 tool_id 优先：浏览器不保存 tools/ 真实路径；旧数据只有
        // 文件名时由服务端 legacy 名称映射兜底。
        fullPath = selectedItem.tool_id || selectedItem.name;
        if (targetInput) {
            targetInput.value = fullPath;
        }
        closeFileBrowserModal();
    } else {
        fullPath = fileBrowserPath(selectedItem.name);
        if (targetInput) {
            targetInput.value = fullPath;
            addLogEntry(`已选择文件: ${fullPath}`, 'info');
        }
        closeFileBrowserModal();
    }
}

function navigateToParent() {
    if (state.fileBrowser.mode === 'suite-retry') return;
    const currentPath = String(state.fileBrowser.currentPath || '').replace(/\/+$/, '');

    if (state.fileBrowser.mode === 'utility-tool') {
        if (!currentPath || !currentPath.includes('/')) {
            showToast('已到达清单顶层', 'info');
            return;
        }
        const parentPath = currentPath.substring(0, currentPath.lastIndexOf('/'));
        loadFileDirectory(parentPath);
        return;
    }

    if (currentPath === '/' || !currentPath.includes('/')) {
        showToast('已到达根目录', 'info');
        return;
    }

    const parentPath = currentPath.substring(0, currentPath.lastIndexOf('/')) || '/';
    loadFileDirectory(parentPath);
}

function navigateToRoot() {
    loadFileDirectory(fileBrowserRoot);
}
function refreshCurrentDirectory() {
    loadFileDirectory(fileBrowserRequestedPath);
}
