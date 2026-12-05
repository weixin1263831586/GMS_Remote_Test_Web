// Resolve the initial Gerrit tab on the parsed header before
// embedded-workspace.js reveals the frame; page.js consumes the same value.
// The HTML marks 个人看板 active so a plain F5 on another tab would paint the
// header with the wrong tab until the deferred page script corrects it.
(function () {
  const tabs = Array.from(document.querySelectorAll('header .workspace-tab[data-tab]'));
  if (!tabs.length) return;
  const names = tabs.map(tab => tab.dataset.tab);
  let initial = 'personal';
  try {
    const requested = new URLSearchParams(location.search).get('tab');
    // A hard refresh starts from the first tab; a plain reload restores the
    // last one, with an explicit URL tab taking precedence.
    initial = window.gmsForceFirstTab ? 'department'
      : (names.includes(requested) ? requested : null)
        || window.gmsPrivateSessionStorage.getItem('gerritCurrentTab') || 'personal';
  } catch (_error) { /* storage unavailable: fall back to the default tab */ }
  if (!names.includes(initial)) initial = 'personal';
  window.__gerritInitialTab = initial;
  // page.css-style first-paint rules show the matching panel until page.js
  // has moved the active classes.
  document.documentElement.dataset.gerritInitialTab = initial;
  tabs.forEach(tab => {
    const active = tab.dataset.tab === initial;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', active ? 'true' : 'false');
  });
})();
