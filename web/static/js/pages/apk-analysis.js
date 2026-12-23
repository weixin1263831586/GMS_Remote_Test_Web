// ==================== APK Analysis ====================

window.apkCurrentTaskId = null;
let apkPolling = null;
let apkStatusRequest = null;
const apkReads = window.gmsCreateRequestScope();
window.apkPollGeneration = 0;
window.apkNotifiedTaskId = null;
window.apkPendingOpenTarget = null;
window.apkOpenFiles = new Map();
window.apkActiveFilePath = null;
window.apkTaskHistory = [];
window.apkTaskHistoryPromise = null;
const APK_ANALYSIS_TAB_STORAGE_KEY = 'gms_apk_analysis_tab';
const APK_ANALYSIS_TABS = new Set(['manifest', 'permissions', 'source']);

function storedApkAnalysisTab() {
    const saved = window.GmsPageRefresh.tabs.read(APK_ANALYSIS_TAB_STORAGE_KEY, 'manifest');
    return APK_ANALYSIS_TABS.has(saved) ? saved : 'manifest';
}

function stopApkPolling() {
    apkPolling?.stop();
    apkPolling = null;
    apkStatusRequest?.abort();
    apkStatusRequest = null;
    // Responses started for the old task are no longer allowed to change the
    // current task's UI, timers, notifications, or selected source files.
    window.apkPollGeneration += 1;
}

function startApkPolling() {
    if (apkPolling && !apkPolling.signal.aborted) return;
    // Completion notifications remain available while the user visits other Shell pages.
    apkPolling = window.gmsStartPolling(pollApkStatus, {interval: STATUS_POLL_INTERVAL});
}

function setApkUploadEmpty(empty) {
    const uploadZone = $('apk-upload-zone');
    if (uploadZone) {
        uploadZone.classList.toggle('upload-empty', empty);
    }
}

function initApkAnalysisPage() {
    const uploadZone = $('apk-upload-zone');
    const fileInput = $('apk-file-input');

    if (!uploadZone || !fileInput) return;

    setApkUploadEmpty(!window.apkCurrentTaskId);
    switchApkTab(storedApkAnalysisTab(), {persist: false});
    const history = loadApkTaskHistory(false);

    if (uploadZone.dataset.initialized === 'true') return history;
    uploadZone.dataset.initialized = 'true';
    const taskHistory = $('apk-task-history');
    const retryHistory = () => {
        if (taskHistory.dataset.historyFailed === 'true') void loadApkTaskHistory(true);
    };
    taskHistory?.addEventListener('focus', retryHistory);
    taskHistory?.addEventListener('pointerdown', retryHistory);
    taskHistory?.addEventListener('keydown', event => {
        if (['Enter', ' ', 'ArrowDown', 'ArrowUp', 'F4'].includes(event.key)) retryHistory();
    });
    const tabBar = document.querySelector('#page-apk-analysis .workspace-tabs--content');
    window.GmsWorkspaceTabs.bind(tabBar, tab => switchApkTab(tab.dataset.apkTab));
    const fileTabs = $('apk-file-tabs');
    window.GmsWorkspaceTabs.bind(fileTabs, tab => {
        const path = tab.dataset.apkFilePath;
        activateApkFileTab(path);
        return Array.from(fileTabs.children).find(item => item.dataset.apkFilePath === path);
    });
    // 绑定拖拽事件
    uploadZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        uploadZone.classList.add('drag-over');
    });
    uploadZone.addEventListener('dragleave', () => {
        uploadZone.classList.remove('drag-over');
    });
    uploadZone.addEventListener('drop', (e) => {
        e.preventDefault();
        uploadZone.classList.remove('drag-over');
        if (e.dataTransfer.files.length > 0) {
            handleApkFile(e.dataTransfer.files[0]);
        }
    });

    // 绑定文件选择事件
    fileInput.addEventListener('change', (e) => {
        const file = e.target.files?.[0];
        e.target.value = '';
        if (file) handleApkFile(file);
    });
    return history;
}

const APK_TASK_STATUS_LABELS = {
    uploaded: '待分析',
    analyzing: '分析中',
    completed: '已完成',
    error: '失败'
};

async function loadApkTaskHistory(force = false) {
    const select = $('apk-task-history');
    if (!select) return [];
    if (window.apkTaskHistoryPromise) return window.apkTaskHistoryPromise;

    const previous = window.apkCurrentTaskId || select.value;
    select.setAttribute('aria-busy', 'true');
    window.apkTaskHistoryPromise = (async () => {
        try {
            const result = await apiCall('/api/apk/tasks');
            if (!result.success) throw new Error(result.error || '任务列表读取失败');
            const tasks = Array.isArray(result.data?.tasks) ? result.data.tasks : [];
            window.apkTaskHistory = tasks;
            delete select.dataset.historyFailed;
            select.removeAttribute('title');
            select.replaceChildren();
            select.add(new Option(tasks.length ? '选择最近任务…' : '暂无历史任务', ''));
            tasks.forEach(task => {
                const state = APK_TASK_STATUS_LABELS[task.status] || task.status || '未知';
                const suffix = task.partial ? '（部分）' : '';
                select.add(new Option(`${task.filename || task.task_id} · ${state}${suffix}`, task.task_id));
            });
            if (previous && tasks.some(task => task.task_id === previous)) {
                select.value = previous;
            }

            // A running decompilation is authoritative and should survive a
            // browser refresh. Completed/error tasks stay opt-in via selector.
            const active = tasks.find(task => task.status === 'analyzing');
            if (!window.apkCurrentTaskId && active) {
                await restoreApkTask(active.task_id, {fromHistoryLoad: true});
            }
            return tasks;
        } catch (error) {
            select.dataset.historyFailed = 'true';
            select.title = '任务列表读取失败，重新打开下拉框可重试';
            // Preserve the last successful task list and selected task on a
            // transient failure; an empty history offers an explicit retry hint.
            if (!window.apkTaskHistory.length) {
                select.replaceChildren(new Option('读取失败，点击重试', ''));
            }
            if (force) showToast(`APK任务刷新失败: ${error.message}`, 'error');
            return [];
        } finally {
            select.setAttribute('aria-busy', 'false');
            window.apkTaskHistoryPromise = null;
        }
    })();
    return window.apkTaskHistoryPromise;
}

