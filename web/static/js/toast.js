(() => {
  const durations = {success: 2000, info: 2500, warning: 3500, error: 5000};
  let timer, clearVisible;
  const reset = () => { timer?.(); timer = undefined; clearVisible?.(); clearVisible = undefined; };
  function present(hide, duration) {
    reset();
    clearVisible = hide;
    const done = () => { timer = undefined; clearVisible = undefined; hide(); };
    timer = window.GmsResources ? window.GmsResources.timeout(done, duration) : (id => () => clearTimeout(id))(setTimeout(done, duration));
  }
  window.showToast = (message, type = 'info') => {
    const resolvedType = type || 'info';
    try {
      if (window.parent !== window && typeof window.parent.showToast === 'function') {
        window.parent.showToast(message, resolvedType);
        return;
      }
    } catch (_) {}
    const toast = document.getElementById('toast');
    if (!toast) return;
    present(() => toast.classList.remove('show'), Number(toast.dataset.durationMs) || durations[resolvedType] || 3000);
    toast.textContent = message;
    toast.className = `toast ${resolvedType} show`;
  };
  window.publishWorkspaceNotification = (type, title, message, level, data) => {
    try {
      if (window.parent !== window) window.parent.postMessage({type, title, message, level, ...(data === undefined ? {} : {data})}, location.origin);
    } catch (_) {}
  };
  window.showDashboardToast = (title, message, level = 'info', {id, notificationType, data} = {}) => {
    window.publishWorkspaceNotification(notificationType, title, message, level, data);
    const lvl = level || 'info';
    const text = title + (message ? ': ' + message : '');
    try {
      if (window.parent !== window && typeof window.parent.showToast === 'function') {
        window.parent.showToast(text, lvl);
        return;
      }
    } catch (_) {}
    const toast = document.createElement('div');
    toast.id = id;
    toast.className = `ui-dashboard-local-toast ${lvl}`;
    toast.setAttribute('role', 'status');
    toast.textContent = text;
    present(() => toast.remove(), durations[lvl] || 3600);
    document.body.appendChild(toast);
  };
  window.createWorkspaceNotifier = ({notificationType, id, usePageToast = false}) => (title, message, level = 'info', data) => {
    const lvl = level || 'info';
    if (usePageToast) {
      window.publishWorkspaceNotification(notificationType, title, message, lvl, data);
      window.showToast(title + (message ? ': ' + message : ''), lvl);
      return;
    }
    window.showDashboardToast(title, message, lvl, {id, notificationType, data});
  };
  if (window.GmsResources) window.GmsResources.listen(window, 'pagehide', reset, {once: true});
  else window.addEventListener('pagehide', reset, {once: true});
})();
