// Redmine knowledge; loaded by page.html in dependency order.
// 知识库：成熟案例、批量导入、案例分析和回复草稿。
let currentCaseOffset = 0;
let selectedCaseEntry = null;

function selectCaseEntry(action, id) {
  selectedCaseEntry = `${action}:${id}`;
  document.querySelectorAll("#casesList .case-card").forEach(entry => {
    entry.classList.toggle("active", `${entry.dataset.click}:${entry.dataset.a0}` === selectedCaseEntry);
  });
}
const casePageSize = 30;
let pendingInternalCaseId = null;
const REDMINE_CASE_VIEW_STORAGE_KEY = 'redmineCaseView';
const REDMINE_CASE_VIEWS = new Set(['facts', 'cases']);
let caseView = new URLSearchParams(window.location.search).get('case_view') || '';
if (!REDMINE_CASE_VIEWS.has(caseView)) {
  try { caseView = window.GmsPageRefresh.tabs.read(REDMINE_CASE_VIEW_STORAGE_KEY, 'facts') || ''; } catch(_) { caseView = ''; }
}
if (!REDMINE_CASE_VIEWS.has(caseView)) caseView = 'facts';

function switchCaseView(view, {persist = true, load = true} = {}) {
  const nextView = REDMINE_CASE_VIEWS.has(view) ? view : 'facts';
  if (caseView !== nextView) selectedCaseEntry = null;
  caseView = nextView;
  document.getElementById('viewBtnFacts').classList.toggle('active', caseView === 'facts');
  document.getElementById('viewBtnCases').classList.toggle('active', caseView === 'cases');
  if (persist) {
    try { window.GmsPageRefresh.tabs.write(REDMINE_CASE_VIEW_STORAGE_KEY, caseView); } catch(_) {}
    var url = new URL(window.location.href);
    if (caseView === 'facts') url.searchParams.delete('case_view');
    else url.searchParams.set('case_view', caseView);
    window.history.replaceState({}, '', url.toString());
  }
  currentCaseOffset = 0;
  if (load) loadCases();
}

function submitCaseSearch(event) {
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  currentCaseOffset = 0;
  return loadCases();
}

async function loadCases() {
  const search = (document.getElementById('caseSearchInput') || {}).value || '';
  try {
    if (caseView === 'facts') {
      const data = await api(`/api/redmine-agent/cases?limit=${casePageSize}&offset=${currentCaseOffset}&search=${encodeURIComponent(search)}`);
      renderFactsList(data.items || [], data.total || 0);
    } else {
      const data = await api(`/api/redmine-agent/mature-cases?limit=${casePageSize}&offset=${currentCaseOffset}&search=${encodeURIComponent(search)}`);
      renderCasesList(data.items || [], data.total || 0);
    }
  } catch (e) {
    const box = document.getElementById('casesList');
    if (box) box.innerHTML = `<div class="ui-sidebar-empty">加载失败: ${esc(e.message)}</div>`;
  }
}

function renderFactsList(items, total) {
  const box = document.getElementById('casesList');
  if (!items.length) {
    box.innerHTML = '<div class="ui-sidebar-empty">暂无已导入的工单。点击顶部「📚 导入」粘贴工单号,或导入最近20个我的指派。</div>';
    return;
  }
  box.innerHTML = items.map(f => {
    const sig = f.error_signature ? `<span class="case-sig">${esc(f.error_signature)}</span>` : '';
    const scope = [f.chip_platform, f.android_version, f.certification_type, f.module].filter(Boolean).map(esc).join(' / ');
    const conf = f.confidence ? `<span class="muted case-confidence">置信度 ${esc(f.confidence)}</span>` : '';
    return `<div class="case-card ui-compact-list-item ${selectedCaseEntry === `showCaseFact:${f.issue_id}` ? 'active' : ''}" data-click="showCaseFact" data-a0="${f.issue_id}">
      <div class="ui-compact-list-copy"><div class="case-head"><span class="case-status ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.verificationToneClass('draft') : 'is-warning'} draft">${renderRedmineIssueLink(f.issue_id)}</span>${sig}${conf}</div>
      <div class="case-title" title="${esc(f.subject || '-')}">${esc(f.subject || '-')}</div>
      <div class="case-scope muted">${scope || '-'}</div>
      <div class="case-sources muted">${esc(f.problem_summary || '').slice(0,80)}</div></div>
    </div>`;
  }).join('') + `<div class="ui-sidebar-empty">共 ${total} 条工单事实</div>`;
}