function resetApkTaskPanels(tabName = 'manifest') {
    apkReads.cancelAll();
    clearApkSearch();
    const sourceTree = $('apk-source-tree');
    if (sourceTree) {
        sourceTree.dataset.loaded = '';
        sourceTree.innerHTML = '';
    }
    const permList = $('apk-permissions-list');
    if (permList) {
        permList.dataset.loaded = '';
        permList.innerHTML = '';
    }
    const manifestInfo = $('apk-manifest-info');
    if (manifestInfo) manifestInfo.innerHTML = '';
    const rawXml = $('apk-raw-xml');
    if (rawXml) rawXml.textContent = '';
    closeApkFileViewer();
    switchApkTab(tabName);
}

async function restoreApkTask(taskId, options = {}) {
    if (!taskId || taskId === window.apkCurrentTaskId) return;
    const task = window.apkTaskHistory.find(item => item.task_id === taskId) || {};
    stopApkPolling();
    window.apkCurrentTaskId = taskId;
    delete $('apk-btn-analyze').dataset.statusOnly;
    delete $('apk-analysis-state').dataset.tone;
    const generation = window.apkPollGeneration;
    window.apkNotifiedTaskId = task.status === 'completed' ? taskId : null;
    setApkUploadEmpty(false);
    resetApkTaskPanels(options.fromHistoryLoad ? storedApkAnalysisTab() : 'manifest');

    if ($('apk-analysis-status')) $('apk-analysis-status').style.display = 'block';
    if ($('apk-analysis-result')) $('apk-analysis-result').style.display = 'none';
    if ($('apk-file-name')) $('apk-file-name').textContent = task.filename || taskId;
    if ($('apk-analysis-state')) $('apk-analysis-state').textContent = '正在恢复任务状态…';
    if ($('apk-analysis-progress-container')) $('apk-analysis-progress-container').style.display = 'block';
    window.GmsUi.setAnalysisProgress($('apk-analysis-status'), task.progress ?? null);
    const select = $('apk-task-history');
    if (select) select.value = taskId;

    const status = await pollApkStatus();
    if (window.apkCurrentTaskId !== taskId || window.apkPollGeneration !== generation) return;
    if (status?.status === 'analyzing') startApkPolling();
    if (!options.fromHistoryLoad) {
        showToast(`已恢复 APK 任务: ${status?.filename || task.filename || taskId}`, 'info');
    }
}

// APK/JAR 文件扩展名常量
const SUPPORTED_APK_EXTENSIONS = ['.apk', '.jar'];

function isSupportedApkFile(filename) {
    const nameLower = filename.toLowerCase();
    return SUPPORTED_APK_EXTENSIONS.some(ext => nameLower.endsWith(ext));
}

async function handleApkFile(file) {
    if (!isSupportedApkFile(file.name)) {
        showToast('仅支持 .apk 和 .jar 文件', 'error');
        return;
    }

    const fileSizeMB = (file.size / (1024 * 1024)).toFixed(1);
    showToast(`正在上传 ${file.name} (${fileSizeMB}MB)...`, 'info');

    const uploadProgress = $('apk-upload-progress');
    const uploadProgressFill = $('apk-progress-fill');
    if (uploadProgress) {
        uploadProgress.style.opacity = '1';
        uploadProgress.setAttribute('aria-hidden', 'false');
    }
    if (uploadProgressFill) uploadProgressFill.style.width = '0%';

    try {
        const transferSession = await window.uploadViaUnifiedTransfer(file, {
            onProgress: (percent) => {
                if (uploadProgressFill) {
                    uploadProgressFill.style.width = `${Math.min(100, Math.max(1, percent))}%`;
                }
            }
        });
        const formData = new FormData();
        formData.append('transfer_id', transferSession.transfer_id);
        formData.append('file_name', file.name);
        const data = await apiCall('/api/apk/upload', 'POST', formData, { silentToast: true });
        if (uploadProgressFill) uploadProgressFill.style.width = '100%';

        if (data.success && data.data) {
            stopApkPolling();
            window.apkCurrentTaskId = data.data.task_id;
            delete $('apk-btn-analyze').dataset.statusOnly;
            delete $('apk-analysis-state').dataset.tone;
            window.apkNotifiedTaskId = null;
            showToast(`上传成功: ${file.name}`, 'success');
            setApkUploadEmpty(false);

            $('apk-analysis-status').style.display = 'block';
            $('apk-file-name').textContent = `${file.name} (${fileSizeMB}MB)`;
            $('apk-analysis-state').textContent = '已上传，正在启动反编译';
            $('apk-btn-download').style.display = 'none';
            $('apk-analysis-result').style.display = 'none';
            $('apk-analysis-progress-container').style.display = 'none';

            resetApkTaskPanels();
            void loadApkTaskHistory(true);
            await startApkAnalysis();
        } else {
            showToast(`上传失败: ${data.error}`, 'error');
        }
    } catch (e) {
        showToast(`上传失败: ${e.message}`, 'error');
    } finally {
        window.GmsResources.timeout(() => {
            if (uploadProgress) {
                uploadProgress.style.opacity = '0';
                uploadProgress.setAttribute('aria-hidden', 'true');
            }
            if (uploadProgressFill) uploadProgressFill.style.width = '0%';
        }, 500);
    }
}

