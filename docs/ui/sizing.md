# UI 几何统一规范

唯一尺寸配置入口：`web/static/css/ui-sizing.css`。**字体、字号只由
`typography.css` 和五个规则文件管理**（详见 [全局字体与字号契约](typography.md)），不得在尺寸 CSS 中重复定义。

| 角色 | 变量 | 基准 |
| --- | --- | --- |
| 页面外围四边（所有 Shell 页面，桌面与移动端） | `--ui-page-edge` | 8px |
| 普通表单按钮、输入框、选择框（非工作区筛选栏） | `--ui-control-height`（引用 `--ui-control-height-dense`） | 24px |
| 表格行内操作 / 紧凑工作区工具栏控件 | `--ui-control-height-dense`（引用 `--ui-compact-heading-height`） | 24px |
| 紧凑工作区单行工具栏 | `--ui-workspace-toolbar-height` | 36px |
| Shell 页头/紧凑标题 | `--ui-compact-heading-height` | 24px |
| 内联图标/面包屑 | `--ui-control-height-icon` | 24px |
| 紧凑弹框操作 | `--ui-control-height-dialog` | 24px |
| 弹框标准表单 | `--ui-control-height-dialog-field` | 24px |
| 数据表头 | `--ui-table-header-height` | 36px |
| 数据行 | `--ui-table-row-height` | 36px |
| 数据表格单元格内边距（垂直 / 水平） | `--ui-table-cell-padding-block` / `--ui-table-cell-padding-inline` | 2 / 10px |
| 工作区页签（桌面/窄屏） | `--ui-tab-height`（引用 `--ui-workspace-toolbar-height`） | 36px |
| 公共工作区页签宽度 | `--workspace-tab-width` | 110px |
| 顶部卡片（常规 KPI / 分析紧凑上传与状态） | `--ui-top-card-height` | 80px |
| 紧凑 KPI 备选（非页头默认） | `--ui-stat-height-compact` | 70px |
| 分段页签及其可点击子项（边框内绘，不占高度） | `--ui-control-height-dense` | 24px |
| 卡片标题区 | `--ui-workspace-toolbar-height` | 36px |
| 与数据表并列的辅助面板标题 | `--ui-table-header-height` | 36px |
| 弹框操作区最小高度 | `--ui-modal-actions-min-height` | 36px（复用工作区标题栏高度，内容不足时可增长） |
| 弹框标题区 | `--ui-modal-header-height` | 50px |
| 弹框关闭图标 | `--ui-modal-close-size` | 30px |
| 单字段输入框与下方注释间距 | `--ui-field-help-gap`（引用 `--ui-spacing-xs`） | 4px |
| 整组表单/输入框组下方独立说明块间距 | `--ui-form-note-gap`（引用 `--ui-spacing-sm`） | 8px |
| 移动端触控目标（普通/危险） | `--ui-touch-target-height` / `--ui-touch-target-danger-height` | 40 / 44px |
| AOA 命令行按钮/编辑框（720p 特例） | `--ui-aoa-command-button-height` / `--ui-aoa-command-editor-height` | 20 / 22px |
| AOA 普通配置及操作控件 | `--ui-control-height-dense`（引用 `--ui-compact-heading-height`） | 24px |
| 嵌入式文件上传进度外框（固件、GSI、普通文件、APK、报告） | `--ui-control-height-dense` / `.ui-upload-progress` | 24px |
| 测试界面设备卡片 | `--ui-control-height-dense`（引用 `--ui-compact-heading-height`） | 24px |
| 测试界面三列参数配置（输入、下拉、同行按钮） | `--ui-control-height-dense`（引用 `--ui-compact-heading-height`） | 24px |

页面外围唯一尺寸定义为 `ui-sizing.css` 中的 `--ui-page-edge: 8px`。该文件只实现全局通用模板：Shell 页面以公共 `.page-content.container` 选择器生效；独立工作区使用 `.ui-page-edge` 标记内容区域。**不允许在统一尺寸文件列出业务页面 ID、模块名称或各页独立覆写。** 各业务样式不得独立声明页面外围 padding/margin，四边统一 8px；卡片、表格、弹框、终端内部内容间距不是页面外围间距，继续由组件自身管理。具有固定顶部页签栏的独立页面仅对内容区域应用这一模板。Shell 导航 iframe 由公共 embedded-workspace 运行时识别，外层独占水平及底部 8px 页面边距，子页 `.ui-page-edge` 的水平及底部 padding 为 0，仅保留顶部 Tab 与内容的 8px 间距；独立打开或非导航弹框不受影响。禁止再添加独立页面 margin 或业务专用边距修正。

