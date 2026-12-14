# 独立 GMS 平台：编译发布与首次部署

适用发布主线：main。
首版目标：Ubuntu 22.04 x86_64。此文档描述编译版独立部署链路，
不是已经完成全功能实机验证的生产发布证明。

## 一、保护边界

- 发布包不能含有项目后端 Python .py、.pyc、测试数据、源码映射、Git 历史、
  开发主机的账号和证书；构建脚本会执行 fail-closed 扫描。
- Nuitka Standalone 编译提高后端逆向成本，但无法保证绝对不可逆向。
  Web HTML/CSS/JS 必须下发到浏览器，无法隐藏。核心逻辑绝对不交付时，
  必须改为调用开发方持有的服务，与完全独立部署目标存在冲突。
- 动态 Python 插件、CLI/MCP 和外部工具尚需逐个通过运行测试，不能只验证
  native Controller 启动就认定 CTS/GTS、AI、Agent 分发等全部可用。

## 二、可信构建机编译

要求：Ubuntu 22.04 x86_64、Python 3.10、编译工具链（gcc）、
Nuitka、patchelf、与仓库匹配的 requirements.txt、受控的 GPG 发布签名私钥。
patchelf 必须在构建时可执行；自托管 Runner 可安装到临时 venv，
不必修改宿主系统的包管理状态。

~~~bash
python3 -m pip install -r requirements.txt
python3 -m pip install 'nuitka>=2.7,<3' ordered-set zstandard patchelf
GMS_RELEASE_SIGNING_KEY='<签名密钥ID>' \
    ./install.sh package --version 1.0.0 --dist-dir dist
~~~

版本号必须以 ASCII 字母或数字开头，最多 63 个字符，后续仅允许 ASCII 字母、数字、点、连字符和下划线。GitHub Release 标签固定为 `gms-v<版本号>`，标签、压缩包文件名与签名包内 manifest 版本必须一致。

目前 install.sh package 默认构建 compiled-v1：
Nuitka 编译 -> 静态资源白名单 -> 源码/私钥/内层档案检查 ->
native doctor -> 临时隔离环境 init 和 production smoke ->
生成清单 -> tar.gz、SHA256 和 GPG detached signature。

内部开发如需旧源码发布包，只允许显式 GMS_ALLOW_SOURCE_PACKAGE=true。
这种源码包不能交付给不可信主机。

## 二-A、将编译安装包发布到 GitHub Releases

`./install.sh package` 完成 Nuitka 原生构建、隔离初始化/生产 Smoke、
无源码及敏感文件检查并生成 GPG 签名后，在**可信构建主机**执行：

```bash
GMS_RELEASE_SIGNING_KEY="<实际长期发布密钥ID>" \
  ./scripts/release/publish_github_release.sh dist/gms-web-app-1.0.0-ubuntu22.04-x86_64.tar.gz
```

发布脚本要求安装并登录 `gh`（GitHub CLI），再次验证安装包 SHA-256
与签名是否属于指定发布者，才创建 GitHub Release。
它会上传 4 个文件：编译包 `.tar.gz`、`.sha256`、`.sig` 以及发布者
**公钥** `publisher.asc`，并在 Release 说明中生成一条可复制的部署命令。
不会上传 GPG 私钥、源码或 CI 测试密钥。

测试版发布可以加 `--prerelease`，安装脚本须加 `--tag gms-v1.0.0`；
GitHub `/releases/latest` 仅返回最新正式发布（不含预发布）。
发布目标来自签名归档内的 `source_commit`；构建要求干净的 Git 工作区。
可选 `GMS_RELEASE_TARGET_REF` 仅作为期望提交的断言，不能覆盖签名清单。
预编译输入（`--compiled-dist`）可用于本地验证，但没有源码构建证明，不允许直接发布。
发布器原子创建指向签名提交的 Git Tag，拒绝重用已有 Tag；上传失败留下 Tag 时必须人工核查后处理。
**发布脚本不会自动创建一个签名可信的构建包；必须先完成构建及验证。**

