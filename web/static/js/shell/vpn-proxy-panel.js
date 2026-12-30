// vpn-proxy management: read-only system status/stats + elevated admin control.
// Uses ModalManager and apiCall; never talks to the privileged stats port from
// the browser and never executes a client installer automatically.
let vpnProxyPolling = null;
let vpnProxyBusy = false;
let vpnProxyRequestGeneration = 0;
let vpnProxyOperationError = '';
let vpnProxyInstallCommands = {linux: '', windows: ''};
let vpnProxyBandwidth = {};
let vpnProxyLimitTarget = null;
let vpnProxyPolicyKey = null;
let vpnProxyRoutingKey = null;
let vpnProxyRouting = {};
let vpnProxyTrendScope = null;
let vpnProxyTrendSnapshot = null;
let vpnProxyTrendGeometry = null;
let vpnProxyTrendHover = null;
let vpnProxyIdentitiesRequest = 0;

function vpnProxyText(id, value) {
    const node = document.getElementById(id);
    if (node) node.textContent = value;
}

function vpnProxyServiceLabel(value) {
    return ({
        active: '运行中', inactive: '已停止', failed: '运行失败',
        activating: '启动中', deactivating: '停止中',
        unknown: '状态未知', unavailable: '不可用'
    })[value] || '状态未知';
}

function vpnProxyRenderService(id, state, label = vpnProxyServiceLabel(state)) {
    const node = document.getElementById(id);
    if (!node) return;
    node.textContent = label;
    node.dataset.serviceState = state || 'unknown';
}

function vpnProxyFormatBytes(bytes) {
    const size = Number(bytes) || 0;
    return formatBinaryBytes(size < 0 ? 0 : size, {decimals: 1, fallback: '0 B', maxUnitIndex: 3});
}

function vpnProxyRenderClients(rows, access, emptyMessage, ruleCount = 0) {
    const tbody = document.getElementById('vpn-proxy-clients');
    if (!tbody) return;
    const existing = new Map([...tbody.rows].filter(row => row.dataset.client).map(row => [row.dataset.client, row]));
    const retained = new Set();
    const labels = {allowed:'允许访问', disabled:'已禁用', unauthorized:'未授权', network:'已授权网段', unknown:'状态未知'};
    const display = value => value == null ? '—' : String(value);
    const sampledRate = item => typeof item.down_bps === 'number' && Number.isFinite(item.down_bps) && item.down_bps >= 0 &&
        typeof item.up_bps === 'number' && Number.isFinite(item.up_bps) && item.up_bps >= 0 ? item.down_bps + item.up_bps : null;
    const sampledTotal = (rows || []).reduce((sum, item) => sum + (sampledRate(item) ?? 0), 0);
    for (const item of rows || []) {
        const key = item.client;
        let row = existing.get(key);
        if (!row) {
            row = document.createElement('tr');
            row.dataset.client = key;
            for (let i = 0; i < 12; i++) {
                const cell = row.insertCell();
                if (i === 1 || (i >= 4 && i <= 9)) cell.className = 'ui-col-num';
            }
        }
        retained.add(row);
        const fields = [key, display(item.connections), (item.networks || []).join('、') || '—',
            labels[item.access] || labels.unknown, vpnProxyMbps(item.down_bps), vpnProxyMbps(item.up_bps), sampledTotal > 0 && sampledRate(item) !== null ? (100 * sampledRate(item) / sampledTotal).toFixed(1) + '%' : '—', display(item.requests),
            item.bytes == null ? '—' : vpnProxyFormatBytes(item.bytes), display(item.errors),
            item.last_seen ? formatLocalTimestamp(new Date(item.last_seen * 1000), {precision:'time', fallback:'—'}) : '—'];
        fields.forEach((value, index) => {
            if (row.cells[index].textContent !== value) row.cells[index].textContent = value;
            row.cells[index].title = value;
        });
        row.cells[3].className = 'vpn-proxy-client-state ' + (item.access === 'disabled' ? 'is-disabled' : ['allowed','network'].includes(item.access) ? 'is-enabled' : '');
        row.cells[9].classList.toggle('is-error-count', Number(item.errors) > 0);
        const actions = [];
        if (item.can_toggle && vpnProxyBandwidth.policy && Object.keys(vpnProxyBandwidth.policy).length) actions.push(['limit', '限速', key, vpnProxyBandwidth.client_available === true]);
        if (item.can_toggle) actions.push([item.access === 'disabled' ? 'enable' : 'disable', item.access === 'disabled' ? '启用' : '禁用', key, access.available === true]);
        if (item.rule) actions.push(['allow-remove', '移除', item.rule, access.allowlist_available === true && ruleCount > 1]);
        if (item.access === 'unauthorized' && item.kind === 'ip' && !item.rule) actions.push(['allow-add', '授权', key, access.allowlist_available === true]);
        let group = row.cells[11].firstElementChild;
        if (!group) {
            group = document.createElement('div');
            group.className = 'ui-table-actions';
            row.cells[11].append(group);
        }
        const old = new Map([...group.children].map(button => [button.dataset.action, button]));
        const keep = new Set();
        for (const [action, label, target, available] of actions) {
            let button = old.get(action);
            if (!button) {
                button = document.createElement('button');
                button.type = 'button';
                button.className = ['disable', 'allow-remove'].includes(action) ? 'btn-xxs btn-danger' : 'btn-xxs';
                button.dataset.action = action;
                button.addEventListener('click', () => action === 'limit' ? editVpnProxyClientLimit(button.dataset.target) : vpnProxyToggleClientAccess(button.dataset.target, action));
                group.append(button);
            }
            keep.add(button);
            button.dataset.target = target;
            if (button.textContent !== label) button.textContent = label;
            button.disabled = vpnProxyBusy || !available;
            button.title = action === 'allow-remove' ? '移除授权规则 ' + target + (ruleCount <= 1 ? '（至少保留一条授权）' : '') : label + ' ' + target;
        }
        for (const button of [...group.children]) if (!keep.has(button)) button.remove();
    }
    for (const row of [...tbody.rows]) if (!retained.has(row)) row.remove();
    let anchor = null;
    for (const row of retained) {
        if ((anchor ? anchor.nextElementSibling : tbody.firstElementChild) !== row)
            tbody.insertBefore(row, anchor ? anchor.nextElementSibling : tbody.firstElementChild);
        anchor = row;
    }
    if (!retained.size) {
        const cell = tbody.insertRow().insertCell();
        cell.colSpan = 12;
        cell.textContent = emptyMessage;
    }
}