普通数据表格（包含 `thead` 的 HTML 表格及公共 `.ui-table` / `.list-table`）和测试套件文件网格统一由 `ui-sizing.css` 管理 36px 表头、36px 数据行和垂直居中。表头统一采用 `theme.css` 的 `--ui-table-header-bg`（灰紫纯色 `#2b2637`）和 `--ui-table-header-text`（浅色文字），由公共表头模板应用，保持滚动时不透明。表头、数据列与行内操作列对齐方式统一由 `ui-foundations.css`（`:is(table.ui-table, table.list-table, table.users-table, table.agent-access-table, table.dept-table, table.dash-resource-table, table.firmware-share-table) :is(th, td) { text-align: left; }`、`.ui-table-actions { justify-content: flex-start; }`）及 `common.css`（`.list-table :is(th, td) { text-align: left; }`）确立为全局左对齐基线；业务样式只负责列宽、内容省略及交互，不得重复声明表头配色、行高、单元格内边距，也不得在业务 CSS/JS 中私自覆写 `th`/`td` 居中/右对齐或在数据表内使用 `ui-table-actions--end`。量化数值列（计数、通过率、文件大小、电量等）统一在表头与单元格显式接入公共 `.ui-col-num`（`text-align: right; font-variant-numeric: tabular-nums;`）；`table-layout: auto` 表的操作列可通过 `.ui-col-actions`（`width: 1%; white-space: nowrap;`）紧贴内容并把宽屏剩余空间归还给弹性文本列，CSS Grid/定宽表的操作列须保持定宽轨道而非弹性 `fr`；高密度多按钮操作列（5–6 个行内按钮）统一通过 `.ui-table-actions--quiet` 降噪为低饱和轮廓层级；其余仅显式结构例外允许居中（勾选框列 `.inventory-select-cell`、二维交叉矩阵 `.critical-matrix-*` 与 `colspan` 空态占位 `.modal-empty-cell` / `.table-placeholder`），以上均由 `tests/test_ui_sizing_contract.py::test_table_alignment_converges_to_left_baseline` 回归守卫。 普通原生数据表的纵向滚动条显示规则由 `ui-sizing.css` 统一维护：仅对直接包含单行表头的公共表格滚动容器，在支持 WebKit 滚动条伪元素的浏览器中使用公共表头高度作为原生纵向轨道顶部留白，并将该留白绘为表头背景色；无溢出不预留滚动条宽度。该规则不转换原生表格为 Flex/Grid，不重新测量列宽，也不改变现有 `colgroup`、`colspan`、横向滚动、排序或数据渲染。此修复仅约束可见滚动轨道，普通表格仍是原滚动容器和 sticky 表头；不能据此认定所有表格已经迁移至真正独立滚动的 `tbody`。已经独立滚动的表体和文件列表不重复应用轨道留白。空数据、加载和失败占位行沿用公共行尺寸；含授权按钮等多行内容时自然扩展。设备分组行也沿用 36px 数据行。AOA 命令列表保持紧凑单行网格，窄屏允许横向滚动；AOA 回放、表单布局、架构及工单键值说明（公共 `.ui-detail-table`）、正文表格和展开详情允许内容自适应，不能裁掉有效信息。

普通数据行状态统一由 `ui-sizing.css` 持有：默认行不主动填色，鼠标悬停使用 `--ui-row-hover-bg`，显式选择使用 `--ui-row-selected-bg`（选中优先于悬停），可聚焦行用内置 focus-visible 轮廓。业务仅维护 `aria-selected` 或现有复选状态 `.is-selected`，不得独立混合行背景色。默认详情预览不等于选择；磁盘审计再次激活同一行或按 Escape 可取消选择，筛选移除所选行时清理选择。保留有语义的分组表头、Markdown 正文、状态标签和通知定位边标，不将这些内容型组件强制改成选中行。不得改变公共表头、滚动机制或列宽。

桌面公共标题栏只允许 24 / 36 / 50px 三种基础高度；普通单行控件统一使用 24px。 紧凑表单容器 `.ui-form--dense` 的单行字段和普通行内按钮继承公共 24px 角色，动态插入同类控件无需再次声明高度；列表和看板显式紧凑操作在 560px 及以下按公共 40/44px 触控目标渲染。24px 用于全部桌面普通单行控件；36px 保留为工具栏、标题栏与表格布局轨道。触控目标、图标、装饰及实际多行内容不属于新增通用高度。禁止通过压缩字体或裁切实现固定高度。

## 按钮组外部间距

按钮组外部间距由 `ui-sizing.css` 中的 `--ui-button-group-gap: var(--ui-spacing-xs);`（4px）统一管理。公共 `.ui-action-group`（普通动作组）、`.ui-table-actions`（表格行内操作组，固定 `justify-content: flex-start` 左对齐）、`.ui-toolbar-actions`、`.ui-pagination` 及各工作区/弹框按钮组均复用 `var(--ui-button-group-gap)`；`.ui-segmented` 与连续 Tab 组内部保持 0px；筛选栏与区块间布局留白仍使用 `--ui-spacing-sm`（8px）。按钮边框盒之间的实际距离应与角色一致，不再通过子按钮 margin、业务专用 5/6/10px gap 或分辨率覆盖补偿，并由 `tests/test_ui_sizing_contract.py::test_public_action_group_spacing_has_distinct_roles` 回归守卫。保留 12px、16px 布局 Token、控件内部图文间距、分区留白以及为响应式布局所需的 auto margin。测试控制台的 ADB/VNC 行以公共间距计算按钮列宽，空间不足时沿用横向滚动，不缩小按钮间距。

## 表单注释与独立说明块间距

表单说明按层级分为两档，统一在 `ui-sizing.css` 中定义并由 `tests/test_ui_sizing_contract.py::test_field_help_spacing_uses_shared_token` 回归守卫：

- **A 类（单字段输入框正下方注释）**：统一使用 `--ui-field-help-gap: var(--ui-spacing-xs);`（4px），涵盖 `.tech-aligned-fields > .tech-field-card`（含登录弹框 `.tech-form-help`）、`.settings-field-row` 折行/单列、`.agent-access-field`、`#radar-settings-form label`、`.agent-question-field`、自动工坊 `label` 与 `.compact-stack > .field-status`、雷达 `main label` 及 Redmine `.setting-help` / `.redmine-field-hint`。
- **B 类（表单/输入框组下方独立说明块）**：统一使用 `--ui-form-note-gap: var(--ui-spacing-sm);`（8px），涵盖 `.modal-info-text`、`.modal-hint-text`、`.modal-ssh-info`、`.tech-notice`、`.config-section > small`、`.vpn-proxy-panel-section > .vpn-proxy-hint`、`.client-account-switch-help`、`.firmware-aoa-hint`、`.device-routing-notes`、`#tailscale-info-modal .tech-tailscale-help`、`#agent-sdk-edit-modal .sdk-edit-hint` 及集群 `.hint`。禁止在业务弹框或页面中再写局部 `2/3/5/6/10/12px` 覆写。

## 控件内部边距与对齐