## 二-B、在目标主机复制一行命令安装

GitHub 仓库 [README](../../README.md) 的 Bash 代码块自带复制按钮。
复制以下整行到**另一台 Ubuntu 22.04 x86_64 服务器**执行：

```bash
curl -fsSLo gms-install.sh https://raw.githubusercontent.com/weixin1263831586/GMS_Remote_Test_Web/main/scripts/release/install_from_github.sh && bash gms-install.sh
```

- 自动从 GitHub 最新正式 Release 获取四个文件，不运行 `git clone`。
- 必须录入可信渠道获得的完整 **40 位 GPG 发布者指纹**（或
  `--fingerprint FINGERPRINT`）。仅信任同一个 Release 附带的公钥不构成
  独立的发布者身份认证；引导脚本会在校验失败时拒绝继续。
- 验证顺序：Release tag、资产 URL 和文件名 → 单一安装包 SHA-256 校验记录 → GPG 签名及签署者 →
  tar 成员路径与类型 → 内层 manifest → 执行 `sudo ./install.sh`。
- 安装程序继续交互输入服务账号、IP/域名、端口、管理员密码和 Redmine。
  如需从 GitHub 引导脚本延后管理员设置，使用 `bash gms-install.sh -- --no-admin-prompt`；
  分隔符 `--` 后的参数转交编译包内的安装器。
- 只验证、不安装可用 `bash gms-install.sh --download-only`；
  指定测试版本可用 `bash gms-install.sh --tag gms-v1.0.0`。
- 此命令依赖公开的 GitHub Release 和互联网下载能力。**仓库目前尚未发布
  Release 安装包，第一次实际安装前必须先执行发布步骤。**
  如果未来转为私有仓库，需要另行通过 GitHub 身份验证才能下载私有资产。

命令中的引导脚本是可审核的公开 Shell，不是后端 Python 源码；
对已认证发布包的下载和签名验证在本地完成，不建议无校验地
`curl | bash` 执行不受信任来源的安装包。

## 三、目标主机签名验证与安装

先通过可信渠道获取发布者 GPG 公钥并核对指纹。三件套：

~~~text
gms-web-app-1.0.0-ubuntu22.04-x86_64.tar.gz
gms-web-app-1.0.0-ubuntu22.04-x86_64.tar.gz.sha256
gms-web-app-1.0.0-ubuntu22.04-x86_64.tar.gz.sig
~~~

~~~bash
PKG=gms-web-app-1.0.0-ubuntu22.04-x86_64.tar.gz
sha256sum -c "$PKG.sha256"
gpg --verify "$PKG.sig" "$PKG"
tar -xzf "$PKG"
cd gms-web-app
sudo ./install.sh
~~~

安装脚本要求 root/sudo，会确认服务用户、IP/域名和 HTTPS 端口，
校验内层 manifest 并安装系统依赖。离线且预装完整依赖时：

~~~bash
sudo ./install.sh --host 192.0.2.40 --port 5001 --offline
~~~

默认独立服务账号 gms-web，端口 5001。
安装程序会调用编译运行时的 init 功能：

1. 自动创建 HTTPS 自签证书、密钥、审计密钥、签名密钥、Worker Token 等；
2. 提示管理员名称、显示名、密码及二次确认，密码经 getpass 安全输入；
3. 可配置 Redmine URL 与 API Key 或用户名/密码，绑定到该管理员的
   按 owner 隔离的加密配置；无须 Redmine 可跳过；
4. 注册 Controller、Local Worker 和加密备份 systemd timer。

--yes 只跳过主机参数询问，不会代替管理员密码输入。明确指定
--no-admin-prompt 才可延后到 Web 的已有 Bootstrap Token 保护初始化流程。
Token 只保存在目标主机 root/service-user 可读的私有文件。
不要把密码、Token 写入 shell argv、工单或日志。

