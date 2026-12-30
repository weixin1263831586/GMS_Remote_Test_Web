// Tradefed 测试结果。
let _reportCopyWorkers = [];
const _reportCopySuites = new Map();
let _reportCopyPreferredReport = '';
let _reportCopyRunning = false;

function setReportCopyStatus(message, kind = 'info') {
    const status = $('report-copy-status');
    if (!status) return;
    status.style.display = message ? 'block' : 'none';
    status.dataset.modalStatus = ['error', 'success'].includes(kind) ? kind : 'info';
    status.textContent = message || '';
}

function currentSuiteReportName() {
    const candidates = [state.suiteBrowser.highlightPath, state.suiteBrowser.currentPath];
    for (const candidate of candidates) {
        const parts = String(candidate || '').split('/').filter(Boolean);
        if (parts[0]?.toLowerCase() === 'results' && parts[1]) {
            const name = tradefedResultFolderName(parts[1]);
            if (name) return name;
        }
    }
    return '';
}

function reportCopyWorkerLabel(worker) {
    const address = worker.address || worker.hostname || '';
    return address && !String(worker.id).includes(address)
        ? `${worker.id} (${address})`
        : worker.id;
}

function fillReportCopyWorkerSelect(select, selectedId = '') {
    if (!select) return;
    select.innerHTML = '';
    _reportCopyWorkers.forEach(worker => {
        const option = new Option(reportCopyWorkerLabel(worker), worker.id);
        select.add(option);
    });
    if (_reportCopyWorkers.some(worker => worker.id === selectedId)) {
        select.value = selectedId;
    }
}

function reportCopySuiteLabel(suite) {
    const pathParts = String(suite?.tools_path || '')
        .replace(/\\/g, '/')
        .split('/')
        .filter(Boolean);
    const releaseDirectory = pathParts.find(part =>
        /^android-(?:cts|gts|vts|sts)(?:[-_].+)$/i.test(part)
    );
    return releaseDirectory
        || suite?.version
        || suite?.suite_version
        || suite?.suite_key
        || suite?.tools_path
        || '-';
}

async function loadReportCopySuites(workerId, selectId, preferredPath = '') {
    const select = $(selectId);
    if (!select) return [];
    select.disabled = true;
    select.innerHTML = '<option value="">正在加载套件...</option>';
    updateReportCopySubmitState();
    try {
        let suites = _reportCopySuites.get(workerId);
        if (!suites) {
            const payload = await apiCall(`/api/cluster/suites?worker_id=${encodeURIComponent(workerId)}`);
            suites = (payload.suites || []).filter(suite => suite.available);
            _reportCopySuites.set(workerId, suites);
        }
        select.innerHTML = '';
        suites.forEach(suite => {
            const label = reportCopySuiteLabel(suite);
            const option = new Option(label, suite.tools_path);
            option.title = suite.tools_path;
            select.add(option);
        });
        if (!suites.length) {
            select.add(new Option('此主机暂无可用套件', ''));
        } else if (suites.some(suite => suite.tools_path === preferredPath)) {
            select.value = preferredPath;
        }
        select.disabled = false;
        return suites;
    } catch (error) {
        select.innerHTML = '<option value="">套件加载失败</option>';
        select.disabled = false;
        throw error;
    }
}

function selectedReportCopySuite(role) {
    const workerId = $(`report-copy-${role}-worker`)?.value || '';
    const suitePath = $(`report-copy-${role}-suite`)?.value || '';
    return (_reportCopySuites.get(workerId) || []).find(
        suite => suite.tools_path === suitePath
    ) || null;
}

function matchingTargetSuitePath(targetSuites) {
    const source = selectedReportCopySuite('source');
    if (!source) return '';
    const sameWorker = $('report-copy-source-worker')?.value === $('report-copy-target-worker')?.value;
    if (sameWorker) {
        targetSuites = targetSuites.filter(suite =>
            reportCopySuiteRoot(suite.tools_path) !== reportCopySuiteRoot(source.tools_path)
        );
    }
    const sourceLabel = reportCopySuiteLabel(source).toLocaleLowerCase();
    const releaseMatch = targetSuites.find(
        suite => reportCopySuiteLabel(suite).toLocaleLowerCase() === sourceLabel
    );
    if (releaseMatch) return releaseMatch.tools_path || '';
    const match = targetSuites.find(suite =>
        (source.suite_key && suite.suite_key === source.suite_key)
        || (
            String(suite.test_type || '').toLowerCase() === String(source.test_type || '').toLowerCase()
            && String(suite.suite_version || suite.version || '')
                === String(source.suite_version || source.version || '')
        )
    );
    return match?.tools_path || (sameWorker ? targetSuites[0]?.tools_path : '') || '';
}

function reportCopySuiteRoot(suitePath) {
    return getSuiteRootFromToolsPath(String(suitePath || '').replace(/\/+$/, ''));
}

function reportCopyTargetsSourceSuite() {
    return $('report-copy-source-worker')?.value === $('report-copy-target-worker')?.value
        && reportCopySuiteRoot($('report-copy-source-suite')?.value)
            === reportCopySuiteRoot($('report-copy-target-suite')?.value);
}

async function loadReportCopySourceReports() {
    const workerId = $('report-copy-source-worker')?.value || '';
    const suitePath = $('report-copy-source-suite')?.value || '';
    const select = $('report-copy-source-report');
    if (!select) return;
    select.disabled = true;
    select.innerHTML = '<option value="">正在加载报告...</option>';
    updateReportCopySubmitState();
    if (!workerId || !suitePath) {
        select.innerHTML = '<option value="">请先选择来源套件</option>';
        updateReportCopySubmitState();
        return;
    }
    try {
        const params = new URLSearchParams({worker_id: workerId, suite_path: suitePath, path: 'results'});
        const payload = await apiCall(`/api/cluster/suites/files?${params.toString()}`);
        const reports = (payload.data?.items || [])
            .filter(item => item.type === 'directory' && tradefedResultFolderName(item.name))
            .sort((left, right) => left.name.localeCompare(right.name));
        select.innerHTML = '';
        reports.forEach(report => select.add(new Option(report.name, report.name)));
        if (!reports.length) {
            select.add(new Option('此套件暂无 results 报告', ''));
        } else if (reports.some(report => report.name === _reportCopyPreferredReport)) {
            select.value = _reportCopyPreferredReport;
        }
        _reportCopyPreferredReport = '';
        select.disabled = false;
    } catch (error) {
        select.innerHTML = '<option value="">results 目录不可用</option>';
        select.disabled = false;
        setReportCopyStatus(`来源报告加载失败：${error.message}`, 'error');
    }
    updateReportCopySubmitState();
}

function updateReportCopySubmitState() {
    const submit = $('report-copy-submit');
    if (!submit) return;
    const sourceWorker = $('report-copy-source-worker')?.value || '';
    const targetWorker = $('report-copy-target-worker')?.value || '';
    submit.disabled = _reportCopyRunning
        || !sourceWorker
        || !targetWorker
        || reportCopyTargetsSourceSuite()
        || $('report-copy-source-suite')?.disabled
        || $('report-copy-source-report')?.disabled
        || $('report-copy-target-suite')?.disabled
        || !$('report-copy-source-suite')?.value
        || !$('report-copy-source-report')?.value
        || !$('report-copy-target-suite')?.value;
    submit.title = reportCopyTargetsSourceSuite()
        ? '同一主机内请选择不同的来源套件和目标套件'
        : '';
}

window.updateReportCopyTargetPath = function updateReportCopyTargetPath() {
    const suitePath = $('report-copy-target-suite')?.value || '';
    const path = $('report-copy-target-path');
    if (path) path.value = suitePath ? `${getSuiteRootFromToolsPath(suitePath)}/results` : '';
    updateReportCopySubmitState();
};

window.onReportCopySourceWorkerChange = async function onReportCopySourceWorkerChange() {
    const workerId = $('report-copy-source-worker')?.value || '';
    const currentWorkerId = $('suite-worker-select')?.value || workspaceLocalWorkerId();
    const preferred = workerId === currentWorkerId ? state.suiteBrowser.selectedSuitePath : '';
    try {
        await loadReportCopySuites(workerId, 'report-copy-source-suite', preferred);
        await window.onReportCopySourceSuiteChange();
    } catch (error) {
        setReportCopyStatus(`来源套件加载失败：${error.message}`, 'error');
        updateReportCopySubmitState();
    }
};

window.onReportCopySourceSuiteChange = async function onReportCopySourceSuiteChange() {
    await loadReportCopySourceReports();
    await window.onReportCopyTargetWorkerChange();
};

