# UI 几何统一规范

唯一尺寸配置入口：`web/static/css/ui-sizing.css`。**字体、字号只由
`typography.css` 和五个规则文件管理**，不得在尺寸 CSS 中重复定义。

| 角色 | 变量 | 基准 |
| --- | --- | --- |
| 页面外围四边（所有 Shell 页面，桌面与移动端） | `--ui-page-edge` | 8px |
| 普通表单按钮、输入框、选择框（非工作区筛选栏） | `--ui-control-height` | 32px |
| 表格行内操作 / 紧凑工作区工具栏控件 | `--ui-control-height-dense` | 28px |
| 紧凑工作区单行工具栏 | `--ui-workspace-toolbar-height` | 36px |
| Shell 页头/密集控件 | `--ui-control-height-dense` | 28px |
| 内联图标/面包屑 | `--ui-control-height-icon` | 24px |
| 紧凑弹框操作 | `--ui-control-height-dialog` | 34px |
| 弹框标准表单 | `--ui-control-height-dialog-field` | 36px |
| 大型明确操作 | `--ui-control-height-large` | 40px |
| 数据表头 | `--ui-table-header-height` | 36px |
| 数据行 | `--ui-table-row-height` | 36px |
| 数据表格单元格内边距（垂直 / 水平） | `--ui-table-cell-padding-block` / `--ui-table-cell-padding-inline` | 2 / 10px |
| 工作区页签（桌面/窄屏） | `--ui-tab-height`（引用 `--ui-workspace-toolbar-height`） | 36px |
| 公共工作区页签宽度 | `--workspace-tab-width` | 110px |
| 常规 KPI 卡片 | `--ui-stat-height` | 95px |
| 紧凑 KPI 备选（非页头默认） | `--ui-stat-height-compact` | 70px |
| 分段页签内部 | `--ui-segmented-inner-height` | 26px |
| 卡片标题区 | `--ui-card-heading-height` | 42px |
| 与数据表并列的辅助面板标题 | `--ui-table-header-height` | 36px |
| 弹框操作区最小高度 | `--ui-modal-actions-min-height` | 58px |
| 弹框标题区（紧凑/正常/宽松） | `--ui-modal-header-height-dense` / `--ui-modal-header-height` / `--ui-modal-header-height-roomy` | 50 / 54 / 56px |
| 弹框关闭图标 | `--ui-modal-close-size` | 30px |
| 移动端触控目标（普通/危险） | `--ui-touch-target-height` / `--ui-touch-target-danger-height` | 40 / 44px |
| AOA 命令行按钮/编辑框（720p 特例） | `--ui-aoa-command-button-height` / `--ui-aoa-command-editor-height` | 20 / 22px |
| AOA 普通配置及操作控件 | `--ui-control-height-dense` | 28px |
| 测试界面设备卡片 | `--ui-control-height-dense` | 28px |
| 测试界面三列参数配置（输入、下拉、同行按钮） | `--ui-control-height-dense` | 28px |

页面外围唯一尺寸定义为 `ui-sizing.css` 中的 `--ui-page-edge: 8px`。该文件只实现全局通用模板：Shell 页面以公共 `.page-content.container` 选择器生效；独立工作区使用 `.ui-page-edge` 标记内容区域。**不允许在统一尺寸文件列出业务页面 ID、模块名称或各页独立覆写。** 各业务样式不得独立声明页面外围 padding/margin，四边统一 8px；卡片、表格、弹框、终端内部内容间距不是页面外围间距，继续由组件自身管理。具有固定顶部页签栏的独立页面仅对内容区域应用这一模板。Shell 导航 iframe 由公共 embedded-workspace 运行时识别，外层独占水平及底部 8px 页面边距，子页 `.ui-page-edge` 的水平及底部 padding 为 0，仅保留顶部 Tab 与内容的 8px 间距；独立打开或非导航弹框不受影响。禁止再添加独立页面 margin 或业务专用边距修正。

普通数据表格（包含 `thead` 的 HTML 表格及公共 `.ui-table` / `.list-table`）和测试套件文件网格统一由 `ui-sizing.css` 管理 36px 表头、36px 数据行和垂直居中。表头统一采用 `theme.css` 的 `--ui-table-header-bg`（灰紫纯色 `#2b2637`）和 `--ui-table-header-text`（浅色文字），由公共表头模板应用，保持滚动时不透明。业务样式只负责列宽、对齐、内容省略及交互，不重复声明表头配色、行高或单元格内边距。空数据、加载和失败占位行沿用公共行尺寸；含授权按钮等多行内容时自然扩展。设备分组行也沿用 36px 数据行。AOA 命令列表保持紧凑单行网格，窄屏允许横向滚动；AOA 回放、表单布局、架构及工单键值说明（公共 `.ui-detail-table`）、正文表格和展开详情允许内容自适应，不能裁掉有效信息。