普通单行文本、数字输入与单选下拉框使用 4px 文字起始内边距（不含边框与字形自身留白）。普通多行文本框左右内边距统一为 4px、上下 6px；多选列表保留 8px 水平内边距，知识正文等独立内容编辑区保留专用内容留白；带前置图标的搜索框为图标保留空间。原生单选下拉框保留浏览器菜单和键盘操作；旧原生样式扣除 Chromium 原生文字偏移 4px，支持 base-select 的浏览器直接使用 4px，不重复补偿。普通单行控件上下 padding 为 0，多行输入及原生多选列表为 6px，原生 size=1 单选框仍使用文字偏移补偿。状态及套件类型标签共享 24px 最小高度、2/6px 内距和 6px 圆角。普通按钮左右 10px，密集表格动作与预留状态按钮左右 6px，普通图文间距 6px，密集表格图文间距 3px。组合输入和按钮共用同一高度：普通组合和科技弹框组合均为 24px。AOA 命令行 20/22px 特殊角色保持原有几何。公共尺寸定义在 ui-sizing.css，公共控件行为由 form-controls.css、common-components.css、ui-foundations.css 维护；不应在业务模块重新声明普通控件内距。

旧式 modal-form-row 字段与科技弹框共用普通输入边距，不再在 modal.css 中重复定义；主机桌面/终端的原生下拉框共用单选文字偏移，返回/连接按钮图标间距只由父布局控制。保留非标准终端内容、复杂报告列表等内容型组件的必要内部布局。

普通独立页面单选高度选择器保持低优先级，分页组件仍由公共分页角色控制（桌面 24px，移动触控 40px）。覆盖率报告分别记录显式公共角色、仅继承公共范围、实际分页尺寸符合情况与未覆盖控件。

## 公共文字选中与复制规范

**普通文字默认允许选中复制，禁止选中必须具有明确的交互用途。**
公共 `theme.css` 负责文字选中语义及唯一 `::selection` 配色（复用 `--primary-strong` 和 `--text-on-accent`）。
页面标题、弹框标题、卡片标题、表格表头及数据、字段标签、提示、折叠标题、日志、源码正文和报告正文均允许原生选择与复制。
输入框及可编辑内容保留浏览器原生行为；文字选中与业务行选中、Tab 激活等状态完全独立。

禁止在 body、页面根容器、弹框、普通标题栏、表格、列表、普通阅读区及其通配后代上设置 `user-select: none`，也不得通过全局鼠标事件拦截原生选择。
仅允许具有明确交互用途的最小范围例外：拖拽手柄、正在调整尺寸的工作区、AOA 远程操作画面、复制按钮、源码及 Markdown 装饰性行号；终端由第三方组件自主管理选择。
不得为了修复个别页面使用全局 `user-select: text !important` 或增加业务专用选中颜色。
新增禁选例外须同步说明用途、限定选择器及补充回归证据。

架构门禁 `test_readable_text_selection_has_one_owner_and_narrow_exceptions` 检查第一方 CSS 和 HTML 中的静态声明。
浏览器验收必须使用真实鼠标拖选及 Selection 结果验证，不以脚本直接设置 Range 或仅检查 CSS 值替代真实交互；并确认关闭弹框、折叠操作、拖拽与远程终端行为不退化。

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

文件浏览工具栏采用公共 `.ui-file-toolbar`，套件身份、弹性目录导航、动态目录操作和固定搜索/常驻操作分区。完整绝对路径通过提示和复制提供，不重复占用工具栏。`GmsFileNavigation` 统一根据实际容器宽度折叠中间目录，保留根目录及当前目录，折叠菜单仍可跳转；调用者负责业务导航和权限校验。APK 源码及文件选择弹框共享只读路径展示与复制，不改变各自文件树、Worker、根目录及选择语义。桌面单行 36px、内部控件 24px、搜索框 240px（空间不足可收缩，窄屏允许换行），动态操作不挤动宽屏固定搜索区。

外部知识源和测试套件复用 `ui-foundations.css` 的 `.ui-workspace-stack`、`.ui-workspace-panel`、`.ui-workspace-toolbar-panel`、`.ui-workspace-content`。区块间距使用 `--ui-spacing-sm`（8px），面板使用统一边框、背景和 `--ui-radius-card`（6px）。所有桌面工作区搜索、筛选及操作栏统一使用 `.ui-workspace-toolbar--filter`：控件 24px，单行外框总高 36px（含边框），控件相对外框上下各 6px。自身带边框的工具栏使用 5px 上下内距；外层面板带边框时内行 34px、上下各 5px。取消独立紧凑变体，不再保留 42px 桌面筛选栏。普通非工具栏表单控件同样为 24px。移动端保留 40px 触控目标及自然换行，下载进度另行展示，不限制面板扩展。分栏内的紧凑工具栏总高 36px，内部控件 24px。公共顶部 Tab 与紧凑工具栏使用同一 36px 高度来源，普通页签宽度仍为 110px，窄屏操作区允许另起一行，不压缩字体或内部控件。可选进度或多行内容自然扩展。需要独立滚动的面板使用 `.ui-workspace-panel--scroll`。标准数据表滚动区若没有纵向溢出，不预留无用滚动条列：共享表格容器复用 `ui-foundations.css` 的 `scrollbar-gutter: auto`（仅匹配直接包含 `<table>` 的滚动容器）；实际溢出时仍显示原生滚动条，日志、侧栏等非表格区域不受影响。设备管理和用户管理继续保持各自原有的独立筛选栏与表格卡片；自动工坊的自动化任务和定时计划复用相同 `ui-panel-frame`、`ui-workspace-toolbar--filter` 和 `list-table-wrap`，筛选栏与表格之间沿用公共 8px 区块间距，不再嵌套重复外框。列数较多、记录较长且需要常驻表头的工作区使用 `ui-table--scroll-rows`：同一个语义表内由 `tbody` 拥有纵向滚动，`thead` 不参与滚动；表头及数据行共享业务列模板，横向滚动则由外层工作区承担。套件文件浏览的 `suite-file-table` 使用同样的滚动职责分离：文件行列表纵向滚动、外层同步横向滚动；滚动条不应从表头位置开始。可折叠详情（如磁盘产物分类证据和只读审计说明）继续复用公共右侧卡片，仅真实内容超出可用高度时显示辅助栏滚动条。各业务页面仅定义特殊列宽、内容布局和交互，不重复声明面板边框或纵向区块间距。同一多栏工作区的普通底部操作栏及状态栏使用 `.ui-workspace-toolbar.ui-workspace-footer`（36px，内部控件24px），多行详情放在底栏上方独立滚动，不改变底栏高度。私人助理、知识空间、测试套件和 APK 源码浏览的导航栏共用 `--ui-workspace-navigation-width`（250px）；知识空间使用两栏布局，左侧目录内切换搜索结果，右侧文档编辑区占用剩余宽度；Agent 执行栏比例独立保留。系统接口与安全审计共用 `.ui-workspace-grid--aside`：宽屏 305–350px，1350px 及以下 275–310px，1150px 及以下单列。

