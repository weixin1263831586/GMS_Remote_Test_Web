# vpn-proxy 管理弹框（GMS 常用工具）

入口：**常用工具 → vpn-proxy**。这是对现有 [vpn-proxy](https://github.com/weixin1263831586/vpn-proxy) 的管理接入，不是跳转链接。

## 架构与数据来源

- `GET /api/tools/vpn-proxy/status`：本机 systemd 的 `is-active` 检查 + 已部署 `/etc/rk-vpn-proxy/config.json` + **仅回环** `127.0.0.1:<stats_port>/api/stats` 客户端统计。统计接口来自上游 `client-stats.sh web` 对应的 `scripts/client_stats.py --serve`，安装服务通常为 `rk-vpn-proxy-stats.service`。
- 客户端的“当前接入”来自代理端口 TCP ESTABLISHED 连接；“最近活跃”来自 Squid 日志最近 300 秒请求。两者不同；如果 `ss` 或日志不可读，UI 显示数据源不可用，**不能把失败当成无客户端**。
- `POST /api/tools/vpn-proxy/control`：需要管理员二次验证，只能 `start` / `stop`。不接受任意命令、服务名、Host/URL。启动先运行防火墙服务再运行代理；停止仅停止代理，**不停止 kill-switch**。
- 安装命令从已部署配置的 `advertise_host`、`installer_port`、`installer_enabled` 生成。前端只复制命令，不会直接在其他客户端执行。执行前必须把目标客户端 IP 纳入 `allowed_clients` 并重部署；内网 HTTP 脚本执行仅适用于可信网络。

## 主机部署前提

Controller 必须与 VPN 代理运行在**同一主机网络命名空间**，使 `127.0.0.1:17898` 指向 vpn-proxy 的统计服务；若 GMS Controller 在容器/另一台服务器，则状态会正确提示统计不可用，不会从浏览器直连统计端口。

Controller 安装器在检测到同机已部署的代理和防火墙时，自动启用仅运行账号可访问的 systemd 本地控制套接字。先安装 Controller 的主机可在部署代理后补装套接字。参见[代理启停授权与重启行为](../deployment/vpn-proxy-management.md#2-授权受限的服务启停)。

系统服务必须已由上游 `sudo bash install.sh` 完整部署。本适配器不会安装 Squid、修改 VPN 路由、开放端口或更改白名单。

客户端统计使用项目已有的 `client-stats.sh json` / Web `/api/stats` 设计；本版优先复用只读 Web API，避免在 GMS HTTP 请求内执行 root Python 脚本。若需远程主机管理，后续应通过 Worker 安全能力或专门认证桥接服务，不能让 GMS 后端直连未经认证的任意 URL。

统一客户端列表以 IP 聚合 TCP 与最近访问记录，并保留离线授权、共享 CIDR 与禁用记录。新增/移除授权通过已部署新版固定 helper 的 allow-add / allow-remove 动作执行；具体权限和重启影响见 [部署说明](../deployment/vpn-proxy-management.md)。

## 带宽保护与监控

GMS 复用上游统计快照、5 秒公共轮询和 v2 控制套接字。`/bandwidth-control` 是管理员二次验证的内部 POST 接口，沿用公共请求安全审计；只传递固定策略动作，不运行 tc/nft/Squid 命令。配置窗口内可设置实测上下行容量、保留百分比、每 IP 默认上限及并发限制；客户端限速编辑区可覆盖单 IP 上限，两个 0 恢复默认。未配置容量不宣称已限流。VPN 总带宽包含非代理流量，客户端速率为存活 TCP 连接估计下限，趋势采样缺失不显示为零。保存会短暂重启运行中的代理。先升级 vpn-proxy，再升级 GMS；旧协议缺少新动作时自动禁用策略按钮。限速执行、回滚及防泄漏由 vpn-proxy 负责。


## Mihomo 客户端分流

GMS 不实现分流规则解析，不运行 Mihomo，不直接编辑 Squid 或 nftables。已部署的
vpn-proxy config.json 是配置源；通过已有控制套接字 routing-set 发布模式。
发布需管理员提权，复用公共审计与错误契约，不重启代理。面板提供配置下载地址及模式，
显示客户端实际生效未知；旧版服务不暴露可写操作。客户端需通过可信渠道取得 Mihomo，
下载配置、校验后使用本地 HTTP 代理 127.0.0.1:17890。DIRECT 流量不经过 Controller，
监控数据仅代表服务端可见流量。HTTP 配置下载不具备完整性保护，应限制在可信链路；
不可信链路使用 SSH。当前不包含自动安装内核、在线热更新确认、客户端遥测或全量实机验收。

新版面板通过 routing-get 读取 vpn-proxy 实际生成的配置 SHA-256；从可信 HTTPS 管理界面复制该摘要给 client/mihomo-client.py。不要使用同一明文 HTTP 响应中的摘要作为信任源。摘要缺失或模式不一致时显示未知。

带宽保护状态复用上游 watchdog 的策略摘要及时间戳证明；GMS 仅判断快照、新旧配置一致性和服务状态，不读取 nftables，也不独立生成生效证明。缺少证明、策略变动或统计过期时显示“内核策略未确认”，不把 systemd active 当成保护生效。

面板仅在特权发布者返回有效配置摘要时显示“服务端配置摘要已确认”，并使用同一响应中的策略；摘要不可用时明确显示未确认。该证据不等同于客户端已下载、验证或加载配置。

签名策略可用时，GMS 从已有 routing-get 特权控制响应读取字符串形式的单调版本与同一响应中的配置摘要，展示只读 /policy.json 下载地址。旧服务不返回版本时保持兼容；GMS 不生成签名、不托管私钥、不验证客户端已应用。公钥须通过独立可信渠道分发。

已接入签名策略的新版 vpn-proxy 公共客户端运行时支持本地周期同步、目录互斥、离线恢复和版本快照启动。GMS 仅展示发布版本，不推断每台客户端已自动同步；客户端本地 last_start_observation 是历史启动监听观测，不是远端可信生效证据。现有 Ubuntu/Windows 安装命令仍是传统远程代理兼容入口，面板明确标识，不将其误称为智能分流安装。

域名后缀增删通过原有 routing-control 提权 API 及 Controller 固定域名操作完成，每次只变更一条规则；旧控制器未宣告能力时禁用编辑。发布历史展示 Controller 返回的最近版本元数据，不替代签名归档或客户端生效证明。

GMS 在已配置分流且签名发布版本确认时默认提供本地可信运行时安装命令（从已验证 checkout 根目录执行，需独立取得 trusted-public.pem）。配置分流但未确认签名版本时拒绝生成安装命令；未配置分流的旧部署保留历史兼容。GMS 只从 routing-get 读取已批准身份及当前版本签名监听观测数量，不能将客户端自报等同于实际规则验证。