window.onReportCopyTargetWorkerChange = async function onReportCopyTargetWorkerChange() {
    const workerId = $('report-copy-target-worker')?.value || '';
    if (!workerId) {
        window.updateReportCopyTargetPath();
        return;
    }
    try {
        const suites = await loadReportCopySuites(workerId, 'report-copy-target-suite');
        const preferred = matchingTargetSuitePath(suites);
        const select = $('report-copy-target-suite');
        if (select && preferred) select.value = preferred;
        window.updateReportCopyTargetPath();
    } catch (error) {
        setReportCopyStatus(`目标套件加载失败：${error.message}`, 'error');
        updateReportCopySubmitState();
    }
};

window.openReportCopyModal = async function openReportCopyModal() {
    ModalManager.open('report-copy-modal');
    setReportCopyStatus('正在加载主机和套件...', 'info');
    _reportCopySuites.clear();
    _reportCopyPreferredReport = currentSuiteReportName();
    const submit = $('report-copy-submit');
    if (submit) {
        submit.textContent = '开始拷贝';
        submit.disabled = true;
    }
    try {
        const payload = await apiCall('/api/cluster/workers');
        _reportCopyWorkers = (payload.workers || []).filter(
            worker => ['online', 'busy'].includes(worker.status)
        );
        if (!_reportCopyWorkers.length) {
            throw new Error('暂无在线 Worker 可供拷贝报告');
        }
        const currentWorkerId = $('suite-worker-select')?.value || workspaceLocalWorkerId();
        const sourceWorkerId = _reportCopyWorkers.some(worker => worker.id === currentWorkerId)
            ? currentWorkerId
            : _reportCopyWorkers[0].id;
        const targetWorkerId = _reportCopyWorkers.find(worker => worker.id !== sourceWorkerId)?.id || sourceWorkerId;
        fillReportCopyWorkerSelect($('report-copy-source-worker'), sourceWorkerId);
        fillReportCopyWorkerSelect($('report-copy-target-worker'), targetWorkerId);
        await window.onReportCopySourceWorkerChange();
        if (
            $('report-copy-source-report')?.value
            && $('report-copy-target-suite')?.value
        ) {
            setReportCopyStatus('', 'info');
        }
    } catch (error) {
        setReportCopyStatus(error.message, 'error');
        updateReportCopySubmitState();
    }
};

window.closeReportCopyModal = function closeReportCopyModal() {
    ModalManager.close('report-copy-modal');
};

async function pollReportCopyTransfer(transferId) {
    while (true) {
        await new Promise(resolve => window.GmsResources.timeout(resolve, 1000));
        const payload = await apiCall(`/api/cluster/transfers/${encodeURIComponent(transferId)}`);
        const transfer = payload.transfer || {};
        if (transfer.status === 'completed') return transfer;
        if (['failed', 'cancelled'].includes(transfer.status)) {
            throw new Error(transfer.error || '来源报告导出失败');
        }
        setReportCopyStatus(
            transfer.status === 'uploading'
                ? '正在通过 Controller 传输来源报告...'
                : '正在来源主机打包报告...',
            'info'
        );
    }
}

async function pollReportCopyCommand(commandId) {
    while (true) {
        await new Promise(resolve => window.GmsResources.timeout(resolve, 1000));
        const payload = await apiCall(`/api/cluster/commands/${encodeURIComponent(commandId)}`);
        const command = payload.command || {};
        if (command.status === 'completed') return command.result || {};
        if (['failed', 'cancelled'].includes(command.status)) {
            throw new Error(command.error || '目标主机导入报告失败');
        }
        setReportCopyStatus('目标主机正在校验并导入报告...', 'info');
    }
}

window.submitReportCopy = async function submitReportCopy() {
    if (_reportCopyRunning) return;
    const sourceWorkerId = $('report-copy-source-worker')?.value || '';
    const sourceSuitePath = $('report-copy-source-suite')?.value || '';
    const reportName = $('report-copy-source-report')?.value || '';
    const targetWorkerId = $('report-copy-target-worker')?.value || '';
    const targetSuitePath = $('report-copy-target-suite')?.value || '';
    if (!sourceWorkerId || !targetWorkerId || !sourceSuitePath || !reportName || !targetSuitePath) {
        setReportCopyStatus('请选择完整的报告来源和拷贝目标', 'error');
        return;
    }
    if (reportCopyTargetsSourceSuite()) {
        setReportCopyStatus('同一主机内请选择不同的来源套件和目标套件', 'error');
        return;
    }
    if (typeof window.requestElevatedAccess === 'function') {
        const granted = await window.requestElevatedAccess(`拷贝测试报告：${reportName}`);
        if (!granted) {
            setReportCopyStatus('已取消管理员验证，未执行拷贝', 'info');
            return;
        }
    }

    _reportCopyRunning = true;
    const submit = $('report-copy-submit');
    if (submit) submit.textContent = '拷贝中...';
    updateReportCopySubmitState();
    try {
        setReportCopyStatus('正在来源主机打包报告...', 'info');
        const created = await apiCall('/api/cluster/suites/report-copies', 'POST', {
            source_worker_id: sourceWorkerId,
            source_suite_path: sourceSuitePath,
            report_name: reportName,
            target_worker_id: targetWorkerId,
            target_suite_path: targetSuitePath
        });
        const transferId = created.copy_id;
        let transfer = created.transfer || {};
        if (transfer.status !== 'completed') {
            transfer = await pollReportCopyTransfer(transferId);
        }
        setReportCopyStatus(
            `来源报告已传输（${formatBytes(transfer.size_bytes || 0, true)}），正在写入目标套件...`,
            'info'
        );
        const imported = await apiCall(
            `/api/cluster/suites/report-copies/${encodeURIComponent(transferId)}/import`,
            'POST'
        );
        const result = imported.command_id
            ? await pollReportCopyCommand(imported.command_id)
            : (imported.result || {});
        const destination = result.destination
            || `${getSuiteRootFromToolsPath(targetSuitePath)}/results/${reportName}`;
        setReportCopyStatus(`拷贝完成：${destination}`, 'success');
        showToast('测试报告拷贝完成', 'success');
        if (typeof notifyOperationResult === 'function') {
            notifyOperationResult('测试报告拷贝完成', destination, 'success', 'report-copy', {
                worker_id: targetWorkerId,
                suite_path: targetSuitePath,
                artifact_id: transferId
            });
        }
        window.GmsWorkspace?.update({artifact_id: transferId}, {source: 'report-copy'});
        if (submit) submit.textContent = '已完成';
    } catch (error) {
        const message = String(error?.message || '未知错误');
        setReportCopyStatus(`拷贝失败：${message}`, 'error');
        if (typeof notifyOperationResult === 'function') {
            notifyOperationResult('测试报告拷贝失败', message, 'error', 'report-copy');
        }
        if (submit) submit.textContent = '重新拷贝';
    } finally {
        _reportCopyRunning = false;
        updateReportCopySubmitState();
    }
};

// 客户端缓存：Worker + suitePath → { results, columns }，避免不同主机的同路径串数据。
const _testResultsCache = new Map();
const _TEST_RESULTS_EMPTY_VALUE = '__empty__';
const _testResultsView = {
    results: [],
    columns: [],
    plan: [],
    project: [],
    cached: false,
    pickerMode: false,
    cacheKey: '',
    selectedCompareDirs: [],
};
let _testResultsMultiSelect = null;

function _ensureTestResultsMultiSelect() {
    if (_testResultsMultiSelect) return _testResultsMultiSelect;
    if (!window.GmsMultiSelectFilters?.create) return null;
    _testResultsMultiSelect = window.GmsMultiSelectFilters.create({
        id: 'test-results-filter-panel',
        multipleLabel: count => `已选 ${count} 项`,
        onChange: (buttonId, values) => {
            const next = Array.isArray(values) ? values : [];
            if (buttonId === 'test-results-filter-plan') {
                _testResultsView.plan = next;
            } else if (buttonId === 'test-results-filter-project') {
                _testResultsView.project = next;
            }
            renderTestResults(_testResultsView.results, _testResultsView.columns, { updateStatus: true });
        },
    });
    return _testResultsMultiSelect;
}
// 选择器模式状态：由自动化向导等调用方打开「测试结果列表」弹框选择报告时启用。
let _testResultsPicker = null;

function _updateTestResultsCompareButton() {
    const btn = $('test-results-compare-btn');
    if (!btn) return;
    const isPicker = Boolean(_testResultsPicker);
    btn.hidden = isPicker;
    if (isPicker) return;
    const count = _testResultsView.selectedCompareDirs.length;
    btn.disabled = count !== 2;
    btn.classList.toggle('btn-primary', count === 2);
    btn.textContent = count > 0 ? `对比报告 (${count}/2)` : '对比报告';
}