function vpnProxyMbps(value) {
    return typeof value === 'number' && Number.isFinite(value) && value >= 0
        ? (value / 1000000).toFixed(2) : '—';
}

function vpnProxyTrendElement(tag, attributes, text) {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    if (text !== undefined) element.textContent = text;
    return element;
}

function vpnProxyTrendReadout() {
    const cursor = document.getElementById('vpn-proxy-trend-cursor');
    const g = vpnProxyTrendGeometry;
    if (!cursor || !g) return;
    const {samples, x, top, bottom} = g;
    const selected = vpnProxyTrendHover == null ? samples.at(-1)
        : samples.reduce((nearest, item) => !nearest || Math.abs(item.time - vpnProxyTrendHover) < Math.abs(nearest.time - vpnProxyTrendHover) ? item : nearest, null);
    cursor.setAttribute('visibility', selected && vpnProxyTrendHover != null ? 'visible' : 'hidden');
    if (!selected) {
        vpnProxyText('vpn-proxy-trend-readout', '暂无有效带宽采样');
        return;
    }
    cursor.setAttribute('x1', x(selected.time));
    cursor.setAttribute('x2', x(selected.time));
    cursor.setAttribute('y1', top);
    cursor.setAttribute('y2', bottom);
    const time = formatLocalTimestamp(new Date(selected.time * 1000), {precision:'time', fallback:'—'});
    vpnProxyText('vpn-proxy-trend-readout', time + '  ·  下载 ' + vpnProxyMbps(selected.rx_bps) + ' Mbps  ·  上传 ' + vpnProxyMbps(selected.tx_bps) + ' Mbps');
}

function vpnProxyRenderTrend(snapshot) {
    vpnProxyTrendSnapshot = snapshot;
    const svg = document.getElementById('vpn-proxy-bandwidth-trend');
    const grid = document.getElementById('vpn-proxy-trend-grid');
    const reference = document.getElementById('vpn-proxy-trend-reference');
    if (!svg || !grid || !reference) return;
    const width = Math.round(svg.clientWidth), height = Math.round(svg.clientHeight);
    if (width < 100 || height < 60) return;
    svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
    const valid = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;
    const end = snapshot?.time;
    const history = Array.isArray(snapshot?.bandwidth_history) ? snapshot.bandwidth_history.slice(-60) : [];
    const samples = valid(end) ? history.filter(item => item && valid(item.time) && item.time >= end - 300 && item.time <= end).sort((a,b) => a.time-b.time) : [];
    const peak = Math.max(0, ...samples.flatMap(item => [item.rx_bps, item.tx_bps].filter(valid))) / 1000000;
    const rawStep = Math.max(0.25, peak / 4);
    const base = 10 ** Math.floor(Math.log10(rawStep));
    const step = ([1, 2, 2.5, 5, 10].find(n => n * base >= rawStep) || 10) * base;
    const max = step * 4 * 1000000;
    const label = value => Number(value.toPrecision(6)).toString();
    const left = Math.min(width / 3, Math.max(36, label(step * 4).length * 7 + 12));
    const right = width - 8, top = 10, bottom = height - 24;
    const x = time => left + (time - end + 300) * (right-left)/300;
    const y = rate => bottom - rate * (bottom-top)/max;
    vpnProxyTrendGeometry = {samples, x, top, bottom, valid, left, right, end};
    const nodes = [];
    for (let i = 0; i <= 4; i++) {
        const py = bottom - i * (bottom-top)/4;
        nodes.push(vpnProxyTrendElement('line', {x1:left,x2:right,y1:py,y2:py,class:'vpn-proxy-trend-gridline'}));
        nodes.push(vpnProxyTrendElement('text', {x:left-6,y:py,'text-anchor':'end','dominant-baseline':'middle'}, label(i*step)));
    }
    const divisions = width < 420 ? 2 : 5;
    for (let i = 0; i <= divisions; i++) {
        const px = left + i * (right-left)/divisions;
        nodes.push(vpnProxyTrendElement('line', {x1:px,x2:px,y1:top,y2:bottom,class:'vpn-proxy-trend-gridline'}));
        const clock = valid(end) ? formatLocalTimestamp(new Date((end-300+i*300/divisions)*1000), {precision:'hour_minute',fallback:'—'}) : '—';
        nodes.push(vpnProxyTrendElement('text', {x:px,y:height-5,'text-anchor':i===0?'start':i===divisions?'end':'middle'}, clock));
    }
    grid.replaceChildren(...nodes);
    const areas = [], points = [];
    for (const [id, key] of [['down','rx_bps'], ['up','tx_bps']]) {
        const segments = [];
        let segment = [], previous = null;
        const finish = () => { if (segment.length) segments.push(segment); segment = []; };
        for (const item of samples) {
            if (!valid(item[key])) { finish(); previous = null; continue; }
            if (previous != null && item.time - previous > 15) finish();
            segment.push([x(item.time).toFixed(1), y(item[key]).toFixed(1)]);
            previous = item.time;
        }
        finish();
        const paths = segments.map(segment => segment.map(([px,py], index) => (index ? 'L' : 'M') + px + ' ' + py).join(' '));
        document.getElementById('vpn-proxy-trend-' + id)?.setAttribute('d', paths.join(' '));
        segments.forEach((segment, index) => {
            if (segment.length > 1) {
                areas.push(vpnProxyTrendElement('path', {d:paths[index]+' L'+segment.at(-1)[0]+' '+bottom+' L'+segment[0][0]+' '+bottom+' Z',class:'vpn-proxy-trend-'+id+' vpn-proxy-trend-area'}));
            }
            const [px, py] = segment.at(-1);
            points.push(vpnProxyTrendElement('circle', {cx:px,cy:py,r:2.4,class:'vpn-proxy-trend-'+id+' vpn-proxy-trend-point'}));
        });
    }
    document.getElementById('vpn-proxy-trend-areas')?.replaceChildren(...areas);
    document.getElementById('vpn-proxy-trend-points')?.replaceChildren(...points);
    // Proxy budgets and interface traffic are not identical measurements.
    // Draw only in-range, enforced budgets as references, without flattening live traffic.
    const refs = [];
    const reserve = vpnProxyBandwidth.policy?.reserve_percent;
    if (vpnProxyBandwidth.protection_state === 'enforced' && valid(reserve) && reserve < 100 && samples.some(item => valid(item.rx_bps) || valid(item.tx_bps))) {
        for (const [id, capacity, name] of [['down',vpnProxyBandwidth.download_capacity_mbps,'下行预算'], ['up',vpnProxyBandwidth.upload_capacity_mbps,'上行预算']]) {
            const rate = capacity * (100-reserve)/100 * 1000000;
            if (!valid(capacity) || rate <= 0 || rate > max) continue;
            const line = vpnProxyTrendElement('line', {x1:left,x2:right,y1:y(rate),y2:y(rate),class:'vpn-proxy-trend-budget vpn-proxy-trend-'+id});
            line.append(vpnProxyTrendElement('title', {}, name + '参考：' + vpnProxyMbps(rate) + ' Mbps（非网卡总流量上限）'));
            refs.push(line);
        }
    }
    reference.replaceChildren(...refs);
    vpnProxyTrendReadout();
}

