// Redmine page; loaded by page.html in dependency order.
var redmineAnalysisOnly = new URLSearchParams(window.location.search).get('analysis_view') === '1';

async function openLinkedRedmineAnalysis(runId, issueId) {
  var payload = await api('/api/redmine-agent/daily-brief/runs/' + encodeURIComponent(runId)) || {};
  var run = payload.run || {};
  var issue = (payload.issues || []).find(function(item) { return Number(item.issue_id) === issueId; });
  if (String(run.run_id) !== runId || !issue) {
    throw new Error('分析任务不存在或当前账号无权访问。');
  }
  if (singleIssueAnalysisIsRunning(run, issue)) {
    showAnalysisTimelineModal(runId, issueId, { subject: issue.subject });
  } else {
    openSingleIssueReportModal({run: run, issues: [issue]}, false);
  }
}

async function initializeRedmineAnalysisView() {
  var query = new URLSearchParams(window.location.search);
  var runId = query.get('analysis_run_id');
  var issueId = Number(query.get('analysis_issue_id'));
  var loading = document.getElementById('redmine-analysis-loading');
  var closed = false;
  function closeView() {
    if (closed) return;
    closed = true;
    stopAnalysisTimelinePolling();
    if (window.parent !== window) {
      window.parent.postMessage({type: 'redmine-analysis-view-close'}, window.location.origin);
    }
  }
  // Closing a nested session/report switch must not close the whole viewer.
  var observer = new MutationObserver(function() {
    if (!document.querySelector('.modal.show') && !loading?.isConnected) {
      observer.disconnect();
      closeView();
    }
  });
  document.addEventListener('keydown', function(event) {
    if (event.key === 'Escape' && loading?.isConnected) closeView();
  });
  window.addEventListener('pagehide', function() {
    observer.disconnect();
    stopAnalysisTimelinePolling();
  }, {once: true});
  try {
    if (!runId || !Number.isSafeInteger(issueId) || issueId <= 0) throw new Error('分析任务标识无效。');
    await openLinkedRedmineAnalysis(runId, issueId);
    if (closed) {
      var reader = ModalLifecycle.findGroup('redmine-analysis-reader');
      if (reader) removeDynamicModal(reader.id);
      return;
    }
    loading?.remove();
    observer.observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['class']});
    // Reveal only after the original modal is laid out.
    requestAnimationFrame(function() {
      if (!closed && document.querySelector('.daily-brief-analysis-overlay.show') && window.parent !== window) {
        window.parent.postMessage({type: 'redmine-analysis-view-ready'}, window.location.origin);
      }
    });
  } catch (error) {
    notifyUser('无法打开分析', error.message || '请刷新后重试。', 'warning');
    closeView();
  }
}

if (redmineAnalysisOnly) {
  initializeRedmineAnalysisView();
} else {
  document.addEventListener('click', function(event) {
    const link = event.target.closest('[data-redmine-issue-id]');
    if (link) selectRedmineWorkspaceIssue(link.dataset.redmineIssueId);
  });
  window.addEventListener('gms:embedded-workspace', function(event) {
    applyRedmineWorkspaceContext(
      event.detail && event.detail.context || {},
      event.detail && event.detail.type === 'workspace-context-navigate'
    ).catch(function(error) { notifyUser('打开工单失败', error.message, 'error'); });
  });
  restoreRedmineProfileState();
  switchCaseView(caseView, {persist: false, load: false});
  var initialTab = new URLSearchParams(window.location.search).get('tab') || (window.sessionStorage.getItem('redmineLastTab') || 'stats');
  if (!document.getElementById('tab-' + initialTab)) initialTab = 'stats';
  var redmineInitialLoad = Promise.resolve(switchTab(initialTab));
  try {
    var initialQuery = new URLSearchParams(window.location.search).get('issue') || new URLSearchParams(window.location.search).get('q') || '';
    if (initialQuery) {
      var searchInput = document.getElementById('searchInput');
      if (searchInput) searchInput.value = String(initialQuery).replace(/^#/, '');
      redmineInitialLoad = Promise.resolve(switchTab('issues')).then(function() {
        return smartSearch();
      });
    }
  } catch (_) {}
  // switchTab has synchronously selected the tab, restored the toolbar and
  // mounted its loading state. Reveal the interactive layout independently
  // of the remote statistics/issue requests, as the cluster workspace does.
  window.GmsEmbeddedWorkspace?.markReady();
  window.GmsEmbeddedWorkspace.trackInitialData(redmineInitialLoad).catch(function(error) {
    console.warn('[Redmine] Initial data load failed:', error);
  });
}

// Auto-refresh status. Hidden iframe pages do not need to keep polling.
var redmineStatusRefreshInterval = null;
var redminePreviousVisible = null;
async function refreshRedmineAgentStatus(signal) {
  try {
    const status = await api('/api/redmine-agent/status', {signal});
    var btn = document.getElementById('scanBtn');
    if (status.running) {
      document.title = '⏳ RedmineAgent (运行中...)';
    } else {
      document.title = '🔧 RedmineAgent';
      if (btn && btn.disabled) btn.disabled = false;
      updateRedmineToolbar();
    }
  } catch (_) {}
}
function syncRedmineStatusRefresh(event) {
  var visible = event && event.detail && event.detail.visible;
  if (visible === undefined) {
    visible = window.GmsEmbeddedWorkspace && window.GmsEmbeddedWorkspace.isVisible
      ? window.GmsEmbeddedWorkspace.isVisible()
      : true;
  }
  var becameVisible = visible && redminePreviousVisible === false;
  redminePreviousVisible = visible;
  if (!visible) {
    redmineStatusRefreshInterval?.stop();
    redmineStatusRefreshInterval = null;
    clearTimeout(dailyBriefAutoPollTimer);
    dailyBriefAutoPollTimer = null;
    return;
  }
  redmineStatusRefreshInterval ??= window.gmsStartPolling(refreshRedmineAgentStatus, {interval: 10000, immediate: true});
  // The embedded iframe stays mounted across navigation. Refresh the
  // Daily Brief and standalone Agent analysis history on re-entry.
  if (becameVisible && currentTab === 'daily-brief') {
    loadDailyBrief().catch(function(error) {
      console.warn('[Redmine] Daily Brief re-entry refresh failed:', error);
    });
  }
}
if (!redmineAnalysisOnly) {
  window.addEventListener('gms:embedded-visibility', syncRedmineStatusRefresh);
  syncRedmineStatusRefresh();
}
// 窄屏页头（tabs+筛选行）换行变高后，晨报工具栏吸附点需要重算。
window.addEventListener('resize', function () {
  if (currentTab === 'daily-brief') syncDailyBriefStickyTop();
});
