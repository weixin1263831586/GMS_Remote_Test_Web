# AOA 工作台使用

AOA 工作台在所选 Worker 上执行 USB 输入。录制和标定需要 ADB 可用的参考设备；
无 ADB 的目标固件需另有已验证的输入配置及可观察画面。
协议、坐标、预算、接口与清理语义见 [AOA 架构](../aoa-mechanism-and-architecture.md)。
当前支持的类别认证和语义模板要求 Controller/Worker 具备 `aoa_semantic_v1`。

## 命令配置与共享约定

仓库没有随代码交付的设备命令 JSON。账号使用的命令保存在 AOA Profile 数据库，
需在工作台导入、编辑并保存，随后才能在固件烧写弹框中选择；向本机目录放文件
不会自动导入或执行。账号导出的 JSON 不等同于数据库备份。

共享命令配置时，建议命名为 `<model>-<firmware>-<scenario>.json`。纳入版本管理前
须脱敏、核对 `.gitignore` 白名单，并注明实际验证的固件、语言、分辨率、方向、
输入模式和起始页面。未经真机验证的坐标不能标为通用恢复配置；使用前核对目标
设备和适用环境。本机录制文件默认不纳入 Git。

## 回放、编辑与调试

点击“开始回放”后，当前列表属于所选配置时采用列表中的编辑内容，否则读取
该配置的命令。右侧“UI 操作对应命令”展示本次回放的完整命令
快照；请求发送同一份命令，避免页面加载后 Profile 修改造成显示与执行不一致。

每条命令显示序号、内容和状态：待执行、执行中、已完成、已暂停或失败。
执行器在命令开始前上报当前步骤，完成后上报完成状态；页面每 500ms 增量
读取进度并在命令列表内部定位当前行。事件序号独立于步骤序号，同一步的
暂停、继续、开始、完成事件不会被数据库去重丢弃。

暂停/继续/停止按钮位于命令轨道标题行（仅回放期间显示），回放进度与
单条调试状态显示在右上角运行状态胶囊；「保持连接」「结束调试」位于命令列表
表头右侧；导入、导出与撤销、清空同排：

- 暂停在当前完整命令结束后生效，不截断按下/抬起或滑动。确认暂停后显示
  下一条待执行命令；继续从该命令执行，不重新派发整个序列。
- 按钮先显示请求中，收到执行器确认后才切换到已暂停/继续状态。
- 暂停期间保留原设备租约并持续校验 fencing。累计暂停上限为 10 分钟，
  防止遗留操作长期占用设备；暂停时间不消耗原命令执行预算。
- 已执行命令不能撤回。停止会结束后续命令并执行 USB 清理。

控制请求必须匹配原命令的账号、Worker 和控制句柄，终态操作不能继续。
本机通过持久命令状态读取控制请求，支持 Web 多进程；远端通过原 Worker
命令通道传递带修订号的控制消息，迟到的暂停不能覆盖较新的继续。

远端 Worker 必须更新并声明 `aoa_playback_control_v1`。更新 Controller 与
Worker 后重新加载页面；已有旧执行器上的回放无法通过刷新页面获得新控制能力。

### 管理员强制释放本机回放

设备管理中的“释放设备”需要管理员提权。针对独立的本机 AOA 回放，释放会先将
原命令置为取消并写入取消控制，再按原 lease ID 和 generation 原子撤销该操作的
设备锁与 USB 物理端口、传输别名锁。原执行器在下一次 fencing 检查时停止，迟到的
成功回执不能恢复已取消的回放；不会自动重新派发命令。

强制释放可能打断正在发送的输入，结果标记 `forced_release=true` 和
`reconcile_required=true`。应先确认设备当前界面，再手动决定后续操作。
正常测试任务、预约、借用的设备锁、正在烧写的任务及远端执行中的回放继续受保护；
这些占用需要先通过各自的停止或取消入口结束。已结束的独立设备操作可以清理残留锁，
并保留原命令的成功或失败结果。不能确认原命令、设备身份或租约时拒绝释放。

释放冲突返回 HTTP 409、`STATE_CONFLICT` 和具体原因，不再使用 HTTP 200 包装失败。

### 单条命令调试

每条命令右侧的“执行”按钮会在“目标设备回放”所选 Worker 和设备上，只执行
该条 AOA 命令。调试使用现有设备动作、租约和持久回执通道，不附加前后命令
或 ADB 恢复等待，适用于逐条检查点击、按键、滑动和等待命令。