Redmine 的成熟案例（工单事实 / 成熟案例）与扫描记录同样复用公共侧栏列表、紧凑控件、工作区面板及 `workspace-resizer.html` / `workspace-resizer.js`。侧栏行按职责分为 `.ui-sidebar-heading`（标题）、`.ui-sidebar-controls`（视图切换或动作组）、`.ui-sidebar-search`（搜索输入）与 `.ui-sidebar-body`（列表），四类行共用同一紧凑内距，只在行内放一类内容。导航列表左右内距统一为 4px，公共侧栏滚动区只在内容实际溢出时占用滚动条空间；普通正文、日志滚动区可保留稳定占位；数据表按是否实际溢出处理，不预留无用的表头右侧空白。默认左列 250px，拖拽只修改当前工作区的临时宽度，双击恢复，刷新不持久化；900px 及以下堆叠并隐藏分隔条。

短文字动作预留 56px（刷新、查询及三个汉字状态），普通文字动作预留 72px；图标及长文字动作保留 82/92px。状态文字必须完整显示且不改变按钮几何。

### 公共右侧辅助栏

设备串口、系统接口、安全审计共用 `.ui-workspace-grid--aside` 与 `.ui-aside-stack`，卡片复用 `.ui-panel-frame.ui-aside-card`，标题复用 `.ui-panel-heading.ui-panel-heading--table`（36px），间距为 `--ui-spacing-sm`（8px），圆角 6px。普通辅助内容可复用 `.ui-aside-body`（8px 内距），图表、键值详情、日志及操作区保留必要内容布局；紧凑控件 24px。可选 `--fill` 卡片填充余量，`--scroll` 辅助列独立滚动；静态辅助栏用 `--tiles` 在 1150px 以下转三列、800px 以下单列。串口终端使用已有 persistent 分栏，850px 以下才堆叠，保留各会话、日志读取及终端输入逻辑。

设备串口、主机终端（含路由命令入口）和主机集群 SSH/ADB 终端使用唯一的 `web/static/js/terminal-runtime.js` 创建入口。字体族引用 `--ui-type-font-terminal`，字号 13px、字重 400/700、letterSpacing 0、lineHeight 1。业务模块保留自己的协议、输入权限、滚动缓冲、可见性与销毁逻辑，不直接构造 xterm 或 FitAddon。实机回归同时测量 ASCII 字符网格的实际字距，而非只比较 computed font-family。公共终端运行时集中处理 xterm 5.3 DOM 字宽缓存失效：可见性恢复、窗口聚焦/尺寸变化、字体加载和异常字距补偿触发可见状态下的重新测量，不重建终端或清空缓冲区；监听器随终端销毁。回归测试注入隐藏布局导致的零字宽缓存，并验证恢复后字距及原始日志保留。终端使用公共 `.ui-terminal-content` 外框（8px 内距）和 `.ui-terminal-mount` 内层（无 padding/border）。xterm FitAddon 以实际内层尺寸计算字符列数及行数，并保留滚动条宽度；不得直接挂载到有内距的外框。验收检查字符网格右边界不超过滚动视口内容区，底边界不超过挂载区。

## 设计边界

1. **保持单行**：单行标题、表格单元格及按钮标签不得折行。
   优先采用 `white-space: nowrap`、局部 `overflow-x: auto`、合理列宽和
   `text-overflow: ellipsis`；不能通过缩小字号压缩内容。
2. **同角色同高度**：同一行的普通搜索输入、过滤下拉和动作按钮在桌面使用 24px。560px 及以下，公共筛选栏普通控件使用 40px，危险操作使用 44px。
   紧凑分栏工具区使用 `.ui-workspace-toolbar` 和 `.ui-workspace-control`，统一 36px 单行栏及 24px 控件；窄屏允许工具栏内容换行扩展。
   Shell 页头统一 24px 布局高度、24px 文字行高；动作区参与正常布局并底部对齐。普通右上角按钮、单选下拉及分段页签的下边框与正文外围框的上边框共享同一个 1px 绘制区域，边框起始坐标差为 0px；正文表面同步从该坐标开始，不另设空隙或页面级位置补偿。自带边框的内容面沿用相同起点；测试工作台保留自身布局。窄屏动作区可横向滚动；APK 双行页头使用文字行高、公共间距和控件高度之和。
3. **卡片内容优先**：用户、设备、审计、系统接口、自动工坊、主机集群、Redmine、Gerrit 看板的顶部 KPI 与报告分析、APK 分析的紧凑上传/状态卡片统一 80px。
   大量数据/趋势图的卡片由内容决定高度；70px 紧凑 KPI 只供显式独立小卡片选用。例外基于组件角色，不能根据页面
   空间随意改字号或另造尺寸值。