function _syncTestResultsCompareSelection() {
    const selected = new Set(_testResultsView.selectedCompareDirs);
    const tbody = $('test-results-tbody');
    if (tbody) {
        tbody.querySelectorAll('tr.test-results-row').forEach(row => {
            const dir = row.dataset.resultDir || '';
            const isChecked = Boolean(dir && selected.has(dir));
            row.classList.toggle('is-compare-selected', isChecked);
            row.setAttribute('aria-selected', isChecked ? 'true' : 'false');
        });
    }
    _updateTestResultsCompareButton();
}

function _toggleTestResultCompareDir(dir) {
    if (!dir) {
        showToast('该结果没有结果目录信息', 'warning');
        return;
    }
    const list = _testResultsView.selectedCompareDirs;
    const idx = list.indexOf(dir);
    if (idx >= 0) {
        list.splice(idx, 1);
    } else {
        if (list.length >= 2) {
            list.shift();
        }
        list.push(dir);
    }
    _syncTestResultsCompareSelection();
}

function _resetTestResultsFilters() {
    _testResultsView.plan = [];
    _testResultsView.project = [];
    _testResultsView.selectedCompareDirs = [];
    _testResultsMultiSelect?.clear('test-results-filter-plan');
    _testResultsMultiSelect?.clear('test-results-filter-project');
    _updateTestResultsCompareButton();
}

function _syncMultiSelectOptions(multiSelect, buttonId, defaultLabel, countsMap, emptyCount = 0) {
    const buttonEl = $(buttonId);
    if (!buttonEl || !multiSelect) return [];
    const sortedKeys = Array.from(countsMap.keys()).sort((a, b) =>
        a.localeCompare(b, undefined, { sensitivity: 'base' })
    );
    const labels = new Map();
    const values = [];
    sortedKeys.forEach(key => {
        values.push(key);
        labels.set(key, `${key} (${countsMap.get(key) || 0})`);
    });
    if (emptyCount > 0) {
        values.push(_TEST_RESULTS_EMPTY_VALUE);
        labels.set(_TEST_RESULTS_EMPTY_VALUE, `未识别项目 (${emptyCount})`);
    }
    multiSelect.setOptions(buttonEl, values, defaultLabel, value => labels.get(value) || value);
    return multiSelect.selected(buttonEl.id);
}

function _populateTestResultsFilterOptions(results) {
    const planCounts = new Map();
    const projectCounts = new Map();
    let emptyProjectCount = 0;
    results.forEach(r => {
        const plan = String(r?.test_plan ?? '').trim();
        if (plan) planCounts.set(plan, (planCounts.get(plan) || 0) + 1);
        const project = String(r?.project ?? '').trim();
        if (project) {
            projectCounts.set(project, (projectCounts.get(project) || 0) + 1);
        } else {
            emptyProjectCount += 1;
        }
    });
    const multiSelect = _ensureTestResultsMultiSelect();
    _testResultsView.plan = _syncMultiSelectOptions(
        multiSelect,
        'test-results-filter-plan',
        '全部 Test Plan',
        planCounts,
    );
    _testResultsView.project = _syncMultiSelectOptions(
        multiSelect,
        'test-results-filter-project',
        '全部 Project',
        projectCounts,
        emptyProjectCount,
    );
}

function _filterTestResults(results) {
    const planFilters = Array.isArray(_testResultsView.plan) ? _testResultsView.plan : [];
    const projectFilters = Array.isArray(_testResultsView.project) ? _testResultsView.project : [];
    if (planFilters.length === 0 && projectFilters.length === 0) return results;
    const allowEmptyProject = projectFilters.includes(_TEST_RESULTS_EMPTY_VALUE);
    return results.filter(r => {
        if (planFilters.length > 0 && !planFilters.includes(String(r?.test_plan ?? '').trim())) {
            return false;
        }
        if (projectFilters.length > 0) {
            const project = String(r?.project ?? '').trim();
            if (!project) {
                if (!allowEmptyProject) return false;
            } else if (!projectFilters.includes(project)) {
                return false;
            }
        }
        return true;
    });
}

function _updateTestResultsStatus(totalCount, filteredCount) {
    const statusEl = $('test-results-modal-status');
    if (!statusEl) return;
    const actionHint = _testResultsView.pickerMode ? '点击某一行选择该测试报告' : '单击选中对比 · 双击跳转目录';
    const cacheTag = _testResultsView.cached ? ' · 缓存' : '';
    const hasFilter = Boolean(
        (Array.isArray(_testResultsView.plan) && _testResultsView.plan.length > 0)
        || (Array.isArray(_testResultsView.project) && _testResultsView.project.length > 0)
    );
    statusEl.textContent = hasFilter
        ? `已筛选 ${filteredCount} / ${totalCount} 条结果 · ${actionHint}${cacheTag}`
        : `共 ${totalCount} 条结果 · ${actionHint}${cacheTag}`;
}

window.onTestResultsFilterChange = function onTestResultsFilterChange() {
    if (_testResultsMultiSelect) {
        _testResultsView.plan = _testResultsMultiSelect.selected('test-results-filter-plan');
        _testResultsView.project = _testResultsMultiSelect.selected('test-results-filter-project');
    }
    renderTestResults(_testResultsView.results, _testResultsView.columns, { updateStatus: true });
};

function _finishTestResultsPicker() {
    const picker = _testResultsPicker;
    if (!picker) return;
    _testResultsPicker = null;
    if (picker.signal && picker.abort) {
        picker.signal.removeEventListener('abort', picker.abort);
    }
    if (typeof picker.settle === 'function') picker.settle();
}

function testResultsCacheKey(suitePath, suite = null) {
    const workerId = suite?.worker_id
        || _testResultsPicker?.workerId
        || _browserSuitesWorkerId
        || $('suite-worker-select')?.value
        || workspaceLocalWorkerId();
    return `${workerId}\u0000${suitePath || ''}`;
}

window.openTestResultsPicker = function openTestResultsPicker({
    workerId = '',
    suitePath = '',
    local = false,
    suiteLabel = '',
    signal = null,
    isCurrent = null,
    onSelect = null,
} = {}) {
    if (!suitePath || typeof onSelect !== 'function' || signal?.aborted || (isCurrent && !isCurrent())) {
        return Promise.resolve();
    }
    _finishTestResultsPicker();
    let settle;
    const closed = new Promise(resolve => { settle = resolve; });
    const abort = () => {
        if (_testResultsPicker?.abort === abort) closeTestResultsModal();
    };
    _testResultsPicker = {
        workerId: String(workerId || ''),
        suitePath: String(suitePath),
        local: Boolean(local),
        suiteLabel: String(suiteLabel || ''),
        signal,
        isCurrent,
        onSelect,
        settle,
        abort,
    };
    signal?.addEventListener('abort', abort, {once: true});
    const nextCacheKey = testResultsCacheKey(suitePath, {worker_id: workerId});
    if (_testResultsView.cacheKey !== nextCacheKey) {
        _resetTestResultsFilters();
    }
    _testResultsView.cacheKey = nextCacheKey;
    _testResultsView.pickerMode = true;
    ModalManager.open('test-results-modal');
    const cached = _testResultsCache.get(nextCacheKey);
    if (cached) {
        _testResultsView.cached = true;
        renderTestResults(cached.results, cached.columns, { updateStatus: true });
        loadTestResults(false, false);
    } else {
        loadTestResults(false);
    }
    return closed;
};

window.openTestResultsModal = function openTestResultsModal() {
    _finishTestResultsPicker();
    if (!state.suiteBrowser.selectedSuitePath) {
        showToast('请先选择一个测试套件', 'warning');
        return;
    }
    const suitePath = state.suiteBrowser.selectedSuitePath;
    const suite = _browserSuitesCache.find(item => item.tools_path === suitePath);
    const nextCacheKey = testResultsCacheKey(suitePath, suite);
    if (_testResultsView.cacheKey !== nextCacheKey) {
        _resetTestResultsFilters();
    }
    _testResultsView.cacheKey = nextCacheKey;
    _testResultsView.pickerMode = false;
    ModalManager.open('test-results-modal');
    // 若已有缓存则立即渲染，再后台静默刷新（后端缓存命中时几乎无延迟）。
    const cached = _testResultsCache.get(nextCacheKey);
    if (cached) {
        _testResultsView.cached = true;
        renderTestResults(cached.results, cached.columns, { updateStatus: true });
        loadTestResults(false, false);
    } else {
        loadTestResults(false);
    }
};

window.closeTestResultsModal = function closeTestResultsModal() {
    _testResultsMultiSelect?.close();
    ModalManager.close('test-results-modal');
    _finishTestResultsPicker();
};

window.minimizeTestResultsModal = function minimizeTestResultsModal() {
    _testResultsMultiSelect?.close();
    const suite = document.getElementById('test-results-modal-suite');
    ModalManager.minimize('test-results-modal', suite?.textContent.trim() || '');
};

