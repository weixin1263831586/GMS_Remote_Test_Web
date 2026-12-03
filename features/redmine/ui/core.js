// Redmine core; loaded by page.html in dependency order.

function scrollToSection(id) {
  var el = document.getElementById(id);
  if (!el) return;
  var header = document.querySelector('header');
  var offset = (header ? header.getBoundingClientRect().height : 0) + 14;
  var top = el.getBoundingClientRect().top + window.pageYOffset - offset;
  window.scrollTo({top: Math.max(0, top), behavior: 'smooth'});
}
let currentTab = 'stats';
let currentPage = 1;
const pageSize = 15;
let currentRunId = '';
let statsUserInitialized = false;
let statsConfig = {stale_days: 20, window_days: 60, cache_ttl: 600, freshness_days: 180, redmine: {base_url: ''}, dashboard: {profiles: [], defaults: {list_limit: 50, issue_limit: 500}}};
let departmentProfileId = '';
let projectProfileId = '';
const redmineDashboardRequestGeneration = {department: 0, stats: 0, project: 0};
// 趋势明细点击上下文：当前看板作用的指派人姓名列表（个人=[name]，部门=全员）
let redmineTrendNames = [];
function updateRedmineTrendNames(selectedName, meta) {
  if (selectedName) {
    redmineTrendNames = [selectedName];
    return;
  }
  redmineTrendNames = ((meta || {}).owner_names || []).map(function(name) {
    return String(name || '').trim();
  }).filter(Boolean);
}
let pendingDepartmentTargetSelect = '';
let pendingTrendChartKey = '';
let projectOpenOnly = false;
let redmineWorkspaceContext = {};
let pendingWorkspaceIssueId = '';

function getSelectedStatsAssignee() {
  var input = document.getElementById('syncAssigneeInput');
  var explicit = input ? String(input.value || '').trim() : '';
  if (explicit) return explicit;
  if (currentTab !== 'stats') return '';
  var select = document.getElementById('statsUserSelect');
  var selected = select ? String(select.value || '').trim() : '';
  if (selected && selected !== '加载中...') return selected;
  try {
    return (new URLSearchParams(window.location.search).get('name') || '').trim();
  } catch (_) {
    return '';
  }
}

// ---- Load stats config from backend (cached 60s) ----
let _statsConfigCacheTs = 0;
async function loadStatsConfig() {
  if (statsConfig.stale_days && Date.now() - _statsConfigCacheTs < 60000) return;
  try {
    statsConfig = await api('/api/redmine-agent/config/stats');
    _statsConfigCacheTs = Date.now();
  } catch (_) {}
}

// ---- API helper ----
async function api(url, options) {
  const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store', ...(options || {})});
  const text = await r.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    throw new Error((r.status ? 'HTTP ' + r.status + ': ' : '') + (text || e.message).slice(0, 180));
  }
  if (!r.ok) {
    const detail = data.error || data.detail || ('HTTP ' + r.status);
    const error = new Error(r.status === 401 ? '登录状态已失效，请刷新后重新登录' : detail);
    error.status = r.status;
    throw error;
  }
  if (!data.success) throw new Error(data.error || '请求失败');
  return data.data || data;
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
// 数据区加载占位：超新星动画（.loading-orbit 舞台，样式见 loading-orbit.css）。
// stage=true 启用视口锚定舞台（.loading-orbit--stage，fixed 居中）。
function loadingOrbitHtml(text, stage) {
  return '<div class="loading-orbit' + (stage ? ' loading-orbit--stage' : '') + '" role="status" aria-label="' + esc(text) + '">'
    + '<div class="loading-orbit-bar" aria-hidden="true"></div>'
    + '<div class="loading-orbit-cards" aria-hidden="true">'
    + '<div class="loading-orbit-card"></div><div class="loading-orbit-card"></div>'
    + '<div class="loading-orbit-card"></div><div class="loading-orbit-card"></div></div>'
    + '<div class="loading-orbit-panels" aria-hidden="true">'
    + '<div class="loading-orbit-panel"></div><div class="loading-orbit-panel"></div></div>'
    + '<span class="loading-orbit-text">' + esc(text) + '</span></div>';
}
// 幂等写入：容器已渲染动画时只改文案、不重建 DOM（重复加载不重播动画）。
function setLoadingOrbit(box, text, stage) {
  if (!box) return false;
  var existing = box.querySelector(':scope > .loading-orbit');
  if (existing) {
    existing.classList.toggle('loading-orbit--stage', Boolean(stage));
    existing.setAttribute('aria-label', text);
    var label = existing.querySelector('.loading-orbit-text');
    if (label) label.textContent = text;
    return false;
  }
  box.innerHTML = loadingOrbitHtml(text, stage);
  return true;
}
function trunc(s, n) {
  s = String(s || '');
  return s.length > n ? s.slice(0, n) + '...' : s;
}
function redmineBaseUrl() {
  return String(((statsConfig.redmine || {}).base_url) || '').replace(new RegExp('/+$'), '');
}
function redmineIssueUrl(issueId) {
  return redmineBaseUrl() + '/issues/' + encodeURIComponent(String(issueId || '').trim());
}
function renderRedmineIssueLink(issueId, options) {
  const id = String(issueId || '').trim();
  if (!id) return '-';
  const opts = options || {};
  const label = opts.label || ('#' + id);
  const stop = opts.stopPropagation === false ? '' : ' data-click="_actStopPropagation" data-r0="event"';
  return '<a class="redmine-issue-link" data-redmine-issue-id="' + esc(id) + '" href="' + redmineIssueUrl(id) + '" target="_blank" rel="noopener"' + stop + '>' + esc(label) + '</a>';
}