执行期间该行显示“执行中”，全部执行/编辑按钮暂时禁用，完成后显示“已执行”
或具体失败原因。调试保留完整命令列表及其顺序。整段回放（含暂停状态）期间
禁用单条执行，避免与已持有 USB 通道的回放交叉输入。

每行的“编辑”打开命令输入框，点击“保存”或按 Enter 应用修改，点击“取消”
或按 Escape 放弃草稿。单条执行、回放、导出及保存配置前会先应用正在编辑
的内容；空命令会阻止这些操作。修改立即用于当前调试，点击“保存当前命令”
后才持久保存到配置。当前列表来自所选配置时，回放使用列表中的修改内容；
切换至其他配置则回放该配置的命令。执行及暂停期间禁止编辑。

未勾选“单条调试保持 HID 连接”时，每条调试都会进入 accessory 模式，结束后复位 USB 并恢复原生模式，因而
可能产生短暂断开/重连日志。需结合命令结果中的 `native_mode_restored`、
`cleanup_errors` 判断恢复状态；没有操作时仍持续重连或伴随失败不能视为正常。

勾选“单条调试保持 HID 连接”后，第一次执行按当前完整命令列表注册所需通道，
但只发送选中的一条命令。后续单条执行共用原 USB/HID 会话和设备锁，不反复移除
鼠标。兼容鼠标模式下，Mouse 条目会与整段连续回放一样持续存在，适合校准整段
脚本的坐标；首次建立连接较慢，后续执行省去连接与清理开销。

点击“结束调试”、离开 AOA 页签、空闲 2 分钟或会话累计满 15 分钟后，统一释放
输入、注销 HID、恢复原生 USB 并释放设备锁。仍在清理时继续跟随原回执；网络故障
不会自动重发输入。调试只支持本机 Worker，远端 Worker 请求明确拒绝。
会话期间可以编辑坐标和逐条执行；设备、输入模式与通道集合固定，需要新增 HID
通道时应先结束调试再执行。整段回放、探测、录制和标定须在结束调试后进行。

配置中的“回放方式”另可选择“按单条方式回放”：每个非 sleep 动作独立建立并清理
USB/HID，sleep 在原生 USB 状态下执行，速度较慢。默认连续回放保持原行为。
切换生命周期会改变 Mouse 条目存在的时机，须使用对应方式下验证的坐标；增加
sleep 只能等待布局稳定，不能隐藏仍已注册的鼠标设备。

## 类别认证与语义模板

### 从参考机签发类别认证

1. 准备同一型号、board/hardware、内核和 Android 版本的两台不同序列号参考设备，均允许 ADB。
   安装 [安全标定应用](../../worker/calibration_app/README.md)。使用现有受授权的认证验证接口，明确 Worker、设备及显示 ID。
   常规 AOA 工作台不再提供类别认证、语义模板和页面参考采集的手工编辑区。
2. 系统打开专用 Activity，检查前台/显示器/锁屏，注册 direct HID，采集输入类型和轴信息并测量七点。
   验证会改变 USB 模式，必须在安全页面操作。失败时查看原命令回执，不用普通页面手工点击作为认证证据。
3. 收集两台参考机的成功命令 ID，通过现有签发接口提交认证名称及命令 ID。
   服务端重新读取完成回执，核对账号、目标、物理端口和租约，然后保存认证。
4. 认证仅覆盖实际验证过的指纹、显示尺寸、密度、方向和显示路由。新增配置需补充实测回执重新签发，
   不能仅改 metadata 把未知配置当作兼容。其他同类设备在这些已测配置下可免逐台仿射标定。
5. 可通过现有接口列出或撤销认证。撤销阻止新解析和新派发；已经接受的操作按冻结计划执行，以保留清晰的刷机终态。

相关接口（均沿用人工会话和设备授权边界）：

| 接口 | 用途 |
| --- | --- |
| `POST /api/devices/aoa/certifications/verify` | `{worker_id, device, display_id}`，返回可查询命令 ID |
| `POST /api/devices/aoa/certifications` | `{label, command_ids}`，从服务器回执签发 |
| `GET /api/devices/aoa/certifications` | 仅列出当前账号认证 |
| `DELETE /api/devices/aoa/certifications/{id}` | 撤销当前账号认证 |
| `POST /api/devices/aoa/templates/resolve` | `{worker_id, device, profile_id?, display_id?}`，唯一匹配当前账号模板 |

### 编辑、保存和选择模板