function renderCasesList(items, total) {
  const box = document.getElementById('casesList');
  if (!items.length) {
    box.innerHTML = '<div class="ui-sidebar-empty">暂无成熟案例。请先点击顶部「📚 导入」结构化历史工单,再选中若干案例构建成熟案例。</div>';
    return;
  }
  box.innerHTML = items.map(c => {
    const status = c.status || 'draft';
    const badge = status === 'approved' ? '✅已审核' : status === 'draft' ? '📝草稿' : esc(status);
    const sig = c.canonical_error_signature ? `<span class="case-sig">${esc(c.canonical_error_signature)}</span>` : '';
    const scope = [c.chip_platform, c.android_version, c.certification_type, c.module].filter(Boolean).map(esc).join(' / ');
    return `<div class="case-card ui-compact-list-item ${selectedCaseEntry === `showCaseDetail:${c.case_id}` ? 'active' : ''}" data-click="showCaseDetail" data-a0="${c.case_id}">
      <div class="ui-compact-list-copy"><div class="case-head"><span class="case-status ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.verificationToneClass(status) : ''} ${esc(status)}">${badge}</span>${sig}</div>
      <div class="case-title" title="${esc(c.title || '-')}">${esc(c.title || '-')}</div>
      <div class="case-scope muted">${scope || '-'}</div>
      <div class="case-sources muted">来源: ${renderRedmineIssueLinks(c.source_issue_ids_json || [])}</div></div>
    </div>`;
  }).join('') + `<div class="ui-sidebar-empty">共 ${total} 个案例</div>`;
}

async function showCaseDetail(caseId) {
  selectCaseEntry("showCaseDetail", caseId);
  document.getElementById('caseDetailTitle').textContent = '案例 #' + caseId;
  const box = document.getElementById('caseDetail');
  box.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const c = await api(`/api/redmine-agent/mature-cases/${caseId}`);
    const sol = c.solution_json || {};
    const rules = c.rules_json || [];
    const sources = c.source_issue_ids_json || [];
    box.innerHTML = `
      <div class="field"><div class="field-label">标题</div><div class="field-content">${esc(c.title||'-')}</div></div>
      <div class="field"><div class="field-label">适用范围</div><div class="field-content">${esc([c.chip_platform,c.android_version,c.certification_type,c.module].filter(Boolean).join(' / ')||'-')}</div></div>
      <div class="field"><div class="field-label">问题摘要</div><div class="field-content">${esc(c.problem_summary||'-')}</div></div>
      <div class="field"><div class="field-label">根因</div><div class="field-content">${esc(c.root_cause||'-')}</div></div>
      <div class="field"><div class="field-label">解决方案</div><div class="field-content">${renderFormattedContent(sol.overview||'-','field-content')}</div></div>
      ${rules.length?`<div class="field"><div class="field-label">经验规则</div><div class="field-content">${rules.map(r=>esc((r.title||'')+(r.content?': '+r.content:''))).join('<br>')}</div></div>`:''}
      <div class="field"><div class="field-label">来源工单</div><div class="field-content">${renderRedmineIssueLinks(sources)}</div></div>
      <div class="case-actions">
        ${c.status!=='approved'?`<button data-click="approveCase" data-a0="${caseId}" data-busy-size="plain">✅ 审核通过</button>`:''}
        <button class="secondary" data-click="draftReply" data-a0="${sources[0]||0}" data-a1="${caseId}" data-busy-size="plain">✉️ 生成回复</button>
        <button class="secondary" data-click="startCreateInternalCase" data-a0="${caseId}" data-busy-size="long">📝 创建内部单</button>
      </div>`;
  } catch (e) { box.innerHTML = `<div class="muted">加载失败: ${esc(e.message)}</div>`; }
}

