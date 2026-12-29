/* Fourteen static topology compositions on a compact 1200x520 swimlane grid.
   Canonical protocol diagrams remain under docs/architecture.
   Edge labels may prefer a zero-based straight segment and side (above/below/left/right).
   These views never assert live device counts, module health, success rates or uptime. */
window.ArchitectureSceneData = Object.freeze({
 platform: {
  w:1200,h:520,
  lanes:[[12,230,'接入与外部协同'],[327,230,'控制与 Source 导出'],[642,230,'执行与并行通道'],[957,230,'物理设备层']],
  nodes:[
   ['entry','用户与入口','统一接入','users','access',20,58,214,184,[
    'Web 工作台与看板',
    ['桌面 / 终端','主机桌面 / 终端访问'],
    ['套件 / ATS','测试套件 / 自动工坊入口'],
    ['私人助理','对话与受控 kkagent / CLI']]],
   ['external','外部协同系统','受控集成','branch','external',20,310,214,184,[
    ['工单 / 代码','Redmine / Gerrit 受控协同'],
    ['构建服务','受审计 SSH 远端构建机'],
    ['外部模型','非 local_only 外部模型 API'],
    ['严格边界','不含内部 Retrieval 检索引擎']]],
   ['controller','Controller','控制与调度中心','server','control',335,58,214,184,[
    '认证、RBAC 与安全审计',
    '任务调度、服务编排与租约',
    '内部 Retrieval 与知识源调度',
    '报告登记索引与工具网关']],
   ['usbip','Source 主机与 USB/IP','物理导出通道','plug','channel',335,310,214,184,[
    'Windows Source / Linux Source',
    '物理 USB 导出至 TCP 3240',
    'Worker 侧 vhci_hcd 挂载还原',
    '支持 ADB / Fastboot / AOA']],
   ['workers','Worker 集群','执行与结果采集','network','worker',650,58,214,184,[
    ['Worker A / B','Linux Worker A / Linux Worker B'],
    'Tradefed / 本地固件烧写',
    'AOAv2 恢复与状态回执',
    '原生 results / logs 目录采集']],
   ['adb','ADB Proxy (5038)','并行远端 ADB 通道','terminal','teal',650,310,214,184,[
    'adb-proxy / adb-hub 独立端口 5038',
    '与 USB/IP 并列的远端 ADB 接入',
    '会话鉴权与命令审计留痕',
    '不支持 Fastboot / AOA 模式']],
   ['device','测试设备池','物理资源层','device','resource',965,166,214,220,[
    ['Android TV / STB','Android TV / 机顶盒物理设备'],
    '手机 / 平板开发板',
    '本地 USB 直连设备',
    '远端 Source USB/IP 设备',
    'ADB / Fastboot / Loader 状态']]],
  edges:[
   ['M234 150 H335','command','HTTPS/Token',285,132,{segment:0,side:'above'}],
   ['M335 196 H285 V402 H234','command','受控协同',285,276,{segment:1,side:'left'}],
   ['M442 242 V310','command','SSH / bind',442,276,{segment:0,side:'left'}],
   ['M549 110 H650','command','Poll / 命令',600,92,{segment:0,side:'above'}],
   ['M650 166 H549','report','Poll / ACK',600,184,{segment:0,side:'below'}],
   ['M549 420 H584 V218 H650','data','USB/IP 3240',584,264,{segment:1,side:'left'}],
   ['M549 218 H616 V364 H650','command','ADB 5038',600,294,{segment:1,side:'right'}],
   ['M864 200 H965','data','设备测试',915,182,{segment:0,side:'above'}],
   ['M864 350 H965','both','远端 ADB',915,332,{segment:0,side:'above'}]],
  legend:[['access','入口 / Agent'],['control','控制与调度'],['worker','Worker 执行'],['channel','Source / USB/IP'],['teal','ADB Proxy 5038'],['resource','物理设备'],['external','外部协同']],
  boundary:[
   'Worker 主动 Heartbeat / Poll，命令随 Poll 响应返回并以 ACK 汇报。',
   'USB/IP（3240）与 ADB Proxy（5038）为两条并列远端通道，ADB Proxy 不支持 Fastboot / AOA。',
   '内部 Retrieval 属于平台内置能力；Feature 通过公共接口 / Foundation Port 交互。'],
  cards:[
   ['核心模块职责','access',[
    ['Controller','认证、租约、任务编排与内部 Retrieval','Web / Worker'],
    ['Worker','Tradefed / ADB、烧写与原生日志采集','Controller / Android'],
    ['Source / USB/IP','Windows / Linux Source 导出物理 USB','Source / Worker'],
    ['ADB Proxy','独立 5038 端口远端 ADB 通道（无 Fastboot）','Controller / 设备']]],
   ['公共能力与基础架构','worker',[
    ['外部协同','Redmine / Gerrit、SSH 构建与外部模型','仅外部系统'],
    ['Knowledge','公共 / 私有双库与内部混合 Retrieval','Wiki / CDD / PDF'],
    ['Bootstrap','应用组装、服务注入与类型契约','Feature / Foundation'],
    ['Foundation','公共存储、CAS、AI 网关与 SSH 端口','SQLite / CAS / SSH']]],
   ['核心数据流（事件流）','risk',[
    ['01','请求接入、身份权限校验与设备租约'],
    ['02','Worker Poll / ACK 与测试烧写执行'],
    ['03','原生 results / logs 采集与按需报告登记'],
    ['04','受控取证、证据门禁复核与只读诊断输出']]]]},

 usbip: {
  w:1200,h:520,
  lanes:[[12,230,'物理设备层'],[327,230,'导出与协调层'],[642,230,'Worker 挂载层'],[957,230,'虚拟总线与工具']],
  nodes:[
   ['android','Android 设备','物理 USB','device','resource',20,184,214,184,[
    '物理 USB 线缆直连 Source',
    '支持 ADB / Fastboot 模式',
    '支持热插拔与可重枚举 USB',
    '烧写 / AOA 期间保持身份追踪']],
   ['win','Windows Source','usbipd-win','monitor','channel',335,48,214,114,[
    'usbipd-win 设备绑定 / 导出',
    '兼顾本地 RKDevTool 烧写']],
   ['control','Controller','协调与控制','server','control',335,218,214,114,[
    '受控 SSH / bind 编排',
    '设备权限与 Claim / Lease 租约']],
   ['linux','Linux Source','usbipd','terminal','channel',335,388,214,114,[
    'Linux usbipd 绑定 / 导出',
    '纯远端 USB 共享导出节点']],
   ['worker','Linux Worker','usbip attach','server','worker',650,218,214,114,[
    '通过 Poll / attach 响应执行挂载',
    '上报端口状态与 ACK 回执']],
   ['vhci','虚拟 USB 总线','vhci_hcd','plug','resource',965,58,214,184,[
    '内核 vhci_hcd 虚拟总线驱动',
    '完整保留 USB 描述符语义',
    '映射为 Worker 本地 USB 节点']],
   ['tools','ADB / Fastboot','Tradefed 执行','test','worker',965,310,214,184,[
    'ADB 调试与日志抓取',
    'Tradefed 自动化测试套执行',
    '受控本地 USB 工具链访问']]],
  edges:[
   ['M234 226 H285 V105 H335','data','选定 Source',285,156,{segment:1,side:'left'}],
   ['M234 326 H285 V445 H335','data','二选一接入',285,394,{segment:1,side:'left'}],
   ['M442 218 V162','command','SSH / bind',442,190,{segment:0,side:'right'}],
   ['M442 332 V388','command','SSH / bind',442,360,{segment:0,side:'right'}],
   ['M549 105 H757 V218','data','TCP 3240',653,87,{segment:0,side:'above'}],
   ['M549 445 H757 V332','data','TCP 3240',653,463,{segment:0,side:'below'}],
   ['M549 252 H650','command','Poll 响应 / attach',600,210,{segment:0,side:'above'}],
   ['M650 298 H549','report','Poll / ACK',600,316,{segment:0,side:'below'}],
   ['M864 252 H915 V150 H965','data','attach',915,184,{segment:1,side:'left'}],
   ['M1072 242 V310','data','本地 USB',1072,276,{segment:0,side:'right'}]],
  legend:[['resource','物理 / 虚拟 USB'],['channel','Source 导出端'],['control','Controller 协调'],['worker','Worker / 工具链']],
  boundary:[
   'Windows / Linux Source 各自导出物理 USB；Controller 经受审计 SSH 编排绑定。',
   'attach 指令随 Worker 主动 Poll 响应下发（非服务端推送），数据经 TCP 3240 由 vhci_hcd 还原。',
   '设备重启或重枚举后由 Controller 协调重新绑定与 attach。'],
  cards:[
   ['接入链路分层','access',[
    ['01 物理直连','Android 设备插入 Windows / Linux Source'],
    ['02 导出绑定','Source 运行 usbipd 导出总线 ID'],
    ['03 虚拟挂载','Worker 随 Poll 响应执行 usbip attach 映射至 vhci_hcd'],
    ['04 工具执行','Tradefed / ADB 透明操作远端设备']]],
   ['关键职责与边界','worker',[
    ['Windows Source','导出 USB 及承接 RKDevTool 烧写'],
    ['Linux Source','轻量导出物理 USB，不承接整包烧写'],
    ['Controller','权限校验、设备租约与 Poll 响应下发'],
    ['Linux Worker','attach 挂载、ADB 维护与测试执行']]],
   ['常见故障排查点','risk',[
    ['Source 异常','usbipd 服务未运行或设备未 bind'],
    ['网络阻断','Source 与 Worker 间 TCP 3240 不通'],
    ['Worker 挂载','vhci_hcd 模块异常或端口占满'],
    ['设备失联','重枚举后总线号变化需重新发现']]]]},

 transfers: {
  w:1200,h:520,
  lanes:[[12,230,'客户端分片层'],[327,230,'传输控制与 CAS'],[642,230,'授权分发与 GC'],[957,230,'业务消费端']],
  nodes:[
   ['client','Web / CLI 上传','大文件发起端','users','access',20,58,214,184,[
    '32 MiB 并发分片切分',
    '单文件支持 GB 级固件包',
    '统一接入 /api/transfers']],
   ['resume','断点续传与同主秒传','owner 隔离预检','shield','access',20,310,214,184,[
    '客户端计算 SHA-256 摘要',
    '仅限同 owner 命中触发秒传',
    '禁止跨用户秒传防账号探测']],
   ['session','Transfer Session','会话编排','server','control',335,58,214,184,[
    '创建会话与 meta.json 状态追踪',
    '并发 os.pwrite 随机偏移写入',
    '合并前执行整包 SHA-256 校验']],
   ['cas','CAS 内容寻址库','物理去重存储','package','resource',335,310,214,184,[
    '物理层按 SHA-256 哈希去重',
    '业务元数据按 owner_id 逻辑隔离',
    '只读不可变对象防篡改']],
   ['dispatch','受控授权拉取','常规鉴权 / Grants','network','worker',650,58,214,184,[
    '常规身份鉴权 + owner_id 校验',
    '跨主体访问需显式 POST /grants',
    '不使用一次性下载 Token']],
   ['gc','Mark-and-Sweep GC','空间回收','settings','control',650,310,214,184,[
    '扫描活跃 meta.json 标记可达对象',
    '非引用计数，采用 mark-and-sweep',
    '安全清理超时会话与不可达大文件']],
   ['flash_use','固件烧写 / GSI','镜像消费','device','channel',965,58,214,184,[
    'update.img 整包烧写消费',
    'system.img / vendor_boot 拉取',
    '校验落地文件 SHA-256 完整性']],
   ['suite_use','套件与 APK 上传','制品输入','test','external',965,310,214,184,[
    'CTS / VTS / GTS 套件包分发',
    'APK 分析静态上传入口',
    '统一制品溯源与审计']]],
  edges:[
   ['M234 150 H335','data','32 MiB 分片',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','command','同 owner 秒传',285,276,{segment:1,side:'left'}],
   ['M442 242 V310','data','os.pwrite 落盘',442,276,{segment:0,side:'left'}],
   ['M549 150 H650','command','鉴权/Grants',600,132,{segment:0,side:'above'}],
   ['M549 402 H650','report','标记清除 GC',600,384,{segment:0,side:'above'}],
   ['M864 150 H965','data','镜像拉取',915,132,{segment:0,side:'above'}],
   ['M864 196 H915 V402 H965','data','套件 / APK',915,276,{segment:1,side:'left'}]],
  legend:[['access','上传 / 续传'],['control','传输控制 / GC'],['resource','CAS 存储'],['worker','受控拉取'],['channel','固件消费'],['external','套件与 APK']],
  boundary:[
   '所有大文件上传统一收敛至 /api/transfers；秒传严格按 owner 隔离，禁止跨用户探测。',
   '下载采用常规鉴权 + owner_id 或显式 POST /grants 授权，不签发一次性下载 Token。',
   '物理 CAS 对象只读去重，空间回收基于活跃 meta.json 执行 mark-and-sweep（非引用计数）。'],
  cards:[
   ['传输核心机制','access',[
    ['分片并发','32 MiB 固定分片并发上传与 os.pwrite 写入'],
    ['同主秒传','按 owner 预检 SHA-256，防止跨账号存在性探测'],
    ['断点续传','会话记录已完成分片位图，按缺口补传'],
    ['完整性校验','合并落盘前强制核对整包 SHA-256']]],
   ['CAS 与治理边界','worker',[
    ['物理去重','物理 CAS 层按 SHA-256 去重且只读不可变'],
    ['显式授权','跨主体下载通过 POST /grants 授权，无临时 Token'],
    ['标记清除','基于活跃 meta.json 执行 mark-and-sweep 回收'],
    ['审计溯源','上传与授权拉取全链路记录归属主体']]],
   ['异常与恢复策略','risk',[
    ['分片失败','单分片独立重试，不影响已成功分片'],
    ['校验不匹配','拒绝入库并清理临时文件，提示重传'],
    ['磁盘水位','上传前校验可用空间阈值防止写满'],
    ['拉取校验','Worker 拉取落地后复核文件完整性']]]]},

 'cluster-lease': {
  w:1200,h:520,
  lanes:[[12,230,'请求与节点层'],[327,230,'调度与代际队列'],[642,230,'设备锁与看门狗'],[957,230,'围栏对账与审计']],
  nodes:[
   ['task_req','业务任务入口','测试 / 烧写 / AOA','users','access',20,58,214,184,[
    '测试任务 / 固件烧写请求',
    'AOA 恢复 / 自动工坊阶段',
    '区分只读预约与变更类操作']],
   ['hosts','主机与节点池','Worker / Source','network','worker',20,310,214,184,[
    'Linux Worker 周期 Heartbeat',
    '携带 session_id + connection_generation',
    '上报连接设备列表与在线健康']],
   ['lease_mgr','Claim / Lease 引擎','互斥调度核心','server','control',335,58,214,184,[
    '原子校验设备空闲与权限',
    '签发带 device_claims.generation 租约',
    '区分 safe_release 与变更类策略']],
   ['heartbeat','Poll 命令队列','异步指令通道','workflow','control',335,310,214,184,[
    'Worker 主动拉取待执行命令',
    '校验 Worker 与 Claim 双层代际',
    '拒绝旧代际延迟 ACK 防脑裂']],
   ['device_lock','设备独占与围栏状态','安全不变量','device','resource',650,58,214,184,[
    '仅 safe_release 类到期自动释放',
    '变更类超时/失联围栏 review_required',
    '严禁对变更类租约自动解锁']],
   ['watchdog','TTL 续租与看门狗','活性与失联判定','shield','channel',650,310,214,184,[
    '活跃任务随 Heartbeat 续期 TTL',
    '检测 worker_lost 与租约超时',
    '变更类触发围栏而非强制解锁']],
   ['reconcile','对账与人工确认','围栏解除入口','warning','worker',965,58,214,184,[
    '对 review_required 设备执行状态对账',
    '确认物理设备无残留烧写/测试',
    '仅经对账或人工确认后释放回池']],
   ['audit_log','调度审计与观测','可追溯记录','chart','external',965,310,214,184,[
    '记录 Claim / 续租 / 围栏与释放轨迹',
    '记录 worker_lost 与代际切换事件',
    '支撑主机集群状态看板观测']]],
  edges:[
   ['M234 150 H335','command','申请设备租约',285,132,{segment:0,side:'above'}],
   ['M234 402 H335','report','Poll / 心跳',285,384,{segment:0,side:'above'}],
   ['M442 242 V310','command','入队 Poll 命令',442,276,{segment:0,side:'left'}],
   ['M549 150 H650','data','加锁 / 释放',600,132,{segment:0,side:'above'}],
   ['M549 402 H650','report','心跳 / 失联',600,384,{segment:0,side:'above'}],
   ['M757 310 V242','command','围栏 review_required',757,276,{segment:0,side:'right'}],
   ['M864 116 H965','report','待对账围栏',915,98,{segment:0,side:'above'}],
   ['M965 184 H864','command','确认释放回池',915,202,{segment:0,side:'below'}],
   ['M864 402 H965','report','写入失联审计',915,384,{segment:0,side:'above'}],
   ['M1072 242 V310','report','确认释放留痕',1072,276,{segment:0,side:'right'}]],
  legend:[['access','调度请求'],['control','租约与代际队列'],['resource','独占与围栏状态'],['channel','TTL 看门狗'],['worker','节点与对账'],['external','审计观测']],
  boundary:[
   '仅 safe_release 类（只读/预约）到期可自动释放；变更类租约（cluster-job/firmware/device-action/usbip）禁止自动释放。',
   '变更类超时或 worker_lost 必须围栏为 review_required，等待对账或人工确认后才允许释放。',
   '通过 Worker session_id + connection_generation 与 device_claims.generation 双层代际围栏防脑裂。'],
  cards:[
   ['租约分类与释放策略','access',[
    ['safe_release','只读或预约类租约到期可安全自动释放'],
    ['变更类租约','cluster-job / firmware / device-action / usbip 禁自动解锁'],
    ['review_required','变更类超时或 worker_lost 必须进入围栏态'],
    ['对账释放','核验物理设备现场或人工确认后解除围栏']]],
   ['双层代际与调度组件','worker',[
    ['Lease 引擎','原子加锁并递增 device_claims.generation'],
    ['Worker 会话','校验 session_id + connection_generation'],
    ['看门狗','识别超时与 worker_lost 并驱动围栏状态转换'],
    ['审计记录','完整留存加锁、续租、围栏与人工释放轨迹']]],
   ['并发与安全底线','risk',[
    ['并发争抢','数据库事务保证同一时刻仅单一有效租约'],
    ['脑裂防护','双层代际校验拦截旧 Worker 延迟到达的 ACK'],
    ['防二次破坏','烧写/AOA 失联不自动解锁，避免并发写坏设备'],
    ['重枚举保持','设备重启重枚举期间保留原租约归属']]]]},

 identity: {
  w:1200,h:520,
  lanes:[[12,328,'认证入口与多类凭据'],[436,328,'IdentityContext 与权限门禁'],[860,328,'文件凭据与安全审计']],
  nodes:[
   ['browser','Web / API / 机器入口','多通道接入','users','access',22,58,308,184,[
    'Web Cookie 会话与人工临时提权（Elevation）',
    'Agent Service Token（scopes / workers / devices）',
    '一次性 Approval Token（X-GMS-Approval-Token）',
    'Machine Capability Token 与 Worker Token']],
   ['idp','身份源与凭据签发','认证校验源','branch','external',22,310,308,184,[
    '本地账户密码哈希与会话校验',
    '多类受控 Token 签发、范围限定与吊销',
    '高危写操作强制校验临时提权或审批令牌']],
   ['auth','统一认证中心','IdentityContext 四元组','shield','control',446,58,308,184,[
    '解析 user_id / actor_id / owner_id 四元组',
    'Host ID 仅按需解析，不作为默认身份主键',
    '未认证或失效凭据请求默认拒绝']],
   ['rbac','RBAC 与权限门禁','所有权与范围校验','settings','worker',446,310,308,184,[
    '管理员 / 普通用户 RBAC 分级授权',
    '校验 Agent Token scopes / 设备与 Worker 白名单',
    '所有业务与凭据读取必经此权限门禁，严禁绕过']],
   ['vault','加密凭据文件存储','Fernet + 环境变量','package','channel',870,58,308,184,[
    'configs/secrets/ 与 owner_config_path 文件存储',
    'Fernet 字段级对称加密（非数据库保险库）',
    'AI Key 支持环境变量注入，运行时按需解密']],
   ['audit','安全审计日志','全链路留痕','chart','resource',870,310,308,184,[
    '记录登录、临时提权、审批令牌与权限变更',
    '记录敏感凭据解封与高危设备操作',
    '接口响应与日志自动脱敏，严禁明文回显']]],
  edges:[
   ['M330 150 H446','command','受控凭据 / 会话',388,132,{segment:0,side:'above'}],
   ['M330 402 H388 V196 H446','command','身份与令牌核验',388,276,{segment:1,side:'left'}],
   ['M600 242 V310','command','IdentityContext',600,276,{segment:0,side:'left'}],
   ['M754 360 H812 V150 H870','command','过门禁按 owner 读',812,276,{segment:1,side:'left'}],
   ['M754 432 H870','report','权限与提权留痕',812,414,{segment:0,side:'above'}],
   ['M1024 242 V310','report','凭据访问审计',1024,276,{segment:0,side:'right'}]],
  legend:[['access','多通道入口'],['external','身份与令牌源'],['control','IdentityContext'],['worker','RBAC 门禁'],['channel','Fernet 凭据文件'],['resource','审计日志']],
  boundary:[
   '认证统一解析 IdentityContext（user_id / actor_id / owner_id / host_id，Host ID 仅按需解析）。',
   '凭据读取必须先经 RBAC 与 owner_id 权限门禁，严禁由认证层绕过 RBAC 直读外部凭据。',
   '外部凭据采用 configs/secrets/ Fernet 文件加密 + 环境变量注入，不采用独立数据库保险库。'],
  cards:[
   ['身份模型与令牌体系','access',[
    ['IdentityContext','统一绑定 user_id / actor_id / owner_id / host_id（按需）'],
    ['人工提权','敏感管理操作需显式 Elevation 临时提权'],
    ['Agent Token','Service Token 限定 scopes / allowed_workers / devices'],
    ['审批与机器令牌','X-GMS-Approval-Token、Machine Capability 与 Worker Token']]],
   ['授权门禁与多用户隔离','worker',[
    ['强制门禁','所有业务与凭据读取先过 RBAC 与范围校验'],
    ['owner_id 隔离','AOA 配置、私有知识库与个人凭据文件互不可见'],
    ['公共权限','公共资源与公共知识库仅管理员可维护'],
    ['最小权限','服务仅在授权上下文内读取所需最小凭据']]],
   ['凭据存储与审计','risk',[
    ['文件加密','foundation/security/secrets.py 基于 Fernet 文件加密'],
    ['环境注入','AI 模型 API Key 支持环境变量注入，禁明文落盘'],
    ['响应脱敏','接口响应与运行日志自动过滤敏感凭据字段'],
    ['全链路审计','登录、提权、令牌使用与凭据访问全部留痕']]]]},

 aoa: {
  w:1200,h:520,
  lanes:[[12,230,'录制与隔离层'],[327,230,'调度与重枚举守护'],[642,230,'AOAv2 与 Worker 回放'],[957,230,'设备与 ADB 验收']],
  nodes:[
   ['ui','AOA 工作台','录制与标定','monitor','access',20,58,214,184,[
    '录制触控轨迹与按键序列',
    '按分辨率与屏幕方向标定',
    '触发单步调试或完整回放']],
   ['isolation','三库 owner_id 隔离','多用户数据边界','shield','resource',20,310,214,184,[
    'Profile 库：按 owner_id 严格隔离',
    'Calibrations 库：按 owner_id 独立标定',
    'Class Certs 库：类证书归属隔离']],
   ['control','Controller AOA 服务','编排与状态管理','server','control',335,58,214,184,[
    '校验用户归属与设备租约',
    '下发 AOA Profile 与步骤指令',
    '维护回放任务状态与异常记录']],
   ['reenum','热插拔重枚举容错','USB 链路守护','workflow','channel',335,310,214,184,[
    '监听 USB 断开与重新枚举事件',
    '自动重新绑定变化后的总线号',
    '防止向导切换导致回放中断']],
   ['aoav2','AOAv2 Accessory','免 ADB 硬件注入','plug','channel',650,58,214,184,[
    '发送 AOAv2 握手切入 Accessory',
    '注册虚拟 HID 触控 / 键盘设备',
    '不依赖系统已有 ADB 调试通道']],
   ['worker','Worker AOA 回放','主机侧执行','settings','worker',650,310,214,184,[
    '定位物理 USB 端口与设备节点',
    '驱动 AOAv2 注入并执行 adb shell true',
    '实时回传步骤事件与 ACK']],
   ['android','Android 开机向导','屏幕交互执行','device','resource',965,58,214,184,[
    '跳过 OOBE / Wi-Fi / 协议页',
    '进入设置开启开发者选项',
    '勾选 USB 调试并确认授权弹窗']],
   ['adb','ADB 连通性验收','回放终态判定','terminal','teal',965,310,214,184,[
    '由 Worker 执行 adb shell true 校验',
    '确认设备上线且授权状态就绪',
    '通过后移交后续自动化测试']]],
  edges:[
   ['M234 150 H335','command','HTTPS/配置',285,132,{segment:0,side:'above'}],
   ['M335 196 H285 V402 H234','data','owner_id 读写',285,276,{segment:1,side:'left'}],
   ['M549 150 H600 V356 H650','both','Poll / 回放与 ACK',600,276,{segment:1,side:'right'}],
   ['M650 416 H549','report','重枚举守护',600,398,{segment:0,side:'above'}],
   ['M757 310 V242','data','启动 AOAv2',757,276,{segment:0,side:'right'}],
   ['M864 150 H965','data','HID 触控注入',915,132,{segment:0,side:'above'}],
   ['M1072 242 V310','data','开启 USB 调试',1072,276,{segment:0,side:'right'}],
   ['M864 402 H965','report','ADB 活体校验',915,384,{segment:0,side:'above'}]],
  legend:[['access','AOA 工作台'],['control','Controller 服务'],['worker','Worker 回放'],['channel','AOAv2 / 重枚举'],['resource','隔离库 / 设备'],['teal','ADB 验收']],
  boundary:[
   'Profile、Calibrations 与 Class Certificates 三表均按 owner_id 多用户严格隔离。',
   'AOAv2 / HID 直接在 USB 底层注入触控，不依赖设备已开启 ADB。',
   '回放完成不等于测试就绪，必须由 Worker 执行 adb shell true 连通性验收。'],
  cards:[
   ['执行链路分层','access',[
    ['AOA 工作台','录制、标定并选取所属 Profile'],
    ['Controller','校验 owner_id 权限、租约与回放编排'],
    ['Worker / AOAv2','物理端口发现、HID 注入与重枚举容错'],
    ['ADB 验收','Worker 执行 adb shell true 验证 USB 调试就绪']]],
   ['三库隔离与适配','worker',[
    ['Profile 库','按 owner_id 存储 HID 参数与触控坐标'],
    ['标定库','按用户与屏幕分辨率独立保存标定映射'],
    ['类证书库','按归属隔离设备匹配特征与恢复凭证'],
    ['屏幕适配','分辨率或系统版本变更时支持独立重标定']]],
   ['ADB 就绪判定','risk',[
    ['01 向导跳过','完成开机向导与隐私协议确认'],
    ['02 开启调试','进入开发者选项打开 USB 调试开关'],
    ['03 授权确认','自动点击 RSA 调试授权弹窗'],
    ['04 活体校验','worker/aoa_actions.py 执行 adb shell true 验收']]]]},

 firmware: {
  w:1200,h:520,
  lanes:[[12,230,'固件与策略层'],[327,230,'调度与 Windows 路径'],[642,230,'执行路径与物理设备'],[957,230,'ATS 准备链顺序验收']],
  nodes:[
   ['store','固件库与 CAS','镜像输入','package','access',20,58,214,184,[
    '统一经 /api/transfers 分片入库',
    '维护机型、版本与分区标签',
    '按 SHA-256 校验镜像完整性']],
   ['policy','烧写编排与门禁','执行约束','shield','access',20,310,214,184,[
    '校验设备租约与本地 Worker / Windows Source 路由',
    'Linux USB/IP 整包烧写不支持（强制拦截）',
    '严格单设备串行防并发冲突']],
   ['control','Controller 烧写调度','控制中心','server','control',335,58,214,184,[
    '创建烧写任务与阶段状态机',
    'USB/IP 设备交还 Windows Source 整包烧写',
    '本地 USB 设备直接派发本地 Worker']],
   ['win_src','Windows Source Agent','RKDevTool 整包','monitor','channel',335,310,214,184,[
    '解绑 USB/IP 回收本地物理 USB',
    '调用 RKDevTool 直接烧写物理设备',
    '向 Controller 回传结果并重建 USB/IP']],
   ['local_w','本地 USB Worker','Linux 烧写执行','server','worker',650,58,214,184,[
    '本地 USB 调用 upgrade_tool 烧写整包',
    '承接重建 USB/IP 后的后续阶段操作',
    '执行 Fastboot / fastbootd 分区刷写']],
   ['source_dev','Source 物理设备','整包目标终端','device','resource',650,310,214,184,[
    '切入 Loader / MaskROM 完成整包写入',
    '冷重启并重新识别 USB 总线身份',
    '重新导出 USB/IP 供 Worker 接管']],
   ['aoa_verify','可选 AOA 与固件校验','整包后前置验收','terminal','teal',965,58,214,184,[
    '整包完成后先按需执行 AOA 恢复',
    '验证 ADB 连通与 Build ID 固件校验',
    '未通过固件校验立即阻断后续阶段']],
   ['gsi_bl','可选 GSI / BL / Wi-Fi','测试前终态准备','workflow','control',965,310,214,184,[
    '固件校验通过后按需刷写 GSI 分区',
    '按需执行 Bootloader 锁定与参数核验',
    '可选 Wi-Fi 配置就绪后移交测试执行']]],
  edges:[
   ['M234 150 H335','data','CAS/SHA256',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','command','租约与策略',285,276,{segment:1,side:'left'}],
   ['M549 116 H650','command','Poll/烧写',600,98,{segment:0,side:'above'}],
   ['M650 184 H549','report','状态 / ACK',600,202,{segment:0,side:'below'}],
   ['M406 242 V310','command','交还 USB/IP',406,262,{segment:0,side:'left'}],
   ['M478 310 V242','report','RKDevTool 回执',478,296,{segment:0,side:'right'}],
   ['M549 402 H650','data','RKDevTool',600,384,{segment:0,side:'above'}],
   ['M757 310 V242','data','重建 USB/IP',757,276,{segment:0,side:'right'}],
   ['M864 150 H965','command','AOA / 校验',915,132,{segment:0,side:'above'}],
   ['M1072 242 V310','command','GSI / BL / Wi-Fi',1072,276,{segment:0,side:'right'}]],
  legend:[['access','固件与门禁'],['control','调度与后置准备'],['channel','Windows Source'],['worker','本地 Worker'],['resource','物理设备'],['teal','AOA 与固件校验']],
  boundary:[
   '本地 Worker / Windows Source 为两条独立物理路径；Linux USB/IP 整包烧写不支持。',
   'Windows Source 完成 RKDevTool 整包烧写后直接回传 Controller 并重建 USB/IP 供 Worker 接管。',
   'ATS 准备链严格按 整包 → 可选 AOA → 固件校验 → 可选 GSI → 可选 Bootloader → 可选 Wi-Fi → 测试 顺序执行。'],
  cards:[
   ['真实烧写与准备顺序','access',[
    ['01 整包烧写','本地 Worker 或 Windows Source RKDevTool 写入整包'],
    ['02 可选 AOA','整包重启后先按需执行 AOA 恢复开启 ADB'],
    ['03 固件校验','核对重启后的 Build ID、版本与基础连通性'],
    ['04 GSI / BL / Wi-Fi','校验通过后依次可选 GSI、Bootloader 与 Wi-Fi 配置']]],
   ['执行路径与所有权','worker',[
    ['本地 USB Worker','直连设备调用 upgrade_tool / Fastboot 刷写'],
    ['Windows Source Agent','解绑 USB/IP 烧写 Source 物理设备并重建 USB/IP'],
    ['Linux Source','仅支持 USB 导出，Linux USB/IP 整包烧写不支持'],
    ['Controller','维护阶段状态机、设备租约与结果回执']]],
   ['风险与恢复边界','risk',[
    ['模式重枚举','Loader / MaskROM 切换后重新识别设备身份'],
    ['USB/IP 恢复','Windows 烧写完毕必须重建 USB/IP 映射再进入后续阶段'],
    ['顺序不可倒置','必须先完成 AOA 与固件校验，再执行 GSI / Bootloader'],
    ['失败围栏','烧写异常保留现场日志并按变更类租约围栏待核']]]]},

 'test-flow': {
  w:1200,h:520,
  lanes:[[12,230,'测试触发层'],[327,230,'调度与人工重跑'],[642,230,'Worker 与设备执行'],[957,230,'原生结果与报告索引']],
  nodes:[
   ['entry','测试工作台','任务入口','users','access',20,58,214,184,[
    '选择测试计划、模块与目标设备',
    '配置过滤参数与执行标签',
    '纯测试执行不含自动编译/烧写']],
   ['suite','测试套件库','CTS / VTS / GTS / STS','package','access',20,310,214,184,[
    '托管标准化认证测试套件包',
    '版本与 Android API 级别绑定',
    '经 CAS / 本地路径供 Worker 使用']],
   ['control','Controller 任务调度','控制与租约','server','control',335,58,214,184,[
    '校验权限并锁定设备 Claim / Lease',
    '生成 Tradefed 执行命令入队',
    '维护任务状态、日志流与事件']],
   ['retry','人工指定 --retry','历史目录重跑','workflow','control',335,310,214,184,[
    '支持人工指定历史结果目录 --retry',
    '不自动执行多轮收敛闭环',
    '自动收敛重试归属「自动工坊」']],
   ['worker','Tradefed Worker','设备执行 Worker','test','worker',650,58,214,184,[
    '通过 Poll 拉取测试任务命令',
    '拉起 Tradefed 控制台执行用例',
    '实时推流控制台日志与事件 / ACK']],
   ['dut','受测 Android 设备','执行终端','device','resource',650,310,214,184,[
    '通过本地 USB 或 USB/IP 接入',
    '执行 CTS / VTS / GTS / STS 用例',
    '全程处于独占 Claim / Lease 保护']],
   ['logs','Worker 原生结果','results / logs','chart','channel',965,58,214,184,[
    'Worker 本地留存原生 results XML',
    '保留完整 logs 与原始执行现场',
    '原生目录与 Controller 索引独立存储']],
   ['report','报告浏览 / 登记','按需登记 / 分析','book','external',965,310,214,184,[
    'Controller 按需登记报告元数据索引',
    '支撑报告浏览、双版本对比与排查',
    '按需衔接只读 Agent 诊断分析']]],
  edges:[
   ['M234 150 H335','command','提交测试任务',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','data','套件与参数',285,276,{segment:1,side:'left'}],
   ['M442 310 V242','command','人工 --retry',442,276,{segment:0,side:'left'}],
   ['M549 116 H650','command','Poll/执行',600,98,{segment:0,side:'above'}],
   ['M650 184 H549','report','事件 / ACK',600,202,{segment:0,side:'below'}],
   ['M757 242 V310','data','ADB / Tradefed',757,276,{segment:0,side:'right'}],
   ['M864 150 H965','data','落盘原生制品',915,132,{segment:0,side:'above'}],
   ['M1072 242 V310','report','结果索引',1072,276,{segment:0,side:'right'}]],
  legend:[['access','工作台与套件'],['control','调度与人工重跑'],['worker','Tradefed 执行'],['resource','受测设备'],['channel','原生结果存储'],['external','按需登记报告']],
  boundary:[
   '本视图聚焦纯测试执行（features/test_execution）：仅支持人工指定历史目录 --retry，自动收敛归属「自动工坊」。',
   'Worker 原生 results / logs 目录与 Controller 已登记报告索引是两套独立存储，按需登记 / 分析。',
   '测试期间设备处于变更类独占租约，所有测试结论以原生 results XML 与原始日志为准。'],
  cards:[
   ['测试执行阶段','access',[
    ['01 任务提交','选定套件、计划与设备，校验并锁定租约'],
    ['02 套件执行','设备执行 Worker 经 Poll 领单并拉起 Tradefed'],
    ['03 原生落盘','Worker 侧保存原生 results XML 与 logs 目录'],
    ['04 按需登记','Controller 索引报告供浏览、对比与按需分析']]],
   ['双存储与职责边界','worker',[
    ['原生 results / logs','留存在 Worker 执行目录，保留完整现场日志'],
    ['报告浏览 / 登记','Controller 侧独立索引层，按需登记 / 分析'],
    ['人工 --retry','显式指定历史目录重跑，不做无人值守收敛'],
    ['自动收敛归属','多轮自动重试与收敛引擎见「自动工坊」']]],
   ['稳定性与隔离保障','risk',[
    ['设备掉线','监测 ADB 断连并及时止损，保留现场日志'],
    ['超时保护','单模块与任务级超时保护防止进程挂死'],
    ['变更类围栏','执行中失联进入 review_required 防并发抢机'],
    ['目录隔离','多设备独立工作目录避免原生结果互串']]]]},

 'automation-ops': {
  w:1200,h:520,
  lanes:[[12,230,'三步向导与触发'],[327,230,'状态机与本地暂存'],[642,230,'ATS 阶段与收敛分离'],[957,230,'分析与受控回写']],
  nodes:[
   ['studio','自动工坊三步向导','固定阶段配置','workflow','access',20,58,214,184,[
    '三步向导配置构建、烧写与测试参数',
    '驱动固定阶段状态机（非可视化 DAG）',
    '支持机型、分支、套件与超时配置']],
   ['triggers','定时与事件触发','Cron / Gerrit','settings','access',20,310,214,184,[
    'Cron 夜间无人值守定时触发',
    'Gerrit Webhook / 轮询补丁事件触发',
    '人工触发或按阶段恢复重跑']],
   ['orchestrator','固定阶段状态机','Orchestrator','server','control',335,58,214,184,[
    '推进构建 → 烧写 → AOA/校验 → 测试',
    '管理跨阶段上下文与设备租约',
    '阶段失败按策略熔断并保留现场']],
   ['build_srv','远端 SSH 构建与暂存','artifact-stage','terminal','worker',335,310,214,184,[
    '受审计 SSH 触发远端编译构建',
    'SFTP / HTTP 断点暂存至本地目录',
    '路径 data/automation/artifact-stage/<run_id>/（非 CAS）']],
   ['flash_step','准备与烧写阶段','复用底层子系统','plug','channel',650,58,214,184,[
    '整包 → 可选 AOA → 固件校验',
    '可选 GSI → Bootloader → Wi-Fi',
    '复用固件烧写与 AOA 底层能力']],
   ['test_step','标准 ATS 测试阶段','analyzing 入口','test','worker',650,310,214,184,[
    '下发 CTS / VTS / 定向冒烟测试',
    '标准 ATS analyzing 调用 /api/reports/analyze',
    '与独立 Convergence 收敛引擎职责分离']],
   ['convergence','独立 Convergence 引擎','收敛与零回归门禁','shield','resource',965,58,214,184,[
    'features/automation/convergence.py 独立引擎',
    '基线报告 Diff 零回归门禁与定向收敛',
    '必要时唤醒外部 Agent 执行分析']],
   ['notify','受控通知与回写','Gerrit / Redmine','chart','external',965,310,214,184,[
    'Gerrit 回写 Verified +1 / -1 评审分',
    'Redmine 仅追加 notes 备注，不修改工单状态',
    '异常中断推送平台通知提醒']]],
  edges:[
   ['M234 150 H335','command','三步向导配置',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','command','Cron / Gerrit 触发',285,276,{segment:1,side:'left'}],
   ['M442 242 V310','command','SSH 编译与暂存',442,276,{segment:0,side:'left'}],
   ['M549 150 H650','command','调度准备阶段',600,132,{segment:0,side:'above'}],
   ['M549 402 H600 V196 H650','data','本地暂存产物',600,276,{segment:1,side:'right'}],
   ['M757 242 V310','data','就绪进入 ATS',757,276,{segment:0,side:'right'}],
   ['M864 360 H915 V150 H965','report','按需进入收敛',915,276,{segment:1,side:'right'}],
   ['M864 432 H965','report','分析与回写',915,414,{segment:0,side:'above'}],
   ['M1072 242 V310','report','收敛结论通知',1072,276,{segment:0,side:'right'}]],
  legend:[['access','向导与触发'],['control','固定状态机'],['worker','构建与 ATS'],['channel','准备与烧写'],['resource','独立收敛引擎'],['external','受控回写']],
  boundary:[
   '自动工坊由三步向导驱动固定阶段状态机（非可视化 DAG），构建产物经 SFTP/HTTP 暂存于 Controller 本地 artifact-stage（非 CAS）。',
   '标准 ATS 的 analyzing 阶段仅调用 /api/reports/analyze；基线 Diff 零回归门禁与外部 Agent 唤醒属于独立 Convergence 引擎。',
   '通知器支持 Gerrit Verified +1/-1，但对 Redmine 仅追加 notes 备注、不修改工单状态。'],
  cards:[
   ['固定状态机流水线','access',[
    ['01 向导/触发','三步向导配置，支持 Cron 与 Gerrit Webhook/轮询'],
    ['02 远端构建','受审计 SSH 编译，SFTP/HTTP 断点暂存至 artifact-stage'],
    ['03 准备烧写','整包 → AOA → 固件校验 → 可选 GSI/BL/Wi-Fi'],
    ['04 测试与回写','标准 ATS 执行并分析，按需衔接独立收敛与回写']]],
   ['ATS 与 Convergence 分离','worker',[
    ['标准 ATS','analyzing 阶段调用 /api/reports/analyze 输出报告分析'],
    ['Convergence 引擎','独立基线 Diff 零回归门禁、堆栈聚类与外部 Agent 唤醒'],
    ['Gerrit 回写','支持按门禁结果回写 Verified +1 / -1'],
    ['Redmine 边界','notifier.py 仅写入 notes 备注，绝不擅自变更工单状态']]],
   ['容错与安全边界','risk',[
    ['编译失败','立即终止流程，不申请物理设备租约'],
    ['断点暂存','构建产物支持断点续传至本地 run_id 暂存目录'],
    ['租约围栏','烧写/测试异常失联按变更类租约围栏待核'],
    ['超时熔断','各阶段独立超时阈值防止夜间任务挂死']]]]},

 'agent-analysis': {
  w:1200,h:520,
  lanes:[[12,230,'触发监控与背景知识'],[327,230,'工具网关与后台 Worker'],[642,230,'证据采集与门禁复核'],[957,230,'只读输出与消费边界']],
  nodes:[
   ['trigger','诊断入口与 run_id','异步状态监控','users','access',20,58,214,184,[
    '按 run_id 异步发起与查询进度',
    '监控恢复复用原任务步骤',
    '查询完成不等于分析完成']],
   ['knowledge','背景知识与授权输入','background 边界','package','access',20,310,214,184,[
    'Android Internals Wiki（仅 background）',
    'Android CDD / Web（仅 background）',
    'owner 授权 PDF / HTML（不进入公共索引）']],
   ['gateway','Controller / 工具网关','权限与审计','server','control',335,58,214,184,[
    'kkagent / CLI 持 Service Token 接入',
    '统一权限与审计，仅开放只读取证工具',
    '写入 AI Execution Ledger（含 unknown 终态）']],
   ['bg_worker','Redmine 后台执行','独立分析 Worker','settings','worker',335,310,214,184,[
    'Redmine 后台分析 Worker（非设备执行 Worker）',
    '拉取工单引用正文与日志片段',
    '不持有设备锁、不接触测试执行队列']],
   ['collect','预检证据采集','Version Match','search','channel',650,58,214,184,[
    '聚合失败断言、日志切片与引用正文',
    '执行 Version Match 核对 Android 版本',
    '严格区分直接证据与 background 知识']],
   ['review','Evidence Gate / 复核','Claim Review','shield','control',650,310,214,184,[
    'Evidence Gate 核验引用覆盖与事实对齐',
    'Claim Review 逐条复核结论依据',
    '证据不足时标注不确定项，禁止臆断']],
   ['read_model','DiagnosisReadModel','诊断结果消费','chart','resource',965,58,214,184,[
    '持久化结构化诊断视图供诊断结果消费',
    '输出 suggested_reply 与证据引用列表',
    '支撑报告页与 Redmine 页只读展示']],
   ['readonly_end','结论与建议（非执行）','严格只读边界','branch','external',965,310,214,184,[
    '仅产出根因结论与建议回复文本',
    '不自动提单、不推送 Gerrit、不触发复测',
    '设备操作须另行授权后由人工或独立入口执行']]],
  edges:[
   ['M234 116 H335','command','run_id 查询',285,98,{segment:0,side:'above'}],
   ['M335 184 H234','report','状态 / 结果',285,202,{segment:0,side:'below'}],
   ['M234 402 H335','data','背景知识',285,384,{segment:0,side:'above'}],
   ['M442 242 V310','command','受控取证调度',442,276,{segment:0,side:'left'}],
   ['M549 402 H600 V150 H650','data','引用正文 / 版本',600,276,{segment:1,side:'right'}],
   ['M757 242 V310','data','预检证据包',757,276,{segment:0,side:'right'}],
   ['M864 402 H915 V150 H965','report','通过 Claim Review',915,276,{segment:1,side:'right'}],
   ['M1072 242 V310','report','只读结论输出',1072,276,{segment:0,side:'right'}]],
  legend:[['access','监控与背景知识'],['control','网关与门禁复核'],['worker','Redmine 后台 Worker'],['channel','预检证据采集'],['resource','DiagnosisReadModel'],['external','只读结论边界']],
  boundary:[
   '诊断运行在独立 Redmine 后台分析 Worker（非设备执行 Worker），按 run_id 异步追踪；监控恢复复用原任务步骤，查询完成不等于分析完成。',
   'Android Internals Wiki 与 Android CDD / Web 仅作为 background；owner 授权 PDF / HTML 不进入公共索引。',
   '诊断链路严格只读，仅产出 DiagnosisReadModel 与 suggested_reply（结论与建议（非执行）），不自动提单、不推送 Gerrit、不触发复测，设备操作须另行授权。'],
  cards:[
   ['异步诊断与门禁流程','access',[
    ['01 异步追踪','按 run_id 发起与轮询，监控恢复复用原任务步骤'],
    ['02 预检取证','Redmine 后台 Worker 采集引用正文并做 Version Match'],
    ['03 门禁复核','Evidence Gate + Claim Review 核验每条结论依据'],
    ['04 只读沉淀','写入 DiagnosisReadModel 与 suggested_reply 供消费']]],
   ['核心边界与组件','worker',[
    ['Controller / 工具网关','kkagent / CLI 持 Service Token 接入，受权限与审计约束'],
    ['AI Execution Ledger','记录执行轨迹与 unknown 等终态，避免静默丢失'],
    ['Redmine 后台执行','独立于设备执行 Worker，零设备写权限'],
    ['DiagnosisReadModel','统一结构化只读模型，供前端诊断结果消费']]],
   ['严格只读与知识约束','risk',[
    ['非执行终态','不自动提 Redmine、不推 Gerrit、不触发复测'],
    ['背景知识降权','Wiki / CDD 仅为 background，不得替代原始日志事实'],
    ['私有文档隔离','owner 授权 PDF / HTML 严禁进入公共索引'],
    ['写操作另行授权','任何设备或代码写操作须另行授权确认']]]]},

 'knowledge-assistant': {
  w:1200,h:520,
  lanes:[[12,230,'交互与受控采集'],[327,230,'权限门禁与检索层'],[642,230,'公共与私有双库'],[957,230,'引用生成与受控协同']],
  nodes:[
   ['chat','私人助理 / GMS 助手','对话入口','users','access',20,58,214,184,[
    '自然语言问答与规范检索',
    '多轮会话上下文延续',
    '所有查询必先过权限与范围门禁']],
   ['ingest','受控知识采集','批次与个人入库','package','access',20,310,214,184,[
    '公共源：CDD / Wiki 由管理员批次同步',
    '个人源：owner 授权文档仅入私有库',
    '明确约束：个人文档不进入公共索引']],
   ['acl','权限与来源门禁','先鉴权后召回','settings','control',335,58,214,184,[
    '检索前先注入当前 owner_id 与可见域',
    '公共知识库仅管理员可维护（全员只读）',
    '严禁问答请求绕过门禁直连知识库']],
   ['retrieval','独立 Retrieval 引擎','FTS + 可选语义 RRF','server','control',335,310,214,184,[
    '默认 FTS + CJK 子串召回（稳定降级）',
    '本地 Embedding / Rerank 为可选增强',
    '多路结果经 RRF 融合排序']],
   ['public_kb','公共知识空间','独立属主 / 只读共享','search','channel',650,58,214,184,[
    'GMS / CTS / CDD 与团队规范文档',
    '公共知识库仅管理员可维护',
    '外部 Wiki / CDD 命中仅作 background']],
   ['private_kb','私有知识与记忆','owner_id 严格隔离','shield','resource',650,310,214,184,[
    '按 owner_id 严格隔离个人笔记与文档',
    'owner 授权 PDF / HTML 不进入公共索引',
    '绝不跨用户共享召回或缓存']],
   ['synthesis','带引用回答生成','Grounded 输出','chart','external',965,58,214,184,[
    '经统一 AI 网关（local_rag）合成答复',
    '逐条附带原始文档与章节引用',
    '检索无命中时明确提示证据不足']],
   ['cli_agent','受控 CLI / 工具协同','按需只读 / 确认写','terminal','worker',965,310,214,184,[
    '按需只读查询平台任务、设备与报告',
    '写操作严格经过用户显式确认门禁',
    '所有调用完整写入安全审计日志']]],
  edges:[
   ['M234 150 H335','command','问答检索请求',285,132,{segment:0,side:'above'}],
   ['M442 242 V310','command','注入 owner_id 域',442,276,{segment:0,side:'left'}],
   ['M234 402 H335','data','受控切片入库',285,384,{segment:0,side:'above'}],
   ['M549 360 H600 V150 H650','both','公共域 / background',600,276,{segment:1,side:'left'}],
   ['M549 432 H650','both','私有召回',600,414,{segment:0,side:'above'}],
   ['M864 150 H965','report','RRF 融合证据',915,132,{segment:0,side:'above'}],
   ['M864 402 H915 V196 H965','report','授权片段引用',915,276,{segment:1,side:'right'}],
   ['M1072 242 V310','command','受控工具协同',1072,276,{segment:0,side:'right'}]],
  legend:[['access','入口与采集'],['control','门禁与 Retrieval'],['channel','公共知识库'],['resource','私有隔离库'],['external','引用生成'],['worker','受控 CLI']],
  boundary:[
   '查询必须先经权限门禁注入 owner_id，再由独立 Retrieval 联合召回公共库与私有库，禁止绕过 ACL。',
   '公共知识库仅管理员可维护；owner 授权导入文档严格隔离于私有库，不进入公共索引；外部 Wiki / CDD 命中仅为 background。',
   '本地 Embedding / Rerank 为可选增强，默认降级 FTS + CJK 子串并以 RRF 融合；证据不足时禁止编造引用。'],
  cards:[
   ['先鉴权后召回链路','access',[
    ['01 权限门禁','检索前先注入 owner_id 与公共可见域'],
    ['02 范围内召回','独立 Retrieval 在授权范围内检索双库'],
    ['03 RRF 融合','默认 FTS + CJK 子串，可选叠加 Embedding / Rerank'],
    ['04 引用核验','生成带出处答复，证据不足时明确声明边界']]],
   ['双库所有权边界','worker',[
    ['公共知识空间','独立属主托管，公共知识库仅管理员可维护'],
    ['私有知识空间','严格绑定 owner_id，个人文档不进入公共索引'],
    ['外部 background','Wiki / CDD 命中仅作背景参考，不覆盖实测事实'],
    ['CLI 协同','受控读取平台状态，敏感写操作须用户确认']]],
   ['合规与准确保障','risk',[
    ['防越权召回','私有切片与缓存严禁跨 owner_id 泄露'],
    ['降级可用','无本地向量模型时无缝回退 FTS + CJK 检索'],
    ['证据不足','无权威命中时直接说明证据不足，拒绝编造'],
    ['审计留痕','外部抓取与工具执行全部纳入安全审计']]]]},

 'ai-gateway': {
  w:1200,h:520,
  lanes:[[12,230,'调用方与管理适配'],[327,230,'TaskProfile 与熔断'],[642,230,'内网与外部 Provider'],[957,230,'执行账本与脱敏边界']],
  nodes:[
   ['callers','平台 AI 业务方','foundation/ai/gateway','users','access',20,58,214,184,[
    'Agent 诊断、报告分析与摘要请求',
    '知识库与私人助理问答合成',
    '按场景声明标准 TaskProfile 调用']],
   ['kkagent','kkagent 适配层','features/kkagent','terminal','access',20,310,214,184,[
    '提供管理接口与 headless kkagent 适配',
    '通过受控上下文访问网关与工具',
    '不绕过网关直接拼接外部密钥']],
   ['profiles','TaskProfile 策略路由','local_only 强约束','server','control',335,58,214,184,[
    'default_text / structured_json / deep_reasoning',
    'local_rag / private_vision 强制 local_only=True',
    '校验 loopback / RFC1918 且 allow_failover=False']],
   ['breaker','ProviderCircuitBreaker','熔断与主备切换','workflow','control',335,310,214,184,[
    '基于 TTLCache：失败 3 次熔断 30s',
    'primary_provider → fallback_providers',
    'local_only 任务严禁故障转移至外部']],
   ['local_llm','内网本地 LLM','local_only 目标','network','worker',650,58,214,184,[
    '仅限 loopback / RFC1918 内网地址',
    '承载源码、日志与私有知识安全推理',
    '注：Embedding / Rerank 在 foundation/retrieval']],
   ['cloud_llm','外部模型 Provider','非 local_only 备选','branch','channel',650,310,214,184,[
    '仅承接允许外出的非 local_only Profile',
    '凭据经 Fernet 文件或环境变量注入',
    '受熔断器保护，异常快速回退']],
   ['ledger','AI Execution Ledger','调用留痕与终态','chart','resource',965,58,214,184,[
    '记录 TaskProfile、Provider 与执行终态',
    '显式追踪 unknown 等异常中断终态',
    '不含 TPM 配额与 Token 成本中心']],
   ['config_sec','日志与配置快照脱敏','真实安全边界','shield','external',965,310,214,184,[
    '对运行日志与配置快照执行密钥脱敏',
    '凭据来自 configs/secrets/ 与环境变量',
    '无出站 Prompt 脱敏与提示注入拦截器']]],
  edges:[
   ['M234 150 H335','command','Profile 请求',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','command','headless 适配',285,276,{segment:1,side:'left'}],
   ['M549 150 H650','data','local_only',600,132,{segment:0,side:'above'}],
   ['M442 242 V310','command','非 local_only 路由',442,276,{segment:0,side:'left'}],
   ['M549 360 H600 V196 H650','data','primary / 回退',600,276,{segment:1,side:'right'}],
   ['M549 432 H650','data','fallback',600,414,{segment:0,side:'above'}],
   ['M864 150 H965','report','记录执行终态',915,132,{segment:0,side:'above'}],
   ['M864 360 H915 V196 H965','report','熔断 / 耗时记录',915,276,{segment:1,side:'right'}],
   ['M1072 242 V310','report','日志快照脱敏',1072,276,{segment:0,side:'right'}]],
  legend:[['access','业务与 kkagent'],['control','TaskProfile / 熔断'],['worker','内网本地 LLM'],['channel','外部 Provider'],['resource','Execution Ledger'],['external','快照脱敏边界']],
  boundary:[
   'foundation/ai/gateway.py 以 TaskProfile 为路由核心：local_rag / private_vision 强制 local_only=True（校验 loopback/RFC1918 且 allow_failover=False）。',
   '容错依赖 ProviderCircuitBreaker（TTLCache，失败 3 次熔断 30s）与 primary_provider → fallback_providers。',
   '本地 Embedding / Rerank 属于 foundation/retrieval/semantic.py（不在 AI 网关）；网关无 TPM 配额、无出站 Prompt 脱敏、无提示注入拦截、无 Token 成本中心。'],
  cards:[
   ['TaskProfile 与熔断机制','access',[
    ['5 类 Profile','default_text / local_rag / private_vision / structured_json / deep_reasoning'],
    ['local_only 锁定','校验 loopback / RFC1918 地址，强制 allow_failover=False'],
    ['熔断器','ProviderCircuitBreaker（TTLCache）失败 3 次熔断 30s'],
    ['主备切换','仅非 local_only 任务按 primary → fallback_providers 切换']]],
   ['模块归属与真实边界','worker',[
    ['AI 网关','foundation/ai/ 负责文本/结构化/视觉推理路由与熔断'],
    ['Retrieval 独立','本地 Embedding / Rerank 位于 foundation/retrieval/semantic.py'],
    ['kkagent 适配','features/kkagent/ 承载管理接口与 headless 适配层'],
    ['脱敏范围','仅对运行日志与配置快照脱敏，无出站 Prompt 改写']]],
   ['未实现能力明确划界','risk',[
    ['无 TPM 配额','当前未实现按用户/场景的 TPM 与并发配额限流'],
    ['无注入拦截','未内置通用 Prompt 注入拦截防火墙'],
    ['无成本中心','未提供按模型单价计费的 Token 成本核算中心'],
    ['内网兜底','敏感数据安全依靠 local_only 强校验而非出站脱敏']]]]},

 'radar-apk': {
  w:1200,h:520,
  lanes:[[12,230,'监测源 / 上传入口'],[327,230,'变更归集 / JADX 解析'],[642,230,'摘要生成 / 源码检索'],[957,230,'邮件触达 / 单机审批']],
  nodes:[
   ['radar_src','GMS 更新雷达','上轨：独立监测','search','access',20,58,214,184,[
    'features/gms/radar/ 独立运行',
    '周期监测 7 类 GMS / Mainline 更新',
    '与 APK 分析模块零代码耦合']],
   ['radar_diff','变更事件归集','更新识别','chart','control',335,58,214,184,[
    '识别 7 类监测源的版本与公告变更',
    '沉淀更新事件记录与影响说明',
    '不自动触发 APK 解析或设备操作']],
   ['radar_digest','邮件摘要生成','定期汇总','workflow','channel',650,58,214,184,[
    '按订阅范围聚合近期 GMS 更新事件',
    '生成可读邮件摘要与变更链接',
    '仅作信息预警与人工评估依据']],
   ['radar_mail','邮件通知触达','人工评估','users','external',965,58,214,184,[
    '投递邮件摘要至目标收件人',
    '由工程师决定是否调整测试计划',
    '不自动下载包、不自动部署设备']],
   ['apk_upload','APK 上传入口','下轨：/api/transfers','package','access',20,310,214,184,[
    '经 /api/transfers 分片上传待分析 APK',
    '记录上传者归属与基础文件信息',
    '不与更新雷达自动串联']],
   ['jadx','JADX 反编译与解析','Manifest / 权限','settings','control',335,310,214,184,[
    '调用 JADX 反编译 APK 源码目录',
    '解析 AndroidManifest 与权限 / 组件',
    '不含 v1/v2/v3 验签、16KB 对齐或 Diff']],
   ['apk_search','源码与权限检索','只读静态分析','search','worker',650,310,214,184,[
    '检索反编译后的 Java / Kotlin / XML',
    '浏览 Manifest 权限与导出组件',
    '纯静态只读视图，不直接下发安装']],
   ['apk_deploy','单设备人工审批安装','独立部署服务','device','resource',965,310,214,184,[
    'features/devices/deployment 独立入口',
    '需经人工审批后对单台设备受控安装',
    '不支持批量设备组部署与首台熔断']]],
  edges:[
   ['M234 150 H335','data','7 类源巡检',285,132,{segment:0,side:'above'}],
   ['M549 150 H650','data','变更事件',600,132,{segment:0,side:'above'}],
   ['M864 150 H965','report','邮件摘要',915,132,{segment:0,side:'above'}],
   ['M234 402 H335','data','分片上传',285,384,{segment:0,side:'above'}],
   ['M549 402 H650','data','JADX 解析',600,384,{segment:0,side:'above'}],
   ['M864 402 H965','command','独立审批安装',915,384,{segment:0,side:'above'}]],
  legend:[['access','上轨雷达 / 下轨上传'],['control','归集 / JADX 解析'],['channel','邮件摘要'],['worker','源码检索'],['resource','单机审批安装'],['external','邮件触达']],
  boundary:[
   'GMS 更新雷达（features/gms/radar）与 APK 分析（features/apk）为两条并行独立链路，彼此零代码耦合。',
   'APK 模块聚焦 /api/transfers 上传 + JADX 反编译 + Manifest / 权限解析 + 源码检索，不含签名校验、16KB 页对齐检测或版本 Diff。',
   '设备侧安装位于独立部署服务（features/devices/deployment/service.py），仅支持单设备人工审批安装，无批量部署与首台熔断。'],
  cards:[
   ['上轨：GMS 更新雷达','access',[
    ['7 类监测源','独立监控 7 类 GMS / Mainline 更新与公告'],
    ['事件归集','识别新增版本与关键变更并留存记录'],
    ['邮件摘要','定时生成结构化邮件摘要推送给订阅成员'],
    ['零自动写机','仅提示人工评估，不串联 APK 解析或安装']]],
   ['下轨：APK 分析与独立安装','worker',[
    ['文件上传','统一经 /api/transfers 上传待分析 APK'],
    ['JADX 反编译','提取反编译源码树、Manifest 与权限清单'],
    ['源码检索','支持只读全文检索源码与 XML 资源'],
    ['单机审批安装','独立 deployment 服务经人工审批后单台安装']]],
   ['能力边界明确划界','risk',[
    ['无验签/16KB','APK 模块未实现签名校验与 16KB 页对齐检测'],
    ['无版本 Diff','未实现新旧 APK 权限/组件自动差异比对'],
    ['无批量部署','不支持按设备组批量下发与冷启动崩溃验收'],
    ['无首台熔断','单机人工审批安装，不存在批量扩散熔断']]]]},

 'report-defect': {
  w:1200,h:520,
  lanes:[[12,230,'报告与基线输入'],[327,230,'前端报告 Diff 引擎'],[642,230,'独立协同与分析入口'],[957,230,'人工闭环与边界']],
  nodes:[
   ['sessions','已登记报告索引','多轮 Session 源','chart','access',20,58,214,184,[
    '按套件、机型、Build ID 检索报告',
    '展示每轮 Pass / Fail 统计指标',
    '来源于 Controller 报告登记索引']],
   ['baseline','基准与目标选择','双版本对照','package','access',20,310,214,184,[
    '选定左基准 Session 与右目标 Session',
    '支持一键互换基准与目标方向',
    '按 ${abi}|${module}|${testName} 精确对齐']],
   ['diff_engine','失败报告 Diff 引擎','三类差异计算','server','control',335,58,214,184,[
    '精确分类：fixed / added / persisted',
    '按模块折叠并支持关键字过滤',
    '支持一键复制结构化差异摘要']],
   ['copy_ctx','摘要复制与诊断查阅','只读协同衔接','search','control',335,310,214,184,[
    '复制差异摘要供人工排查与贴单',
    '只读查看关联 Agent 诊断结果',
    '报告对比页本身不含堆栈聚类与提单']],
   ['conv_cluster','收敛分析堆栈聚类','独立收敛模块','workflow','worker',650,58,214,184,[
    '位于 convergence_analysis.py（非报告页）',
    '按失败堆栈特征归并收敛轮次问题',
    '服务于自动工坊独立收敛流程']],
   ['redmine_case','内部工单创建入口','Redmine 案例模块','branch','channel',650,310,214,184,[
    '位于 features/redmine/cases/internal_issue_creator',
    '由工程师在 Redmine 案例工作台手动发起',
    '报告对比页无一键创建/关联 Redmine 按钮']],
   ['manual_retest','人工定向复测','手动验证闭环','test','resource',965,58,214,184,[
    '修复合入后由工程师发起定向测试',
    '再次对比新旧报告确认 added / persisted 清零',
    '无自动触发复测与自动结单流水线']],
   ['closure','人工确认与留痕','明确边界','check','external',965,310,214,184,[
    '工程师结合新报告结果人工更新缺陷状态',
    '无 Gerrit ↔ Redmine 双向状态自动绑定',
    '所有外部写操作均需用户显式确认']]],
  edges:[
   ['M234 150 H335','data','加载失败明细',285,132,{segment:0,side:'above'}],
   ['M234 402 H285 V196 H335','data','ABI/模块/用例对齐',285,276,{segment:1,side:'left'}],
   ['M442 242 V310','data','生成差异摘要',442,276,{segment:0,side:'left'}],
   ['M549 150 H650','report','收敛场景聚类',600,132,{segment:0,side:'above'}],
   ['M549 402 H650','command','人工建单',600,384,{segment:0,side:'above'}],
   ['M864 150 H965','command','人工发起复测',915,132,{segment:0,side:'above'}],
   ['M864 402 H965','report','工单人工跟进',915,384,{segment:0,side:'above'}],
   ['M1072 242 V310','report','实测验证后人工结单',1072,276,{segment:0,side:'right'}]],
  legend:[['access','报告与基线'],['control','前端 Diff 引擎'],['worker','独立收敛聚类'],['channel','Redmine 案例模块'],['resource','人工复测'],['external','人工结单边界']],
  boundary:[
   '报告对比页聚焦前端 Diff（${abi}|${module}|${testName} 对齐、fixed/added/persisted、互换基线与复制摘要）。',
   '堆栈聚类位于独立 convergence_analysis.py；内部建单（create_issue）位于 features/redmine/cases/internal_issue_creator.py，报告页不提供一键提单。',
   '当前未实现 Gerrit ↔ Redmine 双向状态绑定与复测自动结单，工单更新与复测均由工程师人工闭环。'],
  cards:[
   ['报告对比页真实能力','access',[
    ['01 精确对齐','按 ${abi}|${module}|${testName} 逐项对齐双报告'],
    ['02 三类差异','准确分类 fixed（已解决）/ added（新增）/ persisted（仍失败）'],
    ['03 互换基线','支持一键互换左右基准与目标 Session'],
    ['04 复制摘要','一键复制结构化差异摘要供排查与人工贴单']]],
   ['跨模块真实归属','worker',[
    ['堆栈聚类','位于 convergence_analysis.py，服务独立收敛流程'],
    ['内部建单','create_issue 位于 features/redmine/cases 独立入口'],
    ['诊断查阅','按需只读查看 DiagnosisReadModel 结论与建议'],
    ['复测闭环','工程师手动发起定向复测并再次比对新旧报告']]],
   ['未实现能力明确划界','risk',[
    ['无一键提单','报告对比页不直接调用 Redmine 创建/关联工单'],
    ['无双向绑定','未实现 Gerrit Change 与 Redmine 状态自动双向同步'],
    ['无自动结单','复测通过后不自动关闭 Redmine 缺陷单'],
    ['凭据隔离','外部系统写操作使用个人加密凭据并须显式确认']]]]}
});