## 控件内部边距与对齐

普通单行字段使用 8px 文字起始边距，明确的紧凑表单使用 4px。原生单选下拉框保留浏览器菜单和键盘操作，公共规则扣除 Chromium 原生文字偏移 4px；多选列表不使用此补偿。普通单行控件上下 padding 为 0，多行输入及原生多选列表为 6px，原生 size=1 单选框仍使用文字偏移补偿。状态及套件类型标签共享 24px 最小高度、2/6px 内距和 6px 圆角。普通按钮左右 10px，密集表格动作与预留状态按钮左右 6px，普通图文间距 6px，密集表格图文间距 3px。组合输入和按钮共用同一高度：普通紧凑组合 28px，科技弹框标准组合 32px。AOA 命令行 20/22px 特殊角色保持原有几何。公共尺寸定义在 ui-sizing.css，公共控件行为由 form-controls.css、common-components.css、ui-foundations.css 维护；不应在业务模块重新声明普通控件内距。

旧式 modal-form-row 字段与科技弹框共用普通输入边距，不再在 modal.css 中重复定义；主机桌面/终端的原生下拉框共用单选文字偏移，返回/连接按钮图标间距只由父布局控制。保留非标准终端内容、复杂报告列表等内容型组件的必要内部布局。

普通独立页面单选高度选择器保持低优先级，分页组件仍由公共分页角色控制（桌面 28px，移动触控 40px）。覆盖率报告分别记录显式公共角色、仅继承公共范围、实际分页尺寸符合情况与未覆盖控件。

## 普通搜索框交互规范

**普通搜索框不保留重复的“搜索”按钮。** 以搜索语义和执行成本划分交互角色，不按业务页面分别定义。搜索入口复用公共 `.entry-field` / `.ui-workspace-control`、普通筛选栏或 `.ui-sidebar-search`，输入框使用可用宽度，不为已删除的按钮预留空间。

| 搜索类型 | 触发规则 | 按钮规则 |
| --- | --- | --- |
| 本地列表筛选 | 输入即时筛选，清空恢复完整列表 | 无独立搜索按钮 |
| 轻量服务端搜索 | 约 300ms 防抖自动搜索，Enter 可立即执行 | 无独立搜索按钮 |
| 高开销或远程单关键词搜索 | Enter 主动提交，输入提示注明“回车搜索” | 无重复搜索按钮 |

- 输入框必须有明确的可访问名称或关联标签。支持 Enter 的搜索不得在中文输入法组词期间误提交；同一事件只触发一次请求。
- 自动搜索复用公共请求取消与页面生命周期，关键词变化、清空、切换视图或离开页面时使旧结果失效；异步结果必须符合最新请求语义。清除/重置是不同操作，可保留必要的控件。
- 多条件表单、明确的业务查询/扫描、需要用户确认参数的高开销操作、以及必须提供可发现的独立提交入口的触控工作流，不属于重复搜索按钮。保留时须有真实业务理由和对应交互测试，不按页面建立白名单。普通单关键词搜索不能仅通过改名为“查询”绕过规则。
- 典型调用：测试套件左侧与私人助理会话采用本地筛选，知识空间采用防抖自动搜索，测试套件文件搜索和 Redmine 成熟案例采用 Enter 主动提交。

验收：`tests/test_ui_sizing_contract.py` 扫描受版本管理的 HTML、JS/TS 和 Python 模板，阻止已具有输入或回车触发能力的相邻搜索框重新添加重复的普通搜索按钮；该源码门禁覆盖字面相邻标记，不代替动态 DOM、外部组件、移动端及实际键盘事件的 Playwright 验收。新增搜索入口须验证查询触发、空关键词语义、输入法、异步竞态与控件尺寸，不允许用隐藏按钮或放宽门禁替代删除。

## 公共工作区布局

