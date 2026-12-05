// Resolve the initial ATS pane on the parsed header before
// embedded-workspace.js reveals the frame; state.js consumes the same value.
// The HTML marks 任务运行 active so a plain F5 on 测试计划 would paint the
// header with the wrong tab until the deferred scripts correct it.
(function () {
  const tabs = Array.from(document.querySelectorAll('header .workflow-tab[data-workflow]'));
  if (!tabs.length) return;
  const panes = new Set(['create', 'runs', 'plans', 'build', 'events', 'ops']);
  const modalPanes = new Set(['create', 'events']);
  let initial = '';
  try {
    if (!window.gmsForceFirstTab) {
      const requested = new URLSearchParams(location.search).get('tab') || '';
      initial = panes.has(requested) ? requested : '';
      if (!initial) {
        const saved = window.gmsPrivateSessionStorage.getItem('gms_automation_workflow_pane') || '';
        initial = panes.has(saved) ? saved : '';
      }
    }
  } catch (_error) { /* storage unavailable: fall back to the default pane */ }
  if (!initial) initial = 'runs';
  if (initial === 'events') initial = 'runs';
  window.__automationInitialPane = initial;
  // Modal panes are opened by page.js once it runs; the first paint shows
  // their background pane, the same one switchWorkflowPane selects.
  const base = modalPanes.has(initial) ? 'runs' : initial;
  document.documentElement.dataset.automationInitialPane = base;
  const primary = base === 'plans' ? 'plans' : 'runs';
  tabs.forEach(tab => {
    const active = tab.dataset.workflow === primary;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
  });
})();
