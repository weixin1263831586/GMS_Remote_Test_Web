// Automation page state chunk; loaded by page.html in dependency order.
const atsReads = window.gmsCreateRequestScope();

async function withAtsRead(key, parentSignal, operation) {
    const signal = atsReads.begin(key, parentSignal);
    try {
        signal.throwIfAborted();
        const value = await operation(signal);
        return signal.aborted ? false : value;
    } catch (error) {
        if (!signal.aborted) throw error;
        return false;
    } finally {
        atsReads.finish(key, signal);
    }
}

const AUTOMATION_WORKFLOW_STORAGE_KEY = 'gms_automation_workflow_pane';
const AUTOMATION_STATUS_STORAGE_KEY = 'gms_automation_status_filter';
const AUTOMATION_WORKFLOW_PANES = new Set(['create', 'runs', 'plans', 'convergence', 'build', 'events', 'ops']);
const AUTOMATION_STATUS_FILTERS = new Set(['', 'queued', 'running', 'testing', 'completed', 'failed', 'cancelled']);

function restoreAutomationViewValue(queryKey, storageKey, allowed, fallback) {
    let value = new URLSearchParams(window.location.search).get(queryKey) || '';
    if (!allowed.has(value)) {
        try { value = window.gmsPrivateSessionStorage.getItem(storageKey) || ''; } catch (_error) { value = ''; }
    }
    return allowed.has(value) ? value : fallback;
}

let atsProfiles = [];
let atsRuns = [];
let atsStatus = restoreAutomationViewValue(
    'status', AUTOMATION_STATUS_STORAGE_KEY, AUTOMATION_STATUS_FILTERS, ''
);
let selectedRunId = '';
let selectedRunRecord = null;
let selectedRunView = 'trace';
const ATS_RUN_VIEWS = new Set(['trace', 'timeline', 'build', 'testlog', 'report']);
const initialRunQuery = new URLSearchParams(location.search);
const initialRunRestore = initialRunQuery.get('tab') === 'events' ? initialRunQuery.get('run') || '' : '';
const initialRunView = initialRunQuery.get('view') || '';
let buildServers = [];
let buildTemplates = [];
let buildJobs = [];
let buildPasswordCache = {};
let testSuites = [];
let connectedDevices = [];
let selectedBuildJobId = '';
// tab-boot.js resolved the same URL/storage precedence on the parsed header;
// keep the expression as the fallback when that script did not run.
const requestedWorkflowPane = new URLSearchParams(location.search).get('tab');
const savedWorkflowPane = window.GmsPageRefresh.tabs.read(AUTOMATION_WORKFLOW_STORAGE_KEY, 'runs');
let activeWorkflowPane = window.__automationInitialPane
    || (AUTOMATION_WORKFLOW_PANES.has(requestedWorkflowPane) ? requestedWorkflowPane
        : AUTOMATION_WORKFLOW_PANES.has(savedWorkflowPane) ? savedWorkflowPane : 'runs');
if (activeWorkflowPane === 'events') activeWorkflowPane = 'runs';
let toastTimer = null;
let atsWorkspaceContext = {};
let applyingWorkspaceContext = false;
let atsLocalWorkerId = String(
    (window.GmsWorkspace && typeof window.GmsWorkspace.localWorkerId === 'function' && window.GmsWorkspace.localWorkerId())
    || (window.__GMS_BOOTSTRAP__ && window.__GMS_BOOTSTRAP__.localWorkerId)
    || ''
);
let pendingBuildWorkspace = '';
let pendingBuildLunchTarget = '';
let workspaceDiscoveryRequest = 0;
let lunchDiscoveryRequest = 0;
let lunchOptionsContext = '';
let atsTimelineEvents = [];
let selectedRunTrace = null;
let buildLogRaw = '';
let lastPreflightSignature = '';
let lastPreflightData = null;
let atsTestPlans = [];
let atsPlanDraft = [];
let atsEditingPlan = null;
let atsPreparationOrder = [];
const atsHistoryViews = {};
for (const view of ['runs']) {
    let stored = {};
    try { stored = JSON.parse(window.gmsPrivateSessionStorage.getItem(`gms_automation_history_${view}`) || '{}') || {}; } catch (_) {}
    atsHistoryViews[view] = {
        query: String(stored.query || '').slice(0, 256),
        profile_id: String(stored.profile_id || '').slice(0, 256),
        worker_id: String(stored.worker_id || '').slice(0, 256),
        outcome: ['passed', 'failed', 'incomplete', 'unknown'].includes(stored.outcome) ? stored.outcome : '',
        reports_only: Boolean(stored.reports_only),
        limit: [25, 50, 100].includes(stored.limit) ? stored.limit : 25,
        cursors: [''], index: 0, nextCursor: '', hasMore: false,
    };
}

