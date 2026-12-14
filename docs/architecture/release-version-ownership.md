# 全系统版本所有权与可信发布规范

本规范管理第一方发布身份，不要求不同产品、协议、数据库迁移或外部依赖共享同一数字。

| 发布或版本域 | 唯一所有者 | 派生及验证 |
| --- | --- | --- |
| GMS Agent | agent/gms-remote-test/package.yaml | release.py、sync_package.py；客户端清单、CLI VERSION、MCP/SDK 与归档从声明派生；持久发布账本绑定 SHA-256 |
| CodeSearch | plugins/codesearch/kk.plugin.json | MCP serverInfo 读取清单，拒绝缺失或非法版本 |
| Native Worker Rust 包 | tools/gms-worker-native/Cargo.toml | 编译期 CARGO_PKG_VERSION，两个 native helper 的 --version；Cargo.lock 为生成锁 |
| Web/Controller 编译发行 | 构建时唯一 --version，签名 manifest.json 固化版本、源码提交及构建来源 | 归档名、Git Tag、发布目标、安装目录从签名身份读取或校验；发布拒绝预编译输入及已存在 Tag |
| Web 静态资源 | 文件内容及已识别依赖闭包 | foundation/browser_assets.py 生成摘要；禁止手工缓存标签 |
| Wire/API/MCP、SQLite schema、诊断算法等 | 各协议或迁移契约 | 按各自兼容规则演进，不使用发布号替代 |
| 第三方 JDK、Python、Rust、Android 测试套件 | 依赖锁或可信外部元数据 | 不跟随产品发布版本变化 |

## 发布与回归门禁

- Agent 只通过 make agent-release V=X.Y.Z 修改唯一版本并同步派生树。
- CodeSearch 的 kk.plugin.json 是已安装插件的根清单，不依赖 Controller 或 GMS Agent。
- Native Worker 包版本与 wire schema 分离。Python Worker/Controller 心跳展示不是 Rust helper 的包版本。
- Web 构建前后必须保持干净 checkout 和同一 HEAD。签名清单记录 source_commit 与 build_origin；预编译输入只能本地验证，不能冒充可信源码构建发布。
- 发布器先验证归档签名，再读取清单，按签名提交创建唯一 Tag；可选期望 ref 仅用于断言，不得覆盖。历史无 source_commit 的归档仍可由旧安装兼容逻辑读取，但不允许作为新可信发布上传。
- `make version-check` 运行所有权登记、Agent 派生检查、手工缓存标签门禁。新增包声明必须在所有权门禁中分类。
- CI 必须继续覆盖 CodeSearch 独立测试、Rust 实际 helper 版本输出、编译发布身份拒绝路径、静态资源缓存失效以及完整真实发布/安装验证。不能用源码检查代替签名发布或 Runner 真实验收。

## 仍需真实环境证据的边界

动态 JS/ES Module 资源依赖与独立路由是否完全纳入版本闭包、非 Rust Worker 的 Controller 展示与运行身份、真实可信签名发布、升级中断和回滚，需要同一最终提交的运行证据。不得把组件版本号、Git SHA 或 wire schema 相互替代。干净源码检查并不证明未追踪的外部工具链或忽略目录完全可复现，生产构建仍须使用可信隔离环境。