function vpnProxyBindTrend() {
    if (vpnProxyTrendScope && !vpnProxyTrendScope.disposed) return;
    const svg = document.getElementById('vpn-proxy-bandwidth-trend');
    vpnProxyTrendScope = window.GmsResources.scope('vpn-proxy-trend');
    const scope = vpnProxyTrendScope;
    scope.resizeObserver(() => vpnProxyRenderTrend(vpnProxyTrendSnapshot), svg);
    scope.listen(svg, 'pointermove', event => {
        const g = vpnProxyTrendGeometry;
        if (!g || !g.samples.length) return;
        const px = event.clientX - svg.getBoundingClientRect().left;
        vpnProxyTrendHover = px < g.left || px > g.right ? null : g.end-300+(px-g.left)*300/(g.right-g.left);
        vpnProxyTrendReadout();
    });
    scope.listen(svg, 'pointerleave', () => { vpnProxyTrendHover = null; vpnProxyTrendReadout(); });
}

function vpnProxyRenderPolicy(data) {
    vpnProxyBandwidth = data || {};
    const p = vpnProxyBandwidth.policy || {};
    const configured = Object.keys(p).length > 0;
    vpnProxyText('vpn-proxy-policy-state', !data ? '状态不可用' : !configured ? '未启用保护'
        : vpnProxyBandwidth.protection_state === 'enforced' ? '已配置 · 内核策略已验证' : '已配置 · 内核策略未确认');
    const key = JSON.stringify([vpnProxyBandwidth.download_capacity_mbps, vpnProxyBandwidth.upload_capacity_mbps, p]);
    // Never overwrite a user's in-progress edits on a polling tick.
    if (key !== vpnProxyPolicyKey && (vpnProxyPolicyKey === null || !document.getElementById('vpn-proxy-policy-details').open)) {
        const fields = {down: vpnProxyBandwidth.download_capacity_mbps, up: vpnProxyBandwidth.upload_capacity_mbps,
            reserve: p.reserve_percent ?? 20, 'client-down': p.client_down_mbps ?? 30,
            'client-up': p.client_up_mbps ?? 10, connections: p.max_connections ?? 128};
        for (const [name, value] of Object.entries(fields))
            document.getElementById('vpn-proxy-policy-' + name).value = value ?? '';
        vpnProxyPolicyKey = key;
    }
    document.getElementById('vpn-proxy-policy-save').disabled = vpnProxyBusy || vpnProxyBandwidth.available !== true;
    document.getElementById('vpn-proxy-limit-save').disabled = vpnProxyBusy || vpnProxyBandwidth.client_available !== true;
}

function editVpnProxyClientLimit(client) {
    if (vpnProxyBusy || !vpnProxyBandwidth.client_available) return;
    vpnProxyLimitTarget = client;
    const limit = vpnProxyBandwidth.policy?.clients?.[client];
    vpnProxyText('vpn-proxy-limit-target', client);
    document.getElementById('vpn-proxy-limit-down').value = limit?.down ?? 0;
    document.getElementById('vpn-proxy-limit-up').value = limit?.up ?? 0;
    document.getElementById('vpn-proxy-client-limit').hidden = false;
    document.getElementById('vpn-proxy-limit-down').focus();
}

function closeVpnProxyClientLimit() {
    vpnProxyLimitTarget = null;
    document.getElementById('vpn-proxy-client-limit').hidden = true;
}

async function vpnProxySavePolicy(body) {
    if (vpnProxyBusy) return;
    const client = body.action === 'client-limit';
    vpnProxyBusy = true;
    try {
        const confirmed = await showConfirmDialog('vpn-proxy 带宽保护',
            {
                confirmLabel: '应用策略',
                sections: [{fields: [
                    {label: '作用范围', value: client ? body.client : '全局', fullWidth: true},
                ]}],
                risks: ['运行中的代理会短暂中断，需管理员二次验证。'],
            });
        if (!confirmed) return;
        vpnProxyOperationError = '';
        document.querySelectorAll('#vpn-proxy-clients button, #vpn-proxy-policy-save, #vpn-proxy-limit-save, #vpn-proxy-allow-add, #vpn-proxy-start, #vpn-proxy-stop')
            .forEach(button => { button.disabled = true; });
        const result = await apiCall('/api/tools/vpn-proxy/bandwidth-control', 'POST', body,
            {timeoutMs: 430000, silentToast: true});
        if (!result.success) throw new Error(result.error || '策略更新失败');
        showToast('带宽策略已更新', 'success');
        if (client) closeVpnProxyClientLimit();
        else document.getElementById('vpn-proxy-policy-details').open = false;
        vpnProxyPolicyKey = null;
    } catch (error) {
        vpnProxyOperationError = '带宽策略操作失败：' + error.message;
        showToast(vpnProxyOperationError, 'error');
    } finally {
        vpnProxyBusy = false;
        await refreshVpnProxyPanel();
    }
}