4. **特殊工作区**：xterm、VNC、AOA、日志、固件拖拽上传、长表单/复杂弹框，
   可根据功能采用独立尺寸或内容自适应，但普通表单控件应使用共享角色。
5. **响应式**：遵循移动端 40/44px 最小触控高度、折行断点和
   页面宽度约束。单行表格允许**表格容器**横向滚动，不能让整个 shell 横溢。

## 合理例外与禁止操作

- **AOA 录制/标定 720p**：命令行内 20/22px 操作保留特殊尺寸；普通配置与操作控件共用 24px 紧凑控件角色。变更必须检验 720p 布局及命令回放可用。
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

普通 KPI 卡片和分析工作台紧凑上传/状态卡片直接引用同一 `--ui-top-card-height: 80px`，不保留旧高度别名。普通 KPI 卡片共用 80px 高度、6px 圆角及主题面板边框，网格间距使用 `--ui-spacing-sm`（8px）。晨报六项指标使用公共紧凑卡片 `.ui-kpi-card--compact`（最小高度 70px），列数由业务页面决定。图标式卡片由 `ui-foundations.css` 提供共同结构，桌面图标容器 42×42px、图标 25×25px；窄屏使用共同的紧凑尺寸。Redmine/Gerrit 居中计数卡、自动工坊纵向统计卡保留各自内容角色，业务网格列数及状态颜色不强制相同。报告分析的横向统计条使用公共 `.ui-detail-strip`、`.ui-detail-pair--compact` 和 36px 工具栏，键值卡片及操作按钮采用24px紧凑角色；仅保留业务字段宽度和状态颜色。

普通输入框、下拉框和表单行使用 24px 控件角色；明确的组合输入及其操作按钮使用 24px 紧凑角色。普通卡片使用 6px 圆角。普通空状态及日志工具栏复用 `ui-foundations.css`；日志内容滚动、特定工具的操作顺序仍由模块管理。

Redmine/Gerrit 通过 `ui-dashboard` 共用普通按钮、输入/选择框及页头筛选布局。普通控件和紧凑筛选均为 24px，移动端触控要求保留。分页采用 `ui-pagination`，页码控件 24px，`ui-pagination-footer` 管理页大小选择框；表格操作组采用 `ui-table-actions`，可通过修饰类指定右对齐。弹框共用科技风底部按钮布局，特定业务宽度及文件浏览、复杂内容布局仍独立。

文本型表格状态标签需要限制列内宽度时，复用 `.ui-status--bounded` 并提供完整 `title`；不改变带图标标签布局。测试套件桌面文件类型列 100px、大小列 80px，无有效扩展名的文件显示“文件”，窄屏类型标签可省略但不得覆盖相邻列。状态标签统一使用 `.ui-status` 和语义色角色（`is-success`、`is-warning`、`is-danger`、`is-info`、`is-accent`），业务状态和值保持原样。普通空状态使用 `.ui-empty-state`，行内提示使用 `ui-empty-state--inline`，表格空态保留单个跨列单元格。日志工具栏、操作组、内容滚动分别使用 `.ui-log-toolbar`、`.ui-log-actions`、`.ui-log-content`；xterm 及日志操作权限不变。报告行操作允许按列宽换行，按钮标签本身不换行。

Runner 的页面清单测试输出 `table-inventory.json`、`component-inventory.json` 和各页面截图；控件采样用于核对字体、尺寸、圆角和滚动，不能替代实测结果审查。

普通卡片可复用 `.ui-card`（6px 圆角、公共边框、背景、12px 内边距），模块只定义必要的内容布局。`.ui-file-preview` 复用滚动边界但保持源代码缩进与横向阅读；日志采用独立换行角色。普通、紧凑和行内空状态使用公共角色。字体规则仍只在 typography/ 中定义。

CSS 引用扫描生成 `css-reference-inventory.json`，包含孤立字面选择器候选、同文本重复规则候选和内联按钮样式候选。该清单不等于死代码结论：动态类名、媒体查询、主题及状态依赖必须结合运行时证据复核。

CSS 引用审核同时记录媒体查询/容器查询上下文与动态类名前缀，不将动画关键帧、不同断点或 `log-${type}` 等生成类当作可直接删除的重复定义。扫描报告附带公共组件的源码引用文件；运行时 `component-role-coverage.json` 记录每个实际页面及分辨率采样到的公共角色。未激活的 Tab、未打开的弹框与无数据状态之外的动态内容仍须通过相应专项用例验证。

普通独立工作区使用 `ui-standalone-controls` 与 Shell 字段共用基础表单外观；紧凑工具栏和 AOA 专用控件继续使用对应尺寸角色。`ui-segmented` 同时用于标题级视图切换和同一业务上下文的连续操作按钮组：组内零间距、零独立圆角、单条分隔线，组外保留公共圆角和边框；操作组使用 role="group"，不冒用 Tab 选中语义，危险操作保留文字语义色。独立筛选字段与不同业务操作组不强行合并。`workspace-header--content` 用于内容区 Tab（包括 APK 的 Manifest，固定视图 Tab 均为 110px）。状态字体由 typography 共享语义规则管理，业务颜色仍由各模块提供。测试启停按钮固定宽度 90px，开始、启动中、停止及停止中保持等宽。

Redmine 与 Gerrit 共用趋势网格、范围设置按钮、条形图及部门数据表样式。图表数据、查询参数和表格列宽由各模块管理。

测试界面设备区固定三行：24px 卡片、4px 行间距、4px 容器内边距（公共 `--ui-spacing-xs`）和 1px 边框，总高 90px。滚动区位于内边距以内，第四行不会在初始状态露出；设备数量变化不影响日志工作区高度。

六个导航工作区（私人助理、知识空间、测试套件、APK 源码浏览、Redmine 成熟案例及扫描记录）共用 `.ui-workspace-grid--navigation` 的首列尺寸；私人助理仅声明右侧两列比例。所有 Shell 导航 iframe 由外层统一提供水平及底部页面边距，独立打开仍保留标准页面边距。桌面几何验收比较同一 Shell 内六个左列的实际宽度和屏幕坐标。

