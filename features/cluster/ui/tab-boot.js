// Resolve the initial cluster tab before the first paint (CSP-safe script).
(function () {
  const activeKey = 'gms_cluster_active_tab';
  const saved = window.GmsPageRefresh.tabs.read(activeKey, 'dashboard') || '';
  const requested = new URLSearchParams(location.search).get('tab') || saved;
  const initial = requested === 'management' ? 'management' : 'dashboard';
  window.__clusterInitialTab = initial;
  document.documentElement.dataset.clusterInitialTab = initial;
  document.querySelectorAll('.dash-tab[data-dash-tab]').forEach(tab => {
    const active = tab.dataset.dashTab === initial;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
  });
  document.getElementById('cluster-search').hidden = initial !== 'management';
  document.getElementById('show-onboarding').hidden = initial !== 'management';
})();
