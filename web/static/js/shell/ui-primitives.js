/* Shared presentation only: labels stay escaped and icons stay decorative. */
window.GmsUi = (() => {
    const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[char]);
    const icon = name => {
        const key = /^[a-z-]+$/.test(name) ? name : 'info';
        if (key === 'refresh') return '<span class="ui-icon ui-icon--emoji" aria-hidden="true">🔄</span>';
        return `<svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#${key}"></use></svg>`;
    };
    // Stable, escaped colored emoji for test-workspace controls and their dynamic states.
    const testEmoji = glyph => `<span class="test-action-icon" aria-hidden="true">${escape(glyph)}</span>`;
    const badge = (tone, name, label) => {
        const safeTone = /^(success|warning|danger|info|accent|neutral)$/.test(tone) ? tone : 'neutral';
        return `<span class="ui-status is-${safeTone}">${icon(name)}<span>${escape(label)}</span></span>`;
    };
    // Keep the size chooser only when a smaller supported page could require navigation.
    const paginationVisibility = (total, size, minimumSize) => ({
        footer: total > minimumSize,
        navigation: total > size,
    });
    // Presentation never rewrites the submitted identity or Worker metadata.
    const deviceLabel = (serial, device = {}, extra = []) => [
        serial, device.model, device.android_version || device.release, ...extra,
    ].filter(Boolean).map(String).filter((part, index, all) => all.indexOf(part) === index).join(' · ');

    // The picker and its closed value share one SN-only label. Metadata
    // remains available in the tooltip; explicit availability states may follow the SN.
    function deviceOption(value, serial, label, status = '') {
        const sn = String(serial || value || '');
        const full = String(label || sn);
        const visible = sn + status;
        const option = new Option(sn ? visible : full, value);
        if (!sn) return option;
        option.dataset.deviceSerial = sn;
        option.title = full + status;
        const text = document.createElement('span');
        text.className = 'ui-device-option-label';
        text.title = option.title;
        text.textContent = visible;
        option.replaceChildren(text);
        return option;
    }

    // Chromium clones option elements into <selectedcontent> on a user selection.
    // Rebuilding options and assigning the same value leaves that slot empty,
    // so the closed control may temporarily be empty. Copy the selected
    // option after the caller finishes assigning the value.
    function mirrorDeviceSelection(select) {
        const slot = select.querySelector(':scope > button > selectedcontent');
        if (!slot) return;
        const option = select.selectedOptions[0];
        slot.replaceChildren(...(option ? [...option.childNodes].map(node => node.cloneNode(true)) : []));
    }

    function replaceSelectOptions(select, options) {
        if (select.matches('.ui-device-select:not([multiple])')
                && CSS.supports('appearance', 'base-select')
                && CSS.supports('selector(::picker(select))')) {
            const button = document.createElement('button');
            button.type = 'button';
            button.append(document.createElement('selectedcontent'));
            select.replaceChildren(button, ...options);
            if (select.dataset.deviceSelectionBound !== '1') {
                select.dataset.deviceSelectionBound = '1';
                select.addEventListener('change', () => mirrorDeviceSelection(select));
            }
            queueMicrotask(() => {
                if (select.isConnected) mirrorDeviceSelection(select);
            });
        } else {
            select.replaceChildren(...options);
        }
    }

    // One presentation contract for determinate and unknown analysis progress.
    function setAnalysisProgress(card, percent) {
        const track = card?.querySelector('.analysis-status-track');
        const fill = track?.querySelector('.analysis-status-fill');
        if (!fill) return;
        const value = percent == null ? NaN : Number(percent);
        const indeterminate = !Number.isFinite(value);
        track.classList.toggle('analysis-status-track--indeterminate', indeterminate);
        fill.style.width = indeterminate ? '' : Math.max(0, Math.min(100, Math.round(value))) + '%';
    }

    return Object.freeze({setAnalysisProgress, icon, testEmoji, badge, escape, paginationVisibility,
        deviceLabel, deviceOption, replaceSelectOptions});
})();
