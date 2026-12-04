// Shared transient feedback for the Shell and standalone workspaces.
(() => {
    const durations = {success: 2000, info: 2500, warning: 3500, error: 5000};
    let timer;
    let clearVisible;
    function present(hide, duration) {
        clearTimeout(timer);
        if (clearVisible) clearVisible();
        clearVisible = hide;
        timer = setTimeout(() => { clearVisible = undefined; hide(); }, duration);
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
    window.showDashboardToast = (title, message, level = 'info', {id, notificationType}) => {
        window.publishWorkspaceNotification(notificationType, title, message, level);
        const toast = document.createElement('div');
        toast.id = id;
        toast.className = 'ui-dashboard-local-toast';
        toast.setAttribute('role', 'status');
        toast.textContent = title + (message ? ': ' + message : '');
        present(() => toast.remove(), 3600);
        document.body.appendChild(toast);
    };
    window.addEventListener('pagehide', () => {
        clearTimeout(timer);
        if (clearVisible) clearVisible();
        clearVisible = undefined;
    }, {once: true});
})();
