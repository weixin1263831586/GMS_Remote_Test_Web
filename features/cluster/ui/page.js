// Cluster page entry chunk; loaded by page.html in dependency order.
window.GmsResources.listen(document, 'click', event=>{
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
 else if(action==='open-job-ats')openJobAtsById(jobId,button.dataset.runId||'');
 else if(action==='cancel-job')cancelJob(jobId);
 else if(action==='delete-job')deleteJob(jobId);
 else if(action==='open-job-report-file')openClusterJobReportFile(selectedClusterJob,button.dataset.artifactId||'',button.dataset.filename||'test_result_failures_suite.html');
 else if(action==='download-job-report')downloadClusterJobReport(selectedClusterJob,button.dataset.artifactId||'');
});
const clusterJobDetailTabs=document.querySelector('#job-detail-tabs');
clusterJobDetailTabs.querySelectorAll('[role="tab"]').forEach(tab=>
 window.GmsResources.listen(tab,'click',()=>selectClusterJobDetailTab(tab.dataset.tabValue)));
window.GmsWorkspaceTabs.bind(clusterJobDetailTabs);
window.GmsResources.listen(document.querySelector('#job-log-search'),'input',filterClusterJobLogs);
window.GmsResources.listen(document.querySelector('#job-copy-content'),'click',copyClusterJobContent);
document.querySelector('#cluster-search')?.addEventListener('input',render);
document.querySelector('#workers')?.addEventListener('toggle',event=>{
 if(event.target.matches('.worker-meta-details')&&event.target.open)positionOpenWorkerDetails();
},true);
document.querySelector('#workers')?.addEventListener('scroll',()=>{
 document.querySelectorAll('#workers .worker-meta-details[open]').forEach(details=>{details.open=false;});
},{passive:true});
document.querySelector('#job-status-filter')?.addEventListener('change',render);
window.GmsResources.listen(window, 'gms:embedded-workspace', event=>applyClusterWorkspace(event.detail?.context||{},event.detail?.type==='workspace-context-navigate').catch(e=>toast(e.message)));
window.showJob=showJob;window.cancelJob=cancelJob;window.deployArchive=deployArchive;window.restartWorkerVnc=restartWorkerVnc;window.redeployWorker=redeployWorker;window.openWorkerConfig=openWorkerConfig;window.saveWorkerConfig=saveWorkerConfig;window.deleteWorker=deleteWorker;window.updateDashGauges=updateDashGauges;window.updateDashTrend=updateDashTrend;window.renderDashPieDetail=renderDashPieDetail;window.renderDashboard=renderDashboard;document.querySelector('#refresh').onclick=()=>{if(document.querySelector('.dash-tab.active')?.dataset.dashTab==='dashboard')dashTrendLastFetch=0;refresh(true)};document.querySelector('#reload-library').onclick=loadLibrary;document.querySelector('#job-open-test').onclick=openClusterJobTest;document.querySelector('#job-open-report').onclick=()=>openClusterJobReport();document.querySelector('#job-open-ats').onclick=openClusterJobAts;document.querySelector('#show-onboarding').onclick=()=>{const idEl=document.querySelector('#new-worker-id');if(idEl){idEl.readOnly=false;idEl.style.opacity='';idEl.value=''}document.querySelector('#onboarding').hidden=false;updateDeployCommand()};document.querySelector('#close-onboarding').onclick=()=>document.querySelector('#onboarding').hidden=true;['new-worker-id','new-worker-host','controller-url','suite-root'].forEach(id=>document.querySelector(`#${id}`).oninput=updateDeployCommand);document.querySelector('#controller-url').value=location.origin;document.querySelector('#copy-deploy').onclick=()=>copyTextToClipboard(document.querySelector('#deploy-command').textContent).then(()=>toast('命令已复制')).catch(e=>toast('复制失败：'+(e?.message||'请手动复制')));document.querySelector('#auto-deploy').onclick=autoDeployWorker;document.querySelector('#close-config-modal')&&(document.querySelector('#close-config-modal').onclick=()=>{document.querySelector('#worker-config-modal').hidden=true});document.querySelector('#save-worker-config')&&(document.querySelector('#save-worker-config').onclick=saveWorkerConfig);document.querySelector('#close-job-detail')?.addEventListener('click',()=>{const detail=document.querySelector('#detail');ModalLifecycle.invalidateRequests(detail);detail.hidden=true;});
// Match the shell-wide reload policy: ordinary F5/Ctrl+R and toolbar refresh
// preserve the active tab; Ctrl+Shift+R and interceptable Ctrl+F5 reset to
// Dashboard. tab-boot.js selects the remembered pane before first paint.
function selectClusterDashboardTab(tab,{persist=true}={}){
 const target=CLUSTER_DASHBOARD_TABS.has(tab)?tab:'dashboard';
 window.GmsEmbeddedWorkspace?.activateView?.(target);
 document.querySelectorAll('.dash-tab').forEach(button=>{
  const active=button.dataset.dashTab===target;
  button.classList.toggle('active',active);
  button.setAttribute('aria-selected',active?'true':'false');
  button.tabIndex=active?0:-1;
 });
 document.getElementById('tab-dashboard').hidden=target!=='dashboard';
 document.getElementById('tab-management').hidden=target!=='management';
 syncClusterDashboardLoading();
 // 顶部操作区跟随 Tab：概览只留刷新，管理 Tab 才显示搜索与添加主机。
 const manage=target==='management';
 const searchInput=document.getElementById('cluster-search');
 if(searchInput){searchInput.hidden=!manage;if(!manage)searchInput.value=''}
 const onboardingButton=document.getElementById('show-onboarding');
 if(onboardingButton)onboardingButton.hidden=!manage;
 if(persist){
  try{window.GmsPageRefresh.tabs.write(CLUSTER_DASHBOARD_TAB_STORAGE_KEY,target)}catch(_error){}
  const url=new URL(window.location.href);
  if(target==='dashboard')url.searchParams.delete('tab');else url.searchParams.set('tab',target);
  window.history.replaceState({},'',url.toString());
 }
 if(target==='dashboard'){window.GmsEmbeddedWorkspace?.viewScope?.('dashboard')?.timeout(()=>{scheduleDashboardChartsResize();if(typeof updateDashTrend==='function')updateDashTrend(true)},50)}
 return target;
}
document.querySelectorAll('.dash-tab').forEach(button=>button.addEventListener('click',()=>selectClusterDashboardTab(button.dataset.dashTab)));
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
  try{initialClusterDashboardTab=window.GmsPageRefresh.tabs.read(CLUSTER_DASHBOARD_TAB_STORAGE_KEY, 'dashboard')||''}catch(_error){}
 }
}
selectClusterDashboardTab(initialClusterDashboardTab,{persist:false});
// The active pane, underline and actions are now set together. Remove the
// early CSS override only after that synchronous update.
delete document.documentElement.dataset.clusterInitialTab;
// Dashboard uses the shared orbit while its first snapshot is pending.
// Management retains the existing table-local skeletons.
window.GmsResources.listen(window, 'resize', scheduleDashboardChartsResize, {passive:true});
window.GmsResources.listen(window, 'resize', positionOpenWorkerDetails, {passive:true});
if(typeof ResizeObserver!=='undefined'){
 const dashboard=document.querySelector('#dashboard');
 dashResizeObserver=window.GmsResources.document.resizeObserver(scheduleDashboardChartsResize, dashboard);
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
window.GmsResources.listen(window, 'gms:embedded-visibility', syncClusterAutoRefresh);
syncClusterAutoRefresh();


// act-bridge 委托目标。
function selectDashGaugesWorker(id){dashGaugesWorker=id;updateDashGauges();}
function selectDashTrendWorker(id){dashTrendWorker=id;updateDashTrend();}
function generateWorkerToken(){
  const bytes=crypto.getRandomValues(new Uint8Array(32));
  document.querySelector('#worker-token').value=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
}