function isLocalAutomationWorker(workerId) {
    return !workerId || workerId === atsLocalWorkerId;
}

function workspaceDeviceSerial(value) {
    const text = String(value || '');
    const worker = selectedWorkerId();
    return !isLocalAutomationWorker(worker) && text.startsWith(`${worker}:`)
        ? text.slice(worker.length + 1) : text;
}
// 流水线阶段（顺序即推进顺序）
const PIPELINE_STAGES = [
    'queued', 'jenkins_queued', 'jenkins_building', 'artifact_ready', 'artifact_fetching',
    'waiting_device', 'device_locked', 'flashing', 'flash_completed',
    'aoa_recovering', 'post_flash_verifying', 'flash_verified', 'gsi_flashing', 'gsi_verifying', 'bootloader_preparing', 'bootloader_verifying', 'wifi_connecting',
    'testing', 'test_running', 'report_collecting', 'analyzing', 'reporting', 'completed',
];
const STAGE_LABELS_ZH = {
    queued: '排队', jenkins_queued: '构建排队', jenkins_building: '编译中',
    artifact_fetching: '固件下载中',
    artifact_ready: '固件就绪', waiting_device: '等待设备', device_locked: '设备已锁',
    flashing: '刷机中', flash_completed: '刷机完成', aoa_recovering: '恢复 USB 调试',
    gsi_flashing: 'GSI 镜像烧写中', gsi_verifying: 'GSI 版本校验中', bootloader_preparing: 'Bootloader 准备中', bootloader_verifying: 'Bootloader 校验中',
    post_flash_verifying: '固件校验中', flash_verified: '固件已校验', wifi_connecting: '连接并验证 Wi-Fi', testing: '启动测试', test_running: '测试中',
    report_collecting: '收集报告', analyzing: '分析中', reporting: '上报中', completed: '完成',
};
const TERMINAL_STATUSES = new Set([
    'completed', 'cancelled', 'failed', 'jenkins_failed', 'artifact_missing',
    'flash_failed', 'aoa_failed', 'wifi_failed', 'test_failed', 'analysis_failed', 'reporting_failed',
]);
const FAILURE_STATUSES = new Set([
    'failed', 'jenkins_failed', 'artifact_missing', 'flash_failed', 'aoa_failed', 'wifi_failed',
    'test_failed', 'analysis_failed', 'reporting_failed',
]);
// 失败状态 → 对应失败阶段的索引（用于进度条标红定位）
const FAILURE_STAGE_INDEX = {
    jenkins_failed: PIPELINE_STAGES.indexOf('jenkins_building'),
    artifact_missing: PIPELINE_STAGES.indexOf('artifact_ready'),
    flash_failed: PIPELINE_STAGES.indexOf('post_flash_verifying'),
    aoa_failed: PIPELINE_STAGES.indexOf('aoa_recovering'),
    wifi_failed: PIPELINE_STAGES.indexOf('wifi_connecting'),
    test_failed: PIPELINE_STAGES.indexOf('test_running'),
    analysis_failed: PIPELINE_STAGES.indexOf('analyzing'),
    reporting_failed: PIPELINE_STAGES.indexOf('reporting'),
};
const STATUS_LABELS_ZH = {
    online: '在线', offline: '离线', busy: '忙碌', draining: '停止派发',
    available: '可用', allocated: '已分配', reserved: '已预留',
    external_busy: '外部占用', unauthorized: '未授权', unknown: '未知',
    fastboot: 'Fastboot',
    created: '已创建', queued: '排队', running: '运行中',
    stopping: '停止后续中',
    jenkins_queued: '构建排队',
    jenkins_building: '编译中', artifact_ready: '固件就绪',
    artifact_fetching: '固件下载中',
    waiting_device: '等待设备', device_locked: '设备已锁',
    flashing: '刷机中', flash_completed: '刷机完成', aoa_recovering: '恢复 USB 调试',
    gsi_flashing: 'GSI 镜像烧写中', gsi_verifying: 'GSI 版本校验中', bootloader_preparing: 'Bootloader 准备中', bootloader_verifying: 'Bootloader 校验中',
    post_flash_verifying: '固件校验中', flash_verified: '固件已校验',
    wifi_connecting: '连接 Wi-Fi',
    flash_firmware: '固件烧写', flash_gsi: 'GSI 烧写', aoa_sequence: 'AOA 恢复',
    device_action: '设备操作', lock_bootloader: 'Bootloader 锁定', unlock_bootloader: 'Bootloader 解锁',
    connect_wifi: 'Wi-Fi 连接',
    recovery: '租约恢复', resource_cleanup: '资源清理', transition: '状态流转', poll: '阶段轮询',
    testing: '启动测试', test_running: '测试中',
    report_collecting: '收集报告', analyzing: '分析中',
    reporting: '上报中', completed: '完成', cancelled: '已取消',
    failed: '失败', jenkins_failed: '构建失败',
    artifact_missing: '固件缺失', flash_failed: '刷机失败', aoa_failed: 'USB 调试恢复失败', wifi_failed: 'Wi-Fi 验证失败',
    test_failed: '测试失败', analysis_failed: '分析失败',
    reporting_failed: '上报失败',
};
const TEST_TYPE_OPTIONS = ['CTS', 'CTS-ON-GSI', 'GTS', 'GTS-ROOT', 'GTS-INTERACTIVE', 'STS', 'VTS', 'APTS'];