// A transport failure is not a terminal task result. Reconcile the same task
// through the shared service-aware poller; never replay a mutation automatically.
function apkStatusUnavailable(error) {
    return error?.network === true || error?.name === 'TimeoutError'
        || error?.retryable === true || [408, 429, 502, 503, 504].includes(error?.status);
}

function showApkStatusUnavailable(error, retry) {
    const text = $('apk-analysis-state');
    text.dataset.tone = retry ? 'warning' : 'error';
    text.textContent = retry ? '连接暂时异常，正在等待恢复任务状态…'
        : '状态查询失败: ' + (error?.message || '未知错误');
    const btn = $('apk-btn-analyze');
    if (btn) {
        btn.style.display = 'inline-flex';
        btn.dataset.statusOnly = 'true';
        btn.disabled = retry;
        btn.textContent = retry ? '等待恢复' : '查询状态';
    }
    if (retry) startApkPolling();
    else stopApkPolling();
}

async function startApkAnalysis() {
    if (!window.apkCurrentTaskId) {
        showToast('请先上传 APK 文件', 'error');
        return;
    }

    if ('Notification' in window && Notification.permission === 'default' && !state.browserNotificationsEnabled) {
        void requestBrowserNotificationPermission();
    }

    const btn = $('apk-btn-analyze');
    if (btn?.dataset.statusOnly === 'true') {
        await pollApkStatus();
        return;
    }
    const taskId = window.apkCurrentTaskId;
    const generation = window.apkPollGeneration;
    const current = () => taskId === window.apkCurrentTaskId && generation === window.apkPollGeneration;
    delete $('apk-analysis-state').dataset.tone;
    if (btn) {
        btn.style.display = 'inline-flex';
        btn.disabled = true;
        btn.textContent = '分析中';
    }
    $('apk-analysis-state').textContent = '正在反编译 APK...';
    $('apk-analysis-progress-container').style.display = 'block';
    window.GmsUi.setAnalysisProgress($('apk-analysis-status'), null);

    try {
        const data = await apiCall(`/api/apk/analyze/${taskId}`, 'POST', null, {silentToast: true});
        if (!current()) return;

        if (data.success) {
            stopApkPolling();
            startApkPolling();
            void loadApkTaskHistory(true);
            await pollApkStatus();
        } else {
            window.GmsUi.setAnalysisProgress($('apk-analysis-status'), 0);
            $('apk-analysis-state').dataset.tone = 'error';
            $('apk-analysis-state').textContent = `分析失败: ${data.error || '未知错误'}`;
            showToast(`分析失败: ${data.error}`, 'error');
            if (btn) {
                btn.disabled = false;
                btn.textContent = '开始分析';
            }
        }
    } catch (e) {
        if (!current() || isApiRequestCancelled(e)) return;
        // The POST may already have reached the server. Even a non-retryable
        // HTTP error must not authorize another start without checking status.
        showApkStatusUnavailable(e, apkStatusUnavailable(e));
        return;
    }
}

async function pollApkStatus(pollSignal) {
    if (!window.apkCurrentTaskId) return;
    if (apkStatusRequest) return;
    const taskId = window.apkCurrentTaskId;
    const generation = window.apkPollGeneration;
    const request = new AbortController();
    apkStatusRequest = request;
    const signal = pollSignal ? AbortSignal.any([request.signal, pollSignal]) : request.signal;
    const currentTask = () => window.apkCurrentTaskId === taskId && window.apkPollGeneration === generation;

    try {
        const data = await apiCall(`/api/apk/status/${taskId}`, 'GET', null, {
            signal, background: true, silentToast: true
        });

        if (!currentTask() || signal.aborted) return;

        if (!data.success) {
            showApkStatusUnavailable(new Error(data.error || data.message || '未知错误'), data.retryable === true);
            return;
        }

        const status = data.data;
        if (!status || !['uploaded', 'analyzing', 'completed', 'error'].includes(status.status)) {
            showApkStatusUnavailable(new Error('响应任务状态无效'), false);
            return;
        }
        delete $('apk-analysis-state').dataset.tone;
        if (status.status === 'error') $('apk-analysis-state').dataset.tone = 'error';
        const statusButton = $('apk-btn-analyze');
        if (statusButton) delete statusButton.dataset.statusOnly;
        window.GmsUi.setAnalysisProgress($('apk-analysis-status'), status.status === 'completed' ? 100 : status.progress ?? null);
        $('apk-analysis-state').textContent =
            status.status === 'analyzing' ? `正在反编译... (${status.progress}%)` :
            status.status === 'completed'
                ? (status.partial ? '反编译完成（部分成功）' : '反编译完成') :
            status.status === 'error' ? `错误: ${status.error}` : status.status;
        const analyzeBtn = $('apk-btn-analyze');
        if (analyzeBtn) {
            analyzeBtn.style.display = ['uploaded', 'error', 'analyzing'].includes(status.status) ? 'inline-flex' : 'none';
            analyzeBtn.disabled = status.status === 'analyzing';
            analyzeBtn.textContent = status.status === 'analyzing'
                ? '分析中'
                : status.status === 'error' ? '重新分析' : '开始分析';
        }

        if (status.status === 'analyzing') startApkPolling();
        else if (status.status === 'uploaded' && apkPolling) stopApkPolling();

        if (status.status === 'completed') {
            stopApkPolling();

            $('apk-btn-download').style.display = 'inline-flex';
            $('apk-analysis-state').textContent = status.partial
                ? `部分反编译成功 - 源码可浏览${status.jadx_error_count ? `，${status.jadx_error_count} 个方法生成失败` : ''}`
                : '反编译完成 - 可查看结果';
            if (status.partial) {
                showToast(
                    `jadx 以退出码 ${status.jadx_exit_code ?? '非零'} 结束：部分方法反编译失败，结果可能不完整`,
                    'warning'
                );
            }
            $('apk-analysis-result').style.display = 'flex';
            void loadApkTaskHistory(true);

            loadApkManifest();
            if (window.apkPendingOpenTarget?.filePath) {
                const target = window.apkPendingOpenTarget;
                window.apkPendingOpenTarget = null;
                window.GmsResources.timeout(() => {
                    if (window.apkCurrentTaskId !== taskId) return;
                    openApkPendingSourceTarget(target)
                        .then(file => {
                            if (window.apkCurrentTaskId !== taskId || !target.diagnosisContext) return;
                            return enhanceReportDiagnosisWithSource(file?.path || target.filePath, file?.content || '', target.diagnosisContext);
                        })
                        .catch(() => {});
                }, 200);
            }
            if (window.apkNotifiedTaskId !== taskId) {
                window.apkNotifiedTaskId = taskId;
                notifyOperationResult(
                    'APK反编译已完成',
                    status.filename || '反编译完成，可查看结果',
                    'success',
                    'apk',
                    { task_id: taskId }
                );
            }
        } else if (status.status === 'error') {
            stopApkPolling();
            window.apkPendingOpenTarget = null;

            showToast(`分析失败: ${status.error}`, 'error');
            void loadApkTaskHistory(true);
            if (window.apkNotifiedTaskId !== taskId) {
                window.apkNotifiedTaskId = taskId;
                notifyOperationResult(
                    'APK分析失败',
                    status.error || '反编译失败',
                    'error',
                    'apk',
                    {
                        task_id: taskId
                    }
                );
            }
        }
        return status;
    } catch (e) {
        if (!currentTask() || isApiRequestCancelled(e, signal)) return;
        showApkStatusUnavailable(e, apkStatusUnavailable(e));
    } finally {
        if (apkStatusRequest === request) apkStatusRequest = null;
    }
}