外部知识源和测试套件复用 `ui-foundations.css` 的 `.ui-workspace-stack`、`.ui-workspace-panel`、`.ui-workspace-toolbar-panel`、`.ui-workspace-content`。区块间距使用 `--ui-spacing-sm`（8px），面板使用统一边框、背景和 `--ui-radius-card`（6px）。所有桌面工作区搜索、筛选及操作栏统一使用 `.ui-workspace-toolbar--filter`：控件 28px，单行外框总高 36px（含边框），控件相对外框上下各 4px。自身带边框的工具栏使用 3px 上下内距；外层面板带边框时内行 34px、上下各 3px。取消独立紧凑变体，不再保留 42px 桌面筛选栏。普通非工具栏表单控件仍为 32px。移动端保留 40px 触控目标及自然换行，下载进度另行展示，不限制面板扩展。分栏内的紧凑工具栏总高 36px，内部控件 28px。公共顶部 Tab 与紧凑工具栏使用同一 36px 高度来源，普通页签宽度仍为 110px，窄屏操作区允许另起一行，不压缩字体或内部控件。可选进度或多行内容自然扩展。需要独立滚动的面板使用 `.ui-workspace-panel--scroll`。各业务页面仅定义特殊列宽、内容布局和交互，不重复声明面板边框或纵向区块间距。同一多栏工作区的普通底部操作栏及状态栏使用 `.ui-workspace-toolbar.ui-workspace-footer`（36px，内部控件28px），多行详情放在底栏上方独立滚动，不改变底栏高度。私人助理、知识空间和测试套件的导航栏共用 `--ui-workspace-navigation-width`（250px）；知识空间使用两栏布局，左侧目录内切换搜索结果，右侧文档编辑区占用剩余宽度；Agent 执行栏比例独立保留。系统接口与安全审计共用 `.ui-workspace-grid--aside`：宽屏 305–350px，1350px 及以下 275–310px，1150px 及以下单列。

Redmine 的成熟案例（工单事实 / 成熟案例）与扫描记录同样复用公共侧栏列表、紧凑控件、工作区面板及 `workspace-resizer.html` / `workspace-resizer.js`。默认左列 250px，拖拽只修改当前工作区的临时宽度，双击恢复，刷新不持久化；900px 及以下堆叠并隐藏分隔条。

短文字动作预留 56px（刷新、查询及三个汉字状态），普通文字动作预留 72px；图标及长文字动作保留 82/92px。状态文字必须完整显示且不改变按钮几何。

### 公共右侧辅助栏

设备串口、系统接口、安全审计共用 `.ui-workspace-grid--aside` 与 `.ui-aside-stack`，卡片复用 `.ui-panel-frame.ui-aside-card`，标题复用 `.ui-panel-heading.ui-panel-heading--table`（36px），间距为 `--ui-spacing-sm`（8px），圆角 6px。普通辅助内容可复用 `.ui-aside-body`（8px 内距），图表、键值详情、日志及操作区保留必要内容布局；紧凑控件 28px。可选 `--fill` 卡片填充余量，`--scroll` 辅助列独立滚动；静态辅助栏用 `--tiles` 在 1150px 以下转三列、800px 以下单列。串口终端使用已有 persistent 分栏，850px 以下才堆叠，保留各会话、日志读取及终端输入逻辑。

终端使用公共 `.ui-terminal-content` 外框（8px 内距）和 `.ui-terminal-mount` 内层（无 padding/border）。xterm FitAddon 以实际内层尺寸计算字符列数及行数，并保留滚动条宽度；不得直接挂载到有内距的外框。验收检查字符网格右边界不超过滚动视口内容区，底边界不超过挂载区。

## 设计边界

1. **保持单行**：单行标题、表格单元格及按钮标签不得折行。
   优先采用 `white-space: nowrap`、局部 `overflow-x: auto`、合理列宽和
   `text-overflow: ellipsis`；不能通过缩小字号压缩内容。
2. **同角色同高度**：同一行的普通搜索输入、过滤下拉和动作按钮在桌面使用 32px。560px 及以下，公共筛选栏普通控件使用 40px，危险操作使用 44px。
   紧凑分栏工具区使用 `.ui-workspace-toolbar` 和 `.ui-workspace-control`，统一 36px 单行栏及 28px 控件；窄屏允许工具栏内容换行扩展。
   Shell 页头统一 28px 布局高度、24px 文字行高；动作区参与正常布局，正文边框按同一页头高度计算。窄屏动作区可横向滚动；APK 双行页头使用文字行高、公共间距和控件高度之和。
