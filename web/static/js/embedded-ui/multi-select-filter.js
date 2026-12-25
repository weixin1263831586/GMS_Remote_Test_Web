/* Shared multi-select dropdown: callers supply options and consume selection only. */
(() => {
    function create({id, onChange, multipleLabel = count => '已选 ' + count + ' 项'}) {
        const states = new Map();
        const owner = window.GmsResources.scope('multi-select:' + id);
        const {signal} = owner;
        const panel = document.createElement('div');
        panel.id = id;
        panel.className = 'ui-multi-select-panel';
        panel.hidden = true;
        panel.setAttribute('role', 'group');
        document.body.append(panel);
        let activeId = null;

        function selected(id) {
            return [...(states.get(id)?.selected || [])];
        }
        function updateButton(state) {
            const labels = state.options.filter(option => state.selected.has(option.value)).map(option => option.label);
            state.button.textContent = labels.length === 0 ? state.title : labels.length === 1 ? labels[0] : multipleLabel(labels.length);
            state.button.setAttribute('aria-label', state.name + '：' + (labels.join('、') || state.title));
        }
        function close(restoreFocus = false) {
            if (!activeId) return;
            const button = states.get(activeId).button;
            activeId = null;
            panel.hidden = true;
            panel.replaceChildren();
            button.setAttribute('aria-expanded', 'false');
            if (restoreFocus && !button.disabled && button.isConnected) button.focus();
        }
        function open(id) {
            const state = states.get(id);
            if (!state || state.button.disabled) return;
            if (activeId === id) { close(); return; }
            close();
            const {button} = state;
            panel.setAttribute('aria-label', state.name);
            const clear = document.createElement('button');
            clear.type = 'button';
            clear.className = 'ui-multi-select-clear';
            clear.textContent = state.title;
            const checkboxes = [];
            const sync = () => {
                const current = states.get(id);
                clear.setAttribute('aria-pressed', String(current.selected.size === 0));
                checkboxes.forEach(input => { input.checked = current.selected.has(input.value); });
                updateButton(current);
            };
            clear.addEventListener('click', () => {
                states.get(id).selected.clear();
                sync();
                onChange?.(id, selected(id));
            });
            panel.append(clear);
            state.options.forEach(option => {
                const row = document.createElement('label');
                row.className = 'ui-multi-select-option ui-choice-row';
                const input = document.createElement('input');
                input.type = 'checkbox';
                input.value = option.value;
                input.addEventListener('change', () => {
                    const current = states.get(id).selected;
                    if (input.checked) current.add(option.value);
                    else current.delete(option.value);
                    sync();
                    onChange?.(id, selected(id));
                });
                checkboxes.push(input);
                const label = document.createElement('span');
                label.textContent = option.label;
                row.append(input, label);
                panel.append(row);
            });
            sync();
            panel.inert = false;
            activeId = id;
            button.setAttribute('aria-expanded', 'true');
            const rect = button.getBoundingClientRect();
            const maxPanelWidth = Math.max(0, Math.min(320, innerWidth - 16));
            const minPanelWidth = Math.min(rect.width, maxPanelWidth);
            panel.style.width = 'max-content';
            panel.style.minWidth = minPanelWidth + 'px';
            panel.style.maxWidth = maxPanelWidth + 'px';
            panel.hidden = false;
            const width = Math.min(panel.offsetWidth || minPanelWidth, maxPanelWidth);
            panel.style.width = width + 'px';
            panel.style.left = Math.max(8, Math.min(rect.left, innerWidth - width - 8)) + 'px';
            const height = panel.offsetHeight;
            panel.style.top = Math.max(8, Math.min(rect.bottom + 4 + height <= innerHeight - 8 ? rect.bottom + 4 : rect.top - height - 4, innerHeight - height - 8)) + 'px';
            clear.focus();
        }
        function setOptions(button, values, title, label = value => value) {
            const id = button.id;
            const previous = states.get(id);
            const options = values.map(value => ({value: String(value), label: String(label(value))}));
            const selection = new Set(options.filter(option => previous?.selected.has(option.value)).map(option => option.value));
            if (activeId === id && JSON.stringify(previous?.options) !== JSON.stringify(options)) close();
            const state = {button, name: previous?.name || button.getAttribute('aria-label') || title, title, options, selected: selection};
            states.set(id, state);
            if (!previous) {
                button.classList.add('ui-multi-select-trigger');
                button.setAttribute('aria-expanded', 'false');
                button.setAttribute('aria-controls', panel.id);
                button.addEventListener('click', () => open(id), {signal});
            }
            updateButton(state);
        }
        const outside = event => {
            if (activeId && !panel.contains(event.target) && !states.get(activeId).button.contains(event.target)) close();
        };
        owner.listen(document, 'pointerdown', outside, {signal});
        owner.listen(document, 'focusin', outside, {signal});
        owner.listen(document, 'keydown', event => {
            if (activeId && event.key === 'Escape') { event.preventDefault(); close(true); }
        }, {signal});
        owner.listen(window, 'resize', () => close(), {signal});
        function clear(id) {
            const state = states.get(id);
            if (!state) return;
            state.selected.clear();
            if (activeId === id) close();
            updateButton(state);
        }
        return Object.freeze({
            setOptions, selected, clear, close,
            get activeId() { return activeId; },
            destroy() { close(); owner.dispose(); panel.remove(); states.clear(); },
        });
    }
    window.GmsMultiSelectFilters = Object.freeze({create});
})();