async function approveCase(caseId) {
  try { await api(`/api/redmine-agent/mature-cases/${caseId}/approve`, {method:'POST'}); notifyUser('已审核', '案例 #'+caseId+' 已标记为 approved'); loadCases(); showCaseDetail(caseId); }
  catch(e){ notifyUser('审核失败', e.message, 'error'); }
}

// ---- Batch import ----
function showBatchImportModal() {
  document.getElementById('batchImportIds').value = '';
  document.getElementById('batchImportResult').innerHTML = '';
  showModal('batchImportModal');
}

function _renderImportResult(data, resultBox) {
  const items = data.items || [];
  const done = items.filter(i => i.status === 'done' || i.status === 'exists').length;
  resultBox.innerHTML = `✅ 完成 ${done}/${items.length}${data.failed ? ` (失败 ${data.failed})` : ''}<br><span class="muted">${items.slice(0, 12).map(i => `${renderRedmineIssueLink(i.issue_id)}:${esc(i.status || '')}`).join('  ')}</span>`;
  notifyUser('批量导入完成', `成功 ${done}/${items.length}，已自动跳转「工单事实」查看`);
  hideModal('batchImportModal');
  switchCaseView('facts');
}

async function submitBatchImport() {
  const raw = document.getElementById('batchImportIds').value.trim();
  const reanalyze = document.getElementById('batchReanalyze').checked;
  const resultBox = document.getElementById('batchImportResult');
  if (!raw) { resultBox.innerHTML = '❌ 请先粘贴工单号,或点「导入最近20个」'; return; }
  resultBox.innerHTML = '⏳ 导入中...';
  try {
    const data = await api('/api/redmine-agent/issues/batch-import', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({issue_ids: raw, reanalyze})});
    _renderImportResult(data, resultBox);
  } catch(e){ resultBox.innerHTML = `❌ ${esc(e.message)}`; }
}

async function submitImportRecent(n) {
  const reanalyze = document.getElementById('batchReanalyze').checked;
  const resultBox = document.getElementById('batchImportResult');
  resultBox.innerHTML = `⏳ 导入最近 ${n} 个我的指派工单...`;
  try {
    const data = await api(`/api/redmine-agent/issues/import-recent?limit=${n}`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({assigned_like: '', reanalyze})});
    _renderImportResult(data, resultBox);
  } catch(e){ resultBox.innerHTML = `❌ ${esc(e.message)}`; }
}

// ---- Per-issue knowledge actions ----
async function toggleIssueWorkbench(issueId) {
  const panel = document.getElementById('issue-workbench-' + issueId);
  if (!panel) return;
  if (panel.style.display !== 'none') {
    panel.style.display = 'none';
    return;
  }
  panel.style.display = 'block';
  panel.innerHTML = '<div class="muted" style="padding:10px">正在汇总结构化事实、历史回复、附件证据和相似工单…</div>';
  try {
    const data = await api(`/api/redmine-agent/issues/${issueId}/workbench?similar_limit=8`);
    panel.innerHTML = renderIssueWorkbench(data);
  } catch (e) {
    panel.innerHTML = `<div class="muted" style="padding:10px">知识面板加载失败: ${esc(e.message)}</div>`;
  }
}

