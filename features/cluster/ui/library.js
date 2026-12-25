// Cluster suite library and deployment chunk; loaded by page.html in dependency order.
function archiveFolder(name){return String(name).replace(/\.(tar\.gz|tar\.bz2|zip|tgz|tar)$/i,'').replace(/[^A-Za-z0-9._+-]+/g,'_')}
function renderLibrary(){
 const body=document.querySelector('#library');if(!body)return;
 // 保存当前草稿（目标 Worker、目录名与焦点），
 // 后台每 10 秒的 refresh 会触发整体重绘——不保留时未提交的下发
 // 草稿被重置为默认目录、目标回到第一台 Worker。
 // 草稿按压缩包稳定标识（name|size）而非数组下标保存：清单前插入
 // 新压缩包后，按 i 恢复会把 cts.zip 的草稿套到 new-archive.zip 上。
 const drafts={};
 state.library.forEach(a=>{
  const key=archiveKey(a);
  const row=document.querySelector(`#library tr[data-archive-key="${cssEscape(key)}"]`);
  if(!row)return;
  const w=row.querySelector('select.library-worker'),f=row.querySelector('input.library-folder');
  if(w)drafts[key]={worker:w.value,folder:f?f.value:''};
 });
 const active=document.activeElement;
 const activeKey=active?.closest?.('tr')?.getAttribute('data-archive-key')||'';
 const activeField=active?(active.tagName==='INPUT'?'folder':active.tagName==='SELECT'?'worker':''):'';
 const workers=commandWorkers();
 body.innerHTML=state.library.map((a,i)=>{
  const key=archiveKey(a);
  // 同时保留 id（library-worker-${i}）与 class：既有冒烟测试与
  // deployArchive 兼容旧 id 选择器；草稿保存/恢复已改用 archive key。
  return `<tr data-archive-key="${esc(key)}"><td title="${esc(a.name)}">${esc(a.name)}${a.complete===false?' <span style="color:var(--danger-color)" title="压缩包不完整（可能下载中断），无法下发">不完整</span>':''}</td><td class="ui-col-num">${formatBytes(a.size)}</td><td>${formatLocalTimestamp(new Date(a.modified*1000),{fallback:'-'})}</td><td><select id="library-worker-${i}" class="library-worker">${workers.map(w=>`<option value="${esc(w.id)}">${esc(w.name||w.id)}</option>`).join('')}</select></td><td><input id="library-folder-${i}" class="library-folder" value="${esc(archiveFolder(a.name))}"></td><td><div class="ui-table-actions"><button class="primary" data-busy-size="long" data-action="deploy-archive" data-archive-key="${esc(key)}" ${workers.length&&a.complete!==false?'':'disabled title="没有可接收命令的在线 Worker 或压缩包不完整"'}>下发并解压</button> <button type="button" data-busy-size="plain" data-action="fingerprint-archive" data-archive-key="${esc(key)}" ${a.complete===false?'disabled':''} title="${esc(verifiedLibraryFingerprint(a)?.sha256 || '计算 SHA-256')}">校验 / 指纹</button> <button type="button" data-busy-size="long" data-action="warm-archive" data-archive-key="${esc(key)}" ${verifiedLibraryFingerprint(a)&&workers.some(w=>w.capabilities?.suite_cache_sha256_v1)?'':'disabled'}>预热到 Worker</button></div></td></tr>`;
 }).join('')||clusterLoadFailureRow('library','测试套件压缩包',6)||'<tr><td colspan="6" class="empty table-placeholder">Controller 套件目录中没有压缩包</td></tr>';
 body.setAttribute('aria-busy','false');
 // 恢复草稿：仅当条目仍存在且选项仍然有效。
 Object.keys(drafts).forEach(key=>{
  const row=document.querySelector(`#library tr[data-archive-key="${cssEscape(key)}"]`);
  if(!row)return;
  const w=row.querySelector('select.library-worker'),f=row.querySelector('input.library-folder');
  if(!w)return;
  if(drafts[key].worker&&Array.from(w.options).some(o=>o.value===drafts[key].worker))w.value=drafts[key].worker;
  if(f&&drafts[key].folder)f.value=drafts[key].folder;
 });
 // 恢复焦点（正在编辑的下发草稿输入框/下拉框），光标落在文本末尾。
 if(activeKey&&activeField){
  const row=document.querySelector(`#library tr[data-archive-key="${cssEscape(activeKey)}"]`);
  const restored=row?.querySelector(activeField==='folder'?'input.library-folder':'select.library-worker');
  if(restored&&restored!==document.body){
   restored.focus();
   if(activeField==='folder'&&typeof restored.setSelectionRange==='function'&&restored.value.length){
    try{restored.setSelectionRange(restored.value.length,restored.value.length)}catch(e){}
   }
  }
 }

}
function archiveKey(a){return `${a.name}|${a.size}`}
// Progress belongs to the library toolbar, not to rows that refresh/reorder.
const libraryProgress = new Map();
function renderLibraryProgress() {
 const status = document.querySelector('#library-progress');
 if (!status) return;
 const entries = Array.from(libraryProgress.values());
 const running = entries.filter(entry => !entry.finished);
 const visible = running.length ? running : entries;
 status.textContent = visible.length > 1
  ? `${visible.length} 项 · ${visible.map(entry => entry.text).join(' / ')}`
  : (visible[0]?.text || '');
 status.title = entries.map(entry => `${entry.label}: ${entry.detail}`).join('\n');
}
function setLibraryProgress(key, label, text, detail = text, finished = false) {
 libraryProgress.set(key, {label, text, detail, finished});
 renderLibraryProgress();
}
function finishLibraryOperation(key) {
 window.GmsResources.timeout(() => {
  libraryProgress.delete(key);
  activeDeployments.delete(key);
  renderLibraryProgress();
  renderLibrary();
 }, 15000);
}
function libraryDownloadPercent(result, size, limit) {
 const total = Number(result.total_bytes || size);
 const downloaded = Number(result.downloaded_bytes);
 if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(downloaded)) return null;
 return Math.round(Math.max(0, Math.min(downloaded / total, 1)) * limit);
}
const libraryFingerprints = new Map();
function verifiedLibraryFingerprint(archive) {
 const fingerprint = libraryFingerprints.get(archiveKey(archive));
 return fingerprint && fingerprint.modified === archive.modified && fingerprint.size === archive.size ? fingerprint : null;
}
async function fingerprintArchive(key) {
 const archive = state.library.find(a => archiveKey(a) === key); if (!archive || archive.complete===false || activeDeployments.has(key)) return;
 activeDeployments.add(key);
 try { const payload = await api(`/api/cluster/suite-library/${encodeURIComponent(archive.name)}/fingerprint`, {method:'POST'}); libraryFingerprints.set(key, payload.data ?? payload); toast('资源指纹已计算'); }
 catch (error) { toast(error.message); }
 finally { activeDeployments.delete(key); renderLibrary(); }
}
async function warmArchive(key) {
 const archive = state.library.find(a => archiveKey(a) === key); if (!archive || archive.complete===false || activeDeployments.has(key)) return;
 const row = document.querySelector(`#library tr[data-archive-key="${cssEscape(key)}"]`);
 const worker = row?.querySelector('select.library-worker')?.value;
 const fingerprint = verifiedLibraryFingerprint(archive);
 if (!worker || !fingerprint || !commandWorkers().some(w => w.id === worker && w.capabilities?.suite_cache_sha256_v1)) { toast('请选择支持 SHA-256 缓存的在线 Worker，并先校验指纹'); return; }
 activeDeployments.add(key);
 const label = `${archive.name} → ${worker}`;
 setLibraryProgress(key, label, '预热 0%', '准备缓存预热');
 try {
  const safe = archive.name.replace(/[^A-Za-z0-9._+-]/g, '_');
  const url = `${location.origin}/api/cluster/suite-library-download/${encodeURIComponent(safe)}/${encodeURIComponent(archive.name)}?worker_id=${encodeURIComponent(worker)}`;
  const response = await api('/api/cluster/suites/download',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({worker_id:worker,url,filename:archive.name,size_bytes:fingerprint.size,sha256:fingerprint.sha256})});
  const accepted = response.data ?? response;
  const result = await waitCommand(accepted.command_id, p => {
   const percent = libraryDownloadPercent(p, archive.size, 100);
   if (percent !== null) setLibraryProgress(key, label, `预热 ${Math.min(percent, 99)}%`, `缓存预热 ${formatBytes(p.downloaded_bytes)} / ${formatBytes(p.total_bytes || archive.size)}`);
  });
  const message = result.cache_hit ? '缓存命中' : '预热完成';
  setLibraryProgress(key, label, `${message} 100%`, message, true); toast(message);
 } catch (error) { setLibraryProgress(key, label, '预热失败', error.message, true); toast(error.message); }
 finally { finishLibraryOperation(key); }
}
function cssEscape(value){return window.CSS&&CSS.escape?CSS.escape(String(value)):String(value).replace(/([^\w-])/g,'\\$1')}
async function loadLibrary(){const button=document.querySelector('#reload-library');if(button){button.disabled=true;button.setAttribute('aria-busy','true')}try{const d=await api('/api/cluster/suite-library');state.library=d.archives||[];renderLibrary();toast('测试套件已更新')}catch(e){toast(e.message)}finally{if(button){button.disabled=false;button.removeAttribute('aria-busy')}}}
async function waitCommand(id,onProgress){for(let i=0;i<7200;i++){const d=await api(`/api/cluster/commands/${encodeURIComponent(id)}`),c=d.command;if(c.status==='completed')return c.result||{};if(['failed','cancelled'].includes(c.status))throw new Error(c.error||`${c.command_type}失败`);if(onProgress&&c.result?.downloaded_bytes!=null)onProgress(c.result);await new Promise(r=>window.GmsResources.timeout(r,1000))}throw new Error('操作超时')}
async function deployArchive(key){
 // 定位下发条目用稳定 archive key，不再用数组下标（清单刷新
 // 重排后下标会指向另一份压缩包）。
 const archive=state.library.find(a=>archiveKey(a)===key);
 if(!archive||archive.complete===false||activeDeployments.has(key))return;
 const row=document.querySelector(`#library tr[data-archive-key="${cssEscape(key)}"]`);
 const worker=row?.querySelector('select.library-worker')?.value,folder=row?.querySelector('input.library-folder')?.value.trim();if(!worker||!folder)return;activeDeployments.add(key);
 const label = `${archive.name} → ${worker}`;
 setLibraryProgress(key, label, '部署 0%', `准备下发 ${formatBytes(archive.size)}`);
 try{
  const ext=archive.name.toLowerCase().endsWith('.tar.gz')?'.tar.gz':(archive.name.match(/\.[A-Za-z0-9]+$/)?.[0]||'.zip'),safe=`suite-${Math.abs([...archive.name].reduce((a,c)=>((a<<5)-a+c.charCodeAt(0))|0,0))}${ext}`;
  const url=`${location.origin}/api/cluster/suite-library-download/${safe}/${encodeURIComponent(archive.name)}?worker_id=${encodeURIComponent(worker)}`;
  const accepted=await api('/api/cluster/suites/download',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({worker_id:worker,url,filename:archive.name,size_bytes:archive.size})});
  const downloaded=await waitCommand(accepted.command_id,p=>{
   const percent=libraryDownloadPercent(p,archive.size,80);
   if(percent!==null)setLibraryProgress(key,label,`部署 ${percent}%`,`正在下发 ${formatBytes(p.downloaded_bytes)} / ${formatBytes(p.total_bytes||archive.size)}`);
  });
  // Retain the existing download/extraction weighting. Extraction has no
  // measured byte progress: stay at the phase boundary until confirmed.
  setLibraryProgress(key,label,'解压 82%','下载完成，正在解压…');
  const extracted=await api('/api/cluster/suites/extract',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({worker_id:worker,archive_path:downloaded.archive_path,target_dir_name:folder})});
  await waitCommand(extracted.command_id);setLibraryProgress(key,label,'部署完成 100%','部署完成',true);toast(`${archive.name} 已部署到 ${worker}`)
 }catch(e){setLibraryProgress(key,label,'部署失败',e.message,true);toast(e.message)}finally{finishLibraryOperation(key)}
}