模板和命令列表一起放在 Profile JSON，导入/导出保留 metadata。下面是结构示例，值均为占位示例，
必须替换为参考机实际环境、当前账号认证 ID 和实测页面。示例没有真实认证效力。

```json
{
  "name": "示例：进入下一页",
  "commands": ["click 180 481"],
  "metadata": {
    "hid_touch_mode": "direct",
    "hid_session_mode": "per_command",
    "hid_settle_seconds": 2,
    "class_certificate_ids": ["替换为已签发认证ID"],
    "target_display_id": 0,
    "semantic_template": {
      "version": 1,
      "layouts": [{
        "id": "product-en-portrait-v1",
        "selector": {
          "model": "实际型号", "release": "实际版本", "fingerprint": "实际完整指纹",
          "locale": "en-US", "display": [800, 1280], "density": 240,
          "rotation": 0, "display_route": "实际uniqueId", "display_id": 0
        },
        "frame": [0, 0, 1, 1],
        "rotate_quarters": 0,
        "targets": {
          "start": {"point": [0.5, 0.75], "bounds": [0.3, 0.65, 0.7, 0.85]}
        }
      }],
      "steps": [{
        "target": "start", "timeout_seconds": 5,
        "before": {"type": "ui", "selector": {"text": "Hi there"}},
        "after": {"type": "ui", "selector": {"text": "Next"}}
      }]
    }
  }
}
```

`commands` 保留可见命令顺序和动作种类；触摸坐标以具名 target 重新编译，原数字仅作兼容显示。
归一化 `point` 和 `bounds` 相对于布局 frame，frame 相对于目标显示屏。
像素宽高和 density 用于精确选择布局，不用 density 推导 HID 比例。
`longClick` 使用 target；`swipe` 步骤使用 `from_target` / `to_target` 并保留原命令时长。
等待步骤可省略断言；其他动作必须同时定义 before/after，before 必须包含可观察页面身份。
每个输入仅执行一次，after 超时不会再次点击。保存命令数量变化时须同步更新 steps。

ADB 可用时，target 可附加 `selector: {resource_id: "包名:id/按钮"}`，系统从当前唯一控件的实际 bounds
选择中心，解决已知页面中行位置变化。选择器支持精确 text/resource_id/content_desc、checked、enabled；
匹配多个元素或控件过小会拒绝。无 ADB 时不能使用这个动态选择器，需要经过画面断言的已知布局点。

已审核的 Profile JSON 可通过工作台导入，保存时由服务端完整校验；现有配置加载、回放和导出仍保留 metadata。
“按目标匹配模板”使用 Worker 真实清单，要求当前账号恰有一个匹配 Profile/布局/认证，否则提示冲突。
单条“执行”仍支持调试，但语义步骤会恢复 USB 后检查状态；保持 HID 的勾选不会取消这些检查。

### 状态条件与无 ADB 观察

`before` / `after` / `skip_if` 支持：

- `ui`：唯一精确元素及其 checked/enabled 状态，`exists:false` 表示在成功取得页面结构后确认不存在。
- `adb_state`：device、unauthorized、offline、absent。探测失败不等于 absent。
- `visual`：绑定画面 ID、归一化 ROI、16×16 灰度参考和最大平均灰度差（0..12，默认 3）。
- `all` / `any`：有界组合。无法观察不会变成“页面满足”；any 只有确实满足的分支才通过。

例如 USB 调试已经成功开启且 ADB 为 device 时，可在该点击步骤设置
`skip_if: {"type":"adb_state","state":"device"}`，避免再次关闭开关。
after 可以等待 unauthorized，随后专门处理 RSA 确认步骤，最终仍须以 ADB device 验收。
RSA 对话框必须核对可信电脑信息；模板页面条件不能只填写“有一个按钮”。

AOA 负责输入，不提供屏幕回读。未开启 ADB 的 user 固件需要外部摄像头或 HDMI→V4L2 采集源。
由 Worker 运维在正常 Worker 环境配置中设置 `GMS_WORKER_AOA_CAPTURE_BINDINGS`，例如：

```json
{
  "实际序列号@1-2": {
    "id": "camera-left", "device": "/dev/video0", "width": 1920, "height": 1080,
    "crop": [0.1, 0, 0.9, 1], "rotate_quarters": 0,
    "context": {"display": [800, 1280], "rotation": 0, "display_route": "实际uniqueId", "display_id": 0}
  }
}
```