window.restoreTestResultsModal = function restoreTestResultsModal() {
    ModalManager.restore('test-results-modal');
};

async function loadTestResults(force = false, showSpinner = true) {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', () => loadTestResults(force, showSpinner));
    }
    const picker = _testResultsPicker;
    const suitePath = picker ? picker.suitePath : state.suiteBrowser.selectedSuitePath;
    const suite = picker
        ? {worker_id: picker.workerId, tools_path: picker.suitePath}
        : _browserSuitesCache.find(s => s.tools_path === suitePath);
    const cacheKey = testResultsCacheKey(suitePath, suite);
    const requestWorkerId = cacheKey.split('\u0000', 1)[0];
    const listEl = $('test-results-list');
    const statusEl = $('test-results-modal-status');
    const suiteLabelEl = $('test-results-modal-suite');

    if (suiteLabelEl) {
        if (picker) {
            suiteLabelEl.textContent = picker.suiteLabel ? `· ${picker.suiteLabel}` : '';
        } else if (suite) {
            let displayType = suite.test_type || '';
            if (displayType === 'cts-verifier') displayType = 'cts-v';
            suiteLabelEl.textContent = `· ${displayType.toUpperCase()} ${getSuiteDisplayName(suite)}`;
        }
    }

    if (!suitePath) {
        if (listEl) listEl.innerHTML = '<div class="ui-empty-state ui-empty-state--compact">请先选择测试套件</div>';
        return;
    }

    if (showSpinner) {
        if (listEl) listEl.innerHTML = '<div class="ui-empty-state ui-empty-state--compact">查询 tradefed list results 中...</div>';
        if (statusEl) statusEl.textContent = '正在执行 tradefed list results，可能需要数秒...';
    }

    try {
        // 不传 tradefed_bin：让后端 find_tradefed_binary 解析绝对路径。
        // suite.binary 只是裸文件名（如 vts-tradefed），cd 到 tools 后不在
        // PATH 中无法直接执行，会触发系统 "command not found" 建议而失败。
        const forceParam = force ? '?force_refresh=true' : '';
        const isRemote = picker
            ? (Boolean(picker.workerId) && !picker.local && !isLocalWorkspaceWorker(picker.workerId))
            : Boolean(suite?.worker_id && !isLocalWorkspaceWorker(suite.worker_id));
        const payload = isRemote
            ? await apiCall(`/api/cluster/suites/results?${new URLSearchParams({
                worker_id: suite.worker_id, suite_path: suitePath
            })}`, 'POST')
            : await apiCall(`/api/test/suites/result${forceParam}`, 'POST', {suite_path: suitePath});
        if (!payload || !payload.success) {
            const msg = (payload && (payload.error || payload.message)) || '查询失败';
            if (listEl) listEl.innerHTML = `<div class="ui-empty-state ui-empty-state--compact is-error">查询失败: ${escapeHtml(msg)}</div>`;
            if (statusEl) statusEl.textContent = '查询失败';
            return;
        }
        if (picker) {
            if (_testResultsPicker !== picker) return;
        } else {
            const currentSuite = _browserSuitesCache.find(item => item.tools_path === suitePath);
            if (state.suiteBrowser.selectedSuitePath !== suitePath
                    || testResultsCacheKey(suitePath, currentSuite).split('\u0000', 1)[0] !== requestWorkerId) {
                return;
            }
        }
        _testResultsCache.set(cacheKey, { results: payload.results || [], columns: payload.columns || [] });
        _testResultsView.cacheKey = cacheKey;
        _testResultsView.pickerMode = Boolean(picker);
        _testResultsView.cached = Boolean(payload.cached);
        renderTestResults(payload.results || [], payload.columns || [], { updateStatus: true });
    } catch (error) {
        if (listEl) listEl.innerHTML = `<div class="ui-empty-state ui-empty-state--compact is-error">加载失败: ${escapeHtml(error.message || String(error))}</div>`;
        if (statusEl) statusEl.textContent = '加载失败';
    }
}

// 原始列名 → 字段渲染。不同套件列不同（CTS/GTS 多 Warning 列），按后端
// 返回的原始表头 columns 动态渲染，列名与 tradefed 输出完全一致。
const RESULT_COLUMN_RENDERERS = {
    'session': r => ({ text: escapeHtml(String(r.session ?? '-')) }),
    'pass': r => ({ text: escapeHtml(String(r.pass ?? '-')), className: 'ui-col-num modal-state-success' }),
    'fail': r => {
        const failNum = Number(r.fail) || 0;
        return {
            text: escapeHtml(String(r.fail ?? '-')),
            className: failNum > 0 ? 'ui-col-num modal-state-error' : 'ui-col-num',
            emphasized: failNum > 0
        };
    },
    'warning': r => ({ text: escapeHtml(String(r.warning ?? '-')), className: 'ui-col-num' }),
    'modules complete': r => ({
        text: (r.modules || r.modules_total)
            ? `${escapeHtml(String(r.modules ?? '-'))}${r.modules_total ? ` of ${escapeHtml(String(r.modules_total))}` : ''}`
            : '<span class="modal-muted">-</span>',
    }),
    'result directory': r => ({
        text: r.result_directory ? `📁 ${escapeHtml(String(r.result_directory))}` : '<span class="modal-muted">-</span>',
    }),
    'test plan': r => ({ text: escapeHtml(String(r.test_plan ?? '-')) }),
    'device serial(s)': r => ({ text: escapeHtml(String(r.device_serial ?? '-')) }),
    'build id': r => ({ text: escapeHtml(String(r.build_id ?? '-')) }),
    'product': r => ({ text: escapeHtml(String(r.product ?? '-')) }),
    'project': r => {
        const project = String(r.project ?? '');
        if (!project) return { text: '<span class="modal-muted">-</span>' };
        const hash = Array.from(project).reduce(
            (value, char) => ((value * 31) + char.charCodeAt(0)) >>> 0,
            0,
        );
        const tone = hash % 6;
        return {
            text: `<span class="test-results-project" data-tone="${tone}" data-ui-type-size="compact" data-ui-type-weight="semibold">${escapeHtml(project)}</span>`,
        };
    },
};

