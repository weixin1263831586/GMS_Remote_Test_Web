// Resolve the initial cluster tab before the first paint (CSP-safe script).
(function () {
  const activeKey = 'gms_cluster_active_tab';
  let saved = '';
  try {
    if (window.gmsForceFirstTab) window.gmsPrivateSessionStorage.removeItem(activeKey);
    else saved = window.gmsPrivateSessionStorage.getItem(activeKey) || '';
  } catch (_error) { /* Storage unavailable: respect URL or default. */ }
  const requested = new URLSearchParams(location.search).get('tab') || saved;
  const initial = requested === 'management' ? 'management' : 'dashboard';
  window.__clusterInitialTab = initial;
  document.documentElement.dataset.clusterInitialTab = initial;
})();