function renderIssueWorkbench(data) {
  const fact = data.fact || {};
  const sections = data.gms_like_sections || {};
  const scope = sections.scope || {};
  const evidence = data.evidence || {};
  const mature = data.mature_case || null;
  const similar = data.similar || [];
  const attachments = evidence.attachment_summary || [];
  const replies = evidence.reply_summary || [];
  const failures = evidence.failure_summary || [];
  const symptoms = sections.symptoms || [];
  const rules = sections.rules || [];
  const sourceIds = sections.source_issue_ids || [];
  return `
    <div class="workbench-grid">
      <section class="workbench-block">
        <div class="workbench-title">GMS风格结构化结论</div>
        <div class="kv-line"><b>范围</b><span>${esc([scope.chip_platform, scope.android_version, scope.test_version, scope.module].filter(Boolean).join(' / ') || '-')}</span></div>
        <div class="kv-line"><b>错误签名</b><span>${esc(fact.error_signature || (mature ? mature.canonical_error_signature : '') || '-')}</span></div>
        <div class="kv-line"><b>问题现象</b><span>${renderListText(symptoms, '暂无结构化现象')}</span></div>
        <div class="kv-line"><b>根因</b><span>${renderFormattedContent(sections.root_cause || '-', 'field-content')}</span></div>
        <div class="kv-line"><b>解决方案</b><span>${renderFormattedContent(sections.solution || '-', 'field-content')}</span></div>
        <div class="kv-line"><b>验证方式</b><span>${esc(sections.verification || '-')}</span></div>
        ${rules.length ? `<div class="kv-line"><b>经验规则</b><span>${rules.map(r => esc((r.title || '') + (r.content ? ': ' + r.content : ''))).join('<br>')}</span></div>` : ''}
      </section>
      <section class="workbench-block">
        <div class="workbench-title">历史依据</div>
        ${mature ? `<div class="mature-hit">命中成熟案例 #${mature.case_id}: ${esc(mature.title || '')}</div>` : '<div class="muted">暂无成熟案例命中，可先从相似工单构建。</div>'}
        <div class="similar-list">${similar.length ? similar.map(s => `
          <div class="ref-item">
            ${renderRedmineIssueLink(s.issue_id, {stopPropagation: false})}
            <span class="ref-badge ui-status ${window.GmsStatusSemantics ? window.GmsStatusSemantics.severityToneClass(s.similarity_level) : ''} ${esc(s.similarity_level || 'low')}">${esc(s.similarity_level || 'low')} ${s.score || 0}</span>
            <span class="ref-title">${esc(s.subject || '')}</span>
          </div>`).join('') : '<div class="muted">暂无相似历史工单。</div>'}</div>
        <div class="source-links">${sourceIds.length ? '来源: ' + renderRedmineIssueLinks(sourceIds, {stopPropagation: false}) : ''}</div>
      </section>
    </div>
    <div class="workbench-grid">
      <section class="workbench-block">
        <div class="workbench-title">附件 / 截图 / 日志证据</div>
        ${failures.length ? `<div class="mini-evidence-title">失败项</div>${failures.map(f => `<div class="evidence-line"><b>${esc(f.module || '-')}</b> ${esc(f.name || '')}<br><span>${esc(f.reason || '')}</span></div>`).join('')}` : ''}
        ${attachments.length ? attachments.map(a => renderAttachmentEvidence(a)).join('') : `<div class="muted">暂无本地解析结果；附件文件不存入内部知识库，请通过上方“Redmine附件 / 补丁”或 <a href="${esc(redmineIssueAttachmentsUrl(data.issue_id))}" target="_blank" rel="noopener noreferrer">Redmine 附件区</a> 查看源文件。</div>`}
      </section>
      <section class="workbench-block">
        <div class="workbench-title">历史回复摘要</div>
        ${replies.length ? replies.map(r => `
          <div class="reply-line">
            <div><b>${esc(r.user || '-')}</b> <span class="muted">${esc(formatRedmineAnalysisTime(r.created_on))}</span></div>
            ${r.notes ? `<div>${esc(r.notes)}</div>` : ''}
            ${r.details && r.details.length ? `<div class="muted">${r.details.map(d => esc([d.name, d.old_value, d.new_value].filter(Boolean).join(' -> '))).join('<br>')}</div>` : ''}
          </div>`).join('') : '<div class="muted">暂无可汇总的历史回复。</div>'}
      </section>
    </div>`;
}

function renderListText(items, emptyText) {
  if (!items || !items.length) return esc(emptyText || '-');
  return '<ul class="compact-list">' + items.slice(0, 8).map(item => `<li>${esc(item)}</li>`).join('') + '</ul>';
}

function renderAttachmentEvidence(a) {
  const detected = a.detected_errors || [];
  const failures = a.failures || [];
  const type = a.type || a.content_type || '';
  return `<div class="attachment-evidence">
    <div><b>${esc(a.filename || '-')}</b> <span class="muted">${esc(type || a.status || '')}</span></div>
    ${detected.length ? `<div class="detected-errors">${detected.map(esc).join(' / ')} ${a.certification_type ? '(' + esc(a.certification_type) + ')' : ''}</div>` : ''}
    ${failures.length ? failures.map(f => `<div class="evidence-line"><b>${esc(f.module || '-')}</b> ${esc(f.name || '')}<br><span>${esc(f.reason || '')}</span></div>`).join('') : ''}
    ${a.text_excerpt ? `<details><summary>OCR/文本摘录</summary><pre>${esc(a.text_excerpt)}</pre></details>` : ''}
  </div>`;
}

async function draftReply(issueId, matureCaseId) {
  openKnowledgeModal(`✉️ 回复草稿 #${issueId}`, '<div class="muted">生成中…</div>');
  try {
    const data = await api(`/api/redmine-agent/issues/${issueId}/draft-reply`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(matureCaseId ? {mature_case_id: matureCaseId} : {})});
    const body = `<div class="muted" style="margin-bottom:6px">Redmine ${renderRedmineIssueLink(issueId, {stopPropagation: false})} · 来源: ${data.source==='mature_case'?'成熟案例 #'+(data.mature_case_id||''):'相似工单'} · 模块 ${esc(data.module||'-')} ${data.error_signature?'/ '+esc(data.error_signature):''}</div>
      <textarea id="replyDraftArea" rows="14" style="width:100%">${esc(data.reply_draft||'')}</textarea>
      <div style="margin-top:8px"><button data-click="copyReplyDraft" data-r0="el" data-busy-size="short">复制</button></div>`;
    setKnowledgeBody(body);
  } catch(e){ setKnowledgeBody(`<div class="muted">失败: ${esc(e.message)}</div>`); }
}