function vpnProxyReadNumber(id) {
    const input = document.getElementById(id);
    return input.value !== '' && input.checkValidity() ? Number(input.value) : NaN;
}

function saveVpnProxyBandwidth() {
    if (vpnProxyBandwidth.available !== true) return;
    const read = key => vpnProxyReadNumber('vpn-proxy-policy-' + key);
    const body = {action: 'bandwidth-set', download_mbps: read('down'), upload_mbps: read('up'),
        reserve_percent: read('reserve'), client_down_mbps: read('client-down'),
        client_up_mbps: read('client-up'), max_connections: read('connections')};
    if (Object.values(body).slice(1).some(v => !Number.isInteger(v))
            || body.client_down_mbps > body.download_mbps || body.client_up_mbps > body.upload_mbps) {
        showToast('请填写有效的实测容量及限速参数', 'warning');
        return;
    }
    return vpnProxySavePolicy(body);
}

function saveVpnProxyClientLimit() {
    if (!vpnProxyLimitTarget || vpnProxyBandwidth.client_available !== true) return;
    const down = vpnProxyReadNumber('vpn-proxy-limit-down'), up = vpnProxyReadNumber('vpn-proxy-limit-up');
    if (!Number.isInteger(down) || !Number.isInteger(up) || (down === 0) !== (up === 0)
            || down > vpnProxyBandwidth.download_capacity_mbps || up > vpnProxyBandwidth.upload_capacity_mbps) {
        showToast('请输入有效限速值，或两个 0 恢复默认', 'warning');
        return;
    }
    return vpnProxySavePolicy({action: 'client-limit', client: vpnProxyLimitTarget,
        download_mbps: down, upload_mbps: up});
}

function vpnProxyRenderBandwidth(snapshot) {
    vpnProxyRenderTrend(snapshot);
    const resources = snapshot?.proxy_resources;
    const health = snapshot?.proxy_health;
    const validMetric = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;
    vpnProxyText('vpn-proxy-cpu', validMetric(resources?.cpu_percent) ? resources.cpu_percent.toFixed(1) + '%' : '—');
    vpnProxyText('vpn-proxy-memory', validMetric(resources?.memory_bytes) ? vpnProxyFormatBytes(resources.memory_bytes) : '—');
    vpnProxyText('vpn-proxy-probe', health?.state === 'failed' ? '探测失败' :
        health?.state === 'ready' && validMetric(health.latency_ms) ? formatLatencyMs(health.latency_ms) : '—');
    const bandwidth = snapshot?.bandwidth;
    const valid = bandwidth?.state === 'ready';
    const rate = value => valid && typeof value === 'number' && Number.isFinite(value) && value >= 0
        ? (value / 1000000).toFixed(2) + ' Mbps' : '—';
    vpnProxyText('vpn-proxy-rx', rate(bandwidth?.rx_bps));
    vpnProxyText('vpn-proxy-tx', rate(bandwidth?.tx_bps));
    const load = bandwidth?.utilization_percent;
    vpnProxyText('vpn-proxy-load', valid && typeof load === 'number' && Number.isFinite(load) && load >= 0
        ? load.toFixed(1) + '%' : '—');
    const node = document.getElementById('vpn-proxy-load');
    if (node) node.dataset.serviceState = valid && Number.isFinite(load)
        ? (load >= 90 ? 'failed' : load >= 75 ? 'activating' : 'active') : 'unknown';
    const total = snapshot?.sources?.connections === true && Array.isArray(snapshot.connected)
        ? snapshot.connected.reduce((sum, item) => sum + (Number(item.connections) || 0), 0) : null;
    vpnProxyText('vpn-proxy-connections', total == null ? '—' : String(total));
    const policy = vpnProxyBandwidth.policy;
    const reserve = policy?.reserve_percent;
    const down = vpnProxyBandwidth.download_capacity_mbps;
    const up = vpnProxyBandwidth.upload_capacity_mbps;
    const configured = policy && Object.keys(policy).length && validMetric(reserve) && reserve <= 100 && validMetric(down) && validMetric(up);
    vpnProxyText('vpn-proxy-budget', configured ? (down * (100-reserve)/100).toFixed(1) + ' / ' + (up * (100-reserve)/100).toFixed(1) + ' Mbps' : '未配置');
    const capacity = bandwidth?.download_capacity_mbps && bandwidth?.upload_capacity_mbps
        ? ' · 容量 下行 ' + bandwidth.download_capacity_mbps + ' / 上行 ' + bandwidth.upload_capacity_mbps + ' Mbps'
        : ' · 容量未配置';
    vpnProxyText('vpn-proxy-bandwidth-note', valid
        ? bandwidth.interface + ' · ' + bandwidth.sample_seconds + ' 秒采样' + capacity
        : bandwidth?.state === 'sampling' ? '正在采样' : '带宽数据不可用，请检查新版统计服务');
}

function vpnProxyRenderCopyField(id, value, reason) {
    const field = document.getElementById(id);
    const copy = document.getElementById(id + '-copy');
    if (!field || !copy) return;
    field.value = value;
    field.placeholder = value ? '' : reason;
    field.title = value || reason;
    copy.disabled = !value;
    copy.title = value ? '复制' : reason;
}