async function loadApkManifest() {
    if (!window.apkCurrentTaskId) return false;
    const taskId = window.apkCurrentTaskId;
    const key = 'manifest';
    const signal = apkReads.begin(key, window.GmsPageLifecycle?.signalFor('apk-analysis'));
    const stale = () => signal?.aborted || taskId !== window.apkCurrentTaskId;

    try {
        const data = await apiCall(`/api/apk/manifest/${window.apkCurrentTaskId}`, 'GET', null, {signal, silentToast: true});
        if (stale()) return false;

        if (!data.success) {
            $('apk-manifest-info').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(data.error)}</div>`;
            return false;
        }

        const manifest = data.data.manifest;
        const rawXml = data.data.raw_xml;

        const version = [
            manifest.versionName ? `版本名 ${manifest.versionName}` : '',
            manifest.versionCode ? `版本号 ${manifest.versionCode}` : ''
        ].filter(Boolean).join(' / ') || '-';
        const sdk = [
            manifest.minSdkVersion ? `min ${manifest.minSdkVersion}` : '',
            manifest.targetSdkVersion ? `target ${manifest.targetSdkVersion}` : ''
        ].filter(Boolean).join(' / ') || '-';
        const fields = [
            { label: '包名', value: manifest.package || '-', icon: '📦' },
            { label: '版本', value: version, icon: '🏷️' },
            { label: 'SDK', value: sdk, icon: '📱' },
        ];

        if (manifest.launchActivity) {
            fields.push({ label: '启动 Activity', value: manifest.launchActivity, icon: '🚀' });
        }

        $('apk-manifest-info').innerHTML = '<div class="ui-panel-frame ui-workspace-toolbar">' +
            '<div class="ui-detail-strip ui-detail-strip--fill" role="region" aria-label="Manifest 信息" tabindex="0">' + fields.map(field =>
            '<div class="ui-detail-pair ui-detail-pair--compact"><span class="apk-manifest-label ui-meta">' + field.icon + ' ' + escapeHtml(field.label) +
            '</span><span class="apk-manifest-value ui-name">' + escapeHtml(field.value) + '</span></div>'
        ).join('') + '</div></div>';

        $('apk-raw-xml').textContent = rawXml;
        return true;
    } catch (e) {
        if (stale() || isApiRequestCancelled(e, signal)) return false;
        $('apk-manifest-info').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(e.message)}</div>`;
        return false;
    } finally {
        apkReads.finish(key, signal);
    }
}

async function loadApkPermissions() {
    if (!window.apkCurrentTaskId) return false;
    const taskId = window.apkCurrentTaskId;
    const key = 'permissions';
    const signal = apkReads.begin(key, window.GmsPageLifecycle?.viewSignalFor('apk-analysis', 'permissions'));
    const stale = () => signal?.aborted || taskId !== window.apkCurrentTaskId;

    try {
        const data = await apiCall(`/api/apk/permissions/${window.apkCurrentTaskId}`, 'GET', null, {signal, silentToast: true});
        if (stale()) return false;

        if (!data.success) {
            $('apk-permissions-list').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(data.error)}</div>`;
            return false;
        }

        const permissions = data.data.permissions;
        $('apk-perm-count').textContent = permissions.length;

        if (permissions.length === 0) {
            $('apk-permissions-list').innerHTML = '<div class="ui-empty-state">未发现权限声明</div>';
            return true;
        }

        $('apk-permissions-list').innerHTML = permissions.map((p, i) =>
            `<div class="apk-permission-item ui-detail-row">
                <div class="apk-perm-left ui-detail-row-main">
                    <span class="apk-perm-index ui-meta">${i + 1}.</span>
                    <span class="apk-perm-name ui-name">${escapeHtml(p.name)}</span>
                </div>
                <span class="apk-perm-short ui-meta">${escapeHtml(p.short_name)}</span>
            </div>`
        ).join('');
        return true;
    } catch (e) {
        if (stale() || isApiRequestCancelled(e, signal)) return false;
        $('apk-permissions-list').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(e.message)}</div>`;
        return false;
    } finally {
        apkReads.finish(key, signal);
    }
}

