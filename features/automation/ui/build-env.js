// ATS SSH build environment variables: draft persistence, policy checks, and rows UI.

function buildEnvironmentDraftKey() {
    const server = qs('build-server')?.value || '';
    const template = qs('build-template')?.value || '';
    if (!server || !template) return '';
    return 'gms_ats_build_environment:' + JSON.stringify([
        qs('automation-profile')?.value || '', server, template
    ]);
}

function currentBuildEnvironmentPolicy() {
    const template = selectedBuildTemplate();
    // Old API responses keep their historical allowlist; current servers publish the policy.
    return template.environment_policy || {
        allow_custom: false,
        max_variables: 32,
        name_pattern: '[A-Z_][A-Z0-9_]{0,63}',
        custom_value_pattern: '[A-Za-z0-9._+,:/@% =-]{1,256}',
        custom_max_length: 256,
    };
}

function buildEnvironmentRows() {
    return [...qs('build-environment-fields').querySelectorAll('.build-environment-row')].map(row => ({
        row,
        nameInput: row.querySelector('[data-build-environment-name]'),
        valueInput: row.querySelector('[data-build-environment]'),
    }));
}

function buildEnvironmentNameError(name) {
    const policy = currentBuildEnvironmentPolicy();
    const schema = selectedBuildTemplate().environment_schema || {};
    if (!new RegExp('^(?:' + policy.name_pattern + ')$').test(name)) return '变量名须为大写字母、数字或下划线，且不能以数字开头';
    if ((policy.blocked_prefixes || []).some(prefix => name.startsWith(prefix)) ||
        (policy.blocked_names || []).includes(name) ||
        (policy.secret_name_pattern && new RegExp(policy.secret_name_pattern).test(name))) {
        return '禁止修改系统、执行器或凭证相关环境变量';
    }
    if (!Object.hasOwn(schema, name) && !policy.allow_custom) return '当前编译模板未授权该变量';
    return '';
}

function readBuildEnvironmentRows() {
    return buildEnvironmentRows().map(({nameInput, valueInput}) => [nameInput.value, valueInput.value]);
}

function persistBuildEnvironmentDraft() {
    const key = buildEnvironmentDraftKey();
    if (!key) return;
    // Retain duplicate rows for correction; do not persist prohibited or unnamed values.
    const rows = readBuildEnvironmentRows().filter(([name, value]) =>
        (!name && !value) || (name && !buildEnvironmentNameError(name)));
    try { window.gmsPrivateSessionStorage.setItem(key, JSON.stringify(rows)); } catch (_) {}
}

function renderBuildEnvironment(values = {}) {
    const target = qs('build-environment-fields');
    let rows = Object.entries(values).filter(([, value]) => typeof value === 'string');
    const key = buildEnvironmentDraftKey();
    if (key) {
        try {
            const draft = JSON.parse(window.gmsPrivateSessionStorage.getItem(key) || 'null');
            if (draft && typeof draft === 'object') {
                // Migrate legacy name/value objects without dropping selected rows.
                rows = (Array.isArray(draft) ? draft : Object.entries(draft))
                    .filter(row => Array.isArray(row) && row.length === 2 &&
                        row.every(value => typeof value === 'string'));
            }
        } catch (_) {}
    }
    target.replaceChildren();
    for (const [name, value] of rows) appendBuildEnvironmentRow(name, value);
    syncBuildEnvironmentChoices();
}

let buildEnvironmentRowId = 0;

function appendBuildEnvironmentRow(name = '', value = '') {
    const row = document.createElement('div');
    row.className = 'build-environment-row';
    const nameInput = document.createElement('input');
    const input = document.createElement('input');
    const id = 'build-environment-row-' + (++buildEnvironmentRowId);
    for (const field of [nameInput, input]) {
        field.className = 'ui-control ui-control--dense';
        field.type = 'text';
        field.autocomplete = 'off';
        field.spellcheck = false;
    }
    nameInput.id = id + '-name';
    nameInput.dataset.buildEnvironmentName = '';
    nameInput.value = name;
    nameInput.maxLength = 64;
    nameInput.placeholder = '变量名';
    nameInput.setAttribute('aria-label', '变量名');
    input.id = id + '-value';
    input.dataset.buildEnvironment = name;
    input.value = String(value ?? '');
    input.maxLength = 4096;
    input.placeholder = '请输入变量值';
    input.setAttribute('aria-label', '变量值');
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn-xs';
    remove.textContent = '移除';
    remove.setAttribute('aria-label', name ? '移除 ' + name : '移除环境变量');
    remove.addEventListener('click', () => {
        row.remove();
        persistBuildEnvironmentDraft();
        syncBuildEnvironmentChoices();
        invalidateRunPreflight();
    });
    row.append(nameInput, input, remove);
    qs('build-environment-fields').append(row);
    return nameInput;
}