function vpnProxyRenderInstall(data, unavailableReason = '') {
    const config = data?.config || {};
    const routing = data?.routing || {};
    const commands = data?.install || {};
    const reason = unavailableReason || (!data?.installed ? '未检测到 vpn-proxy 部署'
        : config.installer_enabled === false ? '安装服务未启用'
        : routing.available !== true ? '分流控制能力未确认'
        : !routing.signed_policy_url || !routing.policy_version ? '签名策略未确认，请先发布策略'
        : '安装命令未确认');
    vpnProxyInstallCommands = {
        linux: typeof commands.linux === 'string' ? commands.linux : '',
        windows: typeof commands.windows === 'string' ? commands.windows : '',
    };
    for (const platform of ['linux', 'windows']) {
        vpnProxyRenderCopyField('vpn-proxy-' + platform + '-command', vpnProxyInstallCommands[platform], reason);
    }
    vpnProxyText('vpn-proxy-install-state', vpnProxyInstallCommands.linux && vpnProxyInstallCommands.windows
        ? '安装命令已就绪' : reason);
}

function vpnProxyRender(data) {
    vpnProxyRenderRouting(data.routing);
    vpnProxyRenderPolicy(data.bandwidth_control);
    vpnProxyRenderBandwidth(data.clients);
    const services = data.services || {};
    vpnProxyRenderService('vpn-proxy-status', services.proxy);
    vpnProxyRenderService('vpn-proxy-firewall', services.firewall);
    vpnProxyRenderService('vpn-proxy-stats', services.stats);
    vpnProxyRenderService('vpn-proxy-installer', services.installer);

    const config = data.config || {};
    vpnProxyText('vpn-proxy-endpoint',
        config.proxy_url ? '代理地址：' + config.proxy_url : '当前未检测到已部署的代理配置');
    // Rows and counts come from the same server-side client aggregation.
    // A failed source remains unknown, not zero.
    const summary = data.client_summary || {};
    const statsError = data.stats_error || null;
    const access = data.client_access || {};
    const rows = Array.isArray(data.client_rows) ? data.client_rows : [];
    const allowed = Array.isArray(config.allowed_clients) ? config.allowed_clients : [];
    vpnProxyRenderClients(rows, access, statsError || '暂无客户端或授权网段', allowed.length);
    vpnProxyText('vpn-proxy-client-note',
        (summary.connected != null ? '当前接入 ' + summary.connected : 'TCP 统计不可用') +
        ' · ' + (summary.recent != null ? '最近 ' + (data.clients?.window_seconds || 300) + ' 秒活跃 ' + summary.recent : '访问统计不可用') +
        ' · 已禁用 ' + (summary.disabled ?? '—') +
        ' · 授权规则 ' + allowed.length);
    document.getElementById('vpn-proxy-allow-add').disabled = vpnProxyBusy || access.allowlist_available !== true;
    vpnProxyText('vpn-proxy-allow-note', (access.allowlist_available ? '' : '授权管理不可用，请确认新版 vpn-proxy 已部署。') +
        '移除仅删除对应授权规则；共享网段单独成行。修改授权将重启防火墙和代理，短暂中断现有连接。');
    vpnProxyRenderInstall(data);
    const start = document.getElementById('vpn-proxy-start');
    const stop = document.getElementById('vpn-proxy-stop');
    if (start) start.disabled = vpnProxyBusy || !data.installed || data.control_available?.start !== true
        || !['inactive', 'failed'].includes(services.proxy);
    if (stop) stop.disabled = vpnProxyBusy || data.control_available?.stop !== true || services.proxy !== 'active';
}

async function refreshVpnProxyPanel(signal = null) {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', () => refreshVpnProxyPanel());
    }
    const generation = ++vpnProxyRequestGeneration;
    try {
        const payload = await apiCall('/api/tools/vpn-proxy/status', 'GET', null, {
            signal, background: Boolean(signal), silentToast: Boolean(signal)
        });
        if (generation !== vpnProxyRequestGeneration || !ModalManager.isOpen('vpn-proxy-modal')) return;
        if (!payload.success) throw new Error(payload.error || '读取失败');
        vpnProxyText('vpn-proxy-error', vpnProxyOperationError);
        vpnProxyRender(payload.data || {});
    } catch (error) {
        if (isApiRequestCancelled(error, signal)) return;
        if (generation !== vpnProxyRequestGeneration || !ModalManager.isOpen('vpn-proxy-modal')) return;
        // Clear the previous successful snapshot: stale service/client data
        // must never remain presented as live data after a poll error.
        vpnProxyText('vpn-proxy-error', '状态读取失败：' + error.message);
        for (const id of ['vpn-proxy-status', 'vpn-proxy-firewall', 'vpn-proxy-stats',
                          'vpn-proxy-installer']) vpnProxyRenderService(id, 'unavailable', '状态不可用');
        vpnProxyText('vpn-proxy-endpoint', '无法确认当前代理服务状态');
        vpnProxyText('vpn-proxy-client-note', '数据不可用');
        vpnProxyRenderPolicy(null);
        vpnProxyRenderBandwidth(null);
        vpnProxyRenderClients([], {}, '统计数据不可用');
        document.getElementById('vpn-proxy-allow-add').disabled = true;
        vpnProxyRenderRouting(null);
        vpnProxyRenderInstall(null, '状态读取失败，安装命令未确认');
        document.getElementById('vpn-proxy-start').disabled = true;
        document.getElementById('vpn-proxy-stop').disabled = true;
    }
}

