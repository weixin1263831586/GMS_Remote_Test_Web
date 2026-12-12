// Content-aware async forms and confirmations; user text is assigned through DOM APIs.
(function () {
    'use strict';
    const titleIcon = `<svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#edit"></use></svg>`;
    function openPrompt(title, fields, options = {}) {
        const key = JSON.stringify([title, options.message, options.submitLabel, options.danger, fields]);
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
                    <div class="modal-body"><p class="tech-intro" hidden></p><div class="tech-prompt-fields"></div></div>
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
            const container = modal.querySelector('.tech-prompt-fields');
            const inputs = new Map();
            fields.forEach((field, index) => {
                const row = document.createElement('div');
                row.className = 'tech-field-card tech-field-stack';
                row.innerHTML = `<span class="tech-field-glyph" aria-hidden="true"><svg class="ui-icon" aria-hidden="true" focusable="false"><use href="/static/icons/ui.svg#edit"></use></svg></span>`;
                const label = document.createElement('label');
                const choices = Array.isArray(field.options) ? field.options : null;
                const input = document.createElement(choices ? 'select' : field.multiline ? 'textarea' : 'input');
                input.id = `${id}-field-${index}`;
                label.htmlFor = input.id;
                label.textContent = field.label;
                if (choices) {
                    const placeholder = new Option(field.placeholder || '请选择', '');
                    placeholder.disabled = Boolean(field.required);
                    input.add(placeholder);
                    for (const choice of choices) {
                        input.add(new Option(String(choice.label ?? choice.value), String(choice.value)));
                    }
                } else {
                    if (!field.multiline) input.type = field.type || 'text';
                    input.placeholder = field.placeholder || '';
                    if (field.maxLength) input.maxLength = field.maxLength;
                }
                input.name = field.name;
                input.value = field.value || '';
                input.required = Boolean(field.required);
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
                (modal.querySelector('input,textarea,select') || modal.querySelector('[data-cancel]')).focus();
            }
        });
    }
    window.GmsDialogs = {
        form: openPrompt,
        async confirm(title, message) {
            if (typeof window.parent.showConfirmDialog === 'function') {
                return window.parent.showConfirmDialog(title, message);
            }
            return (await openPrompt(title, [], {message, danger: true})) !== null;
        }
    };
})();