async function agentReplyDraft(issueId, btn) {
  if (!issueId) return;
  if (btn) { btn.disabled = true; var oldBtn = btn.textContent; btn.textContent = '⏳ 生成中…'; }
  notifyUser('正在生成回复', '联网拉取工单详情、附件与历史回复，约 10-30s');
  try {
    const data = await api(`/api/redmine-agent/issues/${issueId}/agent-reply`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({force: false}),
    });
    const srcMap = {mature_case: '成熟案例 #' + (data.mature_case_id || ''), ai_analysis: 'AI 分析（联网）', similar_issues: '相似历史工单'};
    const srcLabel = srcMap[data.source] || data.source;
    const sigLine = data.error_signature ? ' / ' + data.error_signature : '';
    const similarText = (data.similar_issues || []).length
      ? ' · 相似历史 ' + (data.similar_issues || []).map(function(s) { return renderRedmineIssueLink(s.issue_id, {stopPropagation: false}); }).join(' ')
      : '';
    const summaryHtml = '来源: ' + esc(srcLabel || '-') + ' · 模块 ' + esc(data.module || '-') + esc(sigLine) + similarText;
    openRedmineReplyModal(issueId, data.reply_draft || '', {summaryHtml: summaryHtml});
  } catch (e) {
    notifyUser('生成失败', e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = oldBtn; }
  }
}