function openVpnProxyPanel() {
    vpnProxyOperationError = '';
    closeVpnProxyClientLimit();
    document.getElementById('vpn-proxy-policy-details').open = false;
    vpnProxyPolicyKey = null;
    vpnProxyRoutingKey = null;
    document.getElementById('vpn-proxy-identities-details').open = false;
    vpnProxyResetIdentities('点击“加载 / 刷新列表”获取身份记录');
    vpnProxyRenderRouting(null, '正在确认签名策略');
    vpnProxyRenderInstall(null, '正在确认安装命令');
    ModalManager.open('vpn-proxy-modal');
    vpnProxyBindTrend();
    vpnProxyRenderTrend(null);
    ModalManager.onClose('vpn-proxy-modal', () => {
        vpnProxyTrendScope?.dispose();
        vpnProxyTrendScope = null;
        vpnProxyTrendSnapshot = null;
        vpnProxyTrendGeometry = null;
        vpnProxyTrendHover = null;
        vpnProxyIdentitiesRequest++;
        document.getElementById('vpn-proxy-identities')?.replaceChildren();
        vpnProxyText('vpn-proxy-identities-state', '');
        vpnProxyRequestGeneration++;
        if (vpnProxyPolling !== null) {
            vpnProxyPolling.stop();
            vpnProxyPolling = null;
        }
    });
    if (vpnProxyPolling === null) {
        vpnProxyPolling = window.gmsStartPolling(signal => {
            if (ModalManager.isOpen('vpn-proxy-modal') && !vpnProxyBusy) return refreshVpnProxyPanel(signal);
        }, {interval: 5000, signal: window.GmsDocumentAbort?.signal});
    }
    refreshVpnProxyPanel(vpnProxyPolling.signal);
}

function closeVpnProxyPanel() { ModalManager.close('vpn-proxy-modal'); }

async function vpnProxyControl(action) {
    if (vpnProxyBusy) return;
    const verb = action === 'start' ? '启动' : '停止';
    vpnProxyBusy = true;
    try {
        const confirmed = await showConfirmDialog('vpn-proxy 服务控制',
        '确定' + verb + '代理服务吗？' + (action === 'stop' ? '已连接的客户端代理请求将中断。' : ''));
        if (!confirmed) return;
        vpnProxyOperationError = '';
        document.querySelectorAll('#vpn-proxy-clients button, #vpn-proxy-allow-add, #vpn-proxy-start, #vpn-proxy-stop')
            .forEach(button => { button.disabled = true; });
        const response = await apiCall('/api/tools/vpn-proxy/control', 'POST', {action}, {timeoutMs: 430000, silentToast: true});
        if (!response.success) throw new Error(response.error || '操作失败');
        showToast('vpn-proxy 已' + verb, 'success');
    } catch (error) {
        vpnProxyOperationError = verb + '失败：' + error.message;
        showToast(vpnProxyOperationError, 'error');
    } finally {
        vpnProxyBusy = false;
        await refreshVpnProxyPanel();
    }
}

async function vpnProxyToggleClientAccess(client, action) {
    if (vpnProxyBusy || !['enable', 'disable', 'allow-add', 'allow-remove'].includes(action)) return;
    const label = ({disable:'禁用', enable:'启用', 'allow-add':'授权', 'allow-remove':'移除授权'})[action];
    const allowlist = action.startsWith('allow-');
    vpnProxyBusy = true;
    try {
        const confirmed = await showConfirmDialog('vpn-proxy 客户端访问控制',
            {
                confirmLabel: label,
                sections: [{fields: [{label: '客户端', value: client, fullWidth: true}]}],
                risks: allowlist ? ['将重启防火墙和代理（已停止的代理也会启动），现有连接可能中断；其他覆盖网段仍可能允许访问。']
                    : action === 'disable' ? ['将阻止新请求；已有长连接可能继续保持。'] : [],
            });
        if (!confirmed) return;
        vpnProxyOperationError = '';
        document.querySelectorAll('#vpn-proxy-clients button, #vpn-proxy-allow-add, #vpn-proxy-start, #vpn-proxy-stop')
            .forEach(button => { button.disabled = true; });
        const response = await apiCall('/api/tools/vpn-proxy/client-control', 'POST', {client, action}, {timeoutMs: 430000, silentToast: true});
        if (!response.success) throw new Error(response.error || '操作失败');
        showToast(label + '成功：' + client, 'success');
        if (action === 'allow-add') {
            const input = document.getElementById('vpn-proxy-allow-input');
            if (input.value.trim() === client) input.value = '';
        }
    } catch (error) {
        vpnProxyOperationError = label + '失败：' + error.message;
        showToast(vpnProxyOperationError, 'error');
    } finally {
        vpnProxyBusy = false;
        await refreshVpnProxyPanel();
    }
}

function addVpnProxyClientNetwork() {
    const value = document.getElementById('vpn-proxy-allow-input').value.trim();
    if (!value) { showToast('请输入客户端 IP 或网段', 'warning'); return; }
    return vpnProxyToggleClientAccess(value, 'allow-add');
}

// ==================== 客户端身份审核 ====================
// 只读指纹核对与人工审批：不自动加载、不轮询，仅在用户点击时请求。
// 管理员提权、失败提示与“至多一次”的重试语义全部复用 apiCall 默认行为。
const VPN_PROXY_IDENTITY_STATUSES = {pending: '待审核', registered: '已注册', blocked: '已屏蔽'};
// 审批只管理回执身份信任：批准/拒绝/吊销/解除屏蔽都不改变代理访问或授权白名单。
const VPN_PROXY_IDENTITY_ACTIONS = {
    approve: {label: '批准', success: '已批准', danger: false, statuses: ['pending'],
        note: '批准仅表示信任该客户端的回执身份，不改变代理访问与授权白名单；请先通过可信渠道核对指纹。'},
    reject: {label: '拒绝', success: '已拒绝', danger: true, statuses: ['pending'],
        note: '拒绝后阻止该客户端提交后续回执。'},
    revoke: {label: '吊销', success: '已吊销', danger: true, statuses: ['registered'],
        note: '吊销后阻止该客户端提交后续回执。'},
    unblock: {label: '解除屏蔽', success: '已解除屏蔽', danger: false, statuses: ['blocked'],
        note: '仅允许该客户端重新发起注册申请，不改变网络授权。'},
};

function vpnProxyValidIdentityClient(clientId) {
    return typeof clientId === 'string' && /^[0-9a-f]{64}$/.test(clientId);
}

function vpnProxyResetIdentities(message) {
    vpnProxyIdentitiesRequest++;
    const tbody = document.getElementById('vpn-proxy-identities');
    if (tbody) {
        const row = document.createElement('tr');
        const cell = row.insertCell();
        cell.colSpan = 6;
        cell.textContent = message;
        tbody.replaceChildren(row);
    }
    vpnProxyText('vpn-proxy-identities-state', message ? '尚未加载' : '');
}