function normalizeTestType(testType) {
    const normalized = String(testType || '').trim().toUpperCase();
    return normalized === 'GSI' ? 'CTS-ON-GSI' : normalized;
}

function suiteTypeForTest(testType) {
    const normalized = normalizeTestType(testType);
    if (normalized === 'CTS-ON-GSI') return 'CTS';
    if (normalized === 'GTS-ROOT' || normalized === 'GTS-INTERACTIVE' || normalized === 'APTS') return 'GTS';
    return normalized;
}

function suiteVersionParts(value) {
    const text = String(value || '');
    const match = text.match(/(\d+(?:\.\d+)*)(?:[_-][rR](\d+))?/);
    return {
        main: match ? match[1].split('.').map(Number) : [0],
        revision: match ? Number(match[2] || 0) : 0,
    };
}

function compareSuitesNewest(first, second) {
    const a = suiteVersionParts(first.version || first.suite_version || first.tools_path);
    const b = suiteVersionParts(second.version || second.suite_version || second.tools_path);
    const length = Math.max(a.main.length, b.main.length);
    for (let index = 0; index < length; index += 1) {
        const difference = (b.main[index] || 0) - (a.main[index] || 0);
        if (difference) return difference;
    }
    return b.revision - a.revision;
}

function qs(id) { return document.getElementById(id); }
function automationStatusTone(value) {
    const status = String(value || 'unknown');
    if (['online', 'available', 'completed', 'artifact_ready', 'flash_completed', 'flash_verified'].includes(status)) return 'is-success';
    if (['offline', 'unauthorized', 'artifact_missing', 'failed'].includes(status) || status.endsWith('_failed')) return 'is-danger';
    if (['created', 'fastboot', 'report_collecting', 'reporting'].includes(status)) return 'is-info';
    if (['unknown', 'cancelled'].includes(status)) return '';
    return Object.prototype.hasOwnProperty.call(STATUS_LABELS_ZH, status) ? 'is-warning' : '';
}
function statusLabel(value) {
    const status = String(value || 'unknown');
    return STATUS_LABELS_ZH[status] || status;
}
function syncAutomationOverlayState() {
    const hasOverlay = Boolean(
        document.querySelector('.password-backdrop, .modal.show')
    );
    document.body.classList.toggle('overlay-open', hasOverlay);
}
const esc = escapeHtml;