3. **卡片内容优先**：用户、设备、审计、系统接口四页的 KPI 统一 95px。
   大量数据/趋势图的卡片由内容决定高度；70px 紧凑 KPI 只供显式独立小卡片选用。例外基于组件角色，不能根据页面
   空间随意改字号或另造尺寸值。
4. **特殊工作区**：xterm、VNC、AOA、日志、固件拖拽上传、长表单/复杂弹框，
   可根据功能采用独立尺寸或内容自适应，但普通表单控件应使用共享角色。
5. **响应式**：遵循移动端 40/44px 最小触控高度、折行断点和
   页面宽度约束。单行表格允许**表格容器**横向滚动，不能让整个 shell 横溢。

## 合理例外与禁止操作

- **AOA 录制/标定 720p**：命令行内 20/22px 操作保留特殊尺寸；普通配置与操作控件共用 28px 紧凑控件角色。变更必须检验 720p 布局及命令回放可用。
- **集群 Worker 卡片**：卡片行内动作不等于顶部普通按钮。保留信息密度和 CPU/内存基线，不改变设备/任务状态语义。
- **API 明细/代码/日志**：代码行、JSON、时间戳可在自己的阅读区域滚动或换行；普通按钮/表格列标题不得新增自动换行。
- **Tailscale/固件/报告拷贝等弹框**：沿用原有紧凑/标准/宽松布局层级。尺寸变量替代字面量时不能改变绝对几何；不得通过统一高度撑开空白。
- **手机**：普通触控 40px、危险操作 44px。必要时滚动控件容器，不能让单行按钮文字折行或挤掉操作按钮。
- 规范按**控件角色**而非页面划分；仅允许带理由、测试的特殊功能尺寸。未使用共享变量的 SVG 图标、滚动容器、内容决定高度、标定输入不视为普通控件残留。

## 验证

运行 `python -m pytest -q tests/test_ui_sizing_contract.py
tests/test_typography_contract.py`；布局回归运行
`python -m pytest -q tests/runtime_ui/test_page_outer_inset.py
 tests/runtime_ui/test_shell_title_geometry.py
tests/runtime_ui/test_workspaces.py`。建议在桌面宽度 1440/1792px
逐页复核标题右侧按钮不换行、KPI 等高、表头对齐及弹框按钮不裁切。
自托管 Chromium 完整矩阵使用 `.github/workflows/onprem-ui-sizing-validation.yml`，
涵盖 390/1440/1792px 的关键页面和复杂弹框；运行中只启用隔离测试服务，
不重启生产业务。

修改 `ui-sizing.css` 的全局尺寸角色后，**所有独立工作区和 Shell 入口**
必须同时更新样式 URL 版本，避免旧浏览器缓存缺失新变量。
`test_geometry_cache_version_is_consistent_between_ui_roots` 用于检查版本一致性。

## KPI、看板控件与表格操作

主机集群、Redmine 和 Gerrit 看板的 KPI 与下方首个内容区由 `.ui-workspace-stack` 统一排列，垂直间距为 `--ui-spacing-sm`（8px）。

普通 KPI 卡片共用 95px 高度、6px 圆角及主题面板边框，网格间距使用 `--ui-spacing-sm`（8px）。晨报六项指标使用公共紧凑卡片 `.ui-kpi-card--compact`（最小高度 70px），列数由业务页面决定。图标式卡片由 `ui-foundations.css` 提供共同结构，桌面图标容器 42×42px、图标 25×25px；窄屏使用共同的紧凑尺寸。Redmine/Gerrit 居中计数卡、GMS ATS 纵向统计卡保留各自内容角色，业务网格列数及状态颜色不强制相同。报告分析的专属统计条不改动。

普通输入框、下拉框和表单行使用 32px 控件角色；明确的组合输入及其操作按钮使用 28px 紧凑角色。普通卡片使用 6px 圆角。普通空状态及日志工具栏复用 `ui-foundations.css`；日志内容滚动、特定工具的操作顺序仍由模块管理。

Redmine/Gerrit 通过 `ui-dashboard` 共用普通按钮、输入/选择框及页头筛选布局。普通控件 32px，紧凑筛选 28px，移动端触控要求保留。分页采用 `ui-pagination`，页码控件 28px，`ui-pagination-footer` 管理页大小选择框；表格操作组采用 `ui-table-actions`，可通过修饰类指定右对齐。弹框共用科技风底部按钮布局，特定业务宽度及文件浏览、复杂内容布局仍独立。