紧凑标题栏（包括主机桌面、主机终端和知识空间编辑区）的 36px 为实际边框盒高度，24px 控件上下各 6px；分隔线使用不占布局空间的内阴影。公共导航面板首行顶部描边同样由首行绘制，避免额外 1px 实体边框使 Shell 与 iframe 顶栏错位。桌面 Chromium 验收比较实际边框盒高度、顶部/底部坐标及按钮垂直位置，固定尺寸及同一渲染环境下公共对齐坐标严格相等（0 CSS px 容差），直接比较实际 DOMRect 数值，不取整、不四舍五入。动态百分比列宽、文本字形测量、真实指针拖动及响应式内容溢出仍按其布局语义和约束验收，不强制整数坐标。

报告管理使用公共列表表头内绘分隔线，与工作区首行的36px上下边界严格对齐；主机工作区不再使用独立34px弹框字段高度。知识空间编辑器自身即为公共面板，避免嵌套容器使首行边框规则失效。
公共 Shell 列表表头分隔线由 `common.css` 的共享表头规则唯一绘制：1px 内阴影、实体下边框为 0；用户、报告、安全审计等列表不得再叠加实体下边框。表体原有行分隔线保持不变。

### 常用工具与常用网址

两个入口使用同一 `tools-page-body.html`、`toolsRenderCategorySection`、`toolsRenderToolCard` 和 `toolsRenderEditDeleteActions`。分类标题使用 36px 工作区工具栏，内部操作及添加分类按钮使用 24px 控件角色。卡片网格列宽与操作槽位不受业务内容或可选下载/扫描按钮数量影响；没有相应业务操作时不生成空按钮。页面内滚动区与固定底栏共享相同滚动条占位。对同一数据夹具通过两个实际渲染入口比较卡片、图标、标题、分类操作及编辑删除按钮的完整矩形，桌面和移动端同角色几何偏差为 0px。

APK 结果工作区使用公共 stack / panel / navigation grid / resizer，默认左列 250px，拖拽临时生效、双击及 Home 恢复，方向键每次调整 16px，900px 及以下采用公共堆叠布局。三个结果 Tab 使用 36×110px；内部文件 Tab 保留文件名自适应宽度、公共 36px 高度及激活底线，支持左右、Home/End、Delete 关闭。公共 workspace-tabs.js 统一可见、可用页签的键盘导航，保留业务激活回调及架构页的原有面板快捷键。Manifest 原始 XML 与源码共用 ui-file-preview；APK 特有的符号跳转和行定位保留在业务层。禁止恢复 APK 专用拖拽、宽度持久化、固定剩余高度或独立 Grid 规则。

报告分析失败用例工作区与 APK、私人助理、知识空间复用公共导航网格与临时拖拽组件：默认250px、方向键每次16px、双击或 Home 恢复、不持久化；无详情时单列铺满并隐藏拖拽手柄。900px及以下复用公共堆叠布局。APK 顶部 Tab 不混用筛选按钮类，文件 Tab 和源码树首行共享边框盒起点；固定标题高度和顶部控件偏移使用 0 CSS px 断言。

顶部卡片 80px 只控制常规 KPI 及分析工作台紧凑上传/状态角色，不改变空上传区域（200～290px）、70px 紧凑 KPI、趋势图或普通内容卡片。公共 KPI 和分析状态卡片纵向内距使用 `--ui-spacing-sm`（8px），字体、图标和横向业务布局不变；桌面等高验收使用实际 CSS 像素 80px，分析双卡片首行对齐偏差为 0px。

APK Manifest 元数据（包名、版本、SDK、可选启动 Activity）复用公共 `ui-panel-frame ui-workspace-toolbar` 与 `ui-detail-strip` / `ui-detail-pair--compact`：外框 36px、键值项 24px、上下各 6px（含边框），与结果 Tab、XML 标题栏和报告统计栏同高。公共 `ui-detail-strip--fill` 按内容横向扩展并滚动，不截断长包名或 Activity，不新增 APK 专属高度规则。

### 业务高度所有权

主机桌面/终端的动态主机选择框显式复用 `ui-control ui-control--dense`，AOA 普通配置使用已有公共角色，测试工作台普通操作按钮沿用公共按钮几何；业务样式只保留列宽及排列。Agent 权限复选框与 AOA 普通复选框继承公共 16px 标记。设备部署审核独立页面直接操作按钮在窄屏复用公共 40/44px 触控目标，不再由业务 CSS 定义。AOA 命令行 20/22px 特例不能机械删除。雷达设置表单使用 `ui-form--touch`，在 560px 及以下复用既有 40px 触控 Token；桌面仍为 24px，原生选择标记仍为 16px。单主机标题栏的刷新按钮复用 `ui-icon-button ui-icon-button--dense`，预渲染占位及状态槽使用既有 Token；设备分组复选框也复用公共标记尺寸。

全仓候选清单由 `tests/test_ui_sizing_contract.py` 的 `test_tracked_ui_height_inventory` 在完整 Git checkout 中生成，使用 `GMS_UI_HEIGHT_INVENTORY` 指定 JSON 输出路径。该清单包含 CSS、内联样式及动态 DOM 高度赋值的候选，不能把所有候选直接视为违规；必须按普通控件、结构容器、特殊组件和动态内容分类复核。On-prem UI 几何工作流归档该清单。

主机集群与 GMS 更新雷达独立页面复用现有 `ui-form--touch` 角色：普通控件在 560px 及以下使用 40px 触控高度（危险操作 44px），大于 560px 使用 24px。页签、图标按钮、分页、原生选择标记继续由各自公共组件管理；雷达原 700px 布局断点只控制布局，不再决定控件高度。

### 原生选择控件