function vpnProxyRenderIdentities(items) {
    const tbody = document.getElementById('vpn-proxy-identities');
    if (!tbody) return;
    const rows = (Array.isArray(items) ? items : []).filter(item =>
        item && typeof item === 'object' && vpnProxyValidIdentityClient(item.client_id));
    const fragment = document.createDocumentFragment();
    const counts = {pending: 0, registered: 0, blocked: 0};
    if (!rows.length) {
        const row = document.createElement('tr');
        const cell = row.insertCell();
        cell.colSpan = 6;
        cell.textContent = '暂无客户端身份记录';
        fragment.append(row);
    }
    for (const item of rows) {
        const status = VPN_PROXY_IDENTITY_STATUSES[item.status] ? item.status : null;
        if (status) counts[status]++;
        const row = document.createElement('tr');
        const fingerprint = row.insertCell();
        const code = document.createElement('code');
        code.textContent = item.client_id;
        code.style.wordBreak = 'break-all';
        fingerprint.append(code);
        const state = row.insertCell();
        state.textContent = status ? VPN_PROXY_IDENTITY_STATUSES[status] : '未知状态';
        state.className = 'vpn-proxy-client-state '
            + (status === 'registered' ? 'is-enabled' : status === 'blocked' ? 'is-disabled' : '');
        const source = row.insertCell();
        source.textContent = typeof item.source_ip === 'string' && item.source_ip ? item.source_ip : '—';
        source.title = '来源 IP 仅供参考，不作为信任依据';
        const seen = row.insertCell();
        seen.textContent = Number.isFinite(item.last_seen) && item.last_seen > 0
            ? formatLocalTimestamp(new Date(item.last_seen * 1000), {precision:'time', fallback:'—'}) : '—';
        const current = row.insertCell();
        current.textContent = item.current === true ? '已收到' : '—';
        if (item.current === true) current.title = '最近 150 秒内对当前策略版本的签名监听回执有效';
        const actions = row.insertCell();
        if (!status) { actions.textContent = '—'; fragment.append(row); continue; }
        const group = document.createElement('div');
        group.className = 'ui-table-actions';
        for (const [action, spec] of Object.entries(VPN_PROXY_IDENTITY_ACTIONS)) {
            if (!spec.statuses.includes(status)) continue;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = spec.danger ? 'btn-xxs btn-danger' : 'btn-xxs';
            button.textContent = spec.label;
            button.title = spec.label + ' ' + item.client_id;
            button.addEventListener('click', () => vpnProxyIdentityAction(item, action));
            group.append(button);
        }
        actions.append(group);
        fragment.append(row);
    }
    tbody.replaceChildren(fragment);
    const skipped = (Array.isArray(items) ? items.length : 0) - rows.length;
    vpnProxyText('vpn-proxy-identities-state', '已加载 ' + rows.length + ' 条：待审核 ' + counts.pending
        + ' · 已注册 ' + counts.registered + ' · 已屏蔽 ' + counts.blocked
        + (skipped > 0 ? '；忽略 ' + skipped + ' 条无效记录' : ''));
}

async function refreshVpnProxyIdentities() {
    if (this?.matches?.('button[data-busy-size]')) {
        return withActionButtonBusy(this, '刷新中', () => refreshVpnProxyIdentities());
    }
    if (vpnProxyBusy || !ModalManager.isOpen('vpn-proxy-modal')) return;
    const generation = ++vpnProxyIdentitiesRequest;
    try {
        const payload = await apiCall('/api/tools/vpn-proxy/identities', 'GET');
        if (generation !== vpnProxyIdentitiesRequest || !ModalManager.isOpen('vpn-proxy-modal')) return;
        if (!payload.success || !Array.isArray(payload.data?.items)) throw new Error(payload.error || '身份数据无效');
        vpnProxyRenderIdentities(payload.data?.items);
    } catch (error) {
        if (isApiRequestCancelled(error, null)) return;
        if (generation !== vpnProxyIdentitiesRequest || !ModalManager.isOpen('vpn-proxy-modal')) return;
        vpnProxyResetIdentities(error.status === 404 ? '请升级代理管理服务' : '读取失败，' + error.message);
        vpnProxyText('vpn-proxy-identities-state', '读取失败');
    }
}

async function vpnProxyIdentityAction(item, action) {
    const spec = VPN_PROXY_IDENTITY_ACTIONS[action];
    if (vpnProxyBusy || !spec?.statuses.includes(item.status)) return;
    const generation = vpnProxyIdentitiesRequest;
    vpnProxyBusy = true;
    let submitted = false;
    try {
        const confirmed = await showConfirmDialog('vpn-proxy 客户端身份审核',
            {
                confirmLabel: spec.label,
                sections: [{fields: [
                    {label: '指纹', value: item.client_id, fullWidth: true},
                    {label: '来源 IP', value: (item.source_ip || '未知') + '（仅参考）', fullWidth: true},
                ]}],
                risks: [spec.note],
            });
        if (!confirmed || generation !== vpnProxyIdentitiesRequest || !ModalManager.isOpen('vpn-proxy-modal')) return;
        submitted = true;
        document.querySelectorAll('#vpn-proxy-identities button').forEach(button => { button.disabled = true; });
        const response = await apiCall('/api/tools/vpn-proxy/identities', 'POST',
            {action, client_id: item.client_id}, {silentToast: true});
        if (!response.success) throw new Error(response.error || '操作失败');
        showToast(spec.success, 'success');
    } catch (error) {
        showToast('身份审核操作失败，' + error.message, 'error');
    } finally {
        vpnProxyBusy = false;
        if (submitted && generation === vpnProxyIdentitiesRequest) await refreshVpnProxyIdentities();
    }
}

function startVpnProxyService() { return vpnProxyControl('start'); }
function stopVpnProxyService() { return vpnProxyControl('stop'); }

