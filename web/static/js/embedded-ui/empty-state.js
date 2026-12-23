/* Shared centered empty/waiting state card and compact inline empty state.
 * Escapes all text values defensively to avoid HTML injection. */
(() => {
    function escapeHtml(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function renderStageCard({
        title = '',
        detail = '',
        pillLabel = '',
        pillText = '',
        actionHtml = '',
        iconSvg = '',
    } = {}) {
        const icon = iconSvg || (
            '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
            + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
            + '<circle cx="12" cy="12" r="9"></circle>'
            + '<polyline points="12 7 12 12 15 14"></polyline>'
            + '</svg>'
        );
        const pill = pillText
            ? `<span class="ats-stage-empty-pill">${pillLabel ? `${escapeHtml(pillLabel)}：` : ''}${escapeHtml(pillText)}</span>`
            : '';
        return `<div class="ats-stage-empty-card">
            <div class="ats-stage-empty-icon" aria-hidden="true">${icon}</div>
            ${pill}
            <div class="ats-stage-empty-title">${escapeHtml(title)}</div>
            ${detail ? `<div class="ats-stage-empty-desc">${escapeHtml(detail)}</div>` : ''}
            ${actionHtml}
        </div>`;
    }

    function renderCompact(message) {
        return `<div class="ui-empty-state ui-empty-state--compact">${escapeHtml(message)}</div>`;
    }

    window.GmsEmptyState = Object.freeze({
        renderStageCard,
        renderCompact,
    });
})();
