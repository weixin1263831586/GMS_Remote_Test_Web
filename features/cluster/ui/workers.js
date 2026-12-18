// Cluster worker deploy/config chunk; loaded by page.html in dependency order.
async function redeployWorker(id,presetHost){
 // 使用相同 Worker ID 预填重新部署表单。
 const modal=document.querySelector('#onboarding');if(!modal)return;
 const idEl=document.querySelector('#new-worker-id'),hostEl=document.querySelector('#new-worker-host'),ctrlEl=document.querySelector('#controller-url'),rootEl=document.querySelector('#suite-root'),tokenEl=document.querySelector('#worker-token'),pwdEl=document.querySelector('#worker-password'),errEl=document.querySelector('#deploy-error');
 if(idEl){idEl.value=id;idEl.readOnly=true;idEl.style.opacity='0.65'}
 if(hostEl)hostEl.value=presetHost||'';
 if(ctrlEl&&!ctrlEl.value)ctrlEl.value=location.origin;
 if(rootEl&&!rootEl.value)rootEl.value='~/GMS-Suite';
 if(tokenEl)tokenEl.value='';
 if(pwdEl)pwdEl.value='';
 if(errEl){errEl.hidden=true;errEl.textContent=''}
 updateDeployCommand&&updateDeployCommand();
 modal.hidden=false;
 toast(`已为 ${id} 打开重新部署表单，请填入 Worker Token 和 SSH 密码后点“自动部署”`);
}
let configWorkerId=null;
async function openWorkerConfig(id){
 const modal=document.querySelector('#worker-config-modal');if(!modal)return;
 const token=ModalLifecycle.beginRequest(modal);
 configWorkerId=id;
 document.querySelector('#config-worker-name').textContent=id;
 document.querySelector('#config-error').hidden=true;document.querySelector('#config-error').textContent='';
 const input=document.querySelector('#config-max-jobs');input.value='';input.disabled=true;input.placeholder='加载中…';
 modal.hidden=false;
 try{const d=await api(`/api/cluster/workers/${encodeURIComponent(id)}/config`);if(!ModalLifecycle.isCurrentRequest(modal,token)||modal.hidden)return;const cfg=d.config||{};input.value=cfg.max_jobs??'';input.disabled=false;input.placeholder=window.GMS_CLUSTER_DEFAULT_MAX_JOBS||'';if(!modal.inert)input.focus({preventScroll:true})}
 catch(e){if(!ModalLifecycle.isCurrentRequest(modal,token)||modal.hidden)return;document.querySelector('#config-error').hidden=false;document.querySelector('#config-error').textContent=e.message}
}
async function saveWorkerConfig(){
 if(!configWorkerId)return;const modal=document.querySelector('#worker-config-modal');const workerId=configWorkerId;const token=ModalLifecycle.requestToken(modal);const input=document.querySelector('#config-max-jobs');const btn=document.querySelector('#save-worker-config');const errEl=document.querySelector('#config-error');
 if(input.disabled||btn.disabled||!ModalLifecycle.isCurrentRequest(modal,token))return;
 const maxJobs=parseInt(input.value,10);if(!maxJobs||maxJobs<1||maxJobs>32){errEl.hidden=false;errEl.textContent='max_jobs 必须是 1-32 的整数';return}
 errEl.hidden=true;errEl.textContent='';setActionButtonBusy(btn,true,'保存中…');
 try{await api(`/api/cluster/workers/${encodeURIComponent(workerId)}/config`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({max_jobs:maxJobs})});toast(`${workerId} 配置已保存并生效`);if(ModalLifecycle.isCurrentRequest(modal,token))modal.hidden=true;await refresh()}
 catch(e){if(ModalLifecycle.isCurrentRequest(modal,token)){errEl.hidden=false;errEl.textContent=e.message}toast(e.message)}
 finally{setActionButtonBusy(btn,false)}
}
function normalizedWorkerId(value){return String(value||'').trim().toLowerCase().replace(/[^a-z0-9._-]+/g,'-').replace(/^-+|-+$/g,'')}
function updateDeployCommand(){
 const quote=value=>"'"+String(value).replace(/'/g,"'\"'\"'")+"'";
 const id=normalizedWorkerId(document.querySelector('#new-worker-id').value)||'WORKER_ID';
 const host=document.querySelector('#new-worker-host').value.trim()||'USER@HOST';
 const controller=document.querySelector('#controller-url').value.trim()||location.origin;
 const root=document.querySelector('#suite-root').value.trim()||'~/GMS-Suite';
 const args=[id,host,controller,root,window.GMS_CLUSTER_DEFAULT_MAX_JOBS||'1'];
 document.querySelector('#deploy-command').textContent='bash scripts/deployment/worker/deploy_worker.sh '+args.map(quote).join(' ');
}

async function autoDeployWorker(){
 const button=document.querySelector('#auto-deploy'),errorBox=document.querySelector('#deploy-error');
 const body={worker_id:normalizedWorkerId(document.querySelector('#new-worker-id').value),ssh_host:document.querySelector('#new-worker-host').value.trim(),controller_url:document.querySelector('#controller-url').value.trim(),suite_root:document.querySelector('#suite-root').value.trim(),token:document.querySelector('#worker-token').value,password:document.querySelector('#worker-password').value,save_password:Boolean(document.querySelector('#save-worker-password')?.checked)};
 if(!body.worker_id||!body.ssh_host||!body.token){toast('请填写 Worker 名称、SSH 主机和 Worker Token');return}
 document.querySelector('#new-worker-id').value=body.worker_id;if(errorBox){errorBox.hidden=true;errorBox.textContent=''}setActionButtonBusy(button,true,'校验 SSH 主机指纹…');
 try{
  const scan=await api('/api/cluster/workers/ssh-host-key/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssh_host:body.ssh_host})});
  const fingerprints=(scan.keys||[]).map(key=>`${key.key_type}  ${key.fingerprint}`).join('\n');
  if(!await confirmAction('确认 SSH 主机指纹',{confirmLabel:'确认指纹',message:'请通过目标主机控制台或运维目录核对以下 SSH 指纹。',sections:[{fields:[{label:'目标主机',value:`${scan.host}:${scan.port}`,fullWidth:true},{label:'SSH 指纹',value:fingerprints,fullWidth:true}]}],risks:['仅在确认这些指纹属于目标主机后继续。']}))throw new Error('管理员取消了 SSH 主机指纹确认');
  await api('/api/cluster/workers/ssh-host-key/trust',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssh_host:body.ssh_host,keys:scan.keys})});
  setActionButtonBusy(button,true,'安装并等待注册…');
  await api('/api/cluster/workers/deploy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  toast(`Worker 已安装并成功注册：${body.worker_id}（${body.ssh_host}）`);document.querySelector('#worker-password').value='';document.querySelector('#onboarding').hidden=true;await refresh()
 }catch(e){if(errorBox){errorBox.hidden=false;errorBox.textContent=`自动部署失败\n${e.message}\n\n可复制上方命令到终端手动执行。`}toast('自动部署失败，请查看详细信息')}finally{setActionButtonBusy(button,false)}
}