function renderTestResults(results, columns, options = {}) {
    const listEl = $('test-results-list');
    if (!listEl) return;

    const allResults = Array.isArray(results) ? results : [];
    const colList = Array.isArray(columns) ? columns : [];
    _testResultsView.results = allResults;
    _testResultsView.columns = colList;
    _populateTestResultsFilterOptions(allResults);
    const filteredResults = _filterTestResults(allResults);

    if (options.updateStatus) {
        _updateTestResultsStatus(allResults.length, filteredResults.length);
    }

    if (!allResults.length) {
        listEl.innerHTML = '<div class="ui-empty-state ui-empty-state--compact">暂无测试结果</div>';
        return;
    }

    if (!filteredResults.length) {
        listEl.innerHTML = '<div class="ui-empty-state ui-empty-state--compact">没有匹配当前筛选条件的测试结果</div>';
        return;
    }

    // 若后端未返回表头，回退到默认列集（不含 Warning）。
    // 始终在 Product 后插入"项目"列以区分不同芯片平台。
    const _DEFAULT_COLS = ['Session', 'Pass', 'Fail', 'Modules Complete', 'Result Directory', 'Test Plan', 'Device serial(s)', 'Build ID', 'Product', 'Project'];
    let cols = colList.length
        ? [...colList]
        : _DEFAULT_COLS;
    // 若后端列已有 Product 但没有 Project，在 Product 后插入。
    if (!cols.map(c => c.toLowerCase()).includes('project')) {
        const productIdx = cols.findIndex(c => c.toLowerCase() === 'product');
        if (productIdx >= 0) {
            cols.splice(productIdx + 1, 0, 'Project');
        } else {
            cols.push('Project');
        }
    }

    const pickerMode = Boolean(_testResultsPicker);
    const validDirs = new Set(allResults.map(r => String(r?.result_directory || '')).filter(Boolean));
    _testResultsView.selectedCompareDirs = pickerMode
        ? []
        : _testResultsView.selectedCompareDirs.filter(dir => validDirs.has(dir));
    _updateTestResultsCompareButton();

    // 按实际返回的列分配宽度：目录、Test Plan、设备及产品标识优先，避免 gts-interactive 与 Warning 表头折行。
    const columnWeights = new Map([
        ['session', 72], ['pass', 72], ['fail', 72], ['warning', 90],
        ['modules complete', 135], ['result directory', 235], ['test plan', 145],
        ['device serial(s)', 150], ['build id', 145], ['product', 135], ['project', 115],
    ]);
    const weights = cols.map(name => columnWeights.get(name.toLowerCase()) ?? 100);
    const totalWeight = weights.reduce((sum, weight) => sum + weight, 0);
    const columnGroup = weights.map(weight => `<col style="width: ${weight / totalWeight * 100}%;">`).join('');

    // 数值列（Pass/Fail/Warning）表头右对齐，与数据 text-align:right 保持一致，
    // 否则宽列里表头左对齐、数字右对齐会错位。
    const numericCols = new Set(['pass', 'fail', 'warning']);
    const headerCells = cols.map(name => {
        const numeric = numericCols.has(name.toLowerCase());
        return `<th class="${numeric ? 'ui-col-num' : ''}">${escapeHtml(name)}</th>`;
    }).join('');

    listEl.innerHTML = `
        <table class="test-results-table ui-table">
            <colgroup>${columnGroup}</colgroup>
            <thead>
                <tr>${headerCells}</tr>
            </thead>
            <tbody id="test-results-tbody"></tbody>
        </table>
    `;

    const selectedSet = new Set(_testResultsView.selectedCompareDirs);
    const tbody = $('test-results-tbody');
    filteredResults.forEach(r => {
        const tr = document.createElement('tr');
        const dir = String(r?.result_directory || '');
        const isSelected = Boolean(!pickerMode && dir && selectedSet.has(dir));
        tr.className = isSelected ? 'test-results-row is-compare-selected' : 'test-results-row';
        tr.dataset.resultDir = dir;
        if (!pickerMode) {
            tr.setAttribute('aria-selected', isSelected ? 'true' : 'false');
        }
        tr.title = dir
            ? (pickerMode ? `选择测试报告 ${dir}` : `单击选中对比，双击跳转到 results/${dir}`)
            : '无结果目录';

        const cells = cols.map(name => {
            const renderer = RESULT_COLUMN_RENDERERS[name.toLowerCase()];
            const cell = renderer ? renderer(r) : { text: '' };
            const titleAttr = cell.title ? ` title="${escapeHtml(cell.title)}"` : '';
            const weightAttr = cell.emphasized ? ' data-ui-type-weight="semibold"' : '';
            return `<td class="${cell.className || ''}"${titleAttr}${weightAttr}>${cell.text}</td>`;
        }).join('');
        tr.innerHTML = cells;

        tr.addEventListener('click', () => {
            if (_testResultsPicker) {
                const pickedDir = r && r.result_directory;
                if (!pickedDir) {
                    showToast('该结果没有结果目录信息', 'warning');
                    return;
                }
                const activePicker = _testResultsPicker;
                closeTestResultsModal();
                if (!activePicker.signal?.aborted && (!activePicker.isCurrent || activePicker.isCurrent())) {
                    activePicker.onSelect(pickedDir, r);
                }
                return;
            }
            _toggleTestResultCompareDir(dir);
        });
        if (!pickerMode) {
            tr.addEventListener('dblclick', () => {
                runSuiteBrowserAction(() => jumpToResultDirectory(r));
            });
        }
        tbody.appendChild(tr);
    });
}

function mapSuiteResultPlanToTestType(testPlan) {
    const normalized = normalizeReportTestType(testPlan);
    if (!normalized) return '';
    if (normalized === 'cts-on-gsi' || normalized === 'gsi' || normalized.startsWith('cts-on-gsi-')) {
        return 'CTS-ON-GSI';
    }
    if (normalized === 'gts-root' || normalized.startsWith('gts-root-')) return 'GTS-ROOT';
    if (normalized === 'gts-interactive' || normalized.startsWith('gts-interactive-')) return 'GTS-INTERACTIVE';
    if (normalized === 'apts' || normalized === 'apts-go' || normalized.startsWith('apts-')) return 'APTS';
    const directMap = { cts: 'CTS', gts: 'GTS', sts: 'STS', vts: 'VTS' };
    return directMap[normalized] || '';
}

function _findCachedSuiteResultPlan(cacheKey, timestamp) {
    if (!timestamp) return '';
    const remembered = state.suiteBrowser?.resultPlanByDir?.[cacheKey]?.[timestamp];
    if (remembered) return remembered;
    const cached = _testResultsCache.get(cacheKey);
    const matched = cached?.results?.find(item => String(item?.result_directory || '').trim() === timestamp);
    return String(matched?.test_plan || '').trim();
}

async function resolveSuiteResultTestType(suitePath, suite, timestamp) {
    if (!suitePath || !timestamp) return '';
    const cacheKey = testResultsCacheKey(suitePath, suite);
    const cachedPlan = _findCachedSuiteResultPlan(cacheKey, timestamp);
    if (cachedPlan) {
        return mapSuiteResultPlanToTestType(cachedPlan);
    }
    try {
        const isRemote = Boolean(suite?.worker_id && !isLocalWorkspaceWorker(suite.worker_id));
        const payload = isRemote
            ? await apiCall(`/api/cluster/suites/results?${new URLSearchParams({
                worker_id: suite.worker_id, suite_path: suitePath
            })}`, 'POST', null, { silentToast: true })
            : await apiCall('/api/test/suites/result', 'POST', { suite_path: suitePath }, { silentToast: true });
        if (payload?.success && Array.isArray(payload.results)) {
            _testResultsCache.set(cacheKey, { results: payload.results, columns: payload.columns || [] });
            const matched = payload.results.find(item => String(item?.result_directory || '').trim() === timestamp);
            return mapSuiteResultPlanToTestType(matched?.test_plan || '');
        }
    } catch (_error) {
        // 查询失败时回退到套件路径推导，不阻塞 retry 跳转。
    }
    return '';
}

async function jumpToResultDirectory(result) {
    const dir = result && result.result_directory;
    if (!dir) {
        showToast('该结果没有结果目录信息', 'warning');
        return;
    }
    const suitePath = state.suiteBrowser.selectedSuitePath;
    const suite = _browserSuitesCache.find(item => item.tools_path === suitePath);
    if (suitePath && result.test_plan) {
        const cacheKey = testResultsCacheKey(suitePath, suite);
        if (!state.suiteBrowser.resultPlanByDir) state.suiteBrowser.resultPlanByDir = {};
        if (!state.suiteBrowser.resultPlanByDir[cacheKey]) state.suiteBrowser.resultPlanByDir[cacheKey] = {};
        state.suiteBrowser.resultPlanByDir[cacheKey][String(dir).trim()] = String(result.test_plan).trim();
    }
    // 结果目录位于套件根下的 results/<timestamp>，文件浏览器以套件根为相对根。
    const relPath = `results/${dir}`;
    closeTestResultsModal();
    // 先确保停留在当前选中套件，再跳转到结果目录并高亮。
    state.suiteBrowser.highlightPath = relPath;
    await loadSuiteBrowserDirectory(relPath);
    setSuiteBrowserHighlightedPath(relPath);
    showToast(`已跳转到 ${relPath}`, 'success');
}

// ==================== 失败报告对比 (BCompare 风格 · test_result_failures_suite.html) ====================

const _reportCompareState = {
    suitePath: '',
    workerId: '',
    reports: [],
    resultsMetaByDir: new Map(),
    activeTab: 'diff',
    activeDiffIndex: -1,
    diff: null,
    controller: null,
    htmlCache: new Map(),
};

function setReportCompareStatus(message, kind = 'info') {
    const status = $('report-compare-status');
    if (!status) return;
    if (!message) {
        status.hidden = true;
        status.textContent = '';
        delete status.dataset.modalStatus;
        return;
    }
    status.hidden = false;
    status.dataset.modalStatus = ['error', 'success'].includes(kind) ? kind : 'info';
    status.textContent = message;
}

