# Rockchip Android 包名注册开发指南

文件标识：RK-KF-YF-E83

发布版本：V1.0.0

日期：2026-10-22

文件密级：□绝密   □秘密   □内部资料   ■公开

**免责声明**

本文档按“现状”提供，瑞芯微电子股份有限公司（“本公司”，下同）不对本文档的任何陈述、信息和内容的准确性、可靠性、完整性、适销性、特定目的性和非侵权性提供任何明示或暗示的声明或保证。本文档仅作为使用指导的参考。

由于产品版本升级或其他原因，本文档将可能在未经任何通知的情况下，不定期进行更新或修改。

**商标声明**

“Rockchip”、“瑞芯微”、“瑞芯”均为本公司的注册商标，归本公司所有。

本文档可能提及的其他所有注册商标或商标，由其各自拥有者所有。

**版权所有 © 2026 瑞芯微电子股份有限公司**

超越合理使用范畴，非经本公司书面许可，任何单位和个人不得擅自摘抄、复制本文档内容的部分或全部，并不得以任何形式传播。

瑞芯微电子股份有限公司

Rockchip Electronics Co., Ltd.

地址：福建省福州市铜盘路软件园A区18号

网址：[www.rock-chips.com](https://www.rock-chips.com)

客户服务电话：+86-4007-700-590

客户服务传真：+86-591-83951833

客户服务邮箱：[fae@rock-chips.com](mailto:fae@rock-chips.com)

---

**概述**

本指南以企业 Android Developer Console（ADC）账号为例，说明项目从 Apex/Firmware 签名替换、固件构建与 BTS 扫描，到处理 `ADV: Unregistered Package`、导出并核对注册 CSV、向 Partner IssueTracker 提单注册及回执复扫的操作流程。

**产品版本**

| **软件平台** | **适用范围** |
| ------------ | ------------ |
| Android 14～17 | 集成提供 `rksignature_csv` 和 `rksignature_verify` 的仓库 `vendor/gms_tools` |

**读者对象**

本文档主要适用于以下人员：

- Android 系统开发工程师
- GMS 认证工程师

**修订记录**

| **版本号** | **作者** | **修改日期** | **修改说明** |
| ------ | ---- | -------- | -------- |
| V1.0.0 | 黄超群 | 2026-10-22 | 介绍 BTS 未注册包的注册审批流程 |

文档问题反馈：chaoqun.huang@rock-chips.com

---

**目录**

[TOC]

---

## 名词解释

| 名词 | 说明 |
| ---- | ---- |
| BTS | Build Test Suite，GMS 固件扫描平台；Export Data 用于导出扫描问题条目 |
| ADV | Android Developer Verification，Android 开发者验证 |
| ADC / Console | Android Developer Console，用于开发者身份验证及包名注册；本文单独使用 Console 时指 ADC |
| developer-id | ADC 账号的 19 位 Account ID，用于注册 CSV 文件命名；选择已注册账号，在 Identity 页面查看，见[获取步骤](#在-adc-查看-developer-id) |
| D-U-N-S | D&B 分配的 9 位企业标识，用于核对开户法律实体，与 Account ID、统一社会信用代码不同；见[主体核对与申请](#d-u-n-s-主体核对与申请) |
| APK / Apex / CAPEX | Android 应用包 / 系统模块容器 / 压缩 APEX；注册核对使用 X.509 签名证书，本地注册核对不检查 payload AVB 密钥 |
| 证书 SHA-256 | 签名证书指纹，去除可选的字节间冒号后为 64 个十六进制字符；从[最终包签名验证](#手工检查单个最终包)结果取得 |
| 包名/证书配对 | 应用包名与签名证书 SHA-256 的组合，同包不同证书分别处理 |
| verification string / snippet | 当前控制台提供的验证字符串，原样用于[制作私钥所有权验证 APK](#制作所有权验证-apk) |

## 问题含义与处理顺序

BTS 的 `ADV: Unregistered Package` 表示扫描结果将某个“包名 + 签名证书 SHA-256”配对列为未注册项。处理时要核对报告版本、最终文件和注册状态；不能只注册包名，也不能看到报错就直接替换签名或将所有条目提交到本方账号。

本指南按以下顺序操作：

| 步骤 | 要做什么 | 完成后取得什么 |
| --- | --- | --- |
| 1 替换签名 | 执行 `rksignature_all` 替换 Apex/Firmware 签名 | 新的源码密钥和公开证书 |
| 2 构建扫描 | 完整构建固件，执行 `rkbuild_mkbts` 生成 BTS 包并上传扫描 | 最终固件和扫描结果 |
| 3 导出报告 | 通过 Export Data 导出 BTS 报告，确认 ADV 报错包及处理责任 | 原始报告和逐包处理结论 |
| 4 准备账号 | 完成 ADC 账号要求，取得 developer-id；账号可提前申请 | 用于申请注册的账号ID |
| 5 导出 CSV | 执行 `rksignature_csv` 获取源码签名证书 SHA-256，审核导出范围 | 待申请的两列注册 CSV |
| 6 核对签名 | 用扫描版本的最终 APK/Apex/CAPEX 核对 CSV 中的全部配对 | 本次核对通过的报告 |
| 7 申请注册 | 在 Partner IssueTracker 按模板提单，并上传本工单 CSV | 工单和对应 CSV 附件 |
| 8 回执复扫 | 按工单回执逐条确认注册结果，复扫对应最终固件 | 相关未注册项已消除 |

Assisted Package Registration 路径需要 Partner IssueTracker 组件访问权限，账号和配对资格由 Google 审核。无此权限、使用 ADC 手工注册流程的客户，在确认问题、账号和最终签名后，按 [ADC 手工注册](#附录-a-adc-手工注册与所有权验证)办理，跳过 CSV 导出和 Partner IssueTracker 提单。

**本项目认证前的 Apex/Firmware 签名替换沿用既有 GMS 流程；报告导出、CSV 核对和注册阶段保持该套密钥不变。** 已完成签名替换、完整构建和 BTS 扫描的同版固件，直接从[导出报告](#下载并确认本次报告)继续，工具导出 CSV 成功、本地核对通过、Partner IssueTracker 提交成功，都不等于 Android Package 已完成注册，具体以 Google 审批为准。

## 换签、构建与 BTS 扫描

### 加载产品环境并替换签名

AOSP 要求公开发布的系统使用自行保管的 release keys，替换公开的 test keys。[AOSP 发行签名说明](https://source.android.com/docs/core/ota/sign_builds#release-keys)

本项目进入 GMS 认证流程前，先按既有要求完成 Apex/Firmware 换签。开始前按项目要求保存已有出货密钥；以下以 Android 17 RK3588 为例，`lunch` 使用实际产品目标：

```bash
source build/envsetup.sh
lunch rk3588_a17-cp2a-user
rksignature_all
```

若命令尚未加载，先执行 `source vendor/gms_tools/vendorsetup.sh`。首次运行按提示配置证书主体（国家、省、市、公司、邮箱），保存在工具目录的 `.rksignature_config`，再输入密钥口令（直接回车表示不加密密钥）。`rksignature_all` 生成 / 替换工具预定义的源码密钥，不导出注册 CSV，随后通过完整构建生成使用这些密钥签名的固件。命令覆盖范围见[工具使用说明](#附录-b-rksignature-工具使用说明)。

同一项目已完成签名初始化时，确认沿用本次正式密钥；后续重复构建、扫描、导出 CSV 或申请注册均保留该套密钥。

### 完整构建并上传 BTS

换签成功后完整构建，产品与板型按实际项目替换：

```bash
make clean && ./build.sh -UCKApud rk3588-evb1-lp4-v10 && rkbuild_mkbts
```

上面命令最后执行 `rkbuild_mkbts` 生成 BTS 包，随后上传 BTS 网站并等待扫描完成（预计约 6 小时，具体以 BTS 实际进度为准）。记录完整 build fingerprint 和本次扫描记录；后续使用这次扫描报告、对应源码证书及最终文件，不混用历史固件或其他产品版本。

## 确认扫描报告与注册责任

### 下载并确认本次报告

在 BTS 打开本次固件的构建详情，确认 build fingerprint 和扫描版本，点击 **Export Data** 下载原始报告 `*_export.csv`。后续导出工具只处理 `ADV: Unregistered Package` 条目。

| 需要保存 | 内容 |
| --- | --- |
| 固件与扫描记录 | 产品、构建类型、完整 build fingerprint、报告 ID/链接及扫描时间 |
| ADV 条目 | 每条包名、报告中的证书指纹、文件路径/分区（若提供）及原始状态 |
| 处理结论 | 保留、移除、转交签名方或确认豁免的结论及依据，记入现有项目工单或报告备注 |

> 图示：BTS 未注册配对问题示意（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/BTS_Unregistered_Package_Example.png`，请以原版文档图示为准。）

*图 1｜未注册配对示意，非真实 BTS 报告；摘要不可照抄。*

报告中的“包名 + 指纹”用于逐项追溯，同包不同证书分别处理。导出工具会从当前源码公开证书重新计算指纹；若与报告不同，必须先查明是否换签、版本不符或源码映射有误，不能直接用新 CSV 代表原扫描固件。

### 按最终签名确定处理责任

先由产品/研发确认组件是否随最终固件出货，再由签名负责人根据最终文件的证书及项目签名配置确认签名方。证书 Subject、证书文件名、包名前缀和源码来源都不能单独证明注册责任。适用规则依据 Google OEM/ODM ADV SOP 和 [MBA 注册要求](https://docs.partner.android.com/gms/policies/domains/mba#android-developer-verification)。

按以下顺序处理本次报告中的每条配对：

| 判断顺序 | 处理方式 | 确认人 |
| --- | --- | --- |
| 1 产品是否保留该组件 | 不保留：修改产品配置、重新构建，并确认最终固件已移除；保留：继续判断签名责任 | 产品/研发负责人 |
| 2 是否使用本次固件的平台签名证书 | 平台密钥签名的预装应用按 SOP 确认注册豁免；保留证书比对依据。其他签名继续下一步 | 签名/认证负责人 |
| 3 是否由本方签名 | 本方签名且应注册的保留项，纳入本方 ADC 账号的注册申请，包含本方签名的 AOSP 和 overlay | 签名/注册负责人 |
| 4 是否由第三方签名 | Google、SoC 或其他提供方签名的包，由对应签名方完成注册；项目方跟进结果。已改由本方重签时，按第 3 项处理 | 提供方与项目负责人 |

平台密钥豁免须比较**最终应用证书与本次固件平台证书**，不能因为证书文件名含 `platform` 就排除。BTS 仍点名时，核对版本和适用条件，并向处理人提供依据确认。

**“包名 + 证书”是注册与核对单位，但注册资格仍受跨开发者的同包名规则约束。** 不同客户的证书须分别申请，不能借用他人的注册结果；资格按 [Google 规则](https://developer.android.com/developer-verification/guides/developer-console-api#key-eligibility-rules)审核，见[多客户处理](#同包名由多个客户分别签名)。

测试/调试、虚拟 HAL 等组件先确认产品依赖和最终 APK 的 `testOnly` / `debuggable`，再决定保留或移除；保留项仍按上表判断注册责任。`review-packages.txt` 提供这类审查线索，不能据此自动删除组件。

版本、用途或签名方尚未确认的条目先查清再申请。从 CSV 排除条目不会移除固件组件，也不代表该问题已解决。

## ADC 账号准备与注册

注册账号应属于实际负责签名和注册的主体。已有 ADC 账号且验证已完成时，直接[查看 developer-id](#在-adc-查看-developer-id)；以下开户和验证步骤供尚未准备好账号的企业使用。

已有 Google Play Console（PDC）账号的开发者按其验证流程办理，无需为本次问题重复开户。[账号入口选择](https://support.google.com/android-developer-console/answer/16604405?hl=en)

### 注册路径与材料准备

以下流程用于仅在 Google Play 之外分发应用的企业开发者，使用 ADC 的 Organization / Full distribution 账号。[ADC 账号注册与分发类型](https://support.google.com/android-developer-console/answer/16604405?hl=en)

| 准备项 | 负责人及应准备的内容 |
| --- | --- |
| 账号与主体 | 长期可控的 Google Account、法律实体、授权代表及官网。 |
| D-U-N-S / payments profile | 提前核对本次开户组织的 9 位号码、法律实体名称、组织地址和 Organization 付款资料，详见 [D-U-N-S 主体核对](#d-u-n-s-主体核对与申请)。 |
| 组织及个人证明 | 按页面要求准备组织文件（如营业执照）和授权代表照片证件（如身份证、护照）；组织名称与 D&B 资料一致。[中国组织可接受的材料](https://support.google.com/android-developer-console/answer/16501669?co=GENIE.CountryCode%3DCN&hl=en) |
| 网站与联系渠道 | IT 可修改 DNS 或有 Search Console Owner 配合；管理员可验证企业邮箱及国际格式电话。 |
| 费用与项目记录 | 财务准备付款方式；管理员保存账号主体、收据和 developer-id。 |

### D-U-N-S 主体核对与申请

开户前按以下步骤确认 D-U-N-S 及对应主体资料。[官方身份与账号说明](https://developer.android.com/developer-verification/guides/faq#identity-and-accounts)

1. **确认主体**：由法务 / 账号负责人确定法律实体和地址，区分母公司、子公司及分支机构。
2. **先查已有号码**：向法务、财务查询；无法确认时，通过 [D&B 官方网站](https://www.dnb.com/)的适用地区渠道查询。使用与本次主体、地址匹配的记录，不因新增 APK 或固件重复申请。
3. **无号码再申请**：打开 [Google 开发者申号入口](https://www.dnb.com/en-us/smb/duns/google-developers.html)，选择国家 / 地区。中国大陆选择 **ASIA PACIFIC → China Mainland**，进入[邓白氏中国官网](https://www.dnb.com.cn/)的“邓白氏编码申请”。
4. **核对资料**：按下表检查四处资料。D&B 记录有误时先向当地官方渠道更正，再提交 ADC 验证。
5. **继续身份验证**：在 ADC 关联本组织的 Organization payments profile，按页面填写号码并补齐材料。取得号码不等于身份已验证或包名已注册。

申号与 Google 审核分别预留时间；ADC 帮助提示申号可能最多 30 天，实际按所在地区确认。[账号资料要求](https://support.google.com/android-developer-console/answer/16640818?hl=en) 申号免费、加急为可选服务，与 ADC 注册费分开。[D&B 费用说明](https://www.dnb.com/en-us/smb/duns/get-a-duns.html)

| 核对位置 | 必须确认的内容 |
| --- | --- |
| D&B / D-U-N-S | 号码、法律实体名称、组织地址和国家 / 地区与本次开户主体相符。 |
| Google payments profile | 类型为 Organization；法律名称和地址与本次主体相符，资料保持最新。 |
| 组织证明文件 | 对应本次法律实体；文件上的组织名称与 D&B 资料一致。 |
| Android Developer Console | 核对所关联的主体、联系信息及官网；Developer name 是显示名称，可以不同于法律名称，不能用其替代主体核验。 |

政府机构或 D&B 不支持地区的组织如需无号码开户，须先申请 [Google 替代身份验证](https://support.google.com/android-developer-console/contact/developer_verification_issue)，由 Google 确认适用方式。

### 创建 ADC 企业账号

入口：[Android Developer Console](https://android.google.com/developerconsole/developers)

| 步骤 | 客户操作 | 本步确认 |
| --- | --- | --- |
| 1 登录 | 使用公司 Google Account；如已有 developer-id，先检查账号 | 进入正确组织 / 账号 |
| 2 选择分发类型 | 企业账号选择 Full distribution | 理解所选分发范围 |
| 3 选择账号主体 | 选择 Organization，并按页面选择适用组织类别 | 与企业法律实体一致 |
| 4 关联付款资料 | 选择或创建正确的 Organization payments profile；按提示填写 D-U-N-S | 名称、地址、主体已核对 |
| 5 补充组织信息 | 填写官网、联系邮箱、电话及其他页面要求的资料 | 联系人可完成后续验证 |
| 6 接受条款并付款 | Full distribution 当前为一次性 25 美元；以页面[费用说明](https://support.google.com/android-developer-console/answer/16604405?hl=en)为准 | 确认付款完成并保存收据 |
| 7 提交验证材料 | 按当前页面上传组织和授权代表证明，跟进审核待办 | 资料已提交 / 待办可跟踪 |

开户后继续完成 Identity 的组织身份、网站和联系人验证，再申请包名注册；账号验证与包名配对的 `Registered` 状态分别核对。[身份验证要求](https://support.google.com/android-developer-console/answer/16604405?hl=en)

### 网站验证与 ADC 关联

ADC → Identity，并查看 Packages / Package names 的 Finish setting up。身份材料待补件时先完成补件；网站待办按下面操作。[身份、邮箱、电话与网站验证](https://support.google.com/android-developer-console/answer/16641416?hl=en)

> 图示：ADC 账号验证待办界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/ADC_Account_Setup.png`，请以原版文档图示为准。）

*图 2｜账号待办示例：网站和电话尚未验证。*

1. 打开 [Google Search Console](https://search.google.com/search-console)，建议与 ADC 使用同一 Google Account。已有企业网站 Owner 时，可请其协助验证或审批关联。
2. 没有可用属性时，选择 Add property。企业根域名可选 Domain，输入 example.com，不带 https:// 或路径。
3. Domain 属性采用 DNS 验证，继续[DNS TXT 验证](#添加-dns-txt-验证网站所有权)；只能管理特定 URL 时，可选择页面支持的 URL-prefix 方式，并确保匹配 ADC 官网。[Search Console 网站所有权验证](https://support.google.com/webmasters/answer/9008080?hl=en)

> 图示：Search Console 添加 Domain 属性界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/Search_Console_Add_Property.png`，请以原版文档图示为准。）

*图 3｜Domain 属性示例：填写根域名。*

#### 添加 DNS TXT 验证网站所有权

Search Console 生成验证值后，将完整内容交给有权限的 DNS 管理员。以下域名和值均为占位示例，实际使用页面生成的内容。[Search Console 网站所有权验证](https://support.google.com/webmasters/answer/9008080?hl=en)

| DNS 字段 | 填写要求 |
| --- | --- |
| Type / Record Type | TXT |
| Host / Name | 根域名记录；通常为 @ 或留空，依 DNS 服务商界面确定。 |
| Value / Content | 完整复制 google-site-verification=…，不修改、不补写省略号。 |
| TTL | 按 DNS 平台默认值或公司规范。 |

> 图示：Search Console DNS TXT 验证界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/Search_Console_DNS_TXT.png`，请以原版文档图示为准。）

*图 4｜DNS TXT 页面示例：复制完整值，记录生效后点击 VERIFY。*

验证成功后保留本次 DNS TXT 记录，避免后续网站所有权验证失效。

> 图示：Search Console 网站所有权验证成功界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/Search_Console_Ownership_Verified.jpg`，请以原版文档图示为准。）

*图 5｜Search Console 所有权验证成功示例。*

#### 回 ADC 关联网站

1. ADC → Identity → About your organization，核对 Website，发送 Send verification request。同一 Google Account 可自动批准；账号不同时，由实际 Search Console Owner 审批。[身份、邮箱、电话与网站验证](https://support.google.com/android-developer-console/answer/16641416?hl=en)
2. 回 ADC 确认关联完成；Search Console 的 Ownership verified 只表示网站所有权，不等于 ADC 关联已完成。

> 图示：ADC 网站关联请求界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/ADC_Website_Association.png`，请以原版文档图示为准。）

*图 6｜点击红框内的 Send verification request，发送网站关联请求。*

### 联系人验证与账号就绪

1. Identity → Contact details：验证企业邮箱；页面已认可其验证状态时无需重复。
2. 完成页面要求的前置验证和资料审核后，确认国际格式电话，选择 SMS / Voice call，输入六位验证码。修改邮箱或电话后需按页面重新验证。[身份、邮箱、电话与网站验证](https://support.google.com/android-developer-console/answer/16641416?hl=en)
3. 确认身份待办完成、官网已关联、联系人已验证；Packages / Package names 出现 Register package name，继续[取得 developer-id](#在-adc-查看-developer-id)，再按所选路径申请注册。

> 图示：ADC 电话验证界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/ADC_Phone_Verification.jpg`，请以原版文档图示为准。）

*图 7｜点击红框内的 Verify phone number，进入电话验证。*

> 图示：ADC 包名注册入口界面（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/ADC_Package_Registration_Entry.jpg`，请以原版文档图示为准。）

*图 8｜账号就绪后的包名注册入口；ADC 手工注册时点击红框内的 Register package name。*

### 在 ADC 查看 developer-id

1. 访问 [Android Developer Console](https://android.google.com/developerconsole/developers)，使用具备相应权限的 Google Account 登录。
2. 在开发者账号列表中选择**已经注册的 ADC 账号**，核对账号名称和组织主体。
3. 进入 **Identity** 页面，查看 **Account ID** 字段。其 19 位数字就是本次导出所需的 developer-id。

后续导出命令使用本次 ADC 账号的 Account ID 命名 CSV，说明和代码示例只使用占位符。

## 导出并审核注册 CSV

本节用于 Assisted Package Registration 路径。准备本次 BTS 网站通过 Export Data 导出的原始四列 CSV 报告、ADC 账号的 19 位 developer-id，以及与最终固件签名配置对应的 Android 源码。命令从 SDK 根目录执行，路径示例须替换为实际路径。

| 文件 | 表头，按原顺序保留 |
| --- | --- |
| 输入：BTS Export Data 原始报告 | `Severity,Grouped Issue Name,Finding ID,Test Description` |
| 输出：两列注册 CSV | `Package Name,SHA-256 Certificate Fingerprint` |

保留原报告和工具导出的表头，不手工改名；两种 CSV 不互相替代。

### 加载 SDK 环境

以下以 Android 17 RK3588 项目为例，`lunch` 目标须使用实际产品：

```bash
source build/envsetup.sh
lunch rk3588_a17-cp2a-user
type -t rksignature_csv rksignature_verify
```

应输出两行 `function`；否则执行 `source vendor/gms_tools/vendorsetup.sh` 后重查。导出使用扫描固件对应的源码证书；签名或组件已变更时，先[重新构建与扫描](#签名调整与重新构建)。

### 直接传入本次 Export Data

```bash
rksignature_csv "" "/path/to/build_export.csv"
```

第一个参数 `""` 表示交互输入 developer-id，第二个参数指定本次 BTS 导出报告。按提示输入账号的 19 位 ID，并记录终端显示的输出目录；报告无需改名。

工具按报告包名从当前源码公开证书计算 SHA-256，保持密钥不变；最终产物在下一节核对，随后人工提交注册。其他参数见[工具使用说明](#附录-b-rksignature-工具使用说明)。

### 审核导出范围

```text
vendor/gms_tools/package_registration/<product>-YYYYMMDD-HHMMSS/
    DDMonYYYY_<DEVELOPER_ID>.csv
    packages.json
    excluded-packages.txt
    review-packages.txt
```

| 输出 | 要确认的内容 |
| --- | --- |
| `DDMonYYYY_<DEVELOPER_ID>.csv` | 包名/证书指纹和所有分卷；同包多证书分别列行，相同配对去重；超出单份上限时生成 `_partXX.csv` 分卷 |
| `packages.json` | 报告来源、源码模块和公开证书映射，供追溯 |
| `excluded-packages.txt` | 逐项解释未导出的包：补充映射、转交签名方，或确认豁免 / 从最终固件移除的依据 |
| `review-packages.txt` | 源码审查线索；结合最终 APK 与产品用途确认 testOnly/debuggable、虚拟 HAL 等条目，数量可与最终核对报告中的审查项不同 |

按[处理责任](#按最终签名确定处理责任)逐项审核，并对照原报告解释缺项和证书变化。需调整 CSV 时，保留原始导出，将最终提交副本另存到独立目录后核对。公开测试密钥等签名问题应先修复并重新构建、扫描。

## 最终签名核对

使用与 BTS 扫描版本对应、已完成后处理及最终签名的 `.apk` / `.apex` / `.capex`；预签名组件和 release 重签均以最终产物为准。最终镜像或 target-files 先解包，保留对应安装分区文件。

Apex 核对容器的 X.509 证书，不能用 payload 的 AVB 公钥摘要代替。[两层签名说明](https://source.android.com/docs/core/ota/apex#signing-options) CAPEX 会临时解包 `original_apex` 后核对，不修改原文件；BTS 点名内部 APK 时，须另从最终 payload 提取。

Partner Assisted Package Registration 路径执行下方批量核对；ADC 手工注册或单包排查见[手工检查](#手工检查单个最终包)。最终文件由构建 / 签名工程师提供。

### 批量核对注册 CSV

在 SDK 根目录、已加载工具的 Shell 中执行，以下面为例说明：

```bash
rksignature_verify \
    "vendor/gms_tools/package_registration/rk3588_a17-20261022-113220" \
    "out/target/product/rk3588_a17"
```

| 参数 | 填写内容 |
| --- | --- |
| 第一个参数：注册 CSV 目录或单个 CSV | 执行 `rksignature_csv` 的输出目录，全部 `*.csv` 都会参与核对，不混入 BTS 原始报告或 Google 回执 |
| 第二个参数：最终包文件目录 | 例如本次构建的 `out/target/product/rk3588_a17/`，递归读取 APK/APEX/CAPEX，自动跳过顶层 `obj/`、`obj_*/`。若构建后另行重签，使用重签后的最终文件目录 |

工具检查 CSV 格式、包名及签名，自动查找 `aapt2`、`apksigner`；工具版本须支持目标 Android，调用 JAR 时需 Java。输入文件保持不变。

报告写到输入 CSV 所在目录的 `verification.json`，再次执行会覆盖。前置检查失败时报告可能未刷新，以本次错误和退出状态为准。

### 判断核对结果

命令结束后立即执行 `echo $?` 查看退出码；0 表示命令通过，非 0 时先处理错误。用文本编辑器打开本次输出目录中的 `verification.json`，按下表判断；不能只看配对数量或旧报告：

| 字段 / 情况 | 含义与处理 |
| --- | --- |
| `passed=true` 且命令退出码为 0 | 全部 CSV 配对均找到，输入目录中对应包名的所有文件 / 当前 signer 均未出现 CSV 外签名身份，且没有文件解析 / 签名验证错误；仍需处理产品审查和排除项 |
| `expected_pair_count` / `matched_pair_count` | 全部输入 CSV 去重后的配对数 / 已匹配配对数；数量相等仍不能单独认定通过 |
| `missing_pairs` 非空 | 缺少 CSV 中某个配对：补齐最终文件、内部 APK，或修正不属于本次申请的候选证书 |
| `artifacts` 中 `matches_csv=false` | CSV 内包名的某个文件 / signer 使用了 CSV 外证书；核对失败，排查历史文件、变体或最终重签 |
| `errors` 非空 | 任意文件解包 / 包名解析失败，或 CSV 内包的签名验证失败，都会导致核对失败 |
| `review_required` 非空 | 记录扫描到的最终文件的 `testOnly` / `debuggable`，可能包含 CSV 外的包；只提示审查，不使 `passed` 自动变为 false |
| `ignored_artifact_count` 大于 0 | 已成功解析出 CSV 外包名，跳过签名验证；这些文件不影响通过结果，也不计入匹配数量 |

核对范围为所提供的最终文件目录，不自动检查设备或整份镜像的文件完整性。核对通过后若修改 CSV 内容，必须重新核对；Google 注册状态另见[注册结果确认](#注册结果确认)，之后执行 [BTS 复扫验收](#bts-复扫验收)。

### 手工检查单个最终包

由研发工程师提供对应最终 APK。以下命令需使用支持目标 Android 版本的 SDK / 构建工具，并将对应 `bin` 目录加入 `PATH`。SDK 主机工具通常在 `$ANDROID_BUILD_TOP/out/host/linux-x86/bin`；也可使用已安装的 Android SDK Build Tools。

```bash
aapt2 dump badging "/path/to/final/App.apk"
apksigner verify --print-certs "/path/to/final/App.apk"
```

| 输出 | 应该记录什么 |
| --- | --- |
| aapt2 的 package: name= | 实际包名；注意重命名、生成 manifest 或不同产品变体。 |
| certificate SHA-256 digest | 实际签名证书的 SHA-256 |
| 验证退出结果 | apksigner 验证失败时先修复签名或工具问题 |

平台托管签名时，取最终分发 APK 的证书，区分[上传密钥与应用签名密钥](https://developer.android.com/studio/publish/app-signing)。

`Signer #1`、`V3.0 Signer` 等标签均取 `certificate SHA-256 digest`；多 signer / 轮换签名由签名负责人确认适用配对。[apksigner 说明](https://developer.android.com/tools/apksigner)

下图采用 Android 17 RK3588 的 `SearchLauncherQuickStep.apk` 输出示例。红框标出应记录的证书 SHA-256；DN 中的主体名称、SHA-1 和 MD5 均不能替代该指纹。

> 图示：Android 17 RK3588 APK 签名证书输出示例，红框标出 certificate SHA-256 digest（原始图片未随文档提交：`Rockchip_Developer_Guide_Android_Package_Registration/APK_Signing_Certificate_Example.png`，请以原版文档图示为准。）

*图 9｜记录 certificate SHA-256 digest，以本次固件实际输出为准，不照抄图中摘要。*

## Partner 提单与 Description 模板

### 进入组件并准备附件

官方流程：[Assisted Package Registration](https://docs.partner.android.com/partners/guides/general/android-developer-verification/assisted-package-registration)。从 [Partner IssueTracker](https://partnerissuetracker.corp.google.com/u/2/home) 进入本 Partner 的组件，确认当前账号具有访问权限；组件选择参考[官方说明](https://docs.partner.android.com/partners/overview/file-issue#component-oem)。

```text
Component: Android > Partner > External > <PARTNER_NAME>
             > Handheld > Android developer verification
Template: Assisted Package Registration
Title: [Assisted Package Registration] <PARTNER_NAME> / <PRODUCT> / <PAIR_COUNT> package-certificate pairs
```

`<PARTNER_NAME>` 替换为本项目可访问的 Partner，`<PRODUCT>` 为实际产品，`<PAIR_COUNT>` 为本工单 CSV 的配对数。本例标题前缀 `[Assisted Package Registration]` 可原样保留；实际页面有标题要求时按页面填写。

优先使用 Assisted Package Registration 专用模板；通用表单按[下方 Description](#可复制的英文-description)填写。其他字段按页面和项目要求填写；批量申请的包名 / 证书以 CSV 为准，不选单条代表全部。

| 提交前检查 | 要求 |
| --- | --- |
| 账号与范围 | 本次 ADC 账号的19 位 developer-id、本方签名范围及注册责任已确认；实际签名 / 账号责任人已确认模板内的签名范围声明 |
| CSV 内容 | 仅包名和证书 SHA-256 两列，保留表头，每个配对一行，不含重复配对或空行；包名各段以字母开头，后续为字母、数字或下划线；指纹去除可选的字节间冒号后，为 64 个十六进制字符 |
| 日期与命名 | `DDMonYYYY_<DEVELOPER_ID>.csv`，日期为提交日期；跨日更新提交副本日期或重新导出 |
| 行数与分卷 | 按每份最多 200 行（含 1 行表头，即最多 199 条配对）准备；工具超限自动分卷；**每份 CSV 单独提一个工单** |
| 分卷副本 | 保留 `_partXX.csv` 原件；提交副本放不同目录，按官方日期/ID 命名，并记录原分卷 → 提交副本 → 工单号。仅改文件名、内容不变时可沿用核对结果；修改内容须重新核对 |
| 附件 | 使用下方模板时，附 1 份两列注册 CSV，加 1 份本次原始四列 BTS Export Data 支持附件 |

填写 Description 前，从运行本次扫描固件的设备读取平台信息；先确认完整 fingerprint 与报告一致：

```bash
adb shell getprop ro.build.version.release
adb shell getprop ro.product.model
adb shell getprop ro.product.device
adb shell getprop ro.build.id
adb shell getprop ro.build.fingerprint
```

### 可复制的英文 Description

以下为本文按通用表单整理的纯注册申请填写示例，保留各段落，并非 Google 官方 Assisted 专用模板；实际页面提供专用模板时优先使用。复制下方 Description 全文后，按以下规则填写，并核对[填写参考](#填写参考)：

- `<大写占位符>`：全部替换为本工单实际值。
- `N/A` / `Not tested`：按实际情况说明，不代表 Google 已认可该项可免填；页面或处理人要求填写或补件时，以其要求为准。

`xml` 仅用于占位符着色，内容是工单纯文本，非 XML；颜色由预览主题决定。

提交前由实际签名 / 账号责任人按[处理责任](#按最终签名确定处理责任)确认本单范围，并确认模板中的签名范围声明属实。未完成确认时先核查，不用审核人 / 日期占位符代替该声明。

`ADV_FINDING_COUNT` 是原报告的 ADV 记录数；`PAIR_COUNT`、`PACKAGE_COUNT`、`ROW_COUNT` 分别是本单最终 CSV 的不同配对数、不同包名数、含表头行数。含表头行数按 `ROW_COUNT = PAIR_COUNT + 1` 计算；CSV 统计不能代替原报告的 ADV 数量。

```xml
**This bug is for Android developer verification issues and questions only**

----------------------------------------------------------------------
DESCRIPTION
----------------------------------------------------------------------
Request: Assisted Package Registration.
Please review our developer account eligibility and register the eligible
package-name / SHA-256 certificate-fingerprint pairs in the attached CSV.

Console account type: ADC
Developer ID: <DEVELOPER_ID>
CSV attachment: <CSV_FILENAME>
Scope: <PAIR_COUNT> pairs, <PACKAGE_COUNT> distinct package names,
       <ROW_COUNT> rows including the header.

I have only included package names and SHA-256 certificate fingerprints that I sign.

----------------------------------------------------------------------
PLATFORM DETAILS
----------------------------------------------------------------------
ANDROID OS VERSION: <ANDROID_VERSION>
DEVICE: <DEVICE_MODEL_SOC_PRODUCT>
BUILD-ID: <BUILD_ID>
BUILD FINGERPRINT: <BUILD_FINGERPRINT>

----------------------------------------------------------------------
ISSUE DETAILS
----------------------------------------------------------------------
STEPS TO REPRODUCE: (please be specific)
1. Submit the firmware identified above for BTS scanning.
2. Open the BTS findings and export the report using Export Data.
   Source report: <REPORT_FILENAME>
3. Review ADV: Unregistered Package findings, confirm the requested
   package/certificate identities and ownership, and prepare the attached CSV.

[Please include a screenshot or video showing the issue]
The BTS Export Data report is provided as supporting evidence.

REPRODUCE RATE:
N/A

OBSERVED RESULTS:
The source BTS report contains <ADV_FINDING_COUNT> ADV: Unregistered Package findings.
This request covers the <PAIR_COUNT> package/certificate pairs in the attached CSV.

EXPECTED RESULTS:
Register all eligible pairs in this issue's CSV to the developer account
above and return a CSV containing the registration status of each pair.

REPRODUCIBLE on Pixel/SoC Reference Device (required): <REFERENCE_DEVICE_RESULT>

BUG REPORT (Please attach a full bugreport, Logcat isn't enough):
N/A

----------------------------------------------------------------------
ADDITIONAL INFORMATION
----------------------------------------------------------------------
N/A
```

### 填写参考

占位符按下表填写；实际故障或处理人要求的材料须补齐，`N/A` 不表示豁免必填项。

| 占位符 / 条件字段 | 填写方法 |
| --- | --- |
| `DEVELOPER_ID` | 本次 ADC 账号在 Identity 页面显示的 19 位 Account ID；模板账号类型固定为 ADC |
| `CSV_FILENAME` | 本工单实际注册 CSV 附件名，格式为 `DDMonYYYY_<DEVELOPER_ID>.csv`；月份用英文缩写 |
| `PAIR_COUNT`、`PACKAGE_COUNT`、`ROW_COUNT` | 按本单最终 CSV 统计，含义见模板前说明；分卷不能直接抄批量核对的总数 |
| `ANDROID_VERSION` | 本次扫描固件的 `ro.build.version.release` |
| `DEVICE_MODEL_SOC_PRODUCT` | 实际设备型号、SoC 和产品目标；可参考 `ro.product.model`、`ro.product.device`，注明厂商时按实际信息填写 |
| `BUILD_ID`、`BUILD_FINGERPRINT` | 本次扫描固件的 `ro.build.id`、完整 `ro.build.fingerprint` |
| `REPORT_FILENAME` | 作为支持附件上传的 BTS Export Data 原始文件名，与两列注册 CSV 区分 |
| `ADV_FINDING_COUNT` | 原始 BTS 报告中 `ADV: Unregistered Package` 的记录数，与本次注册 CSV 数量分别统计 |
| `REFERENCE_DEVICE_RESULT` | 实测填写 Yes 或 No，并注明设备 / 版本；未测试填写 `Not tested - administrative registration request, no runtime defect`。页面强制 Yes/No 时向处理人确认适用填法，不以 No 代替未测试 |
| 截图、复现率、bugreport | 纯注册申请可保留不适用说明；页面或处理人要求的材料仍须补齐 |
| ADDITIONAL INFORMATION | 无补充信息时保留 N/A；有需要时写入 BTS 报告链接、扫描时间、排除项说明或分卷及关联工单号 |

提交前确认占位符已替换、条件字段如实填写，固定表单提示保留；ID、附件名及数量一致，并附本单注册 CSV 和原始 Export Data 支持附件。

模板已包含以下声明，须由实际签名 / 账号责任人确认后提交；Google 要求补件时，在原工单直接回复同一声明，并注明对应的注册 CSV：

```text
I have only included package names and SHA-256 certificate fingerprints that I sign.
```

同一申请的补件、结果缺项或异常沿原工单跟进，工单已关闭时按处理人要求重新打开；独立的新注册申请另开工单。

## 注册结果确认

本地 `rksignature_verify` 只核对最终文件与提交 CSV 的签名一致性，不查询 Google 注册状态。CSV 格式通过、工单受理或已转交工程团队，也不等于配对已完成注册。Partner Assisted 路径须核对 Google 回执；ADC 手工注册路径须核对控制台中的实际包名与证书关联，之后再执行 [BTS 复扫验收](#bts-复扫验收)。

### 下载并逐条核对结果 CSV

按 Assisted Package Registration 官方页面说明，资格和 CSV 核验后通常需 3～5 个工作日，以实际工单进展为准。收到完成通知后，下载该工单的注册结果 CSV（官方说明称为 `DDMonYYYY_*_results_<DEVELOPER_ID>.csv` 实际附件名以工单为准）。结果 CSV 通常在原两列之后增加 `Status`：

```csv
Package Name,SHA-256 Certificate Fingerprint,Status
com.example.app,<ACTUAL_64_HEX_CERTIFICATE_SHA256>,Registered
```

上面仅说明列格式，指纹占位符不能用于注册。将回执保存到独立的归档目录，与**实际上传的提交副本**对账；不要将三列回执放入 `rksignature_verify` 的注册 CSV 输入目录，该命令只接受两列提交 CSV。

### 在 ADC 交叉确认

使用申请账号进入 ADC 的 Package names 页面，核对本次包名及实际证书的注册关联。不能将“同包名已注册”或“其他证书已注册”视为本方配对成功。Partner 路径的控制台显示与回执不一致时，记录账号、包名、证书及状态，在原工单核实。

## BTS 复扫验收

全部目标配对完成注册后，复扫确定的最终固件，保存新报告 ID、时间及结果。仅注册状态变化且固件未改时可复扫原版本；产品内容或签名变化时先生成对应新固件。

### 闭环检查

- [ ] 本方保留项的最终“包名 + 证书”已完成注册；各 CSV 分卷与回执逐条对应，未将待审、失败或缺失项算作成功。
- [ ] 第三方项已取得签名方的处理结果；平台密钥豁免有证书及适用依据；移除项已从最终固件确认消失。
- [ ] 工具排除项、产品审查项和本地签名核对问题均有处理结论。
- [ ] 复扫的是确定的最终版本，最新 BTS 中相关 `ADV: Unregistered Package` 已消除，并核对 [Partner Approval](https://partner.android.com/approvals/adi)；仍报错时按[常见问题](#常见问题)排查。
- [ ] 原始报告、最终签名依据、注册 CSV/回执或 ADC 完成记录、复扫结果已保存在项目工单或归档目录。

未完成条目在原工单继续跟进；本节只验收未注册包问题，其他事项按适用的 [GMS ADV 要求](https://docs.partner.android.com/gms/policies/domains/reqs#android-developer-verification)执行。对外通用 SDK 不附带实际账号 ID、snippet、注册 CSV 或验证 APK。

## 常见问题

| 现象 | 优先检查与下一步 |
| --- | --- |
| 找不到工具命令 / 无法确定产品 | 重新[加载 SDK 环境](#加载-sdk-环境)，使用实际产品的 lunch 目标 |
| 导出提示报告不存在或格式错误 | 检查路径和读取权限，使用本次 BTS 原始四列 Export Data CSV（UTF-8，可带 BOM），不要传入包名文本或两列注册 CSV |
| 部分包未导出 / 提示 `outside rksignature's key set` | 查看 `excluded-packages.txt`；确认需由本方注册的保留项，由研发核对并[补充证书映射](#附录-c-未导出包的证书映射)，其他条目按责任处理 |
| 最终签名核对失败 | 按[核对结果](#判断核对结果)补齐最终文件或修正映射；重签配置可参考最终 target-files 的 `META/apkcerts.txt`、`META/apexkeys.txt`，以最终文件实测为准 |
| 更换注册账号、重导 CSV 或换签后导出失败 | 保留当前密钥，修复输入或映射问题后重新运行 `rksignature_csv`；不为重导 CSV 再次换签 |
| 已 Registered，BTS 仍报错 | 比较完整包名/证书配对、提交版本及扫描时间，按 [BTS 复扫验收](#bts-复扫验收)复扫；仍有问题时向处理人提供依据 |

需要支持时，提供项目/产品、固件版本、报告 ID 与时间、包名和实际证书 SHA-256、注册状态、错误信息及已有工单。账号标识等材料仅通过有权限的支持渠道提交。

## 附录 A ADC 手工注册与所有权验证

本附录用于 ADC 手工注册路径，或 Google 明确要求补充验证 APK 的情况。已通过 Partner 提交相同配对时，不重复申请，按原工单要求补件。

### ADC 手工注册包名与签名

账号就绪后，进入 ADC → Package names → Register package name。[官方注册步骤](https://developer.android.com/developer-verification/guides/android-developer-console)

1. 输入实际包名，按控制台识别进入 New / Existing 流程。
2. New 包名添加实际证书 SHA-256；Existing 选择匹配的 eligible key，并按要求[证明私钥所有权](#制作所有权验证-apk)。未找到匹配 key 时核对最终签名，按控制台要求补充说明或联系支持。
3. 提交后跟进审核，确认实际包名和证书的关联达到 `Registered`；同包多个出货证书须逐个核对。

### 同包名由多个客户分别签名

以多个客户分别签署 AOSP `com.android.launcher3` 为例：

1. 每个客户沿用自己的稳定发行密钥，向本方 ADC 账号提交实际配对。
2. 注册状态须匹配本方包名及证书。API 返回 `REGISTERED_WITH_ANOTHER_CERTIFICATE_FINGERPRINT` 只说明其他证书已注册，不代表本方配对成功。[配对状态说明](https://developer.android.com/developer-verification/guides/check-registration-status)
3. 出现 `Ineligible key` / `requires justification` 时，在当前 ADC 申请或原 Partner 工单说明 AOSP 来源、预装用途及多客户独立签名情况，申请本方 key 资格及共享包名审核；按要求[提供签名 APK](#制作所有权验证-apk)，由 Google 审核决定。[官方 FAQ](https://developer.android.com/developer-verification/guides/faq#package-name-registration-and-signing-keys)

Partner 批量提交仍受[同包名资格规则](https://developer.android.com/developer-verification/guides/developer-console-api#key-eligibility-rules)约束，沿原渠道补件。

### 制作所有权验证 APK

1. 在当前 challenge 核对目标包名、证书，复制本次 verification string / snippet。[ADC 包名与签名密钥注册](https://developer.android.com/developer-verification/guides/android-developer-console)
2. 可基于[官方验证 APK 示例项目](https://github.com/android/security-samples/tree/main/AndroidDeveloperVerificationAPKSigningExample)准备工程，或使用页面允许的实际应用；显式设置 applicationId 为目标包名，不能只改工程名或 namespace。[Android 应用 applicationId 与 namespace](https://developer.android.com/build/configure-app-module#set-application-id)
3. 在下面的源码路径创建文件，内容只放当前控制台原始 snippet，不添加 token=、引号或示例值。[官方验证 APK 示例的 assets 文件](https://github.com/android/security-samples/blob/main/AndroidDeveloperVerificationAPKSigningExample/app/src/main/assets/adi-registration.properties)

```text
app/src/main/assets/adi-registration.properties
```

#### 先构建并签名

构建 release 验证 APK；如需 zipalign，先对齐。使用目标证书对应的已有密钥，选择一种方式签名；以下命令从验证项目的产物目录执行，JKS 示例的 `<KEY_ALIAS>` 替换为目标证书对应的实际别名。若工程已正确配置 release 签名，可使用其最终输出。[apksigner：签名验证与签名选项](https://developer.android.com/tools/apksigner)

```bash
# JKS 方式
apksigner sign --ks "/secure/customer-release.jks" \
  --ks-key-alias "<KEY_ALIAS>" \
  --out "proof-signed.apk" "proof-unsigned-aligned.apk"
# 或 PK8 + X.509 方式
apksigner sign --key "/secure/release.pk8" \
  --cert "/secure/release.x509.pem" \
  --out "proof-signed.apk" "proof-unsigned-aligned.apk"
```

#### 再检查并上传

```bash
aapt2 dump badging "proof-signed.apk"
apksigner verify --print-certs "proof-signed.apk"
unzip -p "proof-signed.apk" assets/adi-registration.properties
```

签名验证须成功，且包名、证书、snippet 三项均与 challenge 对应，再上传并跟进审核 / justification。签名后修改 APK 会使签名无效，需按上述顺序重做。[apksigner：签名验证与签名选项](https://developer.android.com/tools/apksigner)

**私钥留在客户签名环境**

仅上传验证 APK，不发送私钥、keystore 或口令。密钥由第三方托管时，交由该平台签名，取回最终 APK 核验后再上传。[验证 APK 制作说明](https://support.google.com/googleplay/android-developer/answer/16761055?hl=en)

## 附录 B rksignature 工具使用说明

本附录列出主要命令及可选配置。

| 命令 | 参数与作用 |
| --- | --- |
| `rksignature_all` | 无参数执行 Apex/Firmware 换签；Firmware 包含 `media`、`platform`、`shared`、`testkey`。默认不导出 CSV，不覆盖所有第三方预签名组件 |
| `rksignature_csv` | 用法：`rksignature_csv [developer-id] <bts-report.csv>`。只传报告或 ID 传空字符串时交互输入 ADC Account ID；保持当前密钥 |
| `rksignature_verify` | 两个参数依次为注册目录 / 单个 CSV、最终文件目录；核对后生成 `verification.json`，不修改输入文件或查询 Google 注册状态 |

三条命令均支持 `--help`。导出必须显式传入原始 BTS 报告，不自动查找文件；无 ADV 未注册项时无需申请空 CSV。

补充用法 `rksignature_all --csv "" "/path/to/build_export.csv"` 适用于已有报告且确需换签同时导出；报告只用于选包，仍须构建并扫描换签后的固件。常规流程继续采用先换签扫描、再单独导出。

### 签名调整与重新构建

签名或组件变化后，返回[构建与扫描步骤](#换签构建与-bts-扫描)，按新报告重新导出、核对。仅调整产品配置时保留密钥；确需换签时先保存原出货密钥。导出失败可修复后单独重导，保持已生成的密钥。

### 范围调整

以下配置均为可选项，正常导出无需设置。

| 环境变量 | 用途 |
| --- | --- |
| `RKSIGNATURE_SOURCE_MAP` | 指定自行准备的公开证书映射 JSON；未设置时，仅在工具目录存在 `package_registration_map.json` 时读取，见[证书映射](#附录-c-未导出包的证书映射) |
| `RKSIGNATURE_EXCLUDE_PACKAGES` | 指定每行一个包名的排除文件，排除该包的全部配对；不移除固件组件，排除依据须按[处理责任](#按最终签名确定处理责任)确认 |

例如，排除已确认单独处理的包：

```bash
RKSIGNATURE_EXCLUDE_PACKAGES="/path/to/excluded-packages.txt" \
  rksignature_csv "" "/path/to/build_export.csv"
```

## 附录 C 未导出包的证书映射

仅当 `excluded-packages.txt` 中的包确需由本方注册、且工具无法自动确定其证书时使用。当前仓库未预置 `package_registration_map.json`，正常导出无需创建；确需补充映射时，由研发确认实际包名和公开证书，在 SDK 的 `vendor/gms_tools/package_registration_map.json` 新建以下内容；已有文件时合并条目：

```json
{
  "com.example.app": "vendor/example/security/release.x509.pem"
}
```

将包名和证书路径替换为实际值。路径相对于当前 SDK 根目录，也可使用绝对路径；只填写公开 `.x509.pem`，不填写私钥或手工录入指纹。

保存后重新执行[CSV 导出](#直接传入本次-export-data)，并用最终文件重新核对。映射只解决源码证书定位，不能证明组件已安装、最终签名一致或具备注册资格。

## 参考资料

本文参考 Google ADV SOP（标注更新日期 2026-09-14）及 Assisted Package Registration 官方说明（页面标注更新日期 2026-10-02）。账号与注册规则以相应官方页面为准；Partner 页面及资料按授权范围访问和使用。

Google ADV SOP 为 Google 提供的受限资料，无公开下载链接；需要原文时，由有权限的项目联系人通过授权渠道获取。

| 资料 | 官方入口 |
| --- | --- |
| ADC 账号注册与分发类型 | [R1](https://support.google.com/android-developer-console/answer/16604405?hl=en) |
| 组织账号资料与 D-U-N-S | [R2](https://support.google.com/android-developer-console/answer/16640818?hl=en) |
| 身份、邮箱、电话与网站验证 | [R3](https://support.google.com/android-developer-console/answer/16641416?hl=en) |
| 中国组织账号可接受的证明文件 | [R4](https://support.google.com/android-developer-console/answer/16501669?co=GENIE.CountryCode%3DCN&hl=en) |
| Search Console 网站所有权验证 | [R5](https://support.google.com/webmasters/answer/9008080?hl=en) |
| ADC 包名与签名密钥注册 | [R6](https://developer.android.com/developer-verification/guides/android-developer-console) |
| 签名并上传所有权验证 APK（Play Console 帮助） | [R7](https://support.google.com/googleplay/android-developer/answer/16761055?hl=en) |
| 官方验证 APK 示例的 assets 文件 | [R8](https://github.com/android/security-samples/blob/main/AndroidDeveloperVerificationAPKSigningExample/app/src/main/assets/adi-registration.properties) |
| apksigner：签名验证与签名选项 | [R9](https://developer.android.com/tools/apksigner) |
| Dun & Bradstreet 官方网站（选择适用地区入口） | [R10](https://www.dnb.com/) |
| Google 开发者 Get a D-U-N-S 申请入口（D&B，按国家/地区） | [R11](https://www.dnb.com/en-us/smb/duns/google-developers.html) |
| Android 应用 applicationId 与 namespace | [R12](https://developer.android.com/build/configure-app-module#set-application-id) |
| Partner Assisted Package Registration（需相应访问权限） | [R13](https://docs.partner.android.com/partners/guides/general/android-developer-verification/assisted-package-registration) |
| Partner 提单：选择 OEM 组件 | [R14](https://docs.partner.android.com/partners/overview/file-issue#component-oem) |
| Partner IssueTracker（以项目实际入口为准） | [R15](https://partnerissuetracker.corp.google.com/u/2/home) |
| Android developer verification 总览 | [R16](https://developer.android.com/developer-verification) |
| Android Developer Console 账号入口 | [R17](https://android.google.com/developerconsole/developers) |
| GMS ADV 集成要求 | [R18](https://docs.partner.android.com/gms/policies/domains/reqs#android-developer-verification) |
| MBA 预装应用注册要求 | [R19](https://docs.partner.android.com/gms/policies/domains/mba#android-developer-verification) |
| Android Partner Approval / ADV | [R20](https://partner.android.com/approvals/adi) |
| 包名与证书配对的注册状态 | [R21](https://developer.android.com/developer-verification/guides/check-registration-status) |
| 同包名的 key 注册资格规则 | [R22](https://developer.android.com/developer-verification/guides/developer-console-api#key-eligibility-rules) |
| 包名、签名密钥及额外审核 FAQ | [R23](https://developer.android.com/developer-verification/guides/faq#package-name-registration-and-signing-keys) |
| ADV 身份、账号与 D-U-N-S FAQ | [R24](https://developer.android.com/developer-verification/guides/faq#identity-and-accounts) |
| ADC 组织身份验证支持入口 | [R25](https://support.google.com/android-developer-console/contact/developer_verification_issue) |
| AOSP 发行签名：测试密钥与发行密钥 | [R26](https://source.android.com/docs/core/ota/sign_builds#release-keys) |
| AOSP APEX 容器签名与 payload 签名 | [R27](https://source.android.com/docs/core/ota/apex#signing-options) |
| Android 应用签名：应用签名密钥与上传密钥 | [R28](https://developer.android.com/studio/publish/app-signing) |
| D&B 申号、费用及可选加急说明 | [R29](https://www.dnb.com/en-us/smb/duns/get-a-duns.html) |
