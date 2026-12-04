// Shared transient feedback for the Shell and standalone workspaces.
(() => {
    const durations = {success: 2000, info: 2500, warning: 3500, error: 5000};
    let timer;
    window.showToast = (message, type = 'info') => {
        const toast = document.getElementById('toast');
        if (!toast) return;
        clearTimeout(timer);
        toast.textContent = message;
        toast.className = `toast ${type} show`;
        const duration = Number(toast.dataset.durationMs) || durations[type] || 3000;
        timer = setTimeout(() => toast.classList.remove('show'), duration);
    };
    window.addEventListener('pagehide', () => clearTimeout(timer), {once: true});
})();