function selectRedmineWorkspaceIssue(issueId) {
  const id = String(issueId || '').replace(/^#/, '').trim();
  if (!id) return;
  redmineWorkspaceContext = Object.assign({}, redmineWorkspaceContext, {redmine_issue_id: id});
  window.GmsEmbeddedWorkspace?.update({redmine_issue_id: id, origin_page: 'redmine'});
}

function navigateFromRedmineIssue(page, issueId) {
  const id = String(issueId || '').replace(/^#/, '').trim();
  selectRedmineWorkspaceIssue(id);
  window.GmsEmbeddedWorkspace?.navigate(page, {redmine_issue_id: id, origin_page: 'redmine'});
}

async function applyRedmineWorkspaceContext(next, navigate) {
  redmineWorkspaceContext = Object.assign({}, redmineWorkspaceContext, next || {});
  const issueId = String(redmineWorkspaceContext.redmine_issue_id || '').replace(/^#/, '').trim();
  if (!navigate || !issueId || pendingWorkspaceIssueId === issueId) return;
  pendingWorkspaceIssueId = issueId;
  const input = document.getElementById('searchInput');
  if (input) input.value = issueId;
  switchTab('issues');
  try {
    await smartSearch();
    const card = document.querySelector(`.issue-card[data-issue-id="${CSS.escape(issueId)}"]`);
    if (card) card.scrollIntoView({behavior: 'smooth', block: 'start'});
  } finally {
    pendingWorkspaceIssueId = '';
  }
}
function renderRedmineIssueLinks(issueIds, options) {
  const ids = (issueIds || []).map(function(id) { return String(id || '').trim(); }).filter(Boolean);
  return ids.length ? ids.map(function(id) { return renderRedmineIssueLink(id, options); }).join(' ') : '-';
}
function linkifyRedmineIssueRefs(escapedText, options) {
  return String(escapedText || '').replace(/(^|[^\w/])#(\d{5,})\b/g, function(_, prefix, id) {
    return prefix + renderRedmineIssueLink(id, options);
  });
}
function redmineIssueAttachmentsUrl(issueId) {
  return redmineIssueUrl(issueId) + '#attachments';
}
function redmineIssueUrls(items) {
  return (items || []).map(function(item) { return item.issue_id || ''; }).filter(Boolean).map(redmineIssueUrl);
}
function formatBytes(bytes) {
  var n = Number(bytes || 0);
  if (!n) return '';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(n >= 100 * 1024 ? 0 : 1) + ' KB';
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}
function departmentProfiles() {
  return ((statsConfig.dashboard || {}).profiles || []);
}
function projectProfiles() {
  return ((statsConfig.dashboard || {}).project_profiles || []);
}
function departmentOptionsHtml(selectedId, includeAll) {
  var profiles = departmentProfiles().filter(function(item) { return includeAll || item.id !== 'all'; });
  return profiles.map(function(item) {
    var selected = item.id === selectedId ? ' selected' : '';
    return '<option value="' + esc(item.id || '') + '"' + selected + '>' + esc(item.name || item.id || '-') + '</option>';
  }).join('');
}
function projectOptionsHtml(selectedId) {
  return projectProfiles().map(function(item) {
    var selected = item.id === selectedId ? ' selected' : '';
    return '<option value="' + esc(item.id || '') + '"' + selected + '>' + esc(item.name || item.project_id || '-') + '</option>';
  }).join('');
}

// ---- Tab switching ----
function syncDailyBriefStickyTop() {
  // 区块工具栏（「Redmine 单号分析」/「每日晨报 · 待回复事项」）吸附点 =
  // 真实页头（tabs+筛选行）的实测高度；页头 sticky/fixed 在视口顶部，
  // 窄屏换行变高时 resize 后重算。
  var header = document.querySelector('body > header');
  var top = header ? Math.ceil(header.getBoundingClientRect().height) : 44;
  document.querySelectorAll('.daily-brief-card').forEach(function (card) {
    card.style.setProperty('--daily-brief-sticky-top', top + 'px');
  });
}

function switchTab(tab, force) {
  var target = document.getElementById('tab-' + tab) ? tab : 'stats';
  currentTab = target;
  updateRedmineToolbar();
  if (target === 'daily-brief') syncDailyBriefStickyTop();
  try { window.sessionStorage.setItem('redmineLastTab', target); } catch(_) {}
  var url = new URL(window.location.href);
  if (target === 'stats') url.searchParams.delete('tab');
  else url.searchParams.set('tab', target);
  window.history.replaceState({}, '', url.toString());
  document.querySelectorAll('.tab').forEach(t => {
    var active = t.dataset.tab === target;
    t.classList.toggle('active', active);
    t.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.querySelectorAll('.tab-content').forEach(t => t.classList.toggle('active', t.id === 'tab-' + target));
  if (target === 'issues') return loadIssues();
  if (target === 'cases') return loadCases();
  if (target === 'runs') return loadRuns();
  if (target === 'department') return loadDepartmentOverdue(false);
  if (target === 'project') return loadProjectDashboard(false);
  if (target === 'daily-brief') {
    loadSingleIssueDevices();
    return loadDailyBrief();
  }  if (target === 'stats') return loadStatistics(force === true);
  return Promise.resolve();
}

// ARIA tablist 方向键导航：Home/End 跳转，←/→ 移动焦点并激活目标页签
// （roving tabindex 简化版：页签是真实 <button>，Tab 键天然可达）。
function redmineTabKeydown(event) {
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.tab'));
  if (!tabs.length) return;
  var index = tabs.indexOf(document.activeElement);
  if (index === -1) return;
  var next = null;
  if (event.key === 'ArrowLeft') next = tabs[(index - 1 + tabs.length) % tabs.length];
  else if (event.key === 'ArrowRight') next = tabs[(index + 1) % tabs.length];
  else if (event.key === 'Home') next = tabs[0];
  else if (event.key === 'End') next = tabs[tabs.length - 1];
  if (!next) return;
  event.preventDefault();
  next.focus();
  if (next.dataset.tab !== currentTab) switchTab(next.dataset.tab);
}

function updateRedmineToolbar() {
  var filters = document.getElementById('issuesToolbarFilters');
  var statsToolbar = document.getElementById('statsToolbar');
  var action = document.getElementById('scanBtn');
  var refresh = document.getElementById('refreshBtn');
  var isIssues = currentTab === 'issues';
  var isAnalysisTab = ['issues', 'cases', 'runs'].includes(currentTab);
  var isStatsTab = ['stats', 'department'].includes(currentTab);

  if (filters) {
    filters.hidden = !isIssues;
    filters.setAttribute('aria-hidden', String(!isIssues));
  }
  if (statsToolbar) {
    // 个人/部门看板的统计身份与部门选择控件随 Tab 显示（内容区不再保留）。
    statsToolbar.hidden = !isStatsTab;
    statsToolbar.setAttribute('aria-hidden', String(!isStatsTab));
  }
  if (action) {
    action.hidden = !isAnalysisTab;
    action.setAttribute('aria-hidden', String(!isAnalysisTab));
    if (action.getAttribute('aria-busy') !== 'true') {
      action.disabled = false;
      action.title = '';
      if (currentTab === 'cases') {
        action.textContent = '导入';
        action.title = '批量导入工单并进行结构化分析';
      } else {
        action.textContent = '扫描';
        action.title = currentTab === 'runs'
          ? '扫描最近 48 小时工单并生成扫描记录'
          : '扫描最近 48 小时工单并更新工单分析';
      }
    }
  }
  if (refresh) {
    refresh.title = currentTab === 'daily-brief'
      ? '只刷新每日晨报展示，不启动新的 AI 分析'
      : '绕过缓存，重新加载当前页面数据';
  }
}

async function runRedmineContextAction() {
  if (currentTab === 'cases') return showBatchImportModal();
  return startScan();
}

function withRefreshButtonBusy(task) {
  return withActionButtonBusy(document.getElementById('refreshBtn'), '刷新中', task);
}

async function reloadCurrentTabView() {
  if (currentTab === 'issues') await loadIssues();
  else if (currentTab === 'runs') await loadRuns();
  else if (currentTab === 'cases') await loadCases();
  else if (currentTab === 'department') await loadDepartmentOverdue(true);
  else if (currentTab === 'project') await loadProjectDashboard(true);
  else if (currentTab === 'daily-brief') await loadDailyBrief();
  else await loadStatistics(true);
}

async function refreshCurrentTab() {
  await withRefreshButtonBusy(async function() {
    if (currentTab === 'issues') {
      await refreshRedmineSnapshots();
      await loadIssues();
    } else if (currentTab === 'runs') {
      await refreshRedmineSnapshots();
      await loadRuns();
    } else if (currentTab === 'cases') {
      await loadCases();
    } else if (currentTab === 'department') {
      await loadDepartmentOverdue(true);
    } else if (currentTab === 'project') {
      await loadProjectDashboard(true);
    } else if (currentTab === 'daily-brief') {
      // 先同步 Redmine 最新标题（subject 在分析入队时冻结，改标题后本地
      // 不会自动跟随），再重拉晨报与单号分析历史。
      try {
        var synced = await api('/api/redmine-agent/daily-brief/sync-subjects', {method: 'POST'}) || {};
        var renamed = (synced.issues || []).length;
        if (renamed) notifyUser('标题已同步', renamed + ' 个单号的 Redmine 标题已更新', 'success');
      } catch (_) { /* 标题同步失败不阻断刷新 */ }
      await loadDailyBrief();
    } else {
      await loadStatistics(true);
    }
  });
}

async function refreshRedmineSnapshots() {
  const assignee = getSelectedStatsAssignee();
  const params = new URLSearchParams({max_analyze: '0'});
  if (assignee) params.set('assignee_name', assignee);
  const started = await api(`/api/redmine-agent/sync?${params}`, {method:'POST'});
  await waitForRun(started.run_id, '刷新', {reload: false});
}

async function initStatsUserSelect() {
  if (statsUserInitialized) return;
  statsUserInitialized = true;
  var select = document.getElementById('statsUserSelect');
  if (!select) return;
  try {
    var data = await api('/api/redmine-agent/users');
    var items = (data.items || []).slice().sort(function(a, b) { return (a.name || '').localeCompare(b.name || ''); });
    select.innerHTML = items.map(function(item) {
      var name = item.name || '';
      return '<option value="' + esc(name) + '">' + esc(name) + '</option>';
    }).join('');
    // 默认选中当前登录用户：优先 URL 上的 name，否则用后端返回的 current_name。
    var q = new URLSearchParams(window.location.search);
    var name = q.get('name') || data.current_name || '';
    if (name) select.value = name;
  } catch (_) {}
}

async function onStatsUserChange() {
  var select = document.getElementById('statsUserSelect');
  var name = select ? select.value : '';
  var url = new URL(window.location.href);
  if (name) url.searchParams.set('name', name);
  else url.searchParams.delete('name');
  url.searchParams.set('tab', 'stats');
  window.history.replaceState({}, '', url.toString());
  if (select) select.disabled = true;
  try {
    // 切换统计身份强制绕过缓存重拉（refresh=true），刷新按钮同步进入
    // 刷新中状态，避免旧身份的数据滞留成「切换未生效」的错觉。
    await withRefreshButtonBusy(function() { return loadStatistics(true); });
  } finally {
    if (select) select.disabled = false;
  }
}

// ---- Shared modal helpers ----
// Modal 生命周期统一走共享控制器（web/static/js/embedded-ui/modal-controller.js）：
// 栈/z-index/inert/aria/Escape/backdrop/focus trap 单一所有者，页面只保留
// 全局函数别名——运行时冒烟测试与 data-click 契约依赖这些名字。
function showModal(id) {
  window.EmbeddedModalController.open(id);
}
function hideModal(id) {
  window.EmbeddedModalController.close(id);
}
function removeDynamicModal(id) {
  window.EmbeddedModalController.remove(id);
}
function showDailyBriefAnalysisModal(modal) {
  // The analysis reader should occupy exactly the Redmine content area below
  // the Tabs. Measure the live header because it wraps to two rows on narrow
  // viewports; a fixed 44px offset would overlap it in that state.
  var header = document.querySelector('body > header');
  modal.style.setProperty('--daily-brief-modal-top', (header ? Math.ceil(header.getBoundingClientRect().height) : 0) + 'px');
  var session = ModalLifecycle.findGroup('redmine-session-reader');
  if (session) removeDynamicModal(session.id);
  window.EmbeddedModalController.registerDynamic(modal, {
    group: 'redmine-analysis-reader',
    onClose: function () {
      if (typeof analysisTimelineState !== 'undefined' && analysisTimelineState.modalId === modal.id) {
        stopAnalysisTimelinePolling();
      }
    }
  });
}
function notifyUser(title, message, level) {
  level = level || 'info';
  try {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({type:'redmine-agent-notification', title:title, message:message, level:level}, window.location.origin);
    }
  } catch (_) {}
  var old = document.getElementById('redmine-local-toast');
  if (old) old.remove();
  var toast = document.createElement('div');
  toast.id = 'redmine-local-toast';
  toast.textContent = title + (message ? ': ' + message : '');
  toast.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:20000;max-width:min(460px,calc(100vw - 32px));padding:10px 12px;border-radius:6px;background:#111827;color:#f8fafc;border:1px solid #334155;box-shadow:0 8px 24px rgba(0,0,0,.28);font-size:var(--ui-type-size-small);overflow-wrap:anywhere;pointer-events:none;';
  document.body.appendChild(toast);
  setTimeout(function(){ if (toast.parentNode) toast.remove(); }, 3600);
}

async function confirmUserAction(title, message) {
  if (typeof window.parent?.showConfirmDialog === 'function') {
    return window.parent.showConfirmDialog(title, message);
  }
  return GmsDialogs.confirm(title, message);
}

function openRedmineReplyModal(issueId, replyText, meta) {
  issueId = String(issueId || '').trim();
  meta = meta || {};
  const group = 'redmine-reply:' + issueId;
  if (ModalLifecycle.findGroup(group)) return;
  const modalId = ModalLifecycle.nextId('redmineReplyModal');
  const issueInputId = modalId + '-issue';
  const replyTextId = modalId + '-reply';
  const fileInputId = modalId + '-files';
  const fileListId = modalId + '-file-list';
  const modal = document.createElement('div');
  modal.id = modalId;
  modal.className = 'modal';
  modal.innerHTML = `
    <div class="modal-content modal-l redmine-reply-modal tech-dialog tech-dialog--redmine-reply">${window.DialogFrameMarkup.perimeter}
      <div class="modal-header tech-dialog-header">${window.DialogFrameMarkup.headerRule}
        <div class="tech-title-group"><span class="tech-title-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#chart"></use></svg></span><span class="tech-title-divider" aria-hidden="true"></span><span class="modal-title">Redmine回复</span></div>
        <button type="button" class="modal-close" aria-label="关闭" data-click="removeDynamicModal" data-a0="${modalId}">&times;</button>
      </div>
      <div class="modal-body">
        ${meta.summaryHtml ? `<div class="muted">${meta.summaryHtml}</div>` : (meta.summary ? `<div class="muted">${esc(meta.summary)}</div>` : '')}
        <div>
          <label>Redmine Issue ID</label>
          <input type="text" id="${issueInputId}" data-redmine-issue-input value="${esc(issueId)}" placeholder="输入 Redmine Issue ID">
        </div>
        <div>
          <label>回复内容</label>
          <textarea id="${replyTextId}" data-redmine-reply-text rows="14" placeholder="输入回复内容...">${esc(replyText || '')}</textarea>
        </div>
        <div>
          <label>📎 附件</label>
          <input type="file" id="${fileInputId}" data-redmine-files multiple style="display:none" data-change="updateRedmineReplyFileList" data-a0="${fileInputId}" data-a1="${fileListId}">
          <div id="${fileInputId}-drop" class="redmine-reply-drop tech-upload-zone" role="button" tabindex="0" data-keydown="_actClickById" data-key="13,32" data-prevent data-click="_actClickById" data-a0="${fileInputId}">拖拽文件到此处，或点击选择文件</div>
          <div id="${fileListId}" class="redmine-reply-file-list"></div>
        </div>
        <div class="modal-buttons tech-dialog-actions"><span class="tech-footer-decoration" aria-hidden="true"></span>
          <button class="secondary" data-click="removeDynamicModal" data-a0="${modalId}">取消</button>
          <button data-click="confirmAndSendRedmineReply" data-a0="${modalId}">确认并发送</button>
        </div>
      </div>
    </div>`;
  window.EmbeddedModalController.registerDynamic(modal, {group});
  const drop = document.getElementById(fileInputId + '-drop');
  if (drop) {
    drop.addEventListener('dragover', function(e) { e.preventDefault(); drop.classList.add('drag-over'); });
    drop.addEventListener('dragleave', function(e) { e.preventDefault(); drop.classList.remove('drag-over'); });
    drop.addEventListener('drop', function(e) {
      e.preventDefault();
      drop.classList.remove('drag-over');
      if (!e.dataTransfer || !e.dataTransfer.files || !e.dataTransfer.files.length) return;
      const input = document.getElementById(fileInputId);
      const dt = new DataTransfer();
      Array.from(input.files || []).forEach(function(file) { dt.items.add(file); });
      Array.from(e.dataTransfer.files || []).forEach(function(file) { dt.items.add(file); });
      input.files = dt.files;
      updateRedmineReplyFileList(fileInputId, fileListId);
    });
  }
  const area = document.getElementById(replyTextId);
  if (area) area.focus();
}

function updateRedmineReplyFileList(fileInputId, fileListId) {
  const input = document.getElementById(fileInputId);
  const box = document.getElementById(fileListId);
  if (!input || !box) return;
  const files = Array.from(input.files || []);
  if (!files.length) { box.innerHTML = ''; return; }
  box.innerHTML = files.map(function(file, idx) {
    return `<div class="redmine-reply-file"><span>📎 ${esc(file.name)} <span class="muted">(${formatBytes(file.size) || '0 B'})</span></span><button type="button" data-click="removeRedmineReplyFile" data-a0="${fileInputId}" data-a1="${fileListId}" data-a2="${idx}">移除</button></div>`;
  }).join('');
}

function removeRedmineReplyFile(fileInputId, fileListId, index) {
  const input = document.getElementById(fileInputId);
  if (!input) return;
  const dt = new DataTransfer();
  Array.from(input.files || []).forEach(function(file, idx) {
    if (idx !== index) dt.items.add(file);
  });
  input.files = dt.files;
  updateRedmineReplyFileList(fileInputId, fileListId);
}

async function confirmAndSendRedmineReply(modalId) {
  const modal = document.getElementById(modalId);
  const issueId = (modal && modal.querySelector('[data-redmine-issue-input]') ? modal.querySelector('[data-redmine-issue-input]').value : '').trim();
  const replyText = (modal && modal.querySelector('[data-redmine-reply-text]') ? modal.querySelector('[data-redmine-reply-text]').value : '').trim();
  const fileInput = modal ? modal.querySelector('[data-redmine-files]') : null;
  if (!issueId) { notifyUser('缺少 Issue ID', '请输入 Redmine Issue ID', 'error'); return; }
  if (!replyText) { notifyUser('回复为空', '请填写回复内容', 'error'); return; }
  const formData = new FormData();
  formData.append('issue_id', issueId);
  formData.append('reply_text', replyText);
  Array.from((fileInput && fileInput.files) || []).forEach(function(file) { formData.append('files', file); });
  const sendBtn = modal ? modal.querySelector('.modal-buttons button:last-child') : null;
  if (sendBtn) { sendBtn.disabled = true; sendBtn.textContent = '发送中...'; }
  try {
    const data = await api('/api/redmine/reply', {method:'POST', body: formData});
    notifyUser('已发送', (data && data.message) || ('回复已发送到 Redmine #' + issueId));
    removeDynamicModal(modalId);
  } catch (e) {
    notifyUser('发送失败', e.message, 'error');
    if (sendBtn) { sendBtn.disabled = false; sendBtn.textContent = '确认并发送'; }
  }
}


// ---- Formatted content rendering ----
var _BT = String.fromCharCode(96);
var _F3 = _BT+_BT+_BT;
var _NL = String.fromCharCode(10);
var _HTML_RE = /<pre><code(?:\s+class="(\w*)")?\s*>([\s\S]*?)<\/code><\/pre>/g;

function _nl2br(s) { return s.replace(new RegExp(_NL, 'g'), '<br>'); }
function normalizeDisplayText(text) {
  return String(text == null ? '' : text).replace(/\\r\\n/g, _NL).replace(/\\n/g, _NL).replace(/\r\n/g, _NL);
}

function renderIssueRichText(text, defaultClass) {
  text = normalizeDisplayText(text);
  if (!text.trim()) return '<div class="muted">-</div>';
  return '<div class="' + (defaultClass || 'rich-field') + '">' + renderMarkdownDoc(text) + '</div>';
}

function renderFormattedContent(text, defaultClass) {
  if (!text) return '';
  text = normalizeDisplayText(text);
  var cls = defaultClass || 'field-content';
  var result = '';
  var parts = []; // {type:'text'|'code', content, lang}
  var lastIdx = 0;

  // 1. Extract HTML <pre><code class="lang">...</code></pre> blocks
  _HTML_RE.lastIndex = 0;
  var m;
  while ((m = _HTML_RE.exec(text)) !== null) {
    if (m.index > lastIdx) parts.push({type:'text', content:text.slice(lastIdx, m.index), lang:''});
    parts.push({type:'code', content:m[2]||'', lang:(m[1]||'').toLowerCase()});
    lastIdx = _HTML_RE.lastIndex;
  }
  if (lastIdx < text.length) parts.push({type:'text', content:text.slice(lastIdx), lang:''});

  // Markdown fences use the common parser. Legacy HTML code and raw logs retain
  // their explicit business formatting path below.
  if (lastIdx === 0 && /^(?: {0,3})(?:`{3,}|~{3,})/m.test(text)) {
    return '<div class="' + cls + '">' + renderMarkdownDoc(text) + '</div>';
  }

  // 自动识别堆栈、命令和键值日志并格式化为代码块。
  if (!parts.length || (parts.length === 1 && parts[0].type === 'text')) {
    var raw = parts.length ? parts[0].content : text;
    var auto = _splitAutoCode(raw);
    if (auto.length > 1 || (auto.length === 1 && auto[0].type === 'code')) {
      parts = auto;
    }
  }

  // If still no blocks, return escaped text
  if (!parts.length) return _nl2br(linkifyRedmineIssueRefs(esc(text), {stopPropagation: false}));

  // 2. Render each part
  for (var i = 0; i < parts.length; i++) {
    var p = parts[i];
    if (p.type === 'text') {
      if (p.content.trim()) result += '<div class="' + cls + '">' + renderMarkdownDoc(p.content) + '</div>';
    } else {
      if (p.lang === 'diff') result += renderDiffBlock(p.content);
      else if (p.lang === 'shell' || p.lang === 'bash' || p.lang === 'sh') result += renderShellBlock(p.content);
      else result += renderGenericCodeBlock(p.content, p.lang);
    }
  }
  return result || _nl2br(linkifyRedmineIssueRefs(esc(text), {stopPropagation: false}));
}

// 将普通文本按可识别的代码行拆分为文本和代码段。
function _splitAutoCode(text) {
  text = String(text || '');
  if (!text.trim()) return [];
  var lines = text.split(_NL);
  var segments = [];
  var textBuf = [];
  var codeBuf = [];
  var inCode = false;

  function flush() {
    if (codeBuf.length) { segments.push({type:'code', content: codeBuf.join(_NL), lang: _guessCodeLang(codeBuf)}); codeBuf = []; }
    if (textBuf.length) { segments.push({type:'text', content: textBuf.join(_NL), lang:''}); textBuf = []; }
  }

  for (var i = 0; i < lines.length; i++) {
    var line = lines[i];
    var isCode = _isCodeLikeLine(line, lines, i);
    if (isCode && !inCode) { flush(); inCode = true; }
    else if (!isCode && inCode) {
      // Allow a single blank line inside a code run to continue it.
      if (line.trim() === '' && codeBuf.length && i + 1 < lines.length && _isCodeLikeLine(lines[i+1], lines, i+1)) {
        codeBuf.push(line); continue;
      }
      flush(); inCode = false;
    }
    if (inCode) codeBuf.push(line); else textBuf.push(line);
  }
  flush();
  return segments;
}

function _isCodeLikeLine(line, lines, idx) {
  var s = String(line || '');
  if (!s.trim()) return false;
  // 识别 Redmine 中粘贴的命令和 unified diff。
  if (/^\s*diff\s+--git\s+/.test(s)) return true;
  if (/^\s*index\s+[0-9a-f]+\.\.[0-9a-f]+/.test(s)) return true;
  if (/^\s*(---|\+\+\+)\s+[ab]\//.test(s)) return true;
  if (/^\s*@@\s+[-+0-9, ]+@@/.test(s)) return true;
  if (idx > 0 && (/^\s*[+-]/.test(s)) && lines && lines.slice(Math.max(0, idx - 6), idx).some(function(prev) {
    return /^\s*(diff\s+--git|---\s+[ab]\/|\+\+\+\s+[ab]\/|@@\s+)/.test(prev);
  })) return true;
  // Stack trace: "at com.foo.Bar.method(File.java:123)"
  if (/^\s*at\s+[\w.$]+\(/.test(s)) return true;
  // Caused by / Exception / Error
  if (/^\s*(Caused by:|Exception|Error|FATAL|AssertionFailedError)/.test(s)) return true;
  // File:line failure (gtest/vts): "path.cpp:123: Failure"
  if (/[\w./\\]+\.(cpp|java|kt|py|h|c|cc):\d+:\s*(Failure|error|FAIL)?/i.test(s)) return true;
  // Shell command prefixes
  if (/^\s*\$\s/.test(s)) return true;
  if (/^\s*(run\s+\w+|adb\s|fastboot\s|python\d?\s|git\s|make\s|cd\s)/.test(s)) return true;
  // Logcat / kernel log: "12-12 15:41:11.123 X/Tag( 123): ..."
  if (/^\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}/.test(s)) return true;
  if (/^\s*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s)) return true;
  // Test result lines: "[1/1] abc def TestRunner"
  if (/^\s*\[\d+\/\d+\]\s/.test(s)) return true;
  if (/\bFAILURE\b|\[\s*FAILED\s*\]|^\s*(Value of:|Actual:|Expected:)/i.test(s)) return true;
  // 混合代码时识别失败模块、用例和关键报错字段。
  return false;
}

function _guessCodeLang(codeLines) {
  var sample = (codeLines || []).slice(0, 16).join(_NL);
  if (/^\s*diff\s+--git\s+/m.test(sample) || /^---\s+[ab]\//m.test(sample) || /^\+\+\+\s+[ab]\//m.test(sample) || /^@@\s+/m.test(sample)) return 'diff';
  if (/^\s*\$\s/m.test(sample) || /^\s*(run|adb|fastboot|python|git|make|cd)\s/m.test(sample)) return 'shell';
  return '';
}

// Redmine-specific evidence and key/value decoration; Markdown syntax is parsed centrally.
function renderMarkdownDoc(text) {
  text = normalizeDisplayText(text);
  if (!text.trim()) return '';
  // Legacy HTML code wrappers contain literal logs, never executable markup.
  text = text.replace(_HTML_RE, (_, lang, code) => {
    const ticks = String.fromCharCode(96);
    let longest = 2;
    for (const run of code.match(/\x60+/g) || []) longest = Math.max(longest, run.length);
    const fence = ticks.repeat(longest + 1);
    return _NL + fence + (lang || '') + _NL + code + _NL + fence + _NL;
  });
  const fragment = GmsMarkdown.fragment(text, 'redmine');
  decorateRedmineClaims(fragment);
  decorateRedmineKeyValues(fragment);
  decorateRedmineReferences(fragment);
  return GmsMarkdown.serialize(fragment);
}

function decorateRedmineClaims(fragment) {
  for (const item of fragment.querySelectorAll('li')) {
    const body = item.firstElementChild?.tagName === 'P' ? item.firstElementChild : item;
    const first = body.firstChild;
    if (!first || first.nodeType !== Node.TEXT_NODE) continue;
    const claim = first.textContent.match(/^\[(事实|推断|待验证)\](?:\[([^\]]*)\])?\s*/);
    if (!claim) continue;
    const badge = document.createElement('span');
    badge.className = 'claim-badge ui-status claim-' + ({
      '事实': 'fact is-success', '推断': 'inference is-info', '待验证': 'unverified is-warning'
    })[claim[1]];
    badge.textContent = claim[1];
    const prefix = document.createDocumentFragment();
    prefix.append(badge, ' ');
    for (const ref of (claim[2] || '').split(',').map(value => value.trim()).filter(Boolean)) {
      const chip = document.createElement('span');
      chip.className = 'claim-ref';
      chip.textContent = ref;
      prefix.append(chip, ' ');
    }
    first.textContent = first.textContent.slice(claim[0].length);
    body.insertBefore(prefix, first);
  }
}

function decorateRedmineKeyValues(fragment) {
  // Retain the compact domain-specific presentation using parsed DOM nodes.
  for (const list of fragment.querySelectorAll('ul')) {
    const items = Array.from(list.children);
    if (!items.length || items.some(item => item.querySelector('ul,ol') ||
        item.querySelectorAll(':scope > p').length > 1)) continue;
    const rows = items.map(item => {
      const body = item.firstElementChild?.tagName === 'P' ? item.firstElementChild : item;
      if (body !== item && item.children.length !== 1) return null;
      const first = body.firstChild;
      if (first?.nodeName === 'STRONG' && first.nextSibling?.nodeType === Node.TEXT_NODE &&
          /^[:：]/.test(first.nextSibling.textContent)) return {body, label: first.textContent, first};
      const match = first?.nodeType === Node.TEXT_NODE && first.textContent.match(/^【([^】]+)】[:：]\s*/);
      return match ? {body, label: match[1], first, prefix: match[0]} : null;
    });
    if (rows.some(row => !row)) continue;
    const grid = document.createElement('div');
    grid.className = 'md-kv-list';
    for (const row of rows) {
      const line = document.createElement('div');
      line.className = 'md-kv-row';
      const key = document.createElement('b');
      key.textContent = row.label;
      const value = document.createElement('span');
      if (row.prefix) row.first.textContent = row.first.textContent.slice(row.prefix.length);
      else {
        row.first.nextSibling.textContent = row.first.nextSibling.textContent.replace(/^[:：]\s*/, '');
        row.first.remove();
      }
      value.append(...row.body.childNodes);
      line.append(key, value);
      grid.append(line);
    }
    list.replaceWith(grid);
  }
}

function decorateRedmineReferences(fragment) {
  const walker = document.createTreeWalker(fragment, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    if (node.parentElement?.closest('a,code,pre,.claim-ref,.claim-badge,.markdown-code-toolbar')) continue;
    const pattern = /(^|[^\w/])#(\d{5,})\b/g;
    let match, end = 0;
    const links = document.createDocumentFragment();
    while ((match = pattern.exec(node.textContent))) {
      const href = GmsMarkdown.safeHref(redmineIssueUrl(match[2]), {allowLocal: true});
      if (!href) continue;
      links.append(node.textContent.slice(end, match.index) + match[1]);
      const anchor = document.createElement('a');
      anchor.className = 'redmine-issue-link';
      anchor.dataset.redmineIssueId = match[2];
      anchor.href = href;
      anchor.target = '_blank';
      anchor.rel = 'noopener noreferrer';
      anchor.textContent = '#' + match[2];
      links.append(anchor);
      end = pattern.lastIndex;
    }
    if (end) { links.append(node.textContent.slice(end)); node.replaceWith(links); }
  }
}

function renderDiffBlock(code) {
  var lines = code.split(_NL).map(function(line) {
    var e = esc(line);
    if (line.startsWith('---') || line.startsWith('+++')) return '<span class="diff-header">' + e + '</span>';
    if (line.startsWith('@@')) return '<span class="diff-hunk">' + e + '</span>';
    if (line.startsWith('+')) return '<span class="diff-add">' + e + '</span>';
    if (line.startsWith('-')) return '<span class="diff-remove">' + e + '</span>';
    return e;
  }).join(_NL);
  return '<div class="code-block diff-block"><div class="code-block-lang">diff</div><pre><code>' + lines + '</code></pre><button class="copy-btn" data-click="copyCode" data-r0="el">复制</button></div>';
}
function renderShellBlock(code) {
  var lines = code.split(_NL).map(function(line) {
    var e = esc(line);
    if (/^\$\s/.test(line)) return '<span class="shell-cmd">' + e + '</span>';
    return e;
  }).join(_NL);
  return '<div class="code-block shell-block"><div class="code-block-lang">shell</div><pre><code>' + lines + '</code></pre><button class="copy-btn" data-click="copyCode" data-r0="el">复制</button></div>';
}
function renderGenericCodeBlock(code, lang) {
  var langLabel = lang || 'code';
  return '<div class="code-block"><div class="code-block-lang">' + esc(langLabel) + '</div><pre><code>' + esc(code) + '</code></pre><button class="copy-btn" data-click="copyCode" data-r0="el">复制</button></div>';
}
function copyCode(btn) {
  var code = btn.previousElementSibling.querySelector('code');
  navigator.clipboard.writeText(code.textContent).then(function() {
    btn.textContent = '已复制';
    setTimeout(function() { btn.textContent = '复制'; }, 1500);
  });
}
function copyText(text, btn) {
  navigator.clipboard.writeText(String(text || '')).then(function() {
    if (!btn) return;
    var old = btn.textContent;
    btn.textContent = '✓';
    setTimeout(function() { btn.textContent = old; }, 1500);
  });
}

// Shared diagnosis presentation for Daily Brief and single-issue analysis.
function dailyBriefEvidenceTag(evidenceStatus) {
  var status = String(evidenceStatus || '').trim();
  if (!status) return '';
  var text = ({
    succeeded: '实机取证成功',
    service_unavailable: '取证服务暂不可用',
    invalid_request: '取证请求无效',
    device_unavailable: '设备取证未完成',
    unavailable: '实机取证失败',
    collecting: '实机取证中',
    not_collected: '未执行实机取证'
  })[status] || '未执行实机取证';
  var evidenceClass = status === 'succeeded' ? 'evidence-ok'
    : (['service_unavailable', 'invalid_request', 'device_unavailable', 'unavailable'].includes(status)
      ? 'evidence-failed' : 'evidence-pending');
  return '<span class="' + evidenceClass + '">' + esc(text) + '</span>';
}

function dailyBriefEvidenceGateNotice(result) {
  var value = result && typeof result === 'object' ? result : {};
  if (!value.needs_human_review) return '';
  var gate = value.evidence_gate && typeof value.evidence_gate === 'object'
    ? value.evidence_gate : {};
  var findings = [];
  if (gate.attachments_checked === false) findings.push('附件尚未全部读取或校验');
  if (gate.history_search_required !== false && gate.history_checked !== true) {
    findings.push('相似历史工单检索未达到要求');
  }
  if (gate.source_evidence_required === true && gate.source_evidence_checked !== true) {
    findings.push('测试失败缺少可追溯的源码级证据');
  }
  if (!findings.length) findings.push('运行时证据校验尚未闭环');
  // 单行紧凑条:findings 内联,标题徽章已含「取证未闭环」,不再 <ul> 大块铺陈。
  return '<div class="daily-brief-warning daily-brief-gate-notice"><b>⚠️ 取证未闭环 · 仅供人工复核</b>'
    + '<span class="daily-brief-gate-findings">' + esc(findings.join('；')) + '</span></div>';
}

function dailyBriefSystemMetadata(result, extraChips) {
  var meta = result && result.report_metadata;
  var chips = String(extraChips || '');
  if (!meta || typeof meta !== 'object') {
    // 无元数据也要让质量徽章有处安放(与正文同一视觉行)。
    return chips ? '<div class="daily-brief-section"><div class="daily-brief-section-body daily-brief-meta-row">' + chips + '</div></div>' : '';
  }
  var source = meta.source === 'redmine_live' ? 'Redmine 实时校验' : '分析快照';
  var fields = [
    ['报告人', meta.author_name], ['当前负责人', meta.assigned_to_name],
    ['状态', meta.status_name], ['Redmine 更新时间', meta.updated_on],
    ['系统校验时间', meta.verified_at], ['数据来源', source]
  ].filter(function (item) { return String(item[1] || '').trim(); });
  return '<div class="daily-brief-section"><div class="daily-brief-section-body daily-brief-meta-row">'
    + fields.map(function (item) { return '<span class="daily-brief-meta-item"><b>'
      + esc(item[0]) + '</b> ' + esc(item[1]) + '</span>'; }).join('')
    + chips + '</div></div>';
}

function dailyBriefQualityChip(result) {
  var quality = String((result || {}).evidence_quality || '');
  if (!quality) return '';
  var label = ({ verified: '证据已验证', partial: '证据部分闭环', insufficient: '证据不足' })[quality] || quality;
  var cls = ({ verified: 'quality-verified', partial: 'quality-partial', insufficient: 'quality-insufficient' })[quality] || 'quality-partial';
  return '<span class="daily-brief-quality-chip ' + cls + '">' + esc(label) + '</span>';
}

function formatRedmineAnalysisTime(value, precision) {
  return formatLocalTimestamp(value, {precision: precision || 'second'});
}

function singleIssueAnalysisMeta(run, issue) {
  var timestamp = formatRedmineAnalysisTime(run.finished_at || run.started_at, 'minute');
  var tags = timestamp ? ['<span>分析时间 ' + esc(timestamp) + '</span>'] : [];
  var serial = String(run.device_serial || '').trim();
  if (serial) {
    tags.push('<span>设备 ' + esc(serial) + '</span>');
    tags.push(dailyBriefEvidenceTag(((issue.ai_execution || {}).device_evidence_status) || 'not_collected'));
  }
  return tags.join('');
}


function dailyBriefPolicyEvidence(result) {
  var checks = ((result || {}).evidence_gate || {}).official_reference_checks || [];
  var sources = {};
  checks.forEach(function (check) {
    ['web_documents', 'gms_requirements', 'owner_policy_imports'].forEach(function (key) {
      var source = (check.sources || {})[key];
      if (source) sources[key] = source;
    });
  });
  var keys = Object.keys(sources);
  if (!keys.length) return '';
  var labels = {web_documents: '公开 CDD / 技术规范', gms_requirements: 'Google GMS 政策', owner_policy_imports: '账号授权导入规范'};
  var statusLabels = {matched: '已召回候选条款', no_match: '未检索到候选', unavailable: '来源不可用', not_applicable: '未执行'};
  return '<div class="daily-brief-section"><div class="daily-brief-section-body">'
    + '<b>规范参考</b><div class="muted">核对条款的适用版本、设备类别和工单证据。</div>'
    + keys.map(function (key) {
      var source = sources[key];
      var refs = (source.references || []).filter(function (ref) {
        return /^(POL-|ref:gms-policy:|ref:owner-policy:)/.test(String(ref));
      });
      return '<div><b>' + esc(labels[key]) + '</b> · '
        + esc(statusLabels[source.status] || '状态未知') + ' · ' + esc(source.count || 0) + ' 条'
        + (refs.length ? '<div class="muted">' + esc(refs.join(' · ')) + '</div>' : '') + '</div>';
    }).join('') + '</div></div>';
}