状态标签统一使用 `.ui-status` 和语义色角色（`is-success`、`is-warning`、`is-danger`、`is-info`、`is-accent`），业务状态和值保持原样。普通空状态使用 `.ui-empty-state`，行内提示使用 `ui-empty-state--inline`，表格空态保留单个跨列单元格。日志工具栏、操作组、内容滚动分别使用 `.ui-log-toolbar`、`.ui-log-actions`、`.ui-log-content`；xterm 及日志操作权限不变。报告行操作允许按列宽换行，按钮标签本身不换行。

Runner 的页面清单测试输出 `table-inventory.json`、`component-inventory.json` 和各页面截图；控件采样用于核对字体、尺寸、圆角和滚动，不能替代实测结果审查。

普通卡片可复用 `.ui-card`（6px 圆角、公共边框、背景、12px 内边距），模块只定义必要的内容布局。`.ui-file-preview` 复用滚动边界但保持源代码缩进与横向阅读；日志采用独立换行角色。普通、紧凑和行内空状态使用公共角色。字体规则仍只在 typography/ 中定义。

CSS 引用扫描生成 `css-reference-inventory.json`，包含孤立字面选择器候选、同文本重复规则候选和内联按钮样式候选。该清单不等于死代码结论：动态类名、媒体查询、主题及状态依赖必须结合运行时证据复核。

CSS 引用审核同时记录媒体查询/容器查询上下文与动态类名前缀，不将动画关键帧、不同断点或 `log-${type}` 等生成类当作可直接删除的重复定义。扫描报告附带公共组件的源码引用文件；运行时 `component-role-coverage.json` 记录每个实际页面及分辨率采样到的公共角色。未激活的 Tab、未打开的弹框与无数据状态之外的动态内容仍须通过相应专项用例验证。

普通独立工作区使用 `ui-standalone-controls` 与 Shell 字段共用基础表单外观；紧凑工具栏和 AOA 专用控件继续使用对应尺寸角色。`ui-segmented` 用于标题级视图切换，`workspace-header--content` 用于内容区 Tab（APK Manifest 长标签允许较宽，常规工作区 Tab 保持 110px）。状态字体由 typography 共享语义规则管理，业务颜色仍由各模块提供。测试启停按钮固定宽度 90px，开始、启动中、停止及停止中保持等宽。

Redmine 与 Gerrit 共用趋势网格、范围设置按钮、条形图及部门数据表样式。图表数据、查询参数和表格列宽由各模块管理。

测试界面设备区固定三行：28px 卡片、4px 行间距、4px 容器内边距（公共 `--ui-spacing-xs`）和 1px 边框，总高 102px。滚动区位于内边距以内，第四行不会在初始状态露出；设备数量变化不影响日志工作区高度。

五个导航工作区（私人助理、知识空间、测试套件、Redmine 成熟案例及扫描记录）共用 `.ui-workspace-grid--navigation` 的首列尺寸；私人助理仅声明右侧两列比例。所有 Shell 导航 iframe 由外层统一提供水平及底部页面边距，独立打开仍保留标准页面边距。桌面几何验收比较同一 Shell 内五个左列的实际宽度和屏幕坐标。

紧凑标题栏（包括主机桌面、主机终端和知识空间编辑区）的 36px 为实际边框盒高度，28px 控件上下各 4px；分隔线使用不占布局空间的内阴影。公共导航面板首行顶部描边同样由首行绘制，避免额外 1px 实体边框使 Shell 与 iframe 顶栏错位。桌面 Chromium 验收比较实际边框盒高度、顶部/底部坐标及按钮垂直位置，固定尺寸及同一渲染环境下公共对齐坐标严格相等（0 CSS px 容差），直接比较实际 DOMRect 数值，不取整、不四舍五入。动态百分比列宽、文本字形测量、真实指针拖动及响应式内容溢出仍按其布局语义和约束验收，不强制整数坐标。

报告管理使用公共列表表头内绘分隔线，与工作区首行的36px上下边界严格对齐；主机工作区不再使用独立34px弹框字段高度。知识空间编辑器自身即为公共面板，避免嵌套容器使首行边框规则失效。
公共 Shell 列表表头分隔线由 `common.css` 的共享表头规则唯一绘制：1px 内阴影、实体下边框为 0；用户、报告、安全审计等列表不得再叠加实体下边框。表体原有行分隔线保持不变。