async function showCaseFact(issueId) {
  selectCaseEntry("showCaseFact", issueId);
  openKnowledgeModal(`📚 案例结构化 #${issueId}`, loadingOrbitHtml('正在加载案例...'));
  try {
    const f = await api(`/api/redmine-agent/cases/${issueId}`);
    setKnowledgeBody(`
      <div class="field"><div class="field-label">Redmine工单</div><div class="field-content">${renderRedmineIssueLink(issueId, {stopPropagation: false})}</div></div>
      <div class="field"><div class="field-label">平台/版本</div><div class="field-content">${esc(f.chip_platform||'-')} / ${esc(f.android_version||'-')} / ${esc(f.certification_type||'-')}</div></div>
      <div class="field"><div class="field-label">模块/错误签名</div><div class="field-content">${esc(f.module||'-')} / ${esc(f.error_signature||'-')} <span class="muted">(置信度 ${f.confidence||0})</span></div></div>
      <div class="field"><div class="field-label">问题摘要</div><div class="field-content">${esc(f.problem_summary||'-')}</div></div>
      <div class="field"><div class="field-label">根因</div><div class="field-content">${esc(f.root_cause||'-')}</div></div>
      <div class="field"><div class="field-label">解决方案</div><div class="field-content">${renderFormattedContent(f.solution||'-','field-content')}</div></div>
      <div class="case-actions">
        <button data-click="buildMatureFromIssue" data-a0="${issueId}" data-busy-size="long">🏗️ 构建成熟案例</button>
        <button class="secondary" data-click="draftReply" data-a0="${issueId}" data-busy-size="plain">✉️ 生成回复</button>
      </div>`);
  } catch(e){ setKnowledgeBody(`<div class="muted">失败: ${esc(e.message)}</div>`); }
}

async function buildMatureFromIssue(issueId) {
  try {
    const data = await api('/api/redmine-agent/mature-cases/build', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({issue_ids: String(issueId)})});
    notifyUser('已构建', '成熟案例 #'+data.case_id); hideModal('knowledgeModal'); loadCases();
  } catch(e){ notifyUser('构建失败', e.message, 'error'); }
}

function copyReplyDraft(btn) {
  const area = document.getElementById('replyDraftArea');
  if (!area) return;
  copyTextToClipboard(area.value).then(function() {
    notifyUser('已复制', '回复草稿已复制到剪贴板');
    if (btn) { var old = btn.textContent; btn.textContent = '✓'; window.GmsResources.timeout(function(){ if (btn.isConnected) btn.textContent = old; }, 1500); }
  }).catch(function() { notifyUser('复制失败', '请手动选中回复草稿复制', 'warning'); });
}

// ---- Internal issue creation ----
function startCreateInternalCase(caseId) { pendingInternalCaseId = caseId; showModal('internalCreateModal'); }

async function confirmInternalCreate() {
  if (!pendingInternalCaseId || confirmInternalCreate._busy) return;
  confirmInternalCreate._busy = true;
  const payload = {
    project_id: document.getElementById('internalProjectId').value,
    tracker_id: parseInt(document.getElementById('internalTrackerId').value)||1,
    priority_id: parseInt(document.getElementById('internalPriorityId').value)||2,
    assigned_to_id: document.getElementById('internalAssignedId').value || null,
    confirmed: true,
  };
  const caseId = pendingInternalCaseId;
  try {
    const url = `/api/redmine-agent/mature-cases/${caseId}/create-internal`;
    const data = await api(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
    pendingInternalCaseId = null;
    hideModal('internalCreateModal');
    if (data.success) notifyUser('已创建', '内部工单 #'+data.internal_issue_id);
    else notifyUser('创建未完成', data.error||'请检查 Redmine 凭据/配置', 'warning');
  } catch(e){ notifyUser('创建失败', e.message, 'error'); }
  finally { confirmInternalCreate._busy = false; }
}

// ---- Knowledge modal helpers ----
function openKnowledgeModal(title, body) {
  document.getElementById('knowledgeTitle').textContent = title;
  document.getElementById('knowledgeFooter').style.display = '';
  setKnowledgeBody(body);
  showModal('knowledgeModal');
}
function setKnowledgeBody(html) { document.getElementById('knowledgeBody').innerHTML = html; }