需要 ffmpeg、Pillow、采集设备权限和固定画面。crop 先裁取设备有效屏幕，rotate_quarters 再顺时针旋转。
实际 USB 端口、显示身份和画面方向必须由操作者核对，不能由上传 Profile 改写。
通过现有受授权的 record/input 接口提交 observe_frame 和 ROI，取得 condition 后放入已审核模板的对应 before/after。
采集本身也走已有设备租约通道；Profile 不能提供任意文件路径或远程 URL。
选择有辨识力且稳定的控件/页面区域，避开时钟、动画、曝光变化；比较是有限参考断言，并非通用图像理解。

### 显示适配与固件接续

不同屏幕方向的 HID 变换来自实测标准方向；UI 布局是否旋转由独立 rotate_quarters 明确指定。
分屏使用明确 frame，多个显示器使用已认证 display_id/uniqueId/viewport；非默认显示器用绑定外部画面观察。
通过 metadata.target_display_id 明确选择目标；同一配置包含多个可匹配显示布局时须显式选择。
新的语言、密度、窗口布局、方向或显示路由需要对应布局和实测配置，不能只沿用旧坐标。
ADB 可用时输入前重查尺寸、密度、方向和路由，变化即停止。无 ADB 时依赖固定的绑定画面及页面断言。

烧写接续仍需 [固件兼容声明](../aoa-mechanism-and-architecture.md)、真实镜像 SHA-256 和冻结的刷后环境。
Worker 缺少 aoa_semantic_v1 会在烧写前被拦截。无 ADB 固件恢复的首个输入必须含可用 visual 前置条件；
烧写前还核对 Worker 的 ffmpeg/Pillow 能力、目标串号/端口绑定、画面 ID 及显示配置。
类别认证、固件声明和最后 ADB 验收各自独立校验。
语义回放每个输入后清理 USB，因此比连续回放慢；后置断言通过才显示“已完成”。
缺少画面、页面不匹配、控件歧义、租约失效或 USB 清理异常时停止后续动作，不自动重放可能已经执行的点击。

## 验收范围

软件回归覆盖权限、证据校验、撤销、模板解析、几何、断言、控制、持久 payload 和重复导航。
USB 桩和浏览器模拟接口不能证明具体硬件已经通过认证；仓库没有提供已完成真机认证的
通用设备类别或恢复脚本。具体板型需验证输入分类、轴、显示绑定、独立落点，以及
清刷 user 固件后从开机向导、USB debugging、RSA 确认到 ADB device 的完整闭环。

设备是否在线、空闲及具有匹配配置，以操作时的 Worker 库存和预检结果为准。


## 多场景恢复配置（ATS）

保持 V1 JSON、commands、metadata 和公共执行器不变。导入现有 wizard-to-usb-debug 文件后，在恢复场景选择「完整固件 / 开机向导」并保存；在真实 GSI Launcher 环境独立新录制「GSI / Launcher」，可使用相同恢复方案名关联两份配置。场景不根据文件名或点击坐标猜测。

未分类 V1 配置仍可用于基础恢复，带既有 GSI 兼容声明的 V1 配置仅用于 GSI。GSI 草稿可在工作台保存与人工调试，未具备有效 GSI 声明时不进入 ATS GSI 选择列表。复制与新录制不继承校准、语义模板或镜像兼容声明，必须重新验证。手动完整固件烧写与 ATS 共用场景校验。

场景筛选仅是配置候选资格，不代表实际设备或镜像已验证。现有 GSI 精确基础镜像 SHA-256、分区 SHA-256、GKI、System Fingerprint、物理端口及触摸/语义验证继续强制执行。未经实机录制，禁止提供猜测坐标或虚构验证证据。Bootloader 独立恢复场景及跨构建兼容证据策略不在本次变更中。


### 手动 GSI 烧写后 AOA

GSI 弹框复用固件烧写的宽屏卡片、目标设备与 AOA 控件，按 GSI 场景过滤配置。自动恢复要求已升级 Worker、单台物理 USB 设备、同账号最近一次完整固件 Worker 烧写后 ADB 恢复回执（实际镜像 SHA256、物理端口和观测 Fingerprint）及匹配的 GSI 兼容声明。已有历史回执不补造证据。Worker 在修改分区前再次检查当前基础固件 Fingerprint、实际分区镜像 SHA256、设备端口与租约；烧写后若 ADB 已可用则跳过回放，否则沿用公共 AOA 恢复，最终核验 System Fingerprint。恢复失败须单独处理，不能盲目重新烧写。传统 SSH GSI 烧写尚不支持自动 AOA；请使用 Worker 或 ATS。外部烧写不在平台回执可见范围内，Fingerprint 也不是分区读回证明。
