// Automation page Gerrit patch row management & patchset resolution chunk;
// extracted from build-config.js and loaded by page.html right after build-config.js.

// URL resolution is scoped to the row and SDK selection. Store the
// server-resolved numeric identities, not untrusted client commit SHAs.
let buildGerritResolutionGeneration = 0;
const MAX_BUILD_GERRIT_PATCHES = 10;

function gerritPatchActive() {
    const section = qs('gerrit-patch-section');
    return Boolean(section && !section.hidden && qs('build-gerrit-enabled')?.checked
        && qs('automation-flash-mode').value === 'build');
}

function buildGerritRows() {
    return [...qs('gerrit-patch-fields').querySelectorAll('[data-gerrit-row]')];
}

function gerritRowFields(row) {
    return {url: row.querySelector('[data-patch-url]'), change: row.querySelector('[data-patch-change]'),
        patchset: row.querySelector('[data-patch-set]'), status: row.querySelector('[data-patch-status]')};
}

function setGerritRowStatus(row, message = '', state = '') {
    const status = gerritRowFields(row).status;
    status.textContent = message;
    status.className = 'field-status' + (state ? ' ' + state : '');
    status.hidden = !message;
}

function refreshBuildGerritRows() {
    const rows = buildGerritRows();
    const active = gerritPatchActive();
    for (const row of rows) {
        for (const field of Object.values(gerritRowFields(row))) field.removeAttribute('id');
    }
    rows.forEach((row, index) => {
        const fields = gerritRowFields(row);
        if (!index) {
            fields.url.id = 'build-gerrit-url';
            fields.change.id = 'build-gerrit-change';
            fields.patchset.id = 'build-gerrit-patchset';
            fields.status.id = 'build-gerrit-patch-info';
        }
        fields.url.setAttribute('aria-label', 'Gerrit 提交链接 ' + (index + 1));
        fields.url.disabled = fields.change.disabled = fields.patchset.disabled = !active;
        row.querySelector('[data-a1="-1"]').disabled = !active || index === 0;
        row.querySelector('[data-a1="1"]').disabled = !active || index === rows.length - 1;
        row.querySelector('[data-click="removeBuildGerritPatch"]').disabled = !active;
        const add = row.querySelector('[data-click="addBuildGerritPatch"]');
        add.hidden = index !== rows.length - 1;
        add.disabled = !active || rows.length >= MAX_BUILD_GERRIT_PATCHES;
    });
}

function clearGerritCandidateSelection(row) {
    delete row.dataset.repoPath;
    row.querySelector('[data-patch-candidate]')?.remove();
}

function showGerritCandidates(row, candidates, input) {
    const select = document.createElement('select');
    select.className = 'ui-control ui-control--dense';
    select.dataset.patchCandidate = 'true';
    select.setAttribute('aria-label', '选择已验证的 SDK 仓库路径');
    select.append(new Option('请选择 SDK 仓库路径', ''));
    for (const candidate of candidates) {
        if (candidate.remote_verified && candidate.repo_path) {
            select.append(new Option(candidate.repo_path, candidate.repo_path));
        }
    }
    select.addEventListener('change', () => {
        if (select.value) resolveGerritPatchset(input, select.value);
    });
    row.insertBefore(select, gerritRowFields(row).status);
    setGerritRowStatus(row, '存在多个已验证的仓库，请明确选择路径', 'error');
}

function clearBuildGerritRow(row) {
    clearGerritCandidateSelection(row);
    row.dataset.resolution = String(Number(row.dataset.resolution || 0) + 1);
    const fields = gerritRowFields(row);
    fields.url.value = fields.change.value = fields.patchset.value = '';
    fields.url.placeholder = 'https://gerrit.example/c/project/+/123456';
    setGerritRowStatus(row);
}

function appendBuildGerritRow(patch = null) {
    const rows = buildGerritRows();
    const row = rows[0].cloneNode(true);
    // 动态行沿用静态首行的 24px 紧凑控件规范。
    gerritRowFields(row).url.classList.add('ui-control', 'ui-control--dense');
    clearBuildGerritRow(row);
    if (patch) {
        const fields = gerritRowFields(row);
        fields.change.value = String(patch.change_id || '');
        fields.patchset.value = String(patch.patchset || '');
        if (patch.repo_path) row.dataset.repoPath = patch.repo_path;
        fields.url.placeholder = '模板固定 Change ' + fields.change.value + ' / Patchset ' + fields.patchset.value;
        setGerritRowStatus(row, [fields.url.placeholder, row.dataset.repoPath].filter(Boolean).join(' · '), 'ready');
    } else {
        gerritRowFields(row).url.placeholder = 'https://gerrit.example/c/project/+/123456';
    }
    qs('gerrit-patch-fields').append(row);
    return row;
}

function resetBuildGerritRows(patches = []) {
    buildGerritResolutionGeneration += 1;
    const rows = buildGerritRows();
    rows.slice(1).forEach(row => row.remove());
    const first = rows[0];
    clearBuildGerritRow(first);
    const fields = gerritRowFields(first);
    fields.url.placeholder = 'https://gerrit.example/c/project/+/123456';
    if (patches.length > MAX_BUILD_GERRIT_PATCHES) {
        // Do not silently truncate a saved plan.
        setGerritRowStatus(first, '模板补丁数量超过限制，请重新配置', 'error');
    } else if (patches.length) {
        fields.change.value = String(patches[0].change_id || '');
        fields.patchset.value = String(patches[0].patchset || '');
        if (patches[0].repo_path) first.dataset.repoPath = patches[0].repo_path;
        fields.url.placeholder = '模板固定 Change ' + fields.change.value + ' / Patchset ' + fields.patchset.value;
        setGerritRowStatus(first, [fields.url.placeholder, first.dataset.repoPath].filter(Boolean).join(' · '), 'ready');
        patches.slice(1).forEach(patch => appendBuildGerritRow(patch));
    }
    refreshBuildGerritRows();
}