function validateBuildEnvironmentRows({mark = false} = {}) {
    const policy = currentBuildEnvironmentPolicy();
    const schema = selectedBuildTemplate().environment_schema || {};
    const rows = buildEnvironmentRows();
    const counts = new Map();
    for (const {nameInput} of rows) {
        const name = nameInput.value;
        if (name) counts.set(name, (counts.get(name) || 0) + 1);
    }
    let firstError = null;
    const values = [];
    for (const {row, nameInput, valueInput} of rows) {
        const name = nameInput.value;
        const value = valueInput.value;
        let nameError = name || value ? buildEnvironmentNameError(name) : '';
        if (name && counts.get(name) > 1) nameError = '环境变量名重复：' + name;
        const spec = Object.hasOwn(schema, name) ? schema[name] : null;
        const max = spec ? Math.min(4096, Number(spec.max_length) || 256) : policy.custom_max_length;
        let valueError = '';
        if (value && (value.length > max || /[\x00-\x1f\x7f]/.test(value))) valueError = '环境变量值过长或包含控制字符';
        else if (value && !spec && !new RegExp('^(?:' + policy.custom_value_pattern + ')$').test(value)) valueError = '自定义变量值仅允许普通编译参数字符';
        else if (value && spec?.choices?.length && !spec.choices.includes(value)) valueError = '环境变量值不符合模板允许值';
        if (mark) {
            valueInput.dataset.buildEnvironment = name;
            row.querySelector('button').setAttribute('aria-label', name ? '移除 ' + name : '移除环境变量');
            nameInput.setAttribute('aria-invalid', String(Boolean(nameError)));
            valueInput.setAttribute('aria-invalid', String(Boolean(valueError)));
        }
        if (!firstError && (nameError || valueError)) {
            firstError = {message: nameError || valueError, fieldId: nameError ? nameInput.id : valueInput.id};
        }
        if (!nameError && !valueError && name && value !== '') values.push([name, value]);
    }
    if (!firstError && rows.length > policy.max_variables) {
        firstError = {message: '编译环境变量数量超出限制', fieldId: 'build-environment-add'};
    }
    return {firstError, values: Object.fromEntries(values)};
}

function syncBuildEnvironmentChoices() {
    const template = selectedBuildTemplate();
    const policy = currentBuildEnvironmentPolicy();
    const rows = buildEnvironmentRows();
    const used = new Set(rows.map(({nameInput}) => nameInput.value));
    const names = Object.keys(template.environment_schema || {});
    const available = names.some(name => !used.has(name));
    const enabled = qs('automation-flash-mode').value === 'build' && Boolean(template.id);
    const add = qs('build-environment-add');
    add.disabled = !enabled || rows.length >= policy.max_variables || (!policy.allow_custom && !available);
    qs('build-environment-availability').textContent = policy.allow_custom
        ? `${rows.length}/${policy.max_variables}` : `已添加 ${rows.length}/${names.length}`;
    add.title = !enabled ? '请选择编译模板' : add.disabled ? '已达到当前模板变量上限' : '添加编译环境变量';
    add.setAttribute('aria-describedby', 'build-environment-availability');
    const {firstError} = validateBuildEnvironmentRows({mark: true});
    const status = qs('build-environment-status');
    status.textContent = firstError?.message || '';
    status.hidden = !firstError;
}

function addBuildEnvironment() {
    if (qs('build-environment-add').disabled) return;
    const policy = currentBuildEnvironmentPolicy();
    const used = new Set(readBuildEnvironmentRows().map(([name]) => name));
    const name = policy.allow_custom ? '' : Object.keys(selectedBuildTemplate().environment_schema || {})
        .find(name => !used.has(name));
    if (name === undefined) return;
    const input = appendBuildEnvironmentRow(name);
    persistBuildEnvironmentDraft();
    syncBuildEnvironmentChoices();
    invalidateRunPreflight();
    input.focus();
}

function collectBuildEnvironment() {
    const {firstError, values} = validateBuildEnvironmentRows({mark: true});
    if (firstError) {
        const error = new Error(firstError.message);
        error.fieldId = firstError.fieldId;
        throw error;
    }
    return values;
}
