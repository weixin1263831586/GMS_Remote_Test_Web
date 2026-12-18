// Content-aware async forms and confirmations; user text is assigned through DOM APIs.
(function () {
    'use strict';
    const titleIcon = `<svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#edit"></use></svg>`;
    // One content contract for shell and standalone confirmations; legacy strings keep conservative danger treatment and button semantics.
    function renderConfirmContent(container, button, message) {
        const structured = message !== null && typeof message === 'object' && !Array.isArray(message);
        const danger = !structured || message.danger !== false;
        const frame = container.closest('.modal-content');
        frame.classList.toggle('modal-s', !structured);
        frame.classList.toggle('modal-m', structured);
        container.classList.add('ui-confirm-content');
        container.classList.toggle('tech-danger-message', !structured);
        container.classList.remove('tech-intro');
        container.classList.toggle('ui-confirm-summary', structured);
        container.replaceChildren();
        button.classList.toggle('btn-danger', danger);
        button.classList.toggle('btn-primary', !danger);
        button.textContent = structured ? (message.confirmLabel || '确定') : '确定';
        button.dataset.busySize = structured && message.confirmLabel ? 'long' : 'short';
        if (!structured) {
            container.textContent = String(message ?? '');
            return;
        }
        function node(tag, className, value) {
            const element = document.createElement(tag);
            element.className = className;
            if (value != null) element.textContent = String(value);
            return element;
        }
        if (message.message) container.append(node('p', 'ui-confirm-lead', message.message));
        for (const section of message.sections || []) {
            const group = node('section', 'ui-confirm-section');
            if (section.title) group.append(node('div', 'ui-confirm-heading', section.title));
            const list = node('dl', 'ui-confirm-grid');
            for (const field of section.fields || []) {
                const row = node('div', 'ui-confirm-field');
                if (field.fullWidth) row.classList.add('ui-confirm-field--full');
                row.append(node('dt', 'ui-confirm-label', field.label),
                    node('dd', 'ui-confirm-value', field.value ?? '—'));
                list.append(row);
            }
            group.append(list);
            container.append(group);
        }
        if (message.risks?.length) {
            const risk = node('div', 'tech-danger-message ui-confirm-risk');
            risk.append(node('div', 'ui-confirm-heading', '风险提示'));
            for (const detail of message.risks) risk.append(node('p', 'ui-confirm-risk-line', detail));
            container.append(risk);
        }
    }

    function openPrompt(title, fields, options = {}) {
        const key = JSON.stringify([title, options.message, options.submitLabel, options.danger, options.confirm, fields]);
        return ModalLifecycle.serialize('form-prompt', key,
            () => renderPrompt(title, fields, options), null);
    }

    function renderPrompt(title, fields, options) {
        return new Promise(resolve => {
            const id = ModalLifecycle.nextId('gms-input-dialog');
            const owner = typeof ModalManager !== 'undefined' ? ModalManager : window.EmbeddedModalController;
            const modal = document.createElement(owner ? 'div' : 'dialog');
            modal.id = id;
            modal.className = owner ? 'modal' : 'modal-backdrop gms-native-dialog';
            modal.setAttribute('aria-labelledby', `${id}-title`);
            modal.innerHTML = `
                <form class="modal-content modal-s tech-dialog tech-dialog--input" autocomplete="off">
                    ${window.DialogFrameMarkup.perimeter}
                    <div class="modal-header tech-dialog-header">
                        <div class="tech-title-group"><span class="tech-title-glyph" aria-hidden="true">${titleIcon}</span><span class="tech-title-divider" aria-hidden="true"></span><h2 class="modal-title" id="${id}-title"></h2></div>
                        <button class="modal-close" type="button" aria-label="关闭">×</button>
                        ${window.DialogFrameMarkup.headerRule}
                    </div>
                    <div class="modal-body"><div class="tech-intro" hidden></div><div class="tech-prompt-fields"></div></div>
                    <div class="modal-buttons tech-dialog-actions"><span class="tech-footer-decoration" aria-hidden="true"></span><button type="button" data-busy-size="short" data-cancel>取消</button><button type="submit" class="btn-primary" data-busy-size="short"></button></div>
                </form>`;
            modal.querySelector('.modal-title').textContent = String(title);
            const message = modal.querySelector('.tech-intro');
            if (options.message) { message.textContent = String(options.message); message.hidden = false; }
            const submit = modal.querySelector('[type=submit]');
            if (options.danger) {
                message.classList.replace('tech-intro', 'tech-danger-message');
                submit.classList.replace('btn-primary', 'btn-danger');
            }
            submit.textContent = options.submitLabel || '确定';
            if (Object.hasOwn(options, 'confirm')) {
                renderConfirmContent(message, submit, options.confirm);
                message.hidden = false;
                modal.querySelector('.tech-prompt-fields').hidden = true;
                modal.querySelector('.modal-content').classList.replace('tech-dialog--input', 'tech-dialog--confirm');
            }
            const container = modal.querySelector('.tech-prompt-fields');
            const inputs = new Map();
            fields.forEach((field, index) => {
                const row = document.createElement('div');
                row.className = 'tech-field-card tech-field-stack';
                row.innerHTML = `<span class="tech-field-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#edit"></use></svg></span>`;
                const label = document.createElement('label');
                const input = document.createElement(field.multiline ? 'textarea' : 'input');
                input.id = `${id}-field-${index}`;
                label.htmlFor = input.id;
                label.textContent = field.label;
                if (!field.multiline) input.type = field.type || 'text';
                input.name = field.name;
                input.value = field.value || '';
                input.placeholder = field.placeholder || '';
                input.required = Boolean(field.required);
                if (field.maxLength) input.maxLength = field.maxLength;
                row.append(label, input);
                container.append(row);
                inputs.set(field.name, input);
            });
            let settled = false;
            function finish(value, fromOwner = false) {
                if (settled) return;
                settled = true;
                if (owner) {
                    if (!fromOwner) owner.close(id);
                } else {
                    ModalLifecycle.closeNative(modal);
                    modal.remove();
                }
                resolve(value);
            }
            modal.querySelector('form').addEventListener('submit', event => {
                event.preventDefault();
                finish(Object.fromEntries([...inputs].map(([name, input]) => [name, input.value.trim()])));
            });
            modal.querySelector('[data-cancel]').addEventListener('click', () => finish(null));
            modal.querySelector('.modal-close').addEventListener('click', () => finish(null));
            modal.addEventListener('click', event => { if (event.target === modal) finish(null); });
            modal.addEventListener('keydown', event => { if (!owner) event.stopPropagation(); });
            modal.addEventListener('cancel', event => { event.preventDefault(); finish(null); });
            modal.addEventListener('close', () => finish(null));
            if (owner) {
                owner.registerDynamic(modal, {onClose: () => finish(null, true)});
            } else {
                ModalLifecycle.mount(modal);
                ModalLifecycle.openNative(modal);
                (modal.querySelector('input,textarea') || modal.querySelector('[data-cancel]')).focus();
            }
        });
    }
    window.GmsDialogs = {
        form: openPrompt,
        renderConfirmContent,
        async confirm(title, message) {
            if (typeof window.parent.showConfirmDialog === 'function') {
                return window.parent.showConfirmDialog(title, message);
            }
            return (await openPrompt(title, [], {confirm: message})) !== null;
        }
    };
})();