function addBuildGerritPatch() {
    if (!gerritPatchActive() || buildGerritRows().length >= MAX_BUILD_GERRIT_PATCHES) return;
    const row = appendBuildGerritRow();
    refreshBuildGerritRows();
    invalidateRunPreflight();
    gerritRowFields(row).url.focus();
}

function removeBuildGerritPatch(button) {
    if (!gerritPatchActive()) return;
    const row = button.closest('[data-gerrit-row]');
    if (buildGerritRows().length === 1) clearBuildGerritRow(row);
    else row.remove();
    refreshBuildGerritRows();
    invalidateRunPreflight();
}

function moveBuildGerritPatch(button, direction) {
    if (!gerritPatchActive()) return;
    const row = button.closest('[data-gerrit-row]');
    const rows = buildGerritRows();
    const index = rows.indexOf(row);
    const other = rows[index + direction];
    if (!other) return;
    const parent = row.parentElement;
    if (direction < 0) parent.insertBefore(row, other);
    else parent.insertBefore(other, row);
    refreshBuildGerritRows();
    invalidateRunPreflight();
}

function collectGerritPatch() {
    if (!gerritPatchActive()) return null;
    const patches = buildGerritRows().map(row => {
        const fields = gerritRowFields(row);
        const change = fields.change.value.trim();
        const patchset = fields.patchset.value.trim();
        if (!/^[1-9][0-9]{0,9}$/.test(change) || !/^[1-9][0-9]{0,8}$/.test(patchset)) {
            throw new Error('请输入有效 Gerrit 提交链接并等待全部解析完成');
        }
        return {change_id: change, patchset, ...(row.dataset.repoPath ? {repo_path: row.dataset.repoPath} : {})};
    });
    if (new Set(patches.map(patch => patch.change_id)).size !== patches.length) {
        throw new Error('请勿重复添加同一个 Gerrit Change');
    }
    return patches.length === 1 ? patches[0] : patches;
}

function onBuildGerritLinkInput(input = qs('build-gerrit-url')) {
    const row = input.closest('[data-gerrit-row]');
    const fields = gerritRowFields(row);
    row.dataset.resolution = String(Number(row.dataset.resolution || 0) + 1);
    fields.change.value = fields.patchset.value = '';
    clearGerritCandidateSelection(row);
    setGerritRowStatus(row);
    invalidateRunPreflight();
}

async function resolveGerritPatchset(input = qs('build-gerrit-url'), selectedPath = '') {
    const url = input.value.trim();
    if (!gerritPatchActive() || !url) return;
    const row = input.closest('[data-gerrit-row]');
    const fields = gerritRowFields(row);
    onBuildGerritLinkInput(input);
    const generation = buildGerritResolutionGeneration;
    const resolution = row.dataset.resolution;
    const context = buildSelectionContext();
    const sdkSource = selectedBuildSourceId();
    const active = () => row.isConnected && row.dataset.resolution === resolution
        && activeWorkflowPane === 'create' && generation === buildGerritResolutionGeneration && gerritPatchActive()
        && buildSelectionContext() === context && selectedBuildSourceId() === sdkSource && input.value.trim() === url;
    if (!sdkSource || !selectedRegisteredSdkSource()) {
        setGerritRowStatus(row, '请先选择已登记 SDK 来源', 'error');
        return;
    }
    if (!buildServerSupportsGerritPatch()) {
        setGerritRowStatus(row, '当前编译服务器未启用 Gerrit 补丁编译（需在服务器配置中开启 gerrit_patch_builds）', 'error');
        return;
    }
    setGerritRowStatus(row, '正在解析 Gerrit 链接及 SDK 仓库…', 'loading');
    try {
        const data = await api('/api/automation/gerrit/patchset/resolve', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({change_url: url,
                ...(selectedPath ? {repo_path: selectedPath} : {discover_candidates: true}), build: {
                server_id: qs('build-server').value, sdk_source_id: sdkSource,
                parameters: {workspace: selectedBuildWorkspace()},
            }}),
        });
        if (!active()) return;
        const change = String(data.change_id || '');
        const patchset = String(data.patchset || '');
        if (!/^[1-9][0-9]{0,9}$/.test(change) || !/^[1-9][0-9]{0,8}$/.test(patchset)) {
            throw new Error('Gerrit 未返回有效补丁身份');
        }
        if (data.project_identity?.match_status === 'selection_required') {
            showGerritCandidates(row, data.project_identity.candidates || [], input);
            return;
        }
        const matched = data.project_identity?.projects?.find(item => item.project === data.project);
        if (!matched?.remote_verified) {
            fields.change.value = fields.patchset.value = '';
            throw new Error('SDK 仓库身份尚未验证');
        }
        if (selectedPath && matched.repo_path !== selectedPath) throw new Error('SDK 仓库选择与校验结果不一致');
        fields.change.value = change;
        fields.patchset.value = patchset;
        if (selectedPath) row.dataset.repoPath = selectedPath;
        setGerritRowStatus(row, '已匹配 · ' + [data.project, matched.repo_path,
            'Remote 已校验', data.branch, 'Patchset ' + patchset, data.commit].filter(Boolean).join(' · '), 'ready');
        invalidateRunPreflight();
    } catch (error) {
        if (active()) setGerritRowStatus(row, error.message, 'error');
    }
}
