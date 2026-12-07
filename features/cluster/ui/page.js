// Cluster page entry chunk; loaded by page.html in dependency order.
document.addEventListener('click',event=>{
 const button=event.target.closest('button[data-action]');if(!button)return;
 const action=button.dataset.action,workerId=button.dataset.workerId||'',jobId=button.dataset.jobId||'';
 if(action==='worker-config')openWorkerConfig(workerId);
 else if(action==='restart-vnc')restartWorkerVnc(workerId);
 else if(action==='local-software')reconfigureLocalSoftware(button);
 else if(action==='redeploy-worker')redeployWorker(workerId,button.dataset.sshHost||'');
 else if(action==='delete-worker')deleteWorker(workerId);
 else if(action==='deploy-archive')deployArchive(button.dataset.archiveKey||'');
 else if(action==='fingerprint-archive')fingerprintArchive(button.dataset.archiveKey||'');
 else if(action==='warm-archive')warmArchive(button.dataset.archiveKey||'');
 else if(action==='show-job')showJob(jobId);
 else if(action==='cancel-job')cancelJob(jobId);
 else if(action==='delete-job')deleteJob(jobId);
 else if(action==='open-job-report-file')openClusterJobReportFile(selectedClusterJob,button.dataset.artifactId||'',button.dataset.filename||'test_result_failures_suite.html');
 else if(action==='download-job-report')downloadClusterJobReport(selectedClusterJob,button.dataset.artifactId||'');
});
document.querySelector('#cluster-search')?.addEventListener('input',render);
document.querySelector('#workers')?.addEventListener('toggle',event=>{
 if(event.target.matches('.worker-meta-details')&&event.target.open)positionOpenWorkerDetails();
},true);
document.querySelector('#workers')?.addEventListener('scroll',()=>{
 document.querySelectorAll('#workers .worker-meta-details[open]').forEach(details=>{details.open=false;});
},{passive:true});
document.querySelector('#job-status-filter')?.addEventListener('change',render);
window.addEventListener('gms:embedded-workspace',event=>applyClusterWorkspace(event.detail?.context||{},event.detail?.type==='workspace-context-navigate').catch(e=>toast(e.message)));
window.showJob=showJob;window.cancelJob=cancelJob;window.deployArchive=deployArchive;window.restartWorkerVnc=restartWorkerVnc;window.redeployWorker=redeployWorker;window.openWorkerConfig=openWorkerConfig;window.saveWorkerConfig=saveWorkerConfig;window.deleteWorker=deleteWorker;window.updateDashGauges=updateDashGauges;window.updateDashTrend=updateDashTrend;window.renderDashPieDetail=renderDashPieDetail;window.renderDashboard=renderDashboard;document.querySelector('#refresh').onclick=()=>{if(document.querySelector('.dash-tab.active')?.dataset.dashTab==='dashboard')dashTrendLastFetch=0;refresh(true)};document.querySelector('#reload-library').onclick=loadLibrary;document.querySelector('#job-open-test').onclick=()=>selectedClusterJob&&window.GmsEmbeddedWorkspace?.navigate('test',{scope_mode:'cluster',worker_id:selectedClusterJob.assigned_worker_id,device_ids:(selectedClusterJob.leases||[]).map(x=>x.device_id),suite_key:selectedClusterJob.suite_key||'',cluster_job_id:selectedClusterJob.id,attempt_id:selectedClusterJob.current_attempt_id||''});document.querySelector('#job-open-report').onclick=()=>openClusterJobReport();document.querySelector('#job-open-ats').onclick=()=>selectedClusterJob&&window.GmsEmbeddedWorkspace?.navigate('automation',{scope_mode:'cluster',worker_id:selectedClusterJob.assigned_worker_id,device_ids:(selectedClusterJob.leases||[]).map(x=>x.device_id),suite_key:selectedClusterJob.suite_key||'',cluster_job_id:selectedClusterJob.id,attempt_id:selectedClusterJob.current_attempt_id||''});document.querySelector('#show-onboarding').onclick=()=>{const idEl=document.querySelector('#new-worker-id');if(idEl){idEl.readOnly=false;idEl.style.opacity='';idEl.value=''}document.querySelector('#onboarding').hidden=false;updateDeployCommand()};document.querySelector('#close-onboarding').onclick=()=>document.querySelector('#onboarding').hidden=true;['new-worker-id','new-worker-host','controller-url','suite-root'].forEach(id=>document.querySelector(`#${id}`).oninput=updateDeployCommand);document.querySelector('#controller-url').value=location.origin;document.querySelector('#copy-deploy').onclick=()=>navigator.clipboard.writeText(document.querySelector('#deploy-command').textContent).then(()=>toast('命令已复制'));document.querySelector('#auto-deploy').onclick=autoDeployWorker;document.querySelector('#close-config-modal')&&(document.querySelector('#close-config-modal').onclick=()=>{document.querySelector('#worker-config-modal').hidden=true});document.querySelector('#save-worker-config')&&(document.querySelector('#save-worker-config').onclick=saveWorkerConfig);document.querySelector('#close-job-detail')?.addEventListener('click',()=>{document.querySelector('#detail').hidden=true;});
// Match the shell-wide reload policy: ordinary F5/Ctrl+R and toolbar refresh
// preserve the active tab; Ctrl+Shift+R and interceptable Ctrl+F5 reset to
// Dashboard. tab-boot.js selects the remembered pane before first paint.
function selectClusterDashboardTab(tab,{persist=true}={}){
 const target=CLUSTER_DASHBOARD_TABS.has(tab)?tab:'dashboard';
 document.querySelectorAll('.dash-tab').forEach(button=>{
  const active=button.dataset.dashTab===target;
  button.classList.toggle('active',active);
  button.setAttribute('aria-selected',active?'true':'false');
  button.tabIndex=active?0:-1;
 });
 document.getElementById('tab-dashboard').hidden=target!=='dashboard';
 document.getElementById('tab-management').hidden=target!=='management';
 // 顶部操作区跟随 Tab：概览只留刷新，管理 Tab 才显示搜索与添加主机。
 const manage=target==='management';
 const searchInput=document.getElementById('cluster-search');
 if(searchInput){searchInput.hidden=!manage;if(!manage)searchInput.value=''}
 const onboardingButton=document.getElementById('show-onboarding');
 if(onboardingButton)onboardingButton.hidden=!manage;
 if(persist){
  try{window.gmsPrivateSessionStorage.setItem(CLUSTER_DASHBOARD_TAB_STORAGE_KEY,target)}catch(_error){}
  const url=new URL(window.location.href);
  if(target==='dashboard')url.searchParams.delete('tab');else url.searchParams.set('tab',target);
  window.history.replaceState({},'',url.toString());
 }
 if(target==='dashboard'){setTimeout(()=>{scheduleDashboardChartsResize();if(typeof updateDashTrend==='function')updateDashTrend(true)},50)}
 return target;
}
document.querySelectorAll('.dash-tab').forEach(button=>button.addEventListener('click',()=>selectClusterDashboardTab(button.dataset.dashTab)));
// 页签获得焦点后，遵循 WAI-ARIA Tabs 键盘模式：左右循环，Home/End 跳至首尾。
document.querySelector('.dash-tabs')?.addEventListener('keydown',event=>{
 const keys=['ArrowLeft','ArrowRight','Home','End'];
 if(!keys.includes(event.key))return;
 const tabs=Array.from(document.querySelectorAll('.dash-tab')).filter(button=>!button.disabled&&button.offsetParent!==null);
 const index=tabs.indexOf(document.activeElement);
 if(index===-1||!tabs.length)return;
 const nextIndex=event.key==='Home'?0:event.key==='End'?tabs.length-1:(index+(event.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;
 event.preventDefault();
 tabs[nextIndex].focus();
 selectClusterDashboardTab(tabs[nextIndex].dataset.dashTab);
});
// 滚轮落在 tab 栏时转发给激活 dash 面板：main 容器 overflow:hidden，
// 页面滚动由面板自身承载。不转发时滚轮冒泡到 main 被吞，“滚不动”，
// 与 Gerrit/Redmine 的滚动语义不一致。
document.querySelector('.dash-tabs')?.addEventListener('wheel',event=>{
 if(Math.abs(event.deltaY)<=Math.abs(event.deltaX))return;
 const pane=document.querySelector('.dash-tab-pane:not([hidden])');
 if(!pane)return;
 const delta=event.deltaMode===1?event.deltaY*40:event.deltaY;
 const layers=[pane,...pane.querySelectorAll(':scope > *'),...pane.querySelectorAll(':scope > * > *'),...pane.querySelectorAll(':scope > * > * > *')];
 const scroller=layers.find(node=>node.scrollHeight>node.clientHeight+1&&['auto','scroll'].includes(getComputedStyle(node).overflowY));
 if(scroller)scroller.scrollTop+=delta;
},{passive:true});
let initialClusterDashboardTab=window.__clusterInitialTab||'';
if(!CLUSTER_DASHBOARD_TABS.has(initialClusterDashboardTab)){
 initialClusterDashboardTab=new URLSearchParams(window.location.search).get('tab')||'';
 if(!CLUSTER_DASHBOARD_TABS.has(initialClusterDashboardTab)){
  try{initialClusterDashboardTab=window.gmsPrivateSessionStorage.getItem(CLUSTER_DASHBOARD_TAB_STORAGE_KEY)||''}catch(_error){}
 }
}
selectClusterDashboardTab(initialClusterDashboardTab,{persist:window.gmsForceFirstTab});
// The active pane, underline and actions are now set together. Remove the
// early CSS override only after that synchronous update.
delete document.documentElement.dataset.clusterInitialTab;
// 管理区的初始表格占位已在 HTML 中渲染，首轮请求期间不再
// 注入固定定位、跨越整个 iframe 的星轨动画。
window.addEventListener('resize',scheduleDashboardChartsResize,{passive:true});
window.addEventListener('resize',positionOpenWorkerDetails,{passive:true});
if(typeof ResizeObserver!=='undefined'){
 dashResizeObserver=new ResizeObserver(scheduleDashboardChartsResize);
 const dashboard=document.querySelector('#dashboard');if(dashboard)dashResizeObserver.observe(dashboard);
}
// Reveal the iframe only after the initial Tab, actions and handlers are
// configured. The data refresh below remains asynchronous, so even slow
// Worker APIs do not hold the shell loading surface open.
window.GmsEmbeddedWorkspace?.markReady();
function syncClusterAutoRefresh(event){
 const visible=event?.detail?.visible??window.GmsEmbeddedWorkspace?.isVisible?.()??true;
 if(!visible){clusterRefreshInterval?.stop();clusterRefreshInterval=null;return}
 clusterRefreshInterval??=window.gmsStartPolling(signal=>{
  const task=refresh(false,signal);
  if(!document.documentElement.dataset.initialDataState)return window.GmsEmbeddedWorkspace.trackInitialData(task);
  return task;
 },{interval:10000,immediate:true});
}
window.addEventListener('gms:embedded-visibility',syncClusterAutoRefresh);
syncClusterAutoRefresh();


// act-bridge 委托目标。
function selectDashGaugesWorker(id){dashGaugesWorker=id;updateDashGauges();}
function selectDashTrendWorker(id){dashTrendWorker=id;updateDashTrend();}
function generateWorkerToken(){
  const bytes=crypto.getRandomValues(new Uint8Array(32));
  document.querySelector('#worker-token').value=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
}