async function vpnProxyCopyCommand(id) {
    const platform = id === 'vpn-proxy-linux-command' ? 'linux' : 'windows';
    const value = vpnProxyInstallCommands[platform] || '';
    if (!value) { showToast(document.getElementById(id)?.placeholder || '安装命令未确认', 'warning'); return; }
    try {
        await copyTextToClipboard(value);
        showToast('已复制客户端一键安装命令', 'success');
    } catch (_) {
        showToast('复制失败，请选中文本手动复制', 'error');
    }
}
function copyVpnProxyLinux() { return vpnProxyCopyCommand('vpn-proxy-linux-command'); }
function copyVpnProxyWindows() { return vpnProxyCopyCommand('vpn-proxy-windows-command'); }


function vpnProxyRenderRouting(routing, unavailableReason = '') {
    vpnProxyRouting = routing || {};
    const select = document.getElementById('vpn-proxy-routing-mode');
    const save = document.getElementById('vpn-proxy-routing-save');
    const signed = document.getElementById('vpn-proxy-signed-policy-url');
    if (!select || !save || !signed) return;
    const ready = vpnProxyRouting.available === true;
    const key = JSON.stringify([ready, vpnProxyRouting.mode]);
    if (key !== vpnProxyRoutingKey) {
        select.value = ready ? vpnProxyRouting.mode : 'smart';
        vpnProxyRoutingKey = key;
    }
    select.disabled = !ready || vpnProxyBusy;
    save.disabled = !ready || vpnProxyBusy;
    const operation = document.getElementById("vpn-proxy-routing-action");
    const domain = document.getElementById("vpn-proxy-routing-domain");
    const editable = ready && vpnProxyRouting.domain_edit_available === true;
    if (operation) {
        operation.disabled = !ready || vpnProxyBusy;
        for (const option of operation.options) if (option.value !== "mode") option.disabled = !editable;
        if (!editable) operation.value = "mode";
    }
    if (domain) domain.disabled = !editable || vpnProxyBusy;
    const domains = vpnProxyRouting.policy?.proxy_domains;
    vpnProxyText("vpn-proxy-routing-domains", Array.isArray(domains) ? "代理域名：" + (domains.join("、") || "无") : "代理域名待确认");
    const history = vpnProxyRouting.history;
    vpnProxyText("vpn-proxy-routing-history", Array.isArray(history) && history.length ? "最近发布版本：" + history.map(item => item.version).join("、") : "发布历史待确认");
    const signedVersion = typeof vpnProxyRouting.policy_version === 'string' && /^[1-9][0-9]{0,18}$/.test(vpnProxyRouting.policy_version) ? vpnProxyRouting.policy_version : null;
    const signedUrl = ready && signedVersion ? (vpnProxyRouting.signed_policy_url || '') : '';
    vpnProxyRenderCopyField('vpn-proxy-signed-policy-url', signedUrl, unavailableReason || (ready
        ? '签名策略未确认，请先发布策略' : '分流控制能力未确认'));
    const receipt = vpnProxyRouting.receipt_summary;
    // Listener observation only: never reword it as verified traffic routing.
    const observed = receipt ? ' · 当前版本客户端监听回执 ' + receipt.observed_current + '/' + receipt.registered : ' · 客户端监听回执未知';
    const verified = ready && typeof vpnProxyRouting.revision === 'string' && /^[a-f0-9]{64}$/.test(vpnProxyRouting.revision);
    vpnProxyText('vpn-proxy-routing-state', ready
        ? (verified ? '服务端配置摘要已确认' : '服务端配置摘要未确认') + (signedVersion ? ' · 签名包版本 ' + signedVersion : ' · 签名包未确认') + observed + ' · 实际规则生效未知 · Geo 数据' + (vpnProxyRouting.policy?.geodata ? '启用' : '未启用')
        : '分流能力未部署或安装服务未启用');
}

async function saveVpnProxyRouting() {
    if (vpnProxyBusy || vpnProxyRouting.available !== true) return;
    const mode = document.getElementById('vpn-proxy-routing-mode').value;
    const action = document.getElementById('vpn-proxy-routing-action')?.value || 'mode';
    let body = {mode};
    if (action !== 'mode') {
        if (vpnProxyRouting.domain_edit_available !== true || !['routing-domain-add', 'routing-domain-remove'].includes(action)) return;
        const domain = document.getElementById('vpn-proxy-routing-domain').value.trim().toLowerCase();
        if (domain.length > 253 || !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/.test(domain)) { showToast('请输入合法域名后缀', 'warning'); return; }
        body = {action, domain};
    } else if (!['smart', 'specified', 'global', 'direct'].includes(mode)) return;
    vpnProxyBusy = true;
    try {
        if (!await showConfirmDialog('vpn-proxy 分流策略',
            {
                confirmLabel: '发布策略',
                sections: [{fields: [{label: '作用范围', value: body.domain || '客户端分流策略', fullWidth: true}]}],
                risks: ['需管理员二次验证；已注册签名运行时的客户端将在同步后重新加载，实际生效仍待确认。'],
            })) return;
        vpnProxyOperationError = '';
        document.getElementById('vpn-proxy-routing-save').disabled = true;
        const result = await apiCall('/api/tools/vpn-proxy/routing-control', 'POST', body,
            {timeoutMs: 430000, silentToast: true});
        if (!result.success) throw new Error(result.error || '策略发布失败');
        showToast('策略已发布，客户端生效待确认', 'success');
        vpnProxyRoutingKey = null;
    } catch (error) {
        vpnProxyOperationError = '分流策略发布失败：' + error.message;
        showToast(vpnProxyOperationError, 'error');
    } finally {
        vpnProxyBusy = false;
        await refreshVpnProxyPanel();
    }
}

async function copyVpnProxySignedPolicy() {
    const value = document.getElementById('vpn-proxy-signed-policy-url')?.value;
    if (vpnProxyRouting.available !== true || !value) {
        showToast('签名策略未确认', 'warning'); return;
    }
    try {
        await copyTextToClipboard(value);
        showToast('已复制签名策略地址', 'success');
    } catch (_) { showToast('复制失败，请选中文本手动复制', 'error'); }
}
