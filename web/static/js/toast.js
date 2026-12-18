// Shared transient feedback for Shell and standalone workspaces.
(() => {
    const durations = {success: 2000, info: 2500, warning: 3500, error: 5000};
    let timer, clearVisible;
    const reset = () => {
        timer?.();
        timer = undefined;
        clearVisible?.();
        clearVisible = undefined;
    };
    function present(hide, duration) {
        reset();
        clearVisible = hide;
        const done = () => { timer = undefined; clearVisible = undefined; hide(); };
        timer = window.GmsResources ? window.GmsResources.timeout(done, duration)
            : (id => () => clearTimeout(id))(setTimeout(done, duration));
    }
    window.showToast = (message, type = 'info') => {
        const toast = document.getElementById('toast');
        if (!toast) return;
        present(() => toast.classList.remove('show'), Number(toast.dataset.durationMs) || durations[type] || 3000);
        toast.textContent = message;
        toast.className = `toast ${type} show`;

    };
    // Keep notification routing separate from the local toast geometry.
    window.publishWorkspaceNotification = (notificationType, title, message, level, data) => {
        try {
            if (window.parent !== window) {
                window.parent.postMessage({type: notificationType, title, message, level,
                    ...(data === undefined ? {} : {data})}, location.origin);
            }
        } catch (_) {}
    };
    window.showDashboardToast = (title, message, level = 'info', {id, notificationType, data} = {}) => {
        window.publishWorkspaceNotification(notificationType, title, message, level, data);
        const toast = document.createElement('div');
        toast.id = id;
        toast.className = 'ui-dashboard-local-toast';
        toast.setAttribute('role', 'status');
        toast.textContent = title + (message ? ': ' + message : '');
        present(() => toast.remove(), 3600);
        document.body.appendChild(toast);
    };
    window.createWorkspaceNotifier = ({notificationType, id, usePageToast = false}) => (
        (title, message, level = 'info', data) => {
            const resolvedLevel = level || 'info';
            if (usePageToast) {
                window.publishWorkspaceNotification(notificationType, title, message, resolvedLevel, data);
                window.showToast(title + (message ? ': ' + message : ''), resolvedLevel);
                return;
            }
            window.showDashboardToast(title, message, resolvedLevel, {id, notificationType, data});
        }
    );
    if (window.GmsResources) window.GmsResources.listen(window, 'pagehide', reset, {once: true});
    else window.addEventListener('pagehide', reset, {once: true});
})();