## 四、版本与持久化目录

~~~text
/opt/gms-remote-test/
  releases/<version>/runtime/    # 独立的 native 可执行文件与 Web
  current -> releases/<version>/runtime
/etc/gms-remote-test/configs/
  examples/  local/  secrets/     # 每台机器独立生成，密钥 0600
/var/lib/gms-remote-test/
  platform_auth.sqlite3
  local-worker/  reports/  uploads/
/var/backups/gms-web-app/          # 默认加密备份目录，与数据源分离
~~~

新发布复制到新版本目录。config/data 始终引用持久化路径。
同版本文件内容不一致时安装器拒绝静默覆盖；安装后校验
/api/auth/status，失败则尝试恢复旧版本的 current 链接。
业务数据、身份和备份密钥不在应用程序版本目录中。

定时备份通过 root 编排先停止本地 Worker 和 Controller，调用编译版备份
命令，再恢复原先运行的服务；备份失败也会执行恢复。任务显式指定持久化
data/configs 根目录，保留版本目录内的软链接，并拒绝数据目录内部的任意
软链接。备份目录可由 `--backup-dir` 指定，必须位于数据和配置目录之外。
离线恢复时，`gms-runtime backup restore` 使用 `GMS_DATA_ROOT` 和当前版本
的 configs 链接定位持久化目录；服务必须预先停止。

公共 Agent 分发包由规范打包器生成并嵌入 native 程序，提供现有 manifest、
下载和 bootstrap 接口。初始化后的生产 Smoke 同时校验 Worker 配置、
备份密钥和 Agent 分发接口；编译安装包仍不包含 Controller Python 源文件。

## 五、必需配置和功能启用

**核心必需：** HTTPS、服务器地址/端口、服务账号、管理员、
系统安全密钥、本地 Worker Token。密钥尽量自动生成。

**Redmine 启用时必需：** URL、API Key 或账号密码，随后在系统设置
检查网络、TLS 与账号权限。安装时保存配置不表示真实连通已成功。
按用户隔离凭据，不把管理员个人凭据自动共享给其他用户。

**其他功能按需配置：** Gerrit REST/SSH、SMTP、AI 模型/API Key、
JDK/SDK/ADB/Fastboot、GTS 凭据、CTS/GTS/VTS/STS 套件、
USB/IP 设备、固件编译服务器和 Code Search。
配置缺失应使对应模块显示未就绪，不应绕过认证或生产密钥门禁。

## 六、运维和交付验收

~~~bash
sudo systemctl status gms-web-app.service
sudo systemctl status gms-web-app-local-worker.service
sudo systemctl status gms-web-app-backup.timer
sudo journalctl -u gms-web-app -n 100 --no-pager
curl -kfsS https://127.0.0.1:5001/api/auth/status
~~~

升级时使用新版本签名包重新安装；版本切换前备份数据。
只有数据库 schema 和密钥兼容时才能单纯回退旧程序，
否则需要离线恢复经验证的加密备份。
独立托管备份密钥，不能只靠备份文件恢复。

正式交付的独立实例需额外证明：
- 真实 Ubuntu 22.04 / x86_64 编译并通过 native production smoke；
- Controller 登录、权限、静态资源、WebSocket、报告和 APK 分析；
- Redmine/Gerrit/SMTP/AI/Agent 分发、远程工具与 CLI 实际联调；
- Local Worker 注册、设备租约、真实 CTS/GTS 和烧写流程；
- 可重复安装、升级、回退、备份恢复、无源码与无密钥泄漏。

静态契约测试可执行：

~~~bash
python3 -m unittest -v tests.test_compiled_release
bash -n scripts/release/install_compiled.sh
~~~

当前分支是实施和验证阶段；未实际生成经全流程测试的签名
二进制制品之前，不应声明可直接向外部环境生产交付。
