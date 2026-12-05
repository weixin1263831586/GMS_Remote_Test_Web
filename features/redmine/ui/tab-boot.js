// Resolve the initial Redmine tab on the parsed header before
// embedded-workspace.js reveals the frame; page.js consumes the same value.
// The HTML marks 个人看板 active so a plain F5 on any other tab would paint
// the header with the wrong tab until the deferred page script corrects it.
(function () {
  const tabs = Array.from(document.querySelectorAll('header .workspace-tab[data-tab]'));
  if (!tabs.length) return;
  const names = tabs.map(tab => tab.dataset.tab);
  let initial = 'stats';
  try {
    const params = new URLSearchParams(location.search);
    // A hard refresh starts from the first tab; a plain reload restores the
    // last one. An issue/query deep link always opens the issue list.
    initial = window.gmsForceFirstTab ? 'department'
      : (params.get('tab') || window.gmsPrivateSessionStorage.getItem('redmineLastTab') || 'stats');
    if (!names.includes(initial)) initial = 'stats';
    if (params.get('issue') || params.get('q')) initial = 'issues';
  } catch (_error) { /* storage unavailable: fall back to the default tab */ }
  window.__redmineInitialTab = initial;
  // The panes are parsed after this script; page.css shows the matching one.
  document.documentElement.dataset.redmineInitialTab = initial;
  tabs.forEach(tab => {
    const active = tab.dataset.tab === initial;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', active ? 'true' : 'false');
  });
})();
