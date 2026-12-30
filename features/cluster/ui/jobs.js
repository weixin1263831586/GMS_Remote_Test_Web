// Cluster job lifecycle chunk (form/workspace/vpn/refresh/reports); loaded by page.html in dependency order.
// Cluster only monitors jobs; the Test and ATS pages own submission.
// Preserve cross-workspace navigation without invisible draft controls.
function syncClusterWorkspace(extra={}) {
 if(applyingClusterWorkspace)return;
 const patch={scope_mode:'cluster',origin_page:'cluster',...extra};
 const merged={...clusterWorkspace,...patch};
 if(!merged.worker_id||merged.worker_id==='auto')return;
 clusterWorkspace=merged;
 window.GmsEmbeddedWorkspace?.update(patch);
}
async function applyClusterWorkspace(next,navigate=false) {
 clusterWorkspace={...clusterWorkspace,...(next||{})};
 applyingClusterWorkspace=true;
 try {
  renderModeStatus();
  if(navigate&&(clusterWorkspace.cluster_job_id||clusterWorkspace.worker_id)){
   selectClusterDashboardTab('management');
   // History is paginated: fetch Job by ID, not via the current list.
   if(clusterWorkspace.cluster_job_id)await showJob(clusterWorkspace.cluster_job_id,false);
   else {
    const detail=document.querySelector('#detail');
    ModalLifecycle.invalidateRequests(detail);
    detail.hidden=true;
    selectedClusterJob=null;
    selectedClusterReport=null;
    selectedClusterJobNavigation={kind:'unresolved',runId:''};
   }
  }
 } finally {applyingClusterWorkspace=false}
}
async function checkLocalVpn(signal){try{const d=await api('/api/vpn/status',{signal,background:Boolean(signal)});localVpnConnected=Boolean(d.connected)}catch(e){if(!signal?.aborted)localVpnConnected=null}}
let vpnElevationPromptAt=0;
async function checkWorkerVpn(signal){
 const promises=state.workers.filter(w=>w.status!=='offline').map(async w=>{
  try{const d=await api(`/api/cluster/workers/${encodeURIComponent(w.id)}/vpn-status`,{signal,background:Boolean(signal),autoElevate:false});workerVpnCache[w.id]=d.connected}catch(e){
   if(signal?.aborted)return;
   // 403 elevation 需弹提权框，但自动刷新周期会反复命中：
   // 节流为 3 分钟一次，窗口内的后续失败保持 VPN 状态未知。
   if(!signal&&e?.elevationRequired&&Date.now()-vpnElevationPromptAt>180000){
    vpnElevationPromptAt=Date.now();
    if(typeof window.GmsApi?.requestElevation==='function'){
     try{
      const granted=await window.GmsApi.requestElevation('查看 Worker VPN 状态');
      if(granted){const d=await api(`/api/cluster/workers/${encodeURIComponent(w.id)}/vpn-status`,{signal,autoElevate:false});workerVpnCache[w.id]=d.connected;return}
     }catch(_){/* 弹框失败保持静默降级 */}
    }
   }
   if(!signal?.aborted)workerVpnCache[w.id]=null
  }
 });
 await Promise.all(promises);
}
function setClusterRefreshBusy(busy){
 // 仅更新 disabled/aria-busy，始终保留「刷新」文字和按钮宽度。
 const button=document.querySelector('#refresh');if(!button)return;
 button.disabled=busy;
 button.setAttribute('aria-busy',busy?'true':'false');
}
async function refresh(showBusy=false,signal){
 if(showBusy)setClusterRefreshBusy(true);
 try{
  if(refreshPromise)return await refreshPromise;
  refreshPromise=(async()=>{
   const requests=[['workers','/api/cluster/workers','workers'],['devices','/api/cluster/devices','devices'],['suites','/api/cluster/suites','suites'],['jobs','/api/cluster/jobs?include_active=true','jobs'],['tests','/api/cluster/worker-tests','tests'],['library','/api/cluster/suite-library','archives'],['status','/api/cluster/status',null]];
   const results=await Promise.allSettled(requests.map(([,path])=>api(path,{signal,background:Boolean(signal)}))),errors=[];
   if(signal?.aborted)return;
   results.forEach((result,index)=>{
    const [stateKey,,payloadKey]=requests[index];
    if(result.status==='fulfilled'){
     state[stateKey]=payloadKey?(result.value[payloadKey]||[]):result.value;
     clusterLoadedResources.add(stateKey);
     delete clusterLoadErrors[stateKey];
    }else{
     clusterLoadErrors[stateKey]=result.reason.message;
     errors.push(`${stateKey}: ${result.reason.message}`);
    }
   });
   clusterInitialRefreshSettled=true;
   render();
   await applyClusterWorkspace(clusterWorkspace);
   if(errors.length)toast(`部分数据刷新失败：${errors.join('；')}`);
   const vpnRefresh=Promise.all([checkLocalVpn(signal),checkWorkerVpn(signal)]).then(()=>{
    if(!signal?.aborted)render();
   }).catch(()=>{});
   if(signal)await vpnRefresh;
  })().finally(()=>{refreshPromise=null});
  return await refreshPromise;
 }finally{
  if(showBusy)setClusterRefreshBusy(false);
 }
}
function displayJobData(job){
 const client=String(job?.client_display_id||job?.owner_id||'unknown');
 const convert=value=>{
  if(Array.isArray(value))return value.map(convert);
  if(!value||typeof value!=='object')return value;
  const result={};
  Object.entries(value).forEach(([key,item])=>{
   if(key==='client_display_id')return;
   if(key==='owner_id'){if(!Object.hasOwn(result,'client'))result.client=client;return}
   result[key]=convert(item);
  });
  return result;
 };
 return convert(job);
}
function jobAtsRunId(job){
 const id=String(job?.request?.automation_run_id||'').trim();
 return id&&!id.startsWith('agent-op:')?id:'';
}
// The request field is also used as an Agent idempotency key. It is not
// evidence of an ATS Run until the readable Run points back to this Job.
async function resolveClusterJobNavigation(job){
 const candidate=jobAtsRunId(job);
 if(candidate){
  try{
   const payload=await window.GmsApi.requestJson(`/api/automation/runs/${encodeURIComponent(candidate)}`,{cache:'no-store',silentToast:true});
   const run=payload?.data||payload;
   if(run?.id===candidate&&run.cluster_job_id===job.id)return {kind:'ats',runId:candidate};
  }catch(_){/* Missing, inaccessible or temporarily unavailable: fail closed. */}
  return {kind:'unresolved',runId:''};
 }
 const rawRunId=String(job?.request?.automation_run_id||'').trim();
 const historicalAgent=String(job?.request?.idempotency_key||'').startsWith('agent-op:')||rawRunId.startsWith('agent-op:');
 return {kind:job?.source_type==='test-ui'||historicalAgent?'test':'unresolved',runId:''};
}
let selectedClusterJobNavigation={kind:'unresolved',runId:''};
function matchesClusterJobReport(job,report){
 return Boolean(report?.report_id&&report?.timestamp&&report.cluster_job_id===job.id
  &&(!job.current_attempt_id||report.attempt_id===job.current_attempt_id));
}
function renderClusterJobNavigation(job,navigation,report){
 document.querySelector('#job-open-test').hidden=navigation.kind!=='test';
 document.querySelector('#job-open-ats').hidden=navigation.kind!=='ats';
 document.querySelector('#job-open-report').hidden=!matchesClusterJobReport(job,report);
}
function clusterJobWorkspace(job,navigation=selectedClusterJobNavigation){
 return {scope_mode:'cluster',worker_id:job.assigned_worker_id,
  device_ids:(job.leases||[]).map(x=>x.device_id),suite_key:job.suite_key||'',
  suite_path:job.suite_path||'',cluster_job_id:job.id,attempt_id:job.current_attempt_id||'',
  automation_run_id:navigation.runId||'',report_id:'',report_timestamp:'',artifact_id:'',
  gerrit_change_id:job.request?.gerrit_change_id||'',gerrit_patchset:job.request?.gerrit_patchset||'',
  redmine_issue_id:job.request?.redmine_issue_id||'',origin_page:'cluster'};
}
function clusterReportContext(job,artifactId=''){
 const report=matchesClusterJobReport(job,selectedClusterReport)?selectedClusterReport:null;
 return {...clusterJobWorkspace(job),report_id:report?.report_id||'',
  report_timestamp:report?.timestamp||'',artifact_id:artifactId};
}
function openClusterJobTest(){
 const job=selectedClusterJob;
 if(!job||selectedClusterJobNavigation.kind!=='test')return;
 window.GmsEmbeddedWorkspace?.navigate('test',clusterJobWorkspace(job));
}
async function openClusterJobAts(){
 const job=selectedClusterJob;
 if(!job||selectedClusterJobNavigation.kind!=='ats')return;
 const navigation=await resolveClusterJobNavigation(job);
 if(selectedClusterJob!==job||document.querySelector('#detail').hidden)return;
 selectedClusterJobNavigation=navigation;
 renderClusterJobNavigation(job,navigation,selectedClusterReport);
 if(navigation.kind!=='ats'){toast('关联 ATS 任务不存在、不可访问或暂不可用');return}
 window.GmsEmbeddedWorkspace?.navigate('automation',clusterJobWorkspace(job,navigation));
}
async function openJobAtsById(jobId,runId=''){
 const job=(selectedClusterJob&&selectedClusterJob.id===jobId?selectedClusterJob:null)
  ||state.jobs.find(item=>item.id===jobId)||null;
 if(!job){
  if(runId)window.GmsEmbeddedWorkspace?.navigate('automation',{automation_run_id:runId,cluster_job_id:jobId||'',scope_mode:'cluster',origin_page:'cluster'});
  return;
 }
 const navigation=await resolveClusterJobNavigation(job);
 if(navigation.kind!=='ats'){toast('关联 ATS 任务不存在、不可访问或暂不可用');return}
 window.GmsEmbeddedWorkspace?.navigate('automation',clusterJobWorkspace(job,navigation));
}
async function openClusterJobReport(job=selectedClusterJob,artifactId=''){
 if(!job)return;
 try{
  const report=await getClusterJobReport(job);
  if(selectedClusterJob!==job||document.querySelector('#detail').hidden)return;
  if(!report){renderClusterJobNavigation(job,selectedClusterJobNavigation,null);toast('尚未找到该任务对应的测试报告');return}
  const context=clusterReportWorkspace(job,report,artifactId);
  syncClusterWorkspace(context);
  if(typeof window.parent?.analyzeReport==='function')window.parent.analyzeReport(context.report_timestamp,context.report_id);
  else window.GmsEmbeddedWorkspace?.navigate('reports',context);
 }catch(error){toast(`打开测试报告失败：${error.message}`)}
}
async function getClusterJobReport(job=selectedClusterJob){
 if(!job)return null;
 if(matchesClusterJobReport(job,selectedClusterReport))return selectedClusterReport;
 const params=new URLSearchParams({cluster_job_id:job.id});
 if(job.current_attempt_id)params.set('attempt_id',job.current_attempt_id);
 const data=await api(`/api/reports/list?${params.toString()}`);
 const report=(data.reports||[]).find(item=>matchesClusterJobReport(job,item))||null;
 if(selectedClusterJob===job)selectedClusterReport=report;
 return report;
}
function clusterReportWorkspace(job,report,artifactId=''){
 return {...clusterReportContext(job,artifactId),report_id:report.report_id||'',report_timestamp:report.timestamp||'',source_timestamp:report.source_timestamp||'',report_name:report.report_name||'',suite_path:report.suite_path||job.suite_path||'',artifact_id:artifactId};
}
async function openClusterJobReportFile(job=selectedClusterJob,artifactId='',filename='test_result_failures_suite.html'){
 if(!job)return;
 try{
  const report=await getClusterJobReport(job);
  if(!report)throw new Error('尚未找到该任务对应的测试报告');
  const context=clusterReportWorkspace(job,report,artifactId);
  syncClusterWorkspace(context);
  const testType=report.test_type||String(job.suite_key||'').split(':',1)[0];
  if(typeof window.parent?.openReportSuiteDirectory==='function')await window.parent.openReportSuiteDirectory(report.timestamp,context.suite_path,testType,'results',context,filename);
  else window.GmsEmbeddedWorkspace?.navigate('test-suites',context);
 }catch(error){toast(`打开失败报告文件失败：${error.message}`)}
}
async function downloadClusterJobReport(job=selectedClusterJob,artifactId=''){
 if(!job)return;
 try{
  const report=await getClusterJobReport(job);
  if(!report)throw new Error('尚未找到该任务对应的测试报告');
  const context=clusterReportWorkspace(job,report,artifactId);
  syncClusterWorkspace(context);
  if(typeof window.parent?.downloadReport==='function')await window.parent.downloadReport(report.timestamp,report.report_id||'',report.report_name||'');
  else window.GmsEmbeddedWorkspace?.navigate('reports',context);
 }catch(error){toast(`下载测试报告失败：${error.message}`)}
}
function artifactDownloadUrl(jobId,artifact){return `/api/cluster/jobs/${encodeURIComponent(jobId)}/artifacts/${encodeURIComponent(artifact.id)}/download`}
// Only matched report metadata contributes counts; absent evidence is not zero.
function renderJobSummary(job, report){
 const time=value=>formatLocalTimestamp(value,{fallback:'—'});
 const currentAttempt=job.attempt?.id===job.current_attempt_id?job.attempt:null;
 const atsRunId=selectedClusterJobNavigation.kind==='ats'?selectedClusterJobNavigation.runId:jobAtsRunId(job);
 const atsBadge=atsRunId
  ?`<button type="button" class="job-ats-badge" data-action="open-job-ats" data-job-id="${esc(job.id)}" data-run-id="${esc(atsRunId)}" title="点击跳转至自动工坊 ${esc(atsRunId)}">ATS · ${esc(atsRunId)}</button>`
  :'';
 const fields=[
  ['任务 ID',job.id],
  ...(atsBadge?[['所属流水线',atsBadge,true]]:[]),
  ['客户端',job.client_display_id],['Worker',job.assigned_worker_id],
  ['状态',badge(job.status),true],['设备',(job.leases||[]).map(x=>x.serial).join(', ')],
  ['套件',job.suite_key]
 ];
 const detailPair=([label,value,markup])=>
  `<div class="ui-detail-pair ui-detail-pair--compact"><span class="ui-meta">${esc(label)}</span><span class="ui-name"${markup?'':` title="${esc(value||'—')}"`}>${markup?value:esc(value||'—')}</span></div>`;
 document.querySelector('#job-identity-fields').innerHTML=fields.map(detailPair).join('');
 document.querySelector('#job-time-fields').innerHTML=[
  ['开始时间',time(currentAttempt?.started_at||job.started_at)],
  ['结束时间',time(currentAttempt?.finished_at||job.finished_at)]
 ].map(detailPair).join('');
 const result=currentAttempt?.result||{};
 const started=parseTimestampMillis(currentAttempt?.started_at||job.started_at);
 const finished=parseTimestampMillis(currentAttempt?.finished_at||job.finished_at);
 const terminal=['completed','failed','cancelled'].includes(job.status);
 const seconds=Math.floor(((terminal?finished:Date.now())-started)/1000);
 const duration=formatDuration(seconds,{unit:'s',style:'clock',fallback:'—'});
 const isCount=value=>Number.isInteger(value)&&value>=0;
 const verified=matchesClusterJobReport(job,report)&&Boolean(report.report_artifact_id)
  &&isCount(report.pass)&&isCount(report.fail)&&isCount(report.total)
  &&report.total>0&&report.pass+report.fail<=report.total;
 const exit=Number.isInteger(result.exit_code)&&result.remote_exit_confirmed!==false?result.exit_code:'—';
 const liveDurationStart=!terminal&&Number.isFinite(started)?started:NaN;
 const metrics=[
  ['PASS',verified?report.pass:'—',verified?'ui-task-kpi-success':'',NaN],
  ['FAIL',verified?report.fail:'—',verified&&report.fail>0?'ui-task-kpi-danger':'',NaN],
  ['执行耗时',duration,'',liveDurationStart],['退出代码',exit,exit!=='—'&&exit!==0?'ui-task-kpi-danger':'',NaN]
 ];
 document.querySelector('#job-result-stats').innerHTML=metrics.map(([label,value,tone,liveStart])=>{
  const liveAttr=Number.isFinite(liveStart)?` data-live-elapsed-start="${liveStart}" data-live-elapsed-format="clock"`:'';
  return `<div class="ui-detail-pair ui-detail-pair--compact"><span class="ui-meta">${esc(label)}</span><strong class="ui-name ${tone}"${liveAttr}>${esc(value)}</strong></div>`;
 }).join('');
 window.GmsLiveClock?.sync();
 const error=document.querySelector('#job-error');
 error.textContent=job.error||currentAttempt?.error||'';
 error.hidden=!error.textContent;
}
let clusterJobLogText='';
function selectClusterJobDetailTab(value){
 const target=value==='raw'?'raw':'logs';
 window.GmsPageRefresh.tabs.selectMarkup(document.querySelector('#job-detail-workspace'),target);
 window.GmsWorkspaceTabs.reconcileSelection(document.querySelector('#job-detail-tabs'));
 document.querySelector('#job-log-search').hidden=target!=='logs';
}
function filterClusterJobLogs(){
 const query=document.querySelector('#job-log-search').value.trim().toLowerCase();
 document.querySelector('#job-logs').textContent=(query?clusterJobLogText.split('\n').filter(line=>line.toLowerCase().includes(query)).join('\n'):clusterJobLogText)|| (query?'没有匹配日志':'暂无日志');
}
function copyClusterJobContent(){
 const raw=document.querySelector('#job-detail-workspace').dataset.tabStateSelected==='raw';
 const text=raw?document.querySelector('#job-detail').textContent:document.querySelector('#job-logs').textContent;
 return copyTextToClipboard(text).then(()=>toast('内容已复制')).catch(error=>toast(error.message));
}
function renderJobArtifacts(job,artifacts,report=null){
 const list=Array.isArray(artifacts)?artifacts:[];
 if(!list.length)return '<span class="empty ui-empty-state ui-empty-state--inline">暂无任务产物</span>';
 const stdout=list.find(item=>item.filename==='stdout.log');
 const stderr=list.find(item=>item.filename==='stderr.log');
 const reportFiles=list.filter(item=>item.artifact_type==='report');
 const reportArchive=list.find(item=>item.artifact_type==='report-archive'||item.filename==='tradefed-results.zip');
 const handled=new Set([stdout,stderr,...reportFiles,reportArchive].filter(Boolean).map(item=>item.id));
 const entries=[];
 if(stdout)entries.push(`<a class="job-artifact-link ui-task-artifact" href="${artifactDownloadUrl(job.id,stdout)}" title="下载 stdout.log"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#download"></use></svg>测试终端日志 (${esc(formatBytes(stdout.size_bytes))})</a>`);
 if(stderr)entries.push(`<a class="job-artifact-link ui-task-artifact" href="${artifactDownloadUrl(job.id,stderr)}" title="下载 stderr.log"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#download"></use></svg>stderr.log (${esc(formatBytes(stderr.size_bytes))})</a>`);
 if(reportFiles.length)entries.push(`<button type="button" class="job-artifact-link ui-task-artifact" data-action="open-job-report-file" data-artifact-id="${esc(reportFiles[0].id)}" data-filename="test_result_failures_suite.html" title="定位失败报告文件"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#book"></use></svg>test_result_failures_suite.html</button>`);
 if(reportArchive){const rn=esc(report?.report_name||'');entries.push(`<button type="button" class="job-artifact-link ui-task-artifact" data-action="download-job-report" data-artifact-id="${esc(reportArchive.id)}" title="按报告管理规则下载 results 和 logs"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#download"></use></svg>测试报告(${rn||'下载'})</button>`);}
 list.filter(item=>!handled.has(item.id)).forEach(item=>entries.push(`<a class="job-artifact-link ui-task-artifact" href="${artifactDownloadUrl(job.id,item)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons/ui.svg#download"></use></svg>${esc(item.filename)} (${esc(formatBytes(item.size_bytes))})</a>`));
 return entries.join('');
}
async function showJob(id,scroll=true){
 const detail=document.querySelector('#detail');
 const token=ModalLifecycle.beginRequest(detail);
 // Remove the previous object's actions immediately while the new detail is
 // being authorized and resolved. A failed read cannot leave stale buttons.
 detail.hidden=true;
 selectedClusterJob=null;
 selectedClusterReport=null;
 selectedClusterJobNavigation={kind:'unresolved',runId:''};
 try{
  const reportParams=new URLSearchParams({cluster_job_id:id});
  const [j,e,a,r]=await Promise.all([api(`/api/cluster/jobs/${id}`),api(`/api/cluster/jobs/${id}/events`),api(`/api/cluster/jobs/${id}/artifacts`),api(`/api/reports/list?${reportParams.toString()}`).catch(()=>({reports:[]}))]);
  if(!ModalLifecycle.isCurrentRequest(detail,token))return;
  if(j.job?.id!==id)throw new Error('返回的任务与目标不匹配');
  const navigation=await resolveClusterJobNavigation(j.job);
  if(!ModalLifecycle.isCurrentRequest(detail,token))return;
  selectedClusterJob=j.job;
  selectedClusterJobNavigation=navigation;
  selectedClusterReport=(r.reports||[]).find(item=>matchesClusterJobReport(j.job,item))||null;
  renderClusterJobNavigation(j.job,navigation,selectedClusterReport);
  detail.hidden=false;
  renderJobSummary(j.job,selectedClusterReport);
  document.querySelector('#job-detail').textContent=JSON.stringify(displayJobData(j.job),null,2);
  clusterJobLogText=(e.events||[]).map(x=>`[${x.source}] ${x.message}`).join('\n');
  document.querySelector('#job-log-search').value='';
  selectClusterJobDetailTab('logs');
  filterClusterJobLogs();
  document.querySelector('#job-logs').scrollTop=document.querySelector('#job-logs').scrollHeight;
  document.querySelector('#artifacts').innerHTML=renderJobArtifacts(j.job,a.artifacts,selectedClusterReport);
  const reportArtifact=(a.artifacts||[]).find(item=>String(item.artifact_type||'').startsWith('report'));
  syncClusterWorkspace(clusterReportContext(j.job,reportArtifact?.id||(a.artifacts||[])[0]?.id||''));
  // The detail panel overlays the inventory instead of extending page height.
  // Focusing it must not move the outer viewport.
  detail.scrollTop=0;
  if(scroll)detail.focus({preventScroll:true});
 }catch(e){if(ModalLifecycle.isCurrentRequest(detail,token))toast(e.message)}
}
async function cancelJob(id){
 const job=(selectedClusterJob&&selectedClusterJob.id===id?selectedClusterJob:null)
  ||state.jobs.find(item=>item.id===id)||null;
 const atsRunId=jobAtsRunId(job);
 if(atsRunId){
  const confirmed=await confirmAction('停止自动工坊子任务',{
   confirmLabel:'确认停止',
   sections:[{fields:[
    {label:'集群任务',value:id,fullWidth:true},
    {label:'所属流水线',value:atsRunId,fullWidth:true}
   ]}],
   message:'该集群任务由自动工坊编排执行。',
   risks:['停止后，对应自动工坊流水线的测试阶段将同步中止并标记为失败或已取消。']
  });
  if(!confirmed)return;
 }
 try{await api(`/api/cluster/jobs/${encodeURIComponent(id)}/cancel`,{method:'POST'});toast('停止命令已下发');await refresh()}catch(e){toast(e.message)}
}
async function deleteJob(id){if(!await confirmAction('删除任务历史','确定删除该任务历史及事件记录？'))return;try{await api(`/api/cluster/jobs/${encodeURIComponent(id)}`,{method:'DELETE'});toast('任务历史已删除');await refresh()}catch(e){toast(e.message)}}
async function deleteWorker(id){if(!await confirmAction('删除集群主机',{confirmLabel:'删除主机',sections:[{fields:[{label:'Worker',value:id,fullWidth:true}]}],message:'不会删除主机上的测试报告和测试数据。',risks:['Worker Agent 将停止，设备和套件记录将从集群移除。']}))return;try{toast(`正在停止 ${id} 的 Worker Agent…`);await api(`/api/cluster/workers/${encodeURIComponent(id)}`,{method:'DELETE'});toast(`${id} 的 Worker Agent 已停止并从集群删除`);await refresh()}catch(e){toast(e.message)}}
async function restartWorkerVnc(id){if(!await confirmAction('重启桌面服务',{confirmLabel:'重启服务',sections:[{fields:[{label:'Worker',value:id,fullWidth:true}]}],risks:['当前桌面连接将中断。']}))return;try{toast(`正在重启 ${id} 的 VNC…`);const d=await api(`/api/cluster/workers/${encodeURIComponent(id)}/restart-vnc`,{method:'POST'});if(d.success)toast(`${id} 桌面 VNC 已恢复`);else toast(`${id} VNC 重启后 RFB 握手仍失败，请检查远端日志`);await refresh()}catch(e){toast(e.message)}}
async function waitLocalSoftwareTask(taskId,button){for(let i=0;i<900;i++){const d=await api(`/api/cluster/workers/local/software/reconfigure/${encodeURIComponent(taskId)}`),task=d.task||{};if(task.status==='completed')return task;if(task.status==='failed')throw new Error(task.error||'Software 重配置失败');setActionButtonBusy(button,true,`配置中 ${i}s`);await new Promise(resolve=>window.GmsResources.timeout(resolve,1000))}throw new Error('Software 重配置超时')}
async function reconfigureLocalSoftware(button){if(!await confirmAction('重新配置本机软件','重新配置 Controller / Local Worker 的 JDK、ADB、Fastboot、AAPT 和 scrcpy？请先停止本机测试。'))return;setActionButtonBusy(button,true,'配置中');try{const accepted=await api('/api/cluster/workers/local/software/reconfigure',{method:'POST',elevation:'重新配置 Controller / Local Worker Software'});toast('已提交本机 Software 重配置任务');await waitLocalSoftwareTask(accepted.task.id,button);toast('本机 Software 已重新配置');await refresh()}catch(e){toast(e.message)}finally{setActionButtonBusy(button,false)}}