Checkbox / Radio 的可视标记统一为 `--ui-choice-size`（16px）；标签点击区使用 `.ui-choice-row` 与 `--ui-choice-target-height`（桌面 24px，移动端 40px）。普通筛选工具栏不得把原生选择标记拉伸到输入框高度。复用标签本身的原生点击、选中与键盘语义，不另建模拟 Checkbox。

### 公共设备选择器显示契约

普通单设备下拉统一使用原生 `select.ui-device-select`、`GmsUi.deviceOption` 与 `GmsUi.replaceSelectOptions`。收起时仅显示 SN，SN 超长时省略；展开选项显示 SN、已上报的型号、Android 版本及必要的身份/可用性说明，完整信息同时作为悬停提示。真实 option.value、Worker 归属、选项禁用、空选项及设备未枚举时的保留行为不得为显示而改变。Chromium 公共 base-select 使用 selectedcontent 克隆，不新增模拟下拉或事件监听；不支持该浏览器能力时保留原生完整选项和键盘行为。Worker、配置、套件等非设备下拉以及 USB/IP、ADB Proxy、设备卡片和多选列表不适用收起单 SN 规则。多设备收起摘要保留已选数量语义。

## 公共颜色架构：普通字段边框与交互状态

`theme.css` 是颜色 Token 的唯一所有者，`form-controls.css` 是普通输入框、下拉框、多行文本框、搜索框及行内文件上传框的边框和交互颜色所有者。业务模块只保留布局、宽度、必要的业务状态，不再声明普通字段默认边框或独立焦点外圈。

| 状态 | 四边统一颜色 |
| --- | --- |
| 普通 | `--border-color`（#353540） |
| 悬停 | `--border-light`（#4a4a58） |
| 聚焦 / 键盘聚焦 | `--primary-color`（#8b74e8） |
| 文件拖入 | `--primary-color` |
| 显式错误（aria-invalid=true） | `--danger-color` |
| 系统高对比度偏好（prefers-contrast: more） | 默认、悬停为 `--ui-field-border-visible`（#6b6b73）；聚焦、拖入和错误保留语义色 |

普通模式四边同色，不允许单边高亮、默认发光或独立边框覆盖。低亮度装饰边框本身不满足 3:1；正常模式必须有清晰可见的字段标签、提示、内容或其他识别方式，不能仅依赖低对比度边框。对仅凭边界识别的控件需要另外核验并完善。系统高对比度偏好下保留完整 3:1 识别边框，不改变原有数值阈值。系统强制颜色模式沿用浏览器原生适配。以上不等同于已经完成全系统 WCAG 合规验收。参考 WCAG 2.2 SC 1.4.11：https://www.w3.org/WAI/WCAG22/Understanding/non-text-contrast.html。

必填但尚未操作的空字段不能自动显示错误色；键盘焦点保留与边框重合的 1px 轮廓。悬停不得变成紫色焦点。上传进度语义状态和专用交互部件保留原业务表现。

测试同时验证普通模式四边同色、公共样式唯一所有权、hover、focus、blur、drag-over、显式错误状态及真实浏览器高对比度偏好下的四边识别色。保留已有文字、焦点及高对比度数值阈值、几何、可达性和其他架构门禁。

## 公共滚动条规范

- `ui-sizing.css` 是 Shell 与本地 iframe 唯一的滚动条视觉入口。普通滚动条纵向宽度、横向高度均为 8px，滑块圆角 4px，轨道/滑块/悬停分别使用 `--darker-bg`、`--border-color`、`--text-muted`。不支持 WebKit 伪元素的引擎使用原生 thin 与相同色彩语义，不承诺其原生像素宽度或圆角。
- 普通内容、导航列表和表格仅实际溢出时占用滚动槽。`ui-scroll--stable` 仅用于日志、成对表头/表体、页脚对齐等需要保持宽度的区域；公共固定尺寸弹框及独立正文面板由 modal.css 管理其稳定槽。不要在业务 CSS 重写 scrollbar-width、scrollbar-color、scrollbar-gutter 或滚动条伪元素。
- 左侧全局导航保留 4px、悬停/键盘焦点显示的特例；顶部 Tab、操作条中的横向导航及紧凑详情条保留可滚动但不绘制轨道的特例。外部 GMS 助手上游、noVNC、xterm 等第三方运行时的内部渲染不通过注入业务 CSS 改写。
- 普通表格保留原生语义和既有固定表头；纵向轨道从公共表头高度下缘开始，表头处只绘制表头颜色；独立表体、文件列表和 AOA 的滚动区域位于表头下方。标题、Tab、操作栏不承担文档纵向滚动。
- 架构门禁：`tests/architecture/test_scrollbar_contract.py`。浏览器门禁：`tests/runtime_ui/test_workspace_tabs.py`，使用 Shell 和本地文档已加载的真实 CSS 检查普通滚动条尺寸/颜色、短内容无预留、稳定槽角色及双向滚动；同时保留各业务页面表头和顶部工具栏几何回归。

### 数据表格内容垂直对齐

普通原生表格由公共 `vertical-align: middle` 对齐；Grid 滚动表格由公共 `align-content: center` 对齐完整单元格内部内容；AOA 命令列表及测试套件文件行由同一公共 `align-items: center` 规则对齐。不得用局部 padding 或固定 line-height 模拟垂直居中。普通数据行/表头保持 36px，普通操作控件复用 24px；AOA 的紧凑行高、多行内容自然增长、窄屏触控尺寸和叙述型/详情/表单表格保留明确的语义特例。验收使用真实 Chromium DOM 坐标：文字范围考虑字体度量（中心偏差不超过 3px），控件和文本不得越出单元格；动态刷新后重复检查。业务只保留列宽、横向对齐、内容及交互。

## 第一方浏览器资源版本规范

