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
  var observer = window.GmsResources.document.mutationObserver(function() {
    if (!document.querySelector('.modal.show') && !loading?.isConnected) {
      observer?.disconnect();
      closeView();
    }
  });
  window.GmsResources.listen(document, 'keydown', function(event) {
    if (event.key === 'Escape' && loading?.isConnected) closeView();
  });
  window.GmsResources.listen(window, 'pagehide', function() {
    observer?.disconnect();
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
  window.GmsResources.listen(document, 'click', function(event) {
    const link = event.target.closest('[data-redmine-issue-id]');
    if (link) selectRedmineWorkspaceIssue(link.dataset.redmineIssueId);
  });
  window.GmsResources.listen(window, 'gms:embedded-workspace', function(event) {
    applyRedmineWorkspaceContext(
      event.detail && event.detail.context || {},
      event.detail && event.detail.type === 'workspace-context-navigate'
    ).catch(function(error) { notifyUser('打开工单失败', error.message, 'error'); });
  });
  restoreRedmineProfileState();
  switchCaseView(caseView, {persist: false, load: false});
  // tab-boot.js already resolved and painted this tab on the header before
  // the frame was revealed; switchTab below makes the panes follow.
  var initialTab = window.__redmineInitialTab || 'stats';
  if (!document.getElementById('tab-' + initialTab)) initialTab = 'stats';
  var initialQuery = new URLSearchParams(window.location.search).get('issue') || new URLSearchParams(window.location.search).get('q') || '';
  if (initialQuery) {
    initialTab = 'issues';
    var searchInput = document.getElementById('searchInput');
    if (searchInput) searchInput.value = String(initialQuery).replace(/^#/, '');
  }
  var redmineInitialLoad = Promise.resolve(switchTab(initialTab));
  // switchTab has already moved the active classes; drop the first-paint
  // override now so a later tab switch is not pinned to the initial pane.
  delete document.documentElement.dataset.redmineInitialTab;
  redmineInitialLoad = redmineInitialLoad.then(function() {
    if (initialQuery && currentTab === 'issues') return smartSearch();
  });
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
    dailyBriefAutoPollTimer?.();
    dailyBriefAutoPollTimer = null;
    return;
  }
  redmineStatusRefreshInterval ??= window.gmsStartPolling(refreshRedmineAgentStatus, {interval: 10000, immediate: true});
  // A hidden iframe cancels view reads, not server-side analysis jobs.
  if (becameVisible) {
    Promise.resolve(switchTab(currentTab)).catch(function(error) {
      if (error.name !== 'AbortError') console.warn('[Redmine] Re-entry refresh failed:', error);
    });
  }
}
if (!redmineAnalysisOnly) {
  window.GmsResources.listen(window, 'gms:embedded-visibility', syncRedmineStatusRefresh);
  syncRedmineStatusRefresh();
}
// 窄屏页头（tabs+筛选行）换行变高后，晨报工具栏吸附点需要重算。
window.GmsResources.listen(window, 'resize', function () {
  if (currentTab === 'daily-brief') syncDailyBriefStickyTop();
});