function parseTradefedModuleHeader(rawText) {
    const normalized = String(rawText || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
    if (!normalized) return { abi: '', module: '未分类模块' };
    const match = normalized.match(/^(arm64-v8a|armeabi-v7a|x86_64|x86|riscv64)\s+(.+)$/i);
    if (match) {
        return { abi: match[1], module: match[2].trim() };
    }
    return { abi: '', module: normalized };
}

function parseFailuresSuiteHtml(htmlText) {
    const doc = new DOMParser().parseFromString(String(htmlText || ''), 'text/html');
    const entries = new Map();
    const tables = Array.from(doc.querySelectorAll('table.testdetails'));
    const containers = tables.length ? tables : [doc];

    for (const container of containers) {
        let currentAbi = '';
        let currentModule = '未分类模块';
        const rows = container.querySelectorAll('tr');
        for (const row of rows) {
            const moduleCell = row.querySelector('td.module, th.module');
            if (moduleCell) {
                const parsed = parseTradefedModuleHeader(moduleCell.textContent);
                currentAbi = parsed.abi;
                currentModule = parsed.module;
                continue;
            }
            const nameCell = row.querySelector('td.testname');
            if (!nameCell) continue;
            const testName = String(nameCell.textContent || '').replace(/\s+/g, ' ').trim();
            if (!testName) continue;
            const resultCell = row.querySelector('td.failed, td.fail, td.testresult');
            const result = String(resultCell?.textContent || 'fail').replace(/\s+/g, ' ').trim() || 'fail';
            const detailsEl = row.querySelector('td.failuredetails .details, .details, td.failuredetails');
            const details = String(detailsEl?.textContent || '').replace(/\r\n/g, '\n').trim();
            const key = `${currentAbi}|${currentModule}|${testName}`;
            if (!entries.has(key)) {
                entries.set(key, {
                    key,
                    abi: currentAbi,
                    module: currentModule,
                    testName,
                    result,
                    details,
                });
            }
        }
    }
    return entries;
}

function normalizeFailureDetailsForDiff(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
}

function diffFailureMaps(baseMap, targetMap, baseName, targetName) {
    const fixed = [];
    const added = [];
    const persisted = [];

    for (const [key, item] of baseMap.entries()) {
        const next = targetMap.get(key);
        if (!next) {
            fixed.push({
                ...item,
                status: 'fixed',
                diffKind: 'fixed',
                isDiff: true,
                baseDetails: item.details,
                targetDetails: '',
                detailsChanged: false,
            });
        } else {
            const detailsChanged = normalizeFailureDetailsForDiff(item.details)
                !== normalizeFailureDetailsForDiff(next.details);
            persisted.push({
                ...next,
                status: 'persisted',
                diffKind: detailsChanged ? 'changed' : 'same',
                isDiff: detailsChanged,
                baseDetails: item.details,
                targetDetails: next.details,
                detailsChanged,
            });
        }
    }
    for (const [key, item] of targetMap.entries()) {
        if (!baseMap.has(key)) {
            added.push({
                ...item,
                status: 'added',
                diffKind: 'added',
                isDiff: true,
                baseDetails: '',
                targetDetails: item.details,
                detailsChanged: false,
            });
        }
    }

    const byOrder = (a, b) =>
        a.module.localeCompare(b.module)
        || a.abi.localeCompare(b.abi)
        || a.testName.localeCompare(b.testName);
    fixed.sort(byOrder);
    added.sort(byOrder);
    persisted.sort(byOrder);

    const diffOnly = [...fixed, ...added, ...persisted.filter(item => item.detailsChanged)].sort(byOrder);
    const all = [...fixed, ...added, ...persisted].sort(byOrder);

    return {
        baseName,
        targetName,
        baseCount: baseMap.size,
        targetCount: targetMap.size,
        fixed,
        added,
        persisted,
        diff: diffOnly,
        all,
    };
}

function formatReportCompareMeta(dirName, parsedFailCount) {
    const meta = _reportCompareState.resultsMetaByDir.get(dirName);
    const parts = [];
    if (meta) {
        if (meta.project) parts.push(String(meta.project));
        if (meta.build_id) parts.push(String(meta.build_id));
        if (meta.test_plan) parts.push(String(meta.test_plan));
    }
    if (typeof parsedFailCount === 'number') {
        parts.push(`失败 ${parsedFailCount} 项`);
    } else if (meta && meta.fail !== undefined && meta.fail !== null) {
        parts.push(`Fail ${meta.fail}`);
    }
    return parts.join(' · ');
}

function updateReportComparePaneMetas(baseName, targetName, diff) {
    const baseMetaEl = $('report-compare-base-meta');
    const targetMetaEl = $('report-compare-target-meta');
    if (baseMetaEl) {
        baseMetaEl.textContent = baseName
            ? formatReportCompareMeta(baseName, diff ? diff.baseCount : undefined)
            : '';
    }
    if (targetMetaEl) {
        targetMetaEl.textContent = targetName
            ? formatReportCompareMeta(targetName, diff ? diff.targetCount : undefined)
            : '';
    }
}

async function fetchSuiteReportFoldersForCompare(suitePath, workerId) {
    const isRemote = Boolean(workerId && !isLocalWorkspaceWorker(workerId));
    const params = new URLSearchParams({ suite_path: suitePath, path: 'results' });
    if (isRemote) params.set('worker_id', workerId);
    const endpoint = isRemote ? '/api/cluster/suites/files' : '/api/test/suites/files';
    const payload = await apiCall(`${endpoint}?${params.toString()}`, 'GET', null, { silentToast: true });
    return (payload.data?.items || [])
        .filter(item => item.type === 'directory' && tradefedResultFolderName(item.name))
        .map(item => item.name)
        .sort((left, right) => right.localeCompare(left));
}

async function fetchReportFailuresHtml(suitePath, workerId, reportName, signal) {
    const cacheKey = `${workerId || 'local'}::${suitePath}::${reportName}`;
    if (_reportCompareState.htmlCache.has(cacheKey)) {
        return _reportCompareState.htmlCache.get(cacheKey);
    }
    const isRemote = Boolean(workerId && !isLocalWorkspaceWorker(workerId));
    const relPath = `results/${reportName}/test_result_failures_suite.html`;
    const params = new URLSearchParams({
        suite_path: suitePath,
        path: relPath,
        inline: 'true',
    });
    if (isRemote) params.set('worker_id', workerId);
    const endpoint = isRemote ? '/api/cluster/suites/download' : '/api/test/suites/download';
    const resp = await window.GmsApi.requestRaw(`${endpoint}?${buildReadablePathQuery(params)}`, { signal });
    if (!resp.ok) {
        if (resp.status === 404) {
            throw new Error(`报告 ${reportName} 中未找到 test_result_failures_suite.html`);
        }
        throw new Error(`读取报告 ${reportName} 失败（HTTP ${resp.status}）`);
    }
    const html = await resp.text();
    _reportCompareState.htmlCache.set(cacheKey, html);
    return html;
}

function updateReportCompareTabCounters(diff) {
    const counts = {
        diff: diff ? diff.diff.length : 0,
        fixed: diff ? diff.fixed.length : 0,
        added: diff ? diff.added.length : 0,
        persisted: diff ? diff.persisted.length : 0,
        all: diff ? diff.all.length : 0,
    };
    for (const [key, value] of Object.entries(counts)) {
        const el = $(`report-compare-count-${key}`);
        if (el) el.textContent = String(value);
    }
    const stats = $('report-compare-stats');
    if (stats) {
        stats.textContent = diff ? `左 ${diff.baseCount} → 右 ${diff.targetCount}` : '';
    }
}

function updateReportCompareNavState() {
    const listEl = $('report-compare-list');
    const diffRows = listEl ? Array.from(listEl.querySelectorAll('.bcompare-row[data-is-diff="true"]')) : [];
    const total = diffRows.length;
    const prevBtn = $('report-compare-prev');
    const nextBtn = $('report-compare-next');
    const posEl = $('report-compare-nav-pos');
    if (prevBtn) prevBtn.disabled = total === 0;
    if (nextBtn) nextBtn.disabled = total === 0;
    if (posEl) {
        if (total === 0) {
            posEl.textContent = '';
        } else if (_reportCompareState.activeDiffIndex >= 0 && _reportCompareState.activeDiffIndex < total) {
            posEl.textContent = `${_reportCompareState.activeDiffIndex + 1} / ${total}`;
        } else {
            posEl.textContent = `共 ${total} 处差异`;
        }
    }
}

window.navigateReportCompareDiff = function navigateReportCompareDiff(delta) {
    const listEl = $('report-compare-list');
    if (!listEl) return;
    const diffRows = Array.from(listEl.querySelectorAll('.bcompare-row[data-is-diff="true"]'));
    if (!diffRows.length) return;

    const step = Number(delta) < 0 ? -1 : 1;
    let nextIdx = _reportCompareState.activeDiffIndex + step;
    if (nextIdx < 0) nextIdx = diffRows.length - 1;
    if (nextIdx >= diffRows.length) nextIdx = 0;

    listEl.querySelectorAll('.bcompare-row.is-active-diff').forEach(el => el.classList.remove('is-active-diff'));
    const targetRow = diffRows[nextIdx];
    const parentDetails = targetRow.closest('details.bcompare-module');
    if (parentDetails && !parentDetails.open) parentDetails.open = true;
    targetRow.classList.add('is-active-diff');
    targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
    _reportCompareState.activeDiffIndex = nextIdx;
    updateReportCompareNavState();
};

window.setReportCompareTab = function setReportCompareTab(tab) {
    const valid = ['diff', 'fixed', 'added', 'persisted', 'all'].includes(tab) ? tab : 'diff';
    _reportCompareState.activeTab = valid;
    _reportCompareState.activeDiffIndex = -1;
    const buttons = document.querySelectorAll('#report-compare-tabs [data-compare-tab]');
    buttons.forEach(btn => {
        const active = btn.dataset.compareTab === valid;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    window.renderReportCompareView();
};

function renderBCompareCellSide(side, item) {
    const isLeft = side === 'left';
    const hasContent = isLeft ? item.status !== 'added' : item.status !== 'fixed';
    if (!hasContent) {
        const label = isLeft ? '左侧无此失败' : '已解决（右侧无此失败）';
        return `<div class="bcompare-cell bcompare-cell--empty"><span class="bcompare-empty-label" data-ui-type-size="compact">${label}</span></div>`;
    }
    const cellCls = item.diffKind === 'fixed'
        ? 'bcompare-cell--fixed'
        : (item.diffKind === 'added'
            ? 'bcompare-cell--added'
            : (item.diffKind === 'changed' ? 'bcompare-cell--changed' : ''));
    const detailText = isLeft ? item.baseDetails : item.targetDetails;
    const detailHtml = detailText
        ? `<pre class="bcompare-detail" data-ui-type-size="compact">${escapeHtml(detailText)}</pre>`
        : '';
    return `
        <div class="bcompare-cell ${cellCls}">
            <div class="bcompare-test-head">
                <code class="bcompare-test-name" data-ui-type-size="small">${escapeHtml(item.testName)}</code>
            </div>
            ${detailHtml}
        </div>
    `;
}

window.renderReportCompareView = function renderReportCompareView() {
    const listEl = $('report-compare-list');
    if (!listEl) return;
    _reportCompareState.activeDiffIndex = -1;
    const diff = _reportCompareState.diff;
    if (!diff) {
        listEl.innerHTML = '<div class="ui-empty-state">请选择两份报告开始对比</div>';
        updateReportCompareNavState();
        return;
    }

    const keyword = String($('report-compare-filter')?.value || '').trim().toLowerCase();
    const sourceItems = diff[_reportCompareState.activeTab] || [];
    const filtered = keyword
        ? sourceItems.filter(item =>
            item.module.toLowerCase().includes(keyword)
            || item.abi.toLowerCase().includes(keyword)
            || item.testName.toLowerCase().includes(keyword)
            || item.baseDetails.toLowerCase().includes(keyword)
            || item.targetDetails.toLowerCase().includes(keyword)
        )
        : sourceItems;

    if (!filtered.length) {
        const emptyMessages = {
            diff: '两份报告的失败项完全一致（可切换到「全部」查看全部仍失败项）',
            fixed: '相对左侧基准报告，暂无已解决的失败用例',
            added: '相对左侧基准报告，暂无新增失败用例',
            persisted: '两份报告之间没有持续失败的用例',
            all: '两份报告均无失败用例',
        };
        listEl.innerHTML = `<div class="ui-empty-state">${
            keyword ? '没有匹配筛选条件的用例' : (emptyMessages[_reportCompareState.activeTab] || '暂无数据')
        }</div>`;
        updateReportCompareNavState();
        return;
    }

    const groups = new Map();
    for (const item of filtered) {
        const groupKey = `${item.abi}|${item.module}`;
        if (!groups.has(groupKey)) {
            groups.set(groupKey, { abi: item.abi, module: item.module, items: [] });
        }
        groups.get(groupKey).items.push(item);
    }

    const gutterMeta = {
        fixed: { glyph: '✓', cls: 'bcompare-gutter--fixed', title: '已解决（左侧失败 → 右侧通过）' },
        added: { glyph: '+', cls: 'bcompare-gutter--added', title: '新增失败（左侧无 → 右侧失败）' },
        changed: { glyph: '≠', cls: 'bcompare-gutter--changed', title: '仍失败（错误信息有变化）' },
        same: { glyph: '=', cls: '', title: '仍失败（报错相同）' },
    };

    const fragment = document.createDocumentFragment();
    for (const group of groups.values()) {
        const detailsEl = document.createElement('details');
        detailsEl.className = 'bcompare-module';
        detailsEl.open = true;

        const leftCount = group.items.filter(i => i.status !== 'added').length;
        const rightCount = group.items.filter(i => i.status !== 'fixed').length;
        const fixedCnt = group.items.filter(i => i.status === 'fixed').length;
        const addedCnt = group.items.filter(i => i.status === 'added').length;
        const changedCnt = group.items.filter(i => i.diffKind === 'changed').length;

        const modGutter = fixedCnt && !addedCnt && rightCount === 0
            ? gutterMeta.fixed
            : (addedCnt && !fixedCnt && leftCount === 0
                ? gutterMeta.added
                : ((fixedCnt || addedCnt || changedCnt) ? gutterMeta.changed : gutterMeta.same));

        const abiTag = group.abi
            ? `<span class="report-compare-badge report-compare-badge--abi" data-ui-type-size="compact">${escapeHtml(group.abi)}</span>`
            : '';

        const summary = document.createElement('summary');
        summary.className = 'bcompare-module-head';
        summary.innerHTML = `
            <div class="bcompare-module-side${leftCount === 0 ? ' is-empty' : ''}">
                <span class="bcompare-module-title" data-ui-type-weight="semibold">${leftCount > 0 ? `${abiTag}<span>${escapeHtml(group.module)}</span>` : '<span>—</span>'}</span>
                ${leftCount > 0 ? `<span class="report-compare-badge report-compare-badge--abi" data-ui-type-size="compact">${leftCount} 项</span>` : ''}
            </div>
            <div class="bcompare-gutter ${modGutter.cls}" title="${escapeHtml(modGutter.title)}" data-ui-type-weight="semibold">${modGutter.glyph}</div>
            <div class="bcompare-module-side${rightCount === 0 ? ' is-empty' : ''}">
                <span class="bcompare-module-title" data-ui-type-weight="semibold">${rightCount > 0 ? `${abiTag}<span>${escapeHtml(group.module)}</span>` : '<span>已全部解决</span>'}</span>
                ${rightCount > 0 ? `<span class="report-compare-badge report-compare-badge--abi" data-ui-type-size="compact">${rightCount} 项</span>` : ''}
            </div>
        `;
        detailsEl.appendChild(summary);

        const rowsWrap = document.createElement('div');
        rowsWrap.className = 'bcompare-rows';
        for (const item of group.items) {
            const row = document.createElement('div');
            row.className = 'bcompare-row';
            row.dataset.diffKind = item.diffKind;
            row.dataset.isDiff = item.isDiff ? 'true' : 'false';
            const g = gutterMeta[item.diffKind] || gutterMeta.same;
            row.innerHTML = `
                ${renderBCompareCellSide('left', item)}
                <div class="bcompare-gutter ${g.cls}" title="${escapeHtml(g.title)}" data-ui-type-weight="semibold">${g.glyph}</div>
                ${renderBCompareCellSide('right', item)}
            `;
            row.addEventListener('click', () => {
                listEl.querySelectorAll('.bcompare-row.is-active-diff').forEach(el => el.classList.remove('is-active-diff'));
                row.classList.add('is-active-diff');
                const diffRows = Array.from(listEl.querySelectorAll('.bcompare-row[data-is-diff="true"]'));
                const idx = diffRows.indexOf(row);
                if (idx >= 0) {
                    _reportCompareState.activeDiffIndex = idx;
                    updateReportCompareNavState();
                }
            });
            rowsWrap.appendChild(row);
        }
        detailsEl.appendChild(rowsWrap);
        fragment.appendChild(detailsEl);
    }

    listEl.replaceChildren(fragment);
    updateReportCompareNavState();
};

window.runReportCompare = async function runReportCompare(options = {}) {
    const baseName = $('report-compare-base')?.value || '';
    const targetName = $('report-compare-target')?.value || '';
    const listEl = $('report-compare-list');
    updateReportComparePaneMetas(baseName, targetName, null);
    if (!baseName || !targetName) {
        setReportCompareStatus('请先选择两份报告', 'info');
        return;
    }
    if (baseName === targetName) {
        _reportCompareState.diff = null;
        updateReportCompareTabCounters(null);
        setReportCompareStatus('左侧基准报告与右侧目标报告相同，请选择不同的报告进行对比', 'error');
        if (listEl) listEl.innerHTML = '<div class="ui-empty-state">请选择两份不同的报告</div>';
        updateReportCompareNavState();
        return;
    }

    _reportCompareState.controller?.abort();
    const controller = new AbortController();
    _reportCompareState.controller = controller;
    setReportCompareStatus(`正在读取并对比 ${baseName} 与 ${targetName} 的 test_result_failures_suite.html...`, 'info');
    if (listEl) listEl.innerHTML = '<div class="ui-empty-state">正在解析失败报告...</div>';

    try {
        const [baseHtml, targetHtml] = await Promise.all([
            fetchReportFailuresHtml(_reportCompareState.suitePath, _reportCompareState.workerId, baseName, controller.signal),
            fetchReportFailuresHtml(_reportCompareState.suitePath, _reportCompareState.workerId, targetName, controller.signal),
        ]);
        if (controller.signal.aborted) return;

        const baseMap = parseFailuresSuiteHtml(baseHtml);
        const targetMap = parseFailuresSuiteHtml(targetHtml);
        const diff = diffFailureMaps(baseMap, targetMap, baseName, targetName);
        _reportCompareState.diff = diff;
        updateReportCompareTabCounters(diff);
        updateReportComparePaneMetas(baseName, targetName, diff);
        setReportCompareStatus('', 'info');
        if (options.autoPickTab) {
            window.setReportCompareTab(diff.diff.length > 0 ? 'diff' : 'all');
        } else {
            window.renderReportCompareView();
        }
    } catch (error) {
        if (controller.signal.aborted || error?.name === 'AbortError') return;
        _reportCompareState.diff = null;
        updateReportCompareTabCounters(null);
        setReportCompareStatus(error?.message || '读取或解析报告失败', 'error');
        if (listEl) listEl.innerHTML = `<div class="ui-empty-state">${escapeHtml(error?.message || '对比失败')}</div>`;
        updateReportCompareNavState();
    } finally {
        if (_reportCompareState.controller === controller) {
            _reportCompareState.controller = null;
        }
    }
};

window.swapReportCompare = function swapReportCompare() {
    const baseSelect = $('report-compare-base');
    const targetSelect = $('report-compare-target');
    if (!baseSelect || !targetSelect) return;
    const prevBase = baseSelect.value;
    baseSelect.value = targetSelect.value;
    targetSelect.value = prevBase;
    window.runReportCompare();
};

window.copyReportCompareSummary = async function copyReportCompareSummary() {
    const diff = _reportCompareState.diff;
    if (!diff) {
        showToast('暂无可复制的对比结果', 'warning');
        return;
    }
    const tabLabels = { diff: '仅差异', fixed: '已解决', added: '新增失败', persisted: '仍失败', all: '全部' };
    const statusTags = { fixed: '[已解决]', added: '[新增失败]', changed: '[报错变化]', same: '[仍失败]' };
    const tab = _reportCompareState.activeTab;
    const items = diff[tab] || [];
    const lines = [
        `失败报告对比: ${diff.baseName} (左·基准) -> ${diff.targetName} (右·目标)`,
        `汇总: 左 ${diff.baseCount} -> 右 ${diff.targetCount} | 已解决 ${diff.fixed.length} | 新增失败 ${diff.added.length} | 仍失败 ${diff.persisted.length}`,
        `当前视图: ${tabLabels[tab] || tab} (${items.length})`,
        '',
    ];
    for (const item of items) {
        const tag = statusTags[item.diffKind] || '';
        const prefix = item.abi ? `[${item.abi}] ` : '';
        lines.push(`${tag} ${prefix}${item.module} :: ${item.testName}`);
    }
    try {
        const copied = await copyTextToClipboard(lines.join('\n'));
        if (!copied) throw new Error('clipboard unavailable');
        showToast(`已复制 ${items.length} 条${tabLabels[tab] || ''}用例`, 'success');
    } catch (_error) {
        showToast('复制失败，请检查浏览器剪贴板权限', 'error');
    }
};

window.closeReportCompareModal = function closeReportCompareModal() {
    _reportCompareState.controller?.abort();
    _reportCompareState.controller = null;
    ModalManager.close('report-compare-modal');
};

window.compareSelectedTestResults = function compareSelectedTestResults() {
    const selected = [..._testResultsView.selectedCompareDirs];
    if (selected.length !== 2) {
        showToast('请先在测试结果列表中勾选 2 份报告', 'warning');
        return;
    }
    const metaByDir = new Map();
    for (const r of (_testResultsView.results || [])) {
        if (r && r.result_directory) metaByDir.set(String(r.result_directory), r);
    }
    // 自动按时间/目录升序排好左右：较早的放左侧（基准），较新的放右侧（目标）。
    selected.sort((left, right) => left.localeCompare(right));
    const [baseDir, targetDir] = selected;
    window.openReportCompareModal({
        baseDir,
        targetDir,
        resultsMeta: _testResultsView.results || [],
    });
};

window.openReportCompareModal = async function openReportCompareModal(options = {}) {
    const suitePath = state.suiteBrowser.selectedSuitePath;
    if (!suitePath) {
        showToast('请先从左侧选择一个测试套件', 'warning');
        return;
    }
    const opts = (options && typeof options === 'object') ? options : { targetDir: String(options || '') };
    const suite = _browserSuitesCache.find(item => item.tools_path === suitePath);
    const workerId = suite?.worker_id || $('suite-worker-select')?.value || workspaceLocalWorkerId();

    _reportCompareState.suitePath = suitePath;
    _reportCompareState.workerId = workerId;
    _reportCompareState.diff = null;
    _reportCompareState.activeTab = 'diff';
    _reportCompareState.activeDiffIndex = -1;
    _reportCompareState.htmlCache.clear();
    _reportCompareState.resultsMetaByDir = new Map();

    const metaList = Array.isArray(opts.resultsMeta) && opts.resultsMeta.length
        ? opts.resultsMeta
        : (_testResultsView.results || []);
    for (const row of metaList) {
        if (row && row.result_directory) {
            _reportCompareState.resultsMetaByDir.set(String(row.result_directory), row);
        }
    }

    const suiteLabel = $('report-compare-suite-label');
    if (suiteLabel) {
        suiteLabel.textContent = reportCopySuiteLabel(suite || { tools_path: suitePath });
    }
    const filterInput = $('report-compare-filter');
    if (filterInput) filterInput.value = '';
    updateReportCompareTabCounters(null);
    updateReportComparePaneMetas('', '', null);
    window.setReportCompareTab('diff');

    ModalManager.open('report-compare-modal');
    setReportCompareStatus('正在加载报告列表...', 'info');
    const baseSelect = $('report-compare-base');
    const targetSelect = $('report-compare-target');
    if (baseSelect) {
        baseSelect.innerHTML = '<option value="">正在加载...</option>';
        baseSelect.disabled = true;
    }
    if (targetSelect) {
        targetSelect.innerHTML = '<option value="">正在加载...</option>';
        targetSelect.disabled = true;
    }

    try {
        let reports = Array.from(_reportCompareState.resultsMetaByDir.keys())
            .sort((left, right) => right.localeCompare(left));
        if (reports.length < 2) {
            reports = await fetchSuiteReportFoldersForCompare(suitePath, workerId);
        }
        _reportCompareState.reports = reports;
        if (baseSelect) baseSelect.innerHTML = '';
        if (targetSelect) targetSelect.innerHTML = '';

        const optionLabel = name => {
            const meta = _reportCompareState.resultsMetaByDir.get(name);
            if (!meta) return name;
            const prefix = (meta.session !== undefined && meta.session !== null && String(meta.session) !== '')
                ? `#${meta.session} · `
                : '';
            const suffix = (meta.fail !== undefined && meta.fail !== null)
                ? ` (Fail ${meta.fail})`
                : '';
            return `${prefix}${name}${suffix}`;
        };

        reports.forEach(name => {
            const label = optionLabel(name);
            baseSelect?.add(new Option(label, name));
            targetSelect?.add(new Option(label, name));
        });
        if (baseSelect) baseSelect.disabled = reports.length < 2;
        if (targetSelect) targetSelect.disabled = reports.length < 2;

        if (reports.length < 2) {
            setReportCompareStatus('当前套件 results 目录下不足 2 份报告，无法进行对比', 'error');
            const listEl = $('report-compare-list');
            if (listEl) listEl.innerHTML = '<div class="ui-empty-state">至少需要 2 份测试报告才能对比</div>';
            return;
        }

        let resolvedBase = opts.baseDir && reports.includes(opts.baseDir) ? opts.baseDir : '';
        let resolvedTarget = opts.targetDir && reports.includes(opts.targetDir) ? opts.targetDir : '';
        if (!resolvedBase || !resolvedTarget) {
            const targetIndex = resolvedTarget ? reports.indexOf(resolvedTarget) : 0;
            const safeTargetIdx = targetIndex >= 0 ? targetIndex : 0;
            const safeBaseIdx = safeTargetIdx + 1 < reports.length
                ? safeTargetIdx + 1
                : Math.max(0, safeTargetIdx - 1);
            resolvedTarget = resolvedTarget || reports[safeTargetIdx];
            resolvedBase = resolvedBase || reports[safeBaseIdx];
        }

        if (baseSelect) baseSelect.value = resolvedBase;
        if (targetSelect) targetSelect.value = resolvedTarget;
        await window.runReportCompare({ autoPickTab: true });
    } catch (error) {
        setReportCompareStatus(error?.message || '加载报告列表失败', 'error');
        const listEl = $('report-compare-list');
        if (listEl) listEl.innerHTML = `<div class="ui-empty-state">${escapeHtml(error?.message || '加载失败')}</div>`;
    }
};