业务源码只声明资源路径，不保存 `?v=...`。Shell 模板、Controller 本地 iframe 及 CSS 响应统一由 `foundation/browser_assets.py` 派生资源内容摘要；公共 CSS 的绝对路径 import 和 url 依赖参与摘要计算。生产部署在进程生命周期内缓存已计算摘要，更新部署需要重启；开发模式根据内容重新计算。未携带版本的静态资源（包括动态 JS 加载）必须重新验证缓存；业务专用白名单资源路由沿用 no-store / no-cache，不通过任意文件路径暴露资产。带版本的 URL 仅短期缓存，不宣称历史版本字节长期不可变。第三方上游 iframe 的资源策略由上游负责。

维护命令 `python tools/scripts/maintenance/asset_revisions.py --check` 禁止源码固定缓存标签；`--write` 只清除历史标签，不再写回版本号。Agent 发布版本与浏览器内容摘要相互独立，见 `agent/gms-remote-test/package.yaml`。


### 公共服务器文件选择

固件与 GSI 烧写使用同一个 `burn.html` 模板，镜像输入、AOA 下拉和启动等待均采用 `ui-control ui-control--dense`。服务器文件选择沿用 `file-browser.html` 和 `file-browser.js`，Controller、Worker、共享固件、原始报告和工具清单复用目录请求生命周期与列表选择契约；已有接口及权限边界不变。文件表格复用 `ui-table--scroll-rows`，表体独立滚动，业务仅声明可选类型；当前目录筛选不发起请求。选中项使用公共 aria-selected 行样式，失效或不可选项禁用确认。工具清单保留稳定 tool_id。未经迁移的嵌入式业务目录选择器另行核查，不把完整文件管理工作区当作轻量选择器重建。

各业务通过 `openServerFileBrowser` 提供模式、目标字段、初始路径、主机及回调，不再直接初始化弹框状态。选择成功后，在账号隔离的私有会话存储中按用途及主机记录目录；报告、共享固件尊重显式初始路径。关闭、切换主机及新的目录读取均取消前一个浏览上下文。ATS 原始报告保留可输入 datalist 交互和套件归属验证，不是另一套弹框。

文件选择列表显示普通文件的实际字节大小及文件/目录修改时间，兼容 `modified` 与 `mtime` 秒级 Unix 时间戳。目录大小明确显示「未统计」，不以目录 inode 大小冒充递归容量，也不在打开目录时触发全树扫描。

公共服务器文件浏览器 XL 档下的名称、大小、修改时间按约 60% / 15% / 25% 分配可用宽度，普通视口保留元数据列最小宽度，窄屏继续使用原有紧凑列宽。名称左对齐，大小及时间右对齐，表头与数据共用公共列轨道；不改变全局表格尺寸 Token。

### 自动工坊四步骤任务向导

任务向导中的普通单行输入框和单选下拉框（包括动态生成的 Gerrit 仓库候选、编译环境变量及固件/Wi-Fi 阶段重试字段）统一声明 `ui-control ui-control--dense`，高度由公共 `--ui-control-height-dense` 派生（24px）。编译来源及 Lunch Target 表单网格复用同一高度轨道，不保留 36px 空槽。复选框、隐藏字段、文件上传、可多行控件与其他独立弹框不变；执行步骤仅显示确认及预检摘要。禁止新增 ATS 专用控件高度或覆盖全局普通表单规范。浏览器门禁检查静态与动态字段、步骤切换及多分辨率下的实际高度。


## 公共操作确认内容

`showConfirmDialog(title, message, onConfirm, onCancel)` 与 `GmsDialogs.confirm(title, message)` 接受同一结构化确认内容：`message`（可选导语）、`sections: [{title, fields: [{label, value, fullWidth}]}]`、`risks: string[]`、`confirmLabel`、`danger`（默认 true）。业务仅提供实际执行参数，不拼接 HTML 或添加业务 CSS。公共渲染器使用 DOM textContent，双列摘要采用 modal-m（620px），窄屏自动单列，长字段整行换行，仅风险区使用危险文字色；既有短文本调用保留 modal-s（500px）及原有危险语义、确认按钮与关闭生命周期。所有授权、预检凭据、设备锁和执行行为仍由原业务负责。禁止依据展示文案自动推断风险或改变授权逻辑。

固件/GSI 参数表单复用 `ui-confirm-risk` 风险内容角色：一般烧写警告用公共 `tech-notice--warning`，擦除 Flash 或 GSI 分区操作用 `tech-danger-message`；原烧写、预检、提权及提交时参数复验保持不变。管理员验证是独立身份凭证流程，不将其改造成普通确认弹框；当前操作说明通过只读值正确显示，不增加额外确认层。

### 按钮间距实测证据

现有 Shell 页面、独立工作区及弹框矩阵统一复用 `BUTTON_GAP_INVENTORY`。每个状态记录 `buttonGapInventory`：父容器定位、角色、computed gap、相邻按钮 DOMRect、外边距、实际距离、分布式对齐、隐藏控件数以及距离分布。实际距离与角色要求分别记录，允许 0.5px 亚像素误差；换行、非角色组及分布对齐单独记录，不视为通过。静态 Shell 激活没有加载的 iframe、未打开的动态弹框或未填充的列表不能算作实测覆盖。沿用现有 JSON 和弹框矩阵产物，不新增 UI Token 或生产组件。

### 专项工作区布局与视口验收

- Agent 工作区使用会话、对话和执行步骤三栏布局，由 `web/static/css/workspace-panels.css` 管理。
- 设备管理使用统计卡、筛选和紧凑列表，由 `web/static/css/device-inventory.css` 管理。
- 其他工作区使用 `web/static/css/other-workspaces.css` 的 `.page-ui-rework` 规则，不覆盖 Agent、设备管理及 AOA 内部布局。
- 主题使用 `web/static/css/theme.css`；字体和尺寸遵循全局规范。验收覆盖 390×844、1440×960、1920×1080 视口，并运行 `tests/runtime_ui/test_ui_foundations.py` 验证事件绑定、导航、权限与控件可达性。