function inferToastType(message) {
    const text = String(message || '');
    if (/失败|错误|无效|不可用|异常|未通过|不存在|冲突|超限|无权/.test(text)) return 'error';
    if (/请先|请选择|请输入|请等待|限制|仅支持|不能|须配置|提醒|注意/.test(text)) return 'warning';
    if (/已刷新|已保存|已创建|已启动|已复制|已添加|已移除|已清除|已恢复|已暂停|已启用|已导出|已导入|完成|成功/.test(text)) return 'success';
    return 'info';
}
function toast(message, type) {
    const text = String(message || '').slice(0, 600);
    if (!text) return;
    const resolvedType = type || inferToastType(text);
    try {
        if (window.parent && window.parent !== window && typeof window.parent.showToast === 'function') {
            window.parent.showToast(text, resolvedType);
            return;
        }
    } catch (_) {}
    const el = qs('automation-toast');
    if (!el) return;
    el.textContent = text;
    el.className = `toast ${resolvedType} show`;
    if (toastTimer) toastTimer();
    toastTimer = window.GmsResources.timeout(() => {
        toastTimer = null;
        el.classList.remove('show');
    }, 4200);
}
function compactTime(value) {
    return value ? formatLocalTimestamp(value, {fallback: '—'}) : '—';
}
function formatDevices(value, workerId = '') {
    if (!value) return '-';
    try {
        const parsed = typeof value === 'string' ? JSON.parse(value) : value;
        const items = Array.isArray(parsed) ? parsed : [parsed];
        const serials = items.map(item => {
            if (typeof item === 'string') return item;
            return item.serial || item.device_id || item.serial_no || '';
        }).filter(Boolean);
        const prefix = workerId ? workerId + ':' : '';
        const display = serials.map(serial => prefix && typeof serial === 'string' && serial.startsWith(prefix) ? serial.slice(prefix.length) : serial);
        return display.length ? display.join(', ') : String(value);
    } catch (_) {
        return String(value);
    }
}
function atsRunNavigationContext(run) {
    return {
        scope_mode: 'cluster',
        worker_id: run.worker_id || atsLocalWorkerId,
        cluster_job_id: run.cluster_job_id || '',
        attempt_id: run.attempt_id || '',
        automation_run_id: run.id,
        report_id: run.report_id || '',
        report_timestamp: run.report_timestamp || '',
        artifact_id: '',
        gerrit_change_id: run.gerrit_change_id || '',
        gerrit_patchset: run.gerrit_patchset || '',
        redmine_issue_id: run.redmine_issue_id || '',
        origin_page: 'automation',
    };
}
async function resolveReportRun(runId, {signal} = {}) {
    try {
        const run = await api('/api/automation/runs/' + encodeURIComponent(runId), {signal});
        if (signal?.aborted) return null;
        if (run?.id !== runId) throw new Error('返回的自动化运行与目标不匹配');
        return run;
    } catch (error) {
        if (!signal?.aborted) toast(error.message);
        return null;
    }
}
async function openRunReport(event, runId) {
    event?.stopPropagation?.();
    const run = await resolveReportRun(runId);
    if (!run?.report_timestamp) return;
    window.GmsEmbeddedWorkspace?.navigate('reports', atsRunNavigationContext(run));
}