async function loadApkSourceTree(path = '') {
    if (!window.apkCurrentTaskId) return false;
    const taskId = window.apkCurrentTaskId;
    const key = 'tree:' + path;
    const signal = apkReads.begin(key, window.GmsPageLifecycle?.viewSignalFor('apk-analysis', 'source'));
    const stale = () => signal?.aborted || taskId !== window.apkCurrentTaskId;

    try {
        const data = await apiCall(`/api/apk/source/${window.apkCurrentTaskId}?path=${encodeURIComponent(path)}`, 'GET', null, {signal, silentToast: true});
        if (stale()) return false;

        if (!data.success) {
            $('apk-source-tree').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(data.error)}</div>`;
            return false;
        }

        const items = data.data.items;

        if (items.length === 0) {
            $('apk-source-tree').innerHTML = '<div class="ui-empty-state">目录为空</div>';
            return true;
        }

        if (!path) {
            $('apk-source-tree').innerHTML = '';
            renderApkSourceItems(items, $('apk-source-tree'), '');
        } else {
            const container = document.querySelector(`[data-apk-path="${CSS.escape(path)}"]`);
            if (container) {
                const childContainer = container.nextElementSibling;
                if (childContainer && childContainer.classList.contains('apk-tree-children')) {
                    childContainer.innerHTML = '';
                    renderApkSourceItems(items, childContainer, path);
                }
            }
        }
        return true;
    } catch (e) {
        if (stale() || isApiRequestCancelled(e, signal)) return false;
        $('apk-source-tree').innerHTML = `<div class="ui-empty-state is-error">加载失败: ${escapeHtml(e.message)}</div>`;
        return false;
    } finally {
        apkReads.finish(key, signal);
    }
}

function renderApkSourceItems(items, container, parentPath) {
    const fragment = document.createDocumentFragment();
    items.forEach(item => {
        const itemDiv = document.createElement('div');

        const itemHeader = document.createElement('button');
        itemHeader.type = 'button';
        itemHeader.className = `apk-tree-item ui-sidebar-entry ui-tree-entry ${item.type}`;
        if (item.type === 'dir') itemHeader.setAttribute('aria-expanded', 'false');
        itemHeader.title = item.name;
        itemHeader.classList.toggle('selected', item.type === 'file' && item.path === window.apkActiveFilePath);
        itemHeader.classList.toggle('is-selected', item.type === 'file' && item.path === window.apkActiveFilePath);
        itemHeader.setAttribute('data-apk-path', item.path);

        const marker = document.createElement('span');
        marker.className = 'ui-tree-marker';
        marker.setAttribute('aria-hidden', 'true');
        itemHeader.appendChild(marker);
        const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        icon.setAttribute('class', 'ui-icon');
        icon.setAttribute('aria-hidden', 'true');
        const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
        use.setAttribute('href', '/static/icons/ui.svg#' + (item.type === 'dir' ? 'folder' : 'book'));
        icon.appendChild(use);
        itemHeader.appendChild(icon);
        const nameSpan = document.createElement('span');
        nameSpan.className = 'ui-sidebar-label';
        nameSpan.textContent = item.name;
        itemHeader.appendChild(nameSpan);

        if (item.type === 'dir') {
            const childContainer = document.createElement('div');
            childContainer.className = 'apk-tree-children ui-tree-children';

            itemHeader.addEventListener('click', async () => {
                if (childContainer.classList.contains('expanded')) {
                    childContainer.classList.remove('expanded');
                    itemHeader.setAttribute('aria-expanded', 'false');
                    return;
                }

                if (childContainer.children.length === 0) {
                    await loadApkSourceTree(item.path);
                }

                childContainer.classList.add('expanded');
                itemHeader.setAttribute('aria-expanded', 'true');
            });

            itemDiv.appendChild(itemHeader);
            itemDiv.appendChild(childContainer);
        } else {
            itemHeader.addEventListener('click', () => viewApkFile(item.path));
            itemDiv.appendChild(itemHeader);
        }

        fragment.appendChild(itemDiv);
    });
    container.appendChild(fragment);
}

function getApkFileLabel(filePath) {
    const parts = String(filePath || '').split(/[\\/]/);
    return parts[parts.length - 1] || filePath || '-';
}

function renderApkFileTabs() {
    const tabsEl = $('apk-file-tabs');
    const viewer = $('apk-file-viewer');
    if (!tabsEl || !viewer) return;

    tabsEl.innerHTML = '';
    window.apkOpenFiles.forEach((file, path) => {
        const tab = document.createElement('button');
        tab.type = 'button';
        tab.className = `apk-file-tab workspace-tab${path === window.apkActiveFilePath ? ' active' : ''}`;
        tab.title = path;
        tab.dataset.apkFilePath = path;
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-controls', 'apk-file-content');
        tab.setAttribute('aria-selected', String(path === window.apkActiveFilePath));
        tab.tabIndex = path === window.apkActiveFilePath ? 0 : -1;

        window.GmsWorkspaceTabs.appendClosable(tab, {
            label: getApkFileLabel(path),
            title: '关闭文件',
            onClose: () => {
                closeApkFileTab(path);
                return tabsEl.querySelector('[aria-selected="true"]') || $('apk-source-tree').querySelector('button');
            },
        });

        tab.addEventListener('click', () => {
            activateApkFileTab(path);
            Array.from(tabsEl.children).find(item => item.dataset.apkFilePath === path)?.focus({preventScroll: true});
        });
        tabsEl.appendChild(tab);
    });

    viewer.style.display = window.apkOpenFiles.size ? 'flex' : 'none';
    const placeholder = $('apk-source-placeholder');
    if (placeholder) placeholder.hidden = window.apkOpenFiles.size > 0;
    document.querySelectorAll('#apk-source-tree .apk-tree-item.file').forEach(item => {
        item.classList.toggle('selected', item.dataset.apkPath === window.apkActiveFilePath);
        item.classList.toggle('is-selected', item.dataset.apkPath === window.apkActiveFilePath);
    });
}

function activateApkFileTab(filePath, targetLine = null) {
    const file = window.apkOpenFiles.get(filePath);
    if (!file) return;

    const contentEl = $('apk-file-content');
    const pathEl = $('apk-file-path');
    window.apkActiveFilePath = filePath;
    window.GmsFileNavigation.renderPath(pathEl, filePath);
    contentEl.dataset.currentPath = filePath;

    if (file.error) {
        contentEl.textContent = file.error;
    } else if (file.contentHtml) {
        contentEl.innerHTML = file.contentHtml;
        bindApkCodeNavigation(contentEl);
    } else {
        contentEl.textContent = '加载中...';
    }

    renderApkFileTabs();
    if (targetLine) {
        requestAnimationFrame(() => scrollApkCodeToLine(targetLine));
    }
}

function closeApkFileTab(filePath) {
    if (!window.apkOpenFiles.has(filePath)) return;

    apkReads.cancel('file:' + filePath);
    const paths = Array.from(window.apkOpenFiles.keys());
    const closedIndex = paths.indexOf(filePath);
    window.apkOpenFiles.delete(filePath);

    if (window.apkActiveFilePath === filePath) {
        const remaining = Array.from(window.apkOpenFiles.keys());
        window.apkActiveFilePath = remaining[Math.max(0, Math.min(closedIndex, remaining.length - 1))] || null;
        if (window.apkActiveFilePath) {
            activateApkFileTab(window.apkActiveFilePath);
        } else {
            const contentEl = $('apk-file-content');
            const pathEl = $('apk-file-path');
            if (contentEl) contentEl.textContent = '';
            if (pathEl) window.GmsFileNavigation.clear(pathEl);
        }
    }

    renderApkFileTabs();
}

async function viewApkFile(filePath) {
    return viewApkFileAt(filePath, null);
}

// Java 语法高亮常量。
const JAVA_KEYWORDS = new Set([
    'abstract', 'assert', 'boolean', 'break', 'byte', 'case', 'catch', 'char', 'class',
    'const', 'continue', 'default', 'do', 'double', 'else', 'enum', 'extends', 'final',
    'finally', 'float', 'for', 'goto', 'if', 'implements', 'import', 'instanceof', 'int',
    'interface', 'long', 'native', 'new', 'package', 'private', 'protected', 'public',
    'return', 'short', 'static', 'strictfp', 'super', 'switch', 'synchronized', 'this',
    'throw', 'throws', 'transient', 'try', 'void', 'volatile', 'while', 'true', 'false',
    'null'
]);
const JAVA_IDENTIFIER_RE = /[A-Za-z_$][A-Za-z0-9_$]*/g;

function renderApkCodeContent(content, filePath) {
    const source = String(content || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    const lightMode = source.length > 300000;
    const lines = source.split('\n');

    return lines.map((line, index) => {
        const lineNo = index + 1;
        let html;
        if (lightMode) {
            html = escapeHtml(line);
        } else {
            html = '';
            let lastIndex = 0;
            JAVA_IDENTIFIER_RE.lastIndex = 0;
            let match;
            while ((match = JAVA_IDENTIFIER_RE.exec(line)) !== null) {
                html += escapeHtml(line.slice(lastIndex, match.index));
                const token = match[0];
                if (JAVA_KEYWORDS.has(token)) {
                    html += `<span class="apk-code-keyword">${escapeHtml(token)}</span>`;
                } else {
                    html += `<span class="apk-code-symbol" data-symbol="${escapeHtml(token)}">${escapeHtml(token)}</span>`;
                }
                lastIndex = match.index + token.length;
            }
            html += escapeHtml(line.slice(lastIndex));
        }

        return `<div class="apk-code-line ui-source-line" id="apk-code-line-${lineNo}" data-line="${lineNo}">
            <span class="apk-code-line-no ui-source-line-number">${lineNo}</span><span class="apk-code-text ui-source-line-text">${html || ' '}</span>
        </div>`;
    }).join('');
}

async function jumpToApkDefinition(symbol, currentPath, currentLine) {
    if (!window.apkCurrentTaskId) return;

    if (!symbol) return;
    const taskId = window.apkCurrentTaskId;
    const key = 'definition';
    const signal = apkReads.begin(key, window.GmsPageLifecycle?.viewSignalFor('apk-analysis', 'source'));
    try {
        const params = new URLSearchParams({
            symbol,
            path: currentPath || '',
            line: String(currentLine || 0)
        });
        const data = await apiCall(`/api/apk/definition/${taskId}?${params.toString()}`, 'GET', null, {signal, silentToast: true});
        if (signal.aborted || taskId !== window.apkCurrentTaskId) return;

        if (!data.success || !data.data?.definition) {
            showToast(data.error || `未找到定义: ${symbol}`, 'warning');
            return;
        }

        const definition = data.data.definition;
        await viewApkFileAt(definition.path, definition.line);
    } catch (e) {
        if (!isApiRequestCancelled(e, signal) && taskId === window.apkCurrentTaskId) showToast(`跳转失败: ${e.message}`, 'error');
    } finally {
        apkReads.finish(key, signal);
    }
}

async function viewApkFileAt(filePath, targetLine = null) {
    if (!window.apkCurrentTaskId) return;

    const existingFile = window.apkOpenFiles.get(filePath);
    if (existingFile && (existingFile.contentHtml || existingFile.error)) {
        activateApkFileTab(filePath, targetLine);
        return existingFile;
    }

    const taskId = window.apkCurrentTaskId;
    const key = 'file:' + filePath;
    const signal = apkReads.begin(key, window.GmsPageLifecycle?.viewSignalFor('apk-analysis', 'source'));
    const pending = { loading: true };
    window.apkOpenFiles.set(filePath, pending);
    const stale = () => signal?.aborted || taskId !== window.apkCurrentTaskId || window.apkOpenFiles.get(filePath) !== pending;
    activateApkFileTab(filePath);

    try {
        const data = await apiCall(`/api/apk/source/${taskId}?path=${encodeURIComponent(filePath)}&view=true`, 'GET', null, {signal, silentToast: true});
        if (stale()) { if (window.apkOpenFiles.get(filePath) === pending) window.apkOpenFiles.delete(filePath); return; }

        if (data.success) {
            window.apkOpenFiles.set(filePath, {
                loading: false,
                content: data.data.content,
                contentHtml: renderApkCodeContent(data.data.content, filePath)
            });
        } else {
            window.apkOpenFiles.set(filePath, {
                loading: false,
                error: `加载失败: ${data.error}`
            });
        }
    } catch (e) {
        if (stale() || isApiRequestCancelled(e, signal)) { if (window.apkOpenFiles.get(filePath) === pending) window.apkOpenFiles.delete(filePath); return; }
        window.apkOpenFiles.set(filePath, {
            loading: false,
            error: `加载失败: ${e.message}`
        });
    } finally {
        apkReads.finish(key, signal);
    }

    if (window.apkActiveFilePath === filePath) activateApkFileTab(filePath, targetLine);
    else renderApkFileTabs();
    return window.apkOpenFiles.get(filePath);
}

async function openApkPendingSourceTarget(target) {
    const paths = Array.from(new Set([
        target?.filePath,
        ...(Array.isArray(target?.fallbackPaths) ? target.fallbackPaths : [])
    ].filter(Boolean)));
    if (paths.length) {
        switchApkTab('source');
    }
    let lastFile = null;
    for (const filePath of paths) {
        const file = await viewApkFileAt(filePath, target?.line || null);
        lastFile = file ? { ...file, path: filePath } : null;
        if (file && !file.error) return lastFile;
        if (paths.length > 1 && window.apkOpenFiles?.has(filePath)) {
            window.apkOpenFiles.delete(filePath);
        }
    }
    if (lastFile?.path) {
        window.apkOpenFiles.set(lastFile.path, lastFile);
        activateApkFileTab(lastFile.path, target?.line || null);
    }
    if (paths.length) {
        showToast(`未能自动打开源码: ${paths[0]}`, 'warning');
    }
    return lastFile;
}

function bindApkCodeNavigation(contentEl) {
    if (!contentEl || contentEl.dataset.navigationBound === 'true') return;
    contentEl.dataset.navigationBound = 'true';
    contentEl.addEventListener('click', async (event) => {
        const symbolEl = event.target.closest('.apk-code-symbol');
        if (!symbolEl || !event.ctrlKey) return;

        event.preventDefault();
        const lineEl = symbolEl.closest('.apk-code-line');
        const symbol = symbolEl.dataset.symbol;
        const currentPath = contentEl.dataset.currentPath || '';
        const currentLine = Number(lineEl?.dataset.line || 0);
        await jumpToApkDefinition(symbol, currentPath, currentLine);
    });
}

function scrollApkCodeToLine(line) {
    const contentEl = $('apk-file-content');
    const target = contentEl?.querySelector(`#apk-code-line-${line}`);
    if (!target) return;

    target.scrollIntoView({ block: 'center' });
    target.classList.add('apk-code-line-target');
    window.GmsResources.timeout(() => { if (target.isConnected) target.classList.remove('apk-code-line-target'); }, 1800);
}

function closeApkFileViewer() {
    for (const path of window.apkOpenFiles?.keys() || []) apkReads.cancel('file:' + path);
    if (!window.apkOpenFiles || typeof window.apkOpenFiles.clear !== 'function') {
        window.apkOpenFiles = new Map();
    } else {
        window.apkOpenFiles.clear();
    }
    window.apkActiveFilePath = null;
    const contentEl = $('apk-file-content');
    const pathEl = $('apk-file-path');
    if (contentEl) contentEl.textContent = '';
    if (pathEl) window.GmsFileNavigation.clear(pathEl);
    renderApkFileTabs();
}

function switchApkTab(tabName, {persist = true} = {}) {
    const target = APK_ANALYSIS_TABS.has(tabName) ? tabName : 'manifest';
    window.GmsPageLifecycle?.activateView('apk-analysis', target);
    if (persist) {
        window.GmsPageRefresh.tabs.write(APK_ANALYSIS_TAB_STORAGE_KEY, target);
    }
    document.querySelectorAll('[data-apk-tab]').forEach(btn => {
        const active = btn.dataset.apkTab === target;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
        btn.tabIndex = active ? 0 : -1;
    });

    $('apk-tab-manifest').style.display = target === 'manifest' ? 'flex' : 'none';
    $('apk-tab-permissions').style.display = target === 'permissions' ? 'flex' : 'none';
    $('apk-tab-source').style.display = target === 'source' ? 'grid' : 'none';

    if (target === 'permissions' && !$('apk-permissions-list').dataset.loaded) {
        const panel = $('apk-permissions-list');
        const taskId = window.apkCurrentTaskId;
        loadApkPermissions().then(ok => {
            if (ok && taskId === window.apkCurrentTaskId) panel.dataset.loaded = 'true';
        });
    }
    if (target === 'source' && !$('apk-source-tree').dataset.loaded) {
        const panel = $('apk-source-tree');
        const taskId = window.apkCurrentTaskId;
        loadApkSourceTree('').then(ok => {
            if (ok && taskId === window.apkCurrentTaskId) panel.dataset.loaded = 'true';
        });
    }
}

function downloadApkSource() {
    if (!window.apkCurrentTaskId) return;
    const link = document.createElement('a');
    link.href = `/api/apk/download/${window.apkCurrentTaskId}`;
    link.download = '';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function resetApkAnalysis() {
    stopApkPolling();
    window.apkCurrentTaskId = null;
    window.apkNotifiedTaskId = null;
    window.apkPendingOpenTarget = null;
    window.apkLastSearchMatches = [];

    setApkUploadEmpty(true);
    $('apk-analysis-status').style.display = 'none';
    $('apk-analysis-result').style.display = 'none';
    $('apk-file-input').value = '';
    $('apk-upload-progress').style.opacity = '0';
    $('apk-upload-progress').setAttribute('aria-hidden', 'true');
    $('apk-progress-fill').style.width = '0%';
    $('apk-analysis-progress-container').style.display = 'none';
    window.GmsUi.setAnalysisProgress($('apk-analysis-status'), 0);
    const analyzeBtn = $('apk-btn-analyze');
    if (analyzeBtn) { analyzeBtn.style.display = 'none'; delete analyzeBtn.dataset.statusOnly; }
    delete $('apk-analysis-state').dataset.tone;
    const history = $('apk-task-history');
    if (history) history.value = '';
    resetApkTaskPanels();
}

// ==================== APK 文件搜索功能 ====================

async function filterApkFiles() {
    const query = $('apk-file-search')?.value?.toLowerCase() || '';
    const resultsEl = $('apk-search-results');

    apkReads.cancel('search');
    if (!query || query.length < 2) {
        window.apkLastSearchMatches = [];
        if (resultsEl) resultsEl.style.display = 'none';
        return;
    }

    const taskId = window.apkCurrentTaskId;
    const signal = apkReads.begin('search', window.GmsPageLifecycle?.viewSignalFor('apk-analysis', 'source'));
    const stale = () => signal.aborted || taskId !== window.apkCurrentTaskId
        || query !== ($('apk-file-search')?.value?.toLowerCase() || '');
    let matches = [];
    try {
        if (taskId) {
            const data = await apiCall(`/api/apk/search/${taskId}?q=${encodeURIComponent(query)}&limit=20`, 'GET', null, {signal, silentToast: true});
            matches = data.success ? (data.data.items || []) : [];
        }
    } catch (e) {
        if (!isApiRequestCancelled(e, signal)) debugLog('[APK Search] backend search failed:', e.message);
    } finally {
        apkReads.finish('search', signal);
    }
    if (stale()) return;
    window.apkLastSearchMatches = matches;

    if (!resultsEl || matches.length === 0) {
        if (resultsEl) resultsEl.style.display = 'none';
        return;
    }

    resultsEl.innerHTML = '';
    for (const file of matches) {
        const item = document.createElement('div');
        item.className = 'apk-search-result-item ui-detail-row';
        item.onclick = () => jumpToApkFile(file.path);
        item.innerHTML = `<span class="apk-search-result-name">${escapeHtml(file.name)}</span><span class="apk-search-result-path">${escapeHtml(file.path)}</span>`;
        resultsEl.appendChild(item);
    }
    resultsEl.style.display = 'block';

}

const debounceFilterApkFiles = debounce(filterApkFiles, 300);

function jumpToApkFile(selectedPath) {
    const query = $('apk-file-search')?.value?.toLowerCase() || '';
    const resultsEl = $('apk-search-results');
    let path = selectedPath;
    if (!path && query) {
        path = (window.apkLastSearchMatches || [])[0]?.path;
    }
    if (!path) {
        showToast('未找到匹配的文件', 'warning');
        return;
    }
    if (resultsEl) resultsEl.style.display = 'none';
    viewApkFile(path);
    expandApkTreeToPath(path);
}

function clearApkSearch() {
    apkReads.cancel('search');
    window.apkLastSearchMatches = [];
    const searchEl = $('apk-file-search');
    const resultsEl = $('apk-search-results');
    if (searchEl) searchEl.value = '';
    if (resultsEl) resultsEl.style.display = 'none';
}

function expandApkTreeToPath(filePath) {
    const parts = filePath.split('/');
    let currentPath = '';
    for (let i = 0; i < parts.length - 1; i++) {
        currentPath = (currentPath ? `${currentPath}/` : '') + parts[i];
        const container = document.querySelector(`[data-apk-path="${CSS.escape(currentPath)}"]`);
        const sibling = container?.nextElementSibling;
        const childContainer = sibling?.classList?.contains('apk-tree-children')
            ? sibling
            : container?.querySelector('.apk-tree-children');
        if (childContainer?.classList.contains('apk-tree-children')) {
            childContainer.classList.add('expanded');
            container?.setAttribute('aria-expanded', 'true');
        }
    }
}

window.GmsResources.listen(document, 'click', (event) => {
    const resultsEl = $('apk-search-results');
    const searchEl = $('apk-file-search');
    if (resultsEl && searchEl && !resultsEl.contains(event.target) && event.target !== searchEl) {
        resultsEl.style.display = 'none';
    }
});

window.filterApkFiles = filterApkFiles;
window.jumpToApkFile = jumpToApkFile;
window.clearApkSearch = clearApkSearch;
window.expandApkTreeToPath = expandApkTreeToPath;
window.debounceFilterApkFiles = debounceFilterApkFiles;
window.handleApkFile = handleApkFile;
window.initApkAnalysisPage = initApkAnalysisPage;
window.loadApkTaskHistory = loadApkTaskHistory;
window.restoreApkTask = restoreApkTask;
