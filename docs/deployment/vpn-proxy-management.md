# vpn-proxy 管理卡片部署与验证

> 适用范围：GMS Controller 运行的本机 Linux 上已安装的
> [weixin1263831586/vpn-proxy](https://github.com/weixin1263831586/vpn-proxy)。
> 这不是对任意 Worker 或远端 IP 的通用管理接口。

## 现有能力与数据边界

“常用工具 → vpn-proxy”打开 GMS 的管理弹框，而不是 GitHub 外链。
服务状态通过固定的 `systemctl is-active` 查询；当前 TCP 接入、
最近活跃客户端、请求数、流量与错误等数据直接读取 vpn-proxy 原有
`client-stats.sh` / `scripts/client_stats.py` 提供的
`http://127.0.0.1:<stats_port>/api/stats`。
GMS 不再另写 `ss` 或 Squid `access.log` 解析器。

客户端数据为快照，不等于持续在线列表：`connected` 表示采集时刻的已建立 TCP
连接；`recent` 表示最近一个窗口内有过请求的客户端。
`sources.connections` 与 `sources.access_log` 分别表示两个采集来源是否可用；
任一来源不可用时，该板块必须显示“数据不可用”，不能当作“0 个客户端”。
快照缺少来源状态、采集失败或时间过期时，GMS 拒绝显示为实时统计。

Linux 和 Windows 一键命令依据**已部署**的
`/etc/rk-vpn-proxy/config.json` 与已安装的客户端安装脚本生成，不从 GitHub 示例配置猜测
实际运行地址；必须先确认 `allowed_clients` 白名单、签名策略服务状态以及控制单元可写
签名状态目录。命令从授权安装服务下载 `/install.sh` 或 `/install.ps1`，先校验
Controller 侧计算并固定在命令中的 SHA-256，再执行；安装脚本内置已审核的根公钥与
客户端运行时包（`/client-bundle.zip`），并再次校验该包的固定 SHA-256。
未准备签名材料的主机对 `/install.sh`、`/install.ps1`、`/client-bundle.zip` 返回 410，
GMS 因缺少脚本摘要而不生成命令。安装脚本调用 `service-install` 时以已部署的代理地址作为
`--bootstrap-proxy`，仅用于下载固定摘要的 Mihomo 内核与 Geo 数据；策略与客户端包仍走
授权安装服务。弹框只复制命令，不在服务器或客户端自动运行。

## 1. 准备服务器

确认 GMS Controller 与已部署的 vpn-proxy 在**同一台 Linux 主机**。
若实际 vpn-proxy 部署在其他 Worker 上，当前适配器不可跨机操作，不应将远端
`stats_port` 直接对公网开放或改为任意用户输入 URL。

```bash
# 在运行 GMS Controller 的 Linux 主机上执行
sudo test -r /etc/rk-vpn-proxy/config.json
systemctl is-active rk-vpn-proxy.service
systemctl is-active rk-vpn-proxy-firewall.service
systemctl is-active rk-vpn-proxy-stats.service
systemctl is-active rk-vpn-proxy-installer.service

# 通过现有统计服务验证采集接口，不需要对外开放 stats_port
curl --noproxy '*' --fail --max-time 5 http://127.0.0.1:17898/api/stats
```

其中端口 `17898` 为默认 `stats_port`。若部署配置修改了端口，需同步替换。
代理本身还需要 VPN 接口与路由、nftables 保护策略满足 vpn-proxy 项目的要求。
不要因为代理服务处于 `active` 就直接判断出口已连通。

## 2. 授权受限的服务启停

GET 状态遵循 GMS 已有登录权限。POST 启停要求**管理员二次验证**。
本机控制服务只运行以下三个固定命令：

```text
systemctl start rk-vpn-proxy-firewall.service
systemctl start rk-vpn-proxy.service
systemctl stop rk-vpn-proxy.service
```

源码和编译包的 Controller 安装器检测到同机已安装的代理和防火墙时，
会自动安装并启用 `<服务名>-vpn-proxy-control.socket`。systemd 将本地套接字
的访问权限授予 Controller 运行账号。Web 操作无需输入主机 sudo 密码，
Controller 仍在 `NoNewPrivileges` 限制下运行。

控制套接字是**唯一**启停路径：套接字不存在时接口直接返回 `DEPENDENCY_UNAVAILABLE`
并提示重新安装，不会退回 `sudo systemctl`。不要为启停代理下发 `systemctl` 的免密
sudo 规则——那会让 Controller 账号派生的任何进程都能停掉生产代理及其断网保护。

现有源码部署可由主机管理员运行 `./restart_services.sh` 完成升级。
检测到代理后，脚本在停止 Web 服务之前检查控制套接字的账号、权限和 systemd 启用状态，
并按需安装或恢复控制套接字。

编译包解压后的安装器目录也包含该脚本。自定义部署需传入实际的服务账号与服务名，
后者与 Controller 的 `GMS_SERVICE_NAME` 一致。脚本安装的处理器可以直接复用 vpn-proxy
随包安装的 `/usr/local/libexec/rk-vpn-proxy-control-handler`（`start` 先启防火墙再启代理，
`stop` 只停代理），避免控制顺序在两个仓库各维护一份。

### Ubuntu 主机重启

部署后的 Controller 和控制套接字随 systemd 启动，无需重复授权。
在 Web 点击「停止代理」只停止当前代理进程，防火墙继续运行。
Ubuntu 重启时，systemd 根据代理的开机设置及其他单元的依赖决定是否启动它。
代理设为 `enabled` 时会重新启动。有些部署中的统计服务通过
`Wants=rk-vpn-proxy.service` 拉起代理。若希望开机后保持代理关闭，主机管理员
需同时处理代理及这些开机依赖，并保留防火墙的开机启动。可用
`systemctl list-dependencies --reverse rk-vpn-proxy.service` 查看依赖。

## 3. 真机验收顺序

1. 更新并重启 **GMS Controller**，检查 `GET /api/tools/vpn-proxy/status`
   返回 `success: true`，未登录用户应受 GMS 认证策略约束；无安装时不应伪造运行状态。
2. 使用有权限的账号进入“常用工具 → vpn-proxy”，确认四个 systemd 状态和
   代理地址与实际部署一致，统计端口故障时显示不可用而非零连接。
3. 使用管理员二次验证后手动测试“停止代理 / 启动代理”。
   停止后 `rk-vpn-proxy-firewall.service` 仍必须保持保护状态。
   在有真实设备任务或下载时**不要执行停机验证**。
4. 从获准接入的客户端使用代理发起 HTTPS 请求，再检查当前 TCP 连接或
   最近活跃记录。不要把单次 `curl` 请求结束后的 TCP 连接清零误判为统计失败。
5. 检查新客户端部署命令来自已部署的 `advertise_host` 与
   `installer_port`，安装器未启用或配置不可读时不生成命令；
   拷贝命令前需按实际来源 IP 更新白名单并重新部署 vpn-proxy。

## 安全提醒

- 保持 `stats` HTTP 服务绑定 `127.0.0.1`；GMS 后端负责中转只读数据，
  不增加公网统计端点。
- 主机授权由部署流程配置，Web 只接收平台自身的管理员二次验证。
- 代理服务开关不等于 VPN 连接开关；vpn-proxy 不创建或自动重连 VPN。
- 当前方案只验证本机安装。跨 Controller/Worker 管理需要新增独立的
  Worker 授权命令与服务身份契约，不能直接通过用户输入的 IP 执行 SSH。


## 客户端使能 / 禁用（需要升级 vpn-proxy 服务）

GMS 弹框的“客户端列表”合并当前接入、最近活跃、已授权网段及禁用记录，现显示**源 IP、连接数、访问状态、操作按钮**。
单个 IP 的禁用记录会持久化，断开连接后仍在表格中显示，便于重新启用。
GMS 后端统一按 IPv4、IPv6 地址数值及网段前缀排序，并排除回环和未指定地址的本机检测记录；
接入、活跃及禁用数量与客户端列表使用同一聚合结果，原始统计快照和本机健康检测不受影响。
禁用后阻止新的代理请求，但**不保证立即结束已有 TCP CONNECT 长连接**。

## Windows 客户端开机自启与 Clash Verge 共存

Windows 客户端由计划任务 `RK-VPN-Mihomo-$sid` 在**用户登录时自启**
（失败自动重启 5 次），托管端口固定 `127.0.0.1:17890`，重启电脑后无需
手动操作。两点约定：

- **端口归属**：`17890` 归 rk-vpn-proxy 客户端所有。Clash Verge 的混合
  端口保持默认 `7897`，不要改成 17890；客户端启动时会检测端口占用，
  仅对 Clash Verge 系内核（`mihomo.exe`/`verge-mihomo.exe` 等白名单镜像）
  先停 `clash_verge_service` 再结束内核以接管端口，其他进程占用则拒绝
  启动并保留错误记录，不误杀。
- **系统代理托管**：客户端偏好文件 `%USERPROFILE%\.config\rk-vpn-mihomo\client.json`
  写入 `{"system_proxy": true}` 后，监督进程在核心就绪后自动接管
  WinINet 系统代理，退出时按日志快照还原；与本机手动改代理冲突时跳过
  并保留用户选择。误删/损坏日志可用
  `pythonw mihomo-client.py proxy-reset` 打印后重置，下次接管重新快照。
  Clash Verge 与本客户端二选一持有系统代理：使用 Verge 时退出客户端
  计划任务（`service-stop`），用回客户端时重新 `service-start`。

共享 NAT 地址的多个设备可能被一起限制；本功能按 IP 而不是设备身份授权。

先部署 vpn-proxy v2 控制协议与统计服务，再更新 GMS 并运行 restart_services.sh 更新 socket 单元。六种操作统一使用本地 socket，旧版或不可用时不开放操作。不要配置 Controller sudoers；已存在的专用旧授权由主机管理员通过 visudo 审核删除。

helper 的单 IP 控制严格校验动作 `enable/disable`，客户端必须是授权网段内的准确单个 IP，
且拒绝回环地址、CIDR、命令拼接和多余参数。所有操作需要 GMS 管理员二次验证；
失败不显示为成功。仍需在低风险维护窗口实测禁用、恢复和重启后记录保留。

### 新增和移除授权网段

授权网段增删使用同一控制套接字，不再执行 sudo helper。

授权变更会重启防火墙和代理，包括原先停止的代理；应在维护窗口操作。宽网段单独成行，避免误删共享授权；IP 行仅移除精确主机规则。存在覆盖网段时移除单条规则不等于禁用 IP。至少保留一个授权网段。上游 helper 负责验证、配置更新和回滚，GMS 不直接修改系统配置。

## VPN 带宽监控

复用 vpn-proxy 的 `clients.bandwidth` 快照；网卡首次采样、消失、服务故障、旧版或计数重置均展示未知。上下行速度来自实际网卡计数差分，容量由 vpn-proxy 的 vpn_download_mbps、vpn_upload_mbps 配置提供，不猜测容量。负载阈值 75%/90% 仅提示，不自动限流。客户端近期流量仍为访问日志累计。控制调用等待超时不代表操作失败，禁止自动重放，刷新确认真实状态。

### 资源保护部署

先升级 vpn-proxy（含 `/etc/tmpfiles.d/rk-vpn-proxy.conf`），再更新 GMS 并执行重启脚本；只授予特权 Socket 服务共享部署锁的可写路径，Controller 的 NoNewPrivileges 不变。保留旧部署的现有业务配置，管理员须按实际 VPN 稳定容量配置上下行预算。客户端限速、并发限制和全局带宽策略均通过固定控制动作，沿用二次验证和安全审计。实际代理带宽采用内核 policing，非严格公平调度；策略配置成功后需用隔离环境并发吞吐测试及真实链路延迟验收。

### 控制单元沙箱与签名策略状态目录

`install_vpn_proxy_control.sh` 生成的 `<服务名>-vpn-proxy-control@.service` 保持
`ProtectSystem=strict`，只按 helper 实际写入的位置逐项授权
`ReadWritePaths`：`/etc/rk-vpn-proxy`、`/etc/ufw`、`/var/log/rk-vpn-proxy`、
共享部署锁 `/run/lock/rk-vpn-proxy-deploy.lock`、`ufw`/`iptables` 的原生锁，
以及存在且所有权安全时的签名策略状态目录 `/var/lib/rk-vpn-proxy-deploy`。

vpn-proxy 的 helper 发布签名策略时先在该状态目录内以临时文件加 rename 预留单调版本号
（`policy-version`），并读取同目录 root 私有签名材料，因此
`/var/lib/rk-vpn-proxy-deploy` 必须可写，否则修改分流模式或自定义域名会在真实沙箱下
以 `Read-only file system` 失败，而代理进程仍在运行。GMS 只授权这一个目录，
不开放整个 `/var/lib`，也不关闭 `ProtectSystem`；目录缺失时（尚未准备签名材料）
不生成该授权，目录存在但不是 root 所有或权限不是 `0700` 时安装脚本直接失败退出。
该目录同时保存部署事务与回滚快照，仍是 root 私有。

### 首次签发与后续发布

面板显示「签名策略未确认，请先发布策略」且签名地址为空时，表示 `routing-get`
没有返回有效 `policy_version`。首次使用前由主机管理员一次性准备签名密钥：

```bash
sudo install -d -m 0700 -o root -g root /var/lib/rk-vpn-proxy-deploy
sudo openssl genpkey -algorithm ED25519 \
    -out /var/lib/rk-vpn-proxy-deploy/policy-signing.pem
sudo chown root:root /var/lib/rk-vpn-proxy-deploy/policy-signing.pem
sudo chmod 0600 /var/lib/rk-vpn-proxy-deploy/policy-signing.pem
# 公钥经独立可信渠道分发给客户端，用作 trusted-public.pem
sudo openssl pkey -in /var/lib/rk-vpn-proxy-deploy/policy-signing.pem \
    -pubout -out /root/trusted-public.pem
```

私钥和单调计数器 `policy-version` 必须单独备份，不能提交到仓库或经 HTTP 接口
取得；更换私钥后客户端需要重新通过可信渠道分发公钥并重新注册。

随后让控制单元授权该状态目录（在控制单元安装或升级之后执行）：

```bash
sudo bash scripts/deployment/install_vpn_proxy_control.sh hcq gms-web-app
```

`restart_services.sh` 也会在检测到该目录存在但控制单元缺少授权时重新安装控制
单元。最后在面板中执行一次「发布策略」（需管理员二次验证），或通过已提权会话
调用 `POST /api/tools/vpn-proxy/routing-control`（`{"mode":"smart"}` 等）。
helper 会写入 `signed_routing_policy` 与 `routing_history`，之后
`routing-get` 返回字符串版本，面板显示只读 `/policy.json` 地址并开放安装命令。
后续发布只需修改分流模式或域名并再次发布，版本号单调递增；无需再次生成密钥。
已授权来源可验证 `curl --noproxy '*' http://<advertise_host>:8089/policy.json`
返回 200 及签名包。

## 双仓库固定 SHA 验收

`.github/workflows/audit-vpn-proxy-host-validation.yml` 与
`tools/scripts/testing/audit_vpn_proxy_host.py` 必须在同一次运行中固定两个提交：

- `--gms-sha`：本轮审核的 Controller 提交，默认取本次工作流运行的 `github.sha`；
- `--vpn-sha`：本轮审核的 vpn-proxy 提交，默认取仓库变量 `VPN_PROXY_AUDITED_SHA`，
  也可在手动触发时显式传入。

两个值都必须是 40 位十六进制提交号，且必须等于主机 checkout 的实际 `HEAD`，
否则本次审计直接判失败；本地分支名不再作为验收条件。报告（`schema: 2`）同时记录：

- 每个已安装 helper 与 vpn-proxy 源码的 SHA-256 对照，以及是否 root 所有、无组/其他写权限；
- 已部署 `/etc/rk-vpn-proxy/config.json` 的 SHA-256；
- `/policy.json` 实际提供内容的 SHA-256 与部署配置中签名包的规范化摘要是否一致，
  未签发时必须明确返回 404；
- `/install.sh`、`/install.ps1`、`/client-bundle.zip` 必须一致：均已提供时两个安装
  脚本固定同一个客户端包 SHA-256 且与实际下载内容一致；未准备签名材料时必须全部
  返回 410；
- GMS 状态接口报告的控制协议能力、`allowed_clients` 与签名版本/摘要。

全部检查只读：不重启服务、不改客户端 ACL、不写部署状态、不读取私钥。
helper 摘要一致只能证明部署文件与源码相同，不能代替防火墙、策略路由和限速运行态验收。
