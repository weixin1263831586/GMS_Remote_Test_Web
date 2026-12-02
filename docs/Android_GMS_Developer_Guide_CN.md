# Rockchip Android GMS用户配置指南

文件标识：RK-YH-YF-237

发布版本：V6.0.0

日期：2026-11-05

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

地址：     福建省福州市铜盘路软件园A区18号

网址：     [www.rock-chips.com](http://www.rock-chips.com)

客户服务电话： +86-4007-700-590

客户服务传真： +86-591-83951833

客户服务邮箱： [fae@rock-chips.com](mailto:fae@rock-chips.com)

---

**前言**

**概述**

**产品版本**

| **芯片名称** | **内核版本**     |
| ----------- | --------------- |
| 全平台       |                 |

**读者对象**

本文档（本指南）主要适用于以下工程师：

技术支持工程师

软件开发工程师

**修订记录**

| 版本号  | 作者   | 修改日期    | 修改说明                                                 |
| ------ | ----- | ---------- | ------------------------------------------------------ |
| V1.0.0   | 卞金晨 | 2020-02-17 | 发布初稿                                                 |
| V1.0.1   | 卞金晨 | 2020-06-30 | 添加user版本相关说明                                      |
| V2.0.0   | 卞金晨 | 2021-02-22 | 添加对Android 11的支持                                    |
| V2.0.1   | 卞金晨 | 2021-03-29 | 添加对测试时机器锁定状态的描述                               |
| V2.0.2   | 蔡建清 | 2022-02-18 | 补充attestation key的相关说明                             |
| V3.0.0   | 卞金晨 | 2022-03-28 | 添加对Android 12的支持                                    |
| V3.0.1   | 卞金晨 | 2022-03-30 | 添加对Android 12 incrementalfs的说明<br />更换固件、Apex签名的说明<br />添加目录 |
| V3.0.2   | 卞金晨 | 2022-04-01 | 添加对adb/fastboot的版本说明<br />更正一些Android 12的细节   |
| V4.0.0   | 卞金晨 | 2023-04-01 | 添加对Android 13的支持                                    |
| V5.0.0   | 黄超群 | 2024-04-12 | 添加对Android 14的支持                                    |
| V5.0.1   | 黄超群 | 2024-07-10 | 添加GMS固件配置脚本和签名替换脚本                            |
| V5.0.2   | 黄超群 | 2024-11-20 | 添加GTS-ROOT和CTS-ON-GSI-SOC说明                          |
| V5.0.3   | 卞金晨 | 2025-01-24 | 补充64bit-only的完整配置说明                               |
| V5.0.4   | 黄超群 | 2025-01-25 | BTS打包镜像说明                                           |
| V6.0.0   | 黄超群 | 2026-11-05 | 添加对Android 16和Android 17的支持                        |

文档问题反馈：kenjc.bian@rock-chips.com

---

**目录**

[TOC]

---

# 认证概览

## GMS 与认证协议

**GMS（Google Mobile Service）**：Google 移动设备服务，包含 Google 服务框架、Play Store 商店、Chrome 浏览器等一系列应用。设备要预置 GMS，必须通过 MADA 或 EDLA 认证。

| 协议                                            | 适用设备                     | 关键限制                                                                 |
| ----------------------------------------------- | ---------------------------- | ------------------------------------------------------------------------ |
| MADA（Mobile Application Distribution Agreement） | 手机、平板等移动设备         | 屏幕尺寸 3.3～18 英寸且**设备必须带电池**，需满足全部 CDD 要求           |
| EDLA（Enterprise Device Licensing Agreement）     | 企业设备，不能直接面向消费者 | 放宽屏幕（18～70 英寸）和电池要求，**但内存必须大于 2GB**                 |

**EEA**：卖往欧盟国家的设备需额外通过 EEA 的 GMS 认证。已签订 EMADA（European Mobile Application Distribution Agreement）协议的客户，代码中的 EEA 类型需按协议约定配置，配置方法见「EEA 配置」。有关 EEA 的相关说明请参考 Google Partner 文档：
<https://support.google.com/androidpartners_gms/answer/9071728?hl=en>

## 版本发布类型（IR / MR / LR / SMR）

| 类型                               | 说明           | 用法                     |
| ---------------------------------- | -------------- | ------------------------ |
| IR（Initial Release）              | 初始版本发布   | 首次发布和大规模生产     |
| MR（Maintenance Release）          | 版本维护       | 修复问题和添加新功能     |
| LR（Letter Upgrade）               | 升级 Android 版本 | 需要提交 LR 版本进行 GMS 认证 |
| SMR（Security Maintenance Release）| 安全补丁版本维护 | 已量产软件定期更新安全补丁 |

## 认证资质与申请路径

想在设备上搭载 Google 移动服务，必须通过 MADA/EDLA 认证。通过认证有两条路径：

**（1）自己拥有 MADA/EDLA 资质**

会有专门的 Google 联系人，Partner 文档权限以及各种账号问题都可以咨询他。需要过 GMS 认证时，联系 Google 联系人或 3PL 申请；按本指南完成配置并自测通过所有 xTS 测试后，即可搭载 GMS 服务。

**（2）自己没有 MADA/EDLA 资质**

请先联系具有资质的 ODM 公司（可自行联系或通过业务同事引荐），由其申请与执行认证。

**相关角色与说明：**

- **3PL**：第三方实验室，根据 Google CDD、GMS Requirements 及各区域配置要求对产品进行认证。常见的有富士康/哈曼/风河/和硕等，一般自行联系，也可找业务引荐。
- **Google Partner**：签署 MADA/EDLA 协议后即具有相应资质，才能访问 Google Partner 文档并联系 3PL 进行 GMS 的申请及测试。

### Android Go 认证

- 目前 2GB 及以下容量的 DDR，均只能以 Android Go 过认证；Android 13 及以上版本不再允许 2GB 以下容量 DDR 过认证（详见「Android 13 新要求」）；Android 14+ 版本 Go 认证需要 3GB 及以上 DDR（见「Android 14 新要求」），即 2GB 设备仅适用于 Android 13 及以下版本的 Go 认证。
- Android Go 通过编译宏 `BUILD_WITH_GO_OPT` 使能（对应 `*_rgo` Go 产品；2GB Go 的 GMS 包配置见「GMS 包使能」），例如：

```shell
lunch rk3566_rgo-user
```

### PX30 / RK3568 认证说明

- PX30 为 RK3326 的工业版本，功能大致相同，且 Google 备案处仅有 RK3326。想用 PX30 过认证，请使用 RK3326 申请与编译。
- RK3568 同属 RK356x 系列，使用 RK3566 或 RK3568 均可；**RK3562 和 RK356x 不是同一系列的芯片，注意不要以 RK356x 申请 RK3562**。

以 PX30 为例：

1. 向实验室提交 sub-license 申请时，与 RK3326 保持一致。
2. 编译直接使用 RK3326，例如 PX30-2GB DDR 版本：`lunch rk3326_rgo-user`。
3. 如需使用一键编译（例如 `./build.sh -UCA`），请先修改 makefile 中的 `PRODUCT_UBOOT_CONFIG`：

```makefile
device/rockchip/rk3326/BoardConfig.mk
PRODUCT_UBOOT_CONFIG := px30
```

## 认证窗口与平台支持

- Rockchip 各芯片平台 Android 版本 MADA/EDLA 认证支持情况查询：
  [GMS Express/GO Ready Chipset](https://docs.google.com/spreadsheets/d/18cNgkWAlt6mYtZIgXS9yHflhMbE8pFB9CgYniqUsWR4/edit#gid=227777885)
- Google 严格把控**首次过 MADA/EDLA 认证产品的 Android 版本**，各 Android 版本认证窗口截止日期：
  [GMS approval windows](https://docs.partner.android.com/gms/policies/domains/reqs?authuser=2#gms_approval_windows_by_release)

示例：Android 16 版本 AOSP 发布日期 2025 年 6 月 10 日，MADA 认证窗口截止日期 2026 年 11 月 7 日，EDLA 认证窗口往后延一年。

## 认证周期预估

- **平板设备**（硬件设计较简单）：获取稳定版本 SDK，且**整机做出来、机器没有明显死机问题**后，处理问题所需周期约 3～4 周。
- **GKI**（Android 13 及以上版本要求）：内核驱动若用到默认 abi 列表之外的接口，需提交到 Google 服务器，审核+合并通常需要 3～4 天。Google 每月 15 号截断当月版本进行测试，释放签名版 `boot.img` 通常在月末。**提交在 15 号之后，最快需等约 40 天才能拿到 release 版本，需额外关注时间节点。** 测试阶段可临时下载 [Google 每日构建 PAB 版 boot.img](https://ci.android.com/builds/branches/aosp_kernel-common-android13-5.10/grid?legacy=1&selected-targets=kernel_aarch64)。
- **RKP**（Android 13 及以上版本要求）：步骤较复杂且需要 Google 端协助，请尽早申请，以免耽误项目周期（详见「RKP（Android 13+）」）。
- **EDLA 设备**：硬件设计较复杂，涉及驱动更多，GKI 部分的时间可能要拉长 4～6 周。
- **测试执行**：必须使用整机测试，EDLA 设备配套多个屏幕时按最大尺寸屏幕测试。所有测试同步进行且机器无死机等问题时，5 天基本能完成。建议整机数量与周期参考：

| 测试项        | 建议整机数量 | 测试周期 |
| ------------- | ------------ | -------- |
| CTS           | 3+           | 2-4 天   |
| CTS-ON-GSI    | 2            | 2        |
| VTS           | 1            | 1        |
| CTS-Verifier  | 1            | 1        |
| GTS           | 1            | 2        |
| GTS-Verifier  | 1            | 1        |
| APTS          | 1            | 1        |
| STS           | 1            | 1        |

## 认证流程总览与前期准备清单

**认证流程总览：**

```text
资质确认 → 硬件/版本确认 → 获取谷歌包与测试包 → 申请密钥相关账号
    → 固件 GMS 配置 → 密钥烧写与签名 → 搭建主机环境 → 自测通过全部 xTS
    → 提交 3PL 正式认证 → 认证通过 → 量产（专用 keybox、量产签名）
```

**为加快认证测试进展，测试开始前请先申请以下内容：**

| 序号 | 事项                                          | 详见   |
| ---- | --------------------------------------------- | ------ |
| 1    | 向 3PL 申请 sub-license                       | 「Keymaster 与 Optee（sub-license）」 |
| 2    | 向 3PL 申请 keybox                            | 「Attestation Key（Google Keybox）」 |
| 3    | 向 3PL 申请 GTS 测试 APE_API_KEY              | 「GTS」 |
| 4    | 向 Google 申请 android-partner-api@company.com 账号并申请 RKP | 「RKP（Android 13+）」 |

---

# 硬件与版本要求

本章列出硬件要求及 Android 13 起各版本的新要求；Android 12 及更早版本的专项说明（内核版本选择、incrementalfs）见附录 C。

## 硬件要求

- 主板必须有硬件 RTC（**不能是虚拟 RTC**）且存在节点 `/sys/class/rtc/rtc0/`。
- 机器必须有 Microphone，可以是内置 Mic 或 USB Mic（**若只有 USB Mic 则必须切成内置 Mic**），测试前需保证机器录音正常。
- 机器必须有 BLE 功能（Bluetooth Low Energy）：Android 11 及以上版本要求 [Nearby Share](https://docs.partner.android.com/gms/policies/domains/reqs?authuser=2#nearby-share)，该功能依赖 BLE。
- 机器若有 Type-C 口则**该 Type-C 口必须支持 OTG 功能**，否则 GTS Interactive 会有 fail 项，硬件设计时请务必确认清楚。
- 机器相关 feature 若有变更，**则必须重新完整过 GMS 认证**，过完 GMS 认证的固件请不要再修改 feature。
- EDLA 设备大多使用 USB Camera，而非 MIPI 这类内置 Camera。过认证时 3PL 测试不会指定某一种 Camera 型号，而 CTS 中测试相对比较严格，目前已经通过认证的 sensor 型号见附录 B。

## Android 13 新要求

- Android 13+ 版本新设备 DDR 内存必须大于等于 2GB，2GB 以下 DDR 不能过 GMS 认证（包括 Go 版本）。参考 [Android Go 配置要求](https://docs.partner.android.com/gms/policies/domains/reqs?authuser=3#10_android_go)。
- Android 13+ 版本新增 RKP（Remote Key Provisioning）要求，详见「RKP（Android 13+）」。

## Android 14 新要求

- Android 14+ 版本需要 3GB 及以上 DDR 内存才能够申请 Go 版本的 GMS 认证。
- Android 14+ 版本要求**CPU 必须有大核，否则无法过 MADA/EDLA 认证**。
- Android 14+ 版本新增 Device ID Attestation 要求，详见「Device ID Attestation（Android 14+）」。
- Android 14+ 版本**新设备** MADA/EDLA 认证**只支持 64-bit only 设备**过认证，需要配置相关宏，**老版本 LR 升级不受此限制**。

配置 64-bit only 的方法如下：

```makefile
# device/rockchip/rk3588/rk3588s_u/BoardConfig.mk
DEVICE_IS_64BIT_ONLY := true

# 并且需确保 second 配置都为空，可以通过 get_build_var TARGET_2ND_ARCH 确认
TARGET_2ND_ARCH :=
TARGET_2ND_ARCH_VARIANT :=
TARGET_2ND_CPU_ABI :=
TARGET_2ND_CPU_ABI2 :=
TARGET_2ND_CPU_VARIANT :=
```

## Android 15 新要求（GRF）

Android 15+ 版本引入了 GRF（Google Requirements Freeze）功能，要求使用 `Android 14 VENDOR + Android 15 SYSTEM` 组合方式编译 GRF 固件。

### GRF 支持平台

| 平台认证版本 | GRF 版本 | Android 15 | Android 16 | Android 17 |
| ------------ | -------- | ---------- | ---------- | ---------- |
| RK3326       | 14       | Y          | Y          | Y          |
| RK3399       | 14       | Y          | Y          | Y          |
| RK3562       | 14       | Y          | Y          | Y          |
| RK356x       | 14       | Y          | Y          | Y          |
| RK3576       | 14       | Y          | Y          | Y          |
| RK3588       | 14       | Y          | Y          | Y          |

### GRF 固件编译方法

1. **SDK 工程**：需要下载 2 套 SDK 工程（Android 14 SDK 和 Android 15 SDK）。
2. **配置固件**：使用脚本 `Android15_SDK/vendor/gms_tools/merge_unity.sh` 配置 GRF 固件（需确保两边基本配置一致）。
3. **编译镜像**：编译生成的 `update.img` 即为最终 GMS 认证测试固件和发货固件。

### GRF 固件验证方法

编译完成后，通过检查 `api_level` 属性值验证 GRF 固件是否编译成功：

```shell
console:/ $ getprop | grep api_level
[ro.board.first_api_level]: [34]              # Vendor API Level (Android 14)
[ro.llndk.api_level]: [202404]
[ro.product.first_api_level]: [35]            # Product API Level (Android 15)
[ro.vendor.api_level]: [34]                   # 与 ro.board.first_api_level 一致
```

### GRF 配置宏

Android 14+ 版本启用 GRF 功能时，必须配置 `BOARD_SHIPPING_API_LEVEL` 宏：

> 📖 注意区分：`BOARD_SHIPPING_API_LEVEL`（生成 ro.board.first_api_level，芯片认证版本）与 `PRODUCT_SHIPPING_API_LEVEL`（生成 ro.product.first_api_level，产品首发版本）含义不同。LR 升级时 PRODUCT 保持不变（见「修改系统 API 等级」），BOARD 按 GRF 规则配置。

```makefile
# device/rockchip/rk3588/rk3588_t/mk.mk
BOARD_SHIPPING_API_LEVEL := 34
```

> ⚠️ **重要说明**：
>
> - Android 13 及以前版本不属于 GRF 范畴，**不需要**配置此宏。
> - Android 13 LR 升级到 Android 14 版本时，需要**删掉**此宏。
> - 未正确配置会导致以下测试失败：
>
> ```shell
> GtsOsTestCases
> com.google.android.os.gts.GoogleRequirementFreezeTest#testChipsetInfo
> ```

## Android 16 新要求（SSI）

Android 16+ 版本引入了 SSI（Shared System Image）功能，大部分平台需要使用 `Android 14 VENDOR + Android 16 SYSTEM` 组合方式编译 GRF+SSI 固件。

### SSI 支持平台

| 平台认证版本 | GRF 版本 | Android 16 | Android 17 | Android 18 | Android 19 |
| ------------ | -------- | ---------- | ---------- | ---------- | ---------- |
| RK3326       | 14       | Y          | Y          | N          | N          |
| RK3399       | 14       | Y          | Y          | N          | N          |
| RK3562       | 14       | Y          | Y          | N          | N          |
| RK356x       | 14       | Y          | Y          | N          | N          |
| RK3576       | 14       | Y          | Y          |            |            |
| RK3588       | 14       | Y          | Y          |            |            |
| RK3572       | 16       | Y          | Y          | Y          | Y          |

> 📖 **详细说明**：
>
> - 大部分平台：请参考 `RKDocs/android/Rockchip_Developer_Guide_Android16_SSI_SDK_CN.pdf`
> - RK3572 平台：提供完整 SDK，不需要组合编译
> - RK3576/RK3588 的 Android 18/19/20/21 支持情况待后续和 Google 签署 GRF18

### SSI 固件编译方法

**方法 1：SSI 组合编译（大部分平台）**

1. **SDK 工程**：需要下载 2 套 SDK 工程（Android 14 SDK 和 Android 16 SDK）。
2. **编译脚本**：使用 `Android16_SDK/device/rockchip/rockchip_generic/vendorsetup.sh` 脚本进行组合编译。
3. **生成固件**：编译生成的 `update.img` 即为完整的 GRF+SSI 认证测试固件。

**方法 2：完整 SDK 编译（仅 RK3572）**

- RK3572 平台提供完整的 Android 16 SDK，无需与其他 SDK 组合，直接编译即可。

---

# 软件包与资源获取

## 资源下载渠道（FTP 服务器）

本指南涉及的安全补丁、测试包、工具等资源均可从 Rockchip FTP 服务器获取，全部下载地址汇总见附录 A。

| 地址                     | 账户      | 密码                     |
| ------------------------ | --------- | ------------------------ |
| ftp://ftp.rock-chips.com | xzj-guest | <凭据见内部渠道，勿入公开文档> |

> FTP 密码不随文档分发，请向平台负责人索取；请勿提交到任何代码仓库。

## 谷歌包获取

GMS 认证需要集成以下三个包：GMS 包、mainline 包、prebuilts 包。

| 谷歌包      | 预置目录                                                            | 更新方法 |
| ----------- | ------------------------------------------------------------------- | -------- |
| GMS 包      | vendor/partner_gms                                                  | 比对更新 |
| mainline 包 | vendor/partner_modules                                              | 删除更新 |
| prebuilts 包| prebuilts/module_sdk（**整个目录**必须同步替换**同个 mainline 包**文件） | 删除更新 |

- GMS 包下载地址：https://docs.partner.android.com/gms/building/integrating/gms-download
- 集成 mainline 包时，请务必确认 mainline 包文档中提到的补丁必须在 SDK 中存在，否则编译报错。
- 最新 mainline 包下载地址：<https://releasetracker.partner.android.com/>
- 最新 mainline 包及 SDK 补丁下载地址：<https://docs.partner.android.com/mainline/release/release-notes>
- GMS 包版本有效期查询网址：`https://docs.partner.android.com/gms/building/integrating/gms-download`
- GMS 包版本信息获取：`getprop | grep ro.com.google.gmsversion`

```makefile
/vendor/partner_gms/products/gms_package_version.mk:    GMS_PACKAGE_VERSION_ID := 14_202403
/vendor/partner_gms/products/gms.mk:      ro.com.google.gmsversion=$(GMS_PACKAGE_VERSION_ID)
```

**获取方式分三种情况：**

1. 没有 MADA/EDLA 资质的客户不能自己下载，我司也无法提供 Google 包，需要找 3PL 实验室获取。
2. 拥有 MADA/EDLA 资质的客户建议使用我们的 Express 分支，同步下来的 GMS 包是符合 GMS Express Plus 规定的，同步方法见「GMS Express」。
3. 拥有 MADA/EDLA 资质的客户想要自己下载 GMS 包，按以下步骤操作。

## 测试包获取

- 测试包版本：要求使用 Google 官方发布的最新测试包（[测试包版本在线查询](https://docs.qq.com/sheet/DVG5KcFNnU2ZFZG9j?tab=BB08J2&u=74e1e99829764a9b8a46607a5c6980cf)），Google 每季度更新一次（即 2/5/8/11 月）。
- 测试包下载链接见附录 A，或从 FTP 服务器目录 `GMS-Test-Suite/xTS` 获取。
- PAB 包：Google 每日构建版本（详见「PAB 每日构建」）。

MADA/EDLA 认证测试包括以下模块：

| 模块            | 固件类型      | 说明                                                |
| --------------- | ------------- | --------------------------------------------------- |
| CTS             | user 固件     |                                                     |
| CTS-ON-GSI      | user 固件     | 烧写 Google 签名 system.img                          |
| GTS             | user 固件     |                                                     |
| STS             | userdebug 固件| 测试包每月第 1 个周三更新                            |
| VTS             | user 固件     | 烧写 Google 签名 system.img 和固件 vendor_boot-debug.img |
| CTS-Verifier    | user 固件     |                                                     |
| GTS-Verifier    | user 固件     | 仅 Android 13 版本需要                              |
| GTS Interactive | user 固件     | Android 13+ 版本新增要求（android-gts-11-R2 以上套件） |
| GTS Root        | user 固件     | 烧写固件 vendor_boot-debug.img                      |
| Checklist       | user 固件     | EDLA 认证也需要测试 Checklist                       |
| BTS             | user 固件     |                                                     |
| GOATS           | userdebug 固件| 仅 Android 11 及以下 Go 版本需要                    |
| APTS            | userdebug 固件| 仅 Android 12 及以上 Go 版本需要                    |

## PAB 每日构建

PAB（Partner Android Build）为 Google 每日构建版本，用于提前排查某些 fail 项是否已被 Google 修复。各 Android 版本 PAB 测试包下载地址见附录 A。

---

# 固件基础配置

本章为固件 GMS 配置的基础部分。可先执行「一键配置脚本」完成基础配置，再运行「配置检查脚本」核对；未 Pass 的项按对应小节修复，直到全部检查项 Pass。

## 配置检查脚本

Rockchip 提供 GMS 固件配置检查脚本，在 `lunch` 项目后使用脚本检查固件配置，**务必保证脚本所有项的检查结果都 Pass** 再进行 GMS 认证测试：

```shell
source build/envsetup.sh
lunch rk3588s_t-user

source device/rockchip/common/scripts/check_gms_env.sh
```

若 u-boot 相关宏已按文档配置，但脚本检查结果仍然 Failed，需要先编译 u-boot 再用脚本检查。例如：

```shell
Android_SDK$ source device/rockchip/common/scripts/check_gms_env.sh
grep: u-boot/.config: No such file or directory
 [Failed]       "CONFIG_ANDROID_AB=y" Check Failed! Expect "CONFIG_ANDROID_AB=y"
 "Android 11+ MUST enable A/B update."
...

解决方法：Android_SDK/u-boot$ ./make.sh rk3588
```

## 一键配置脚本

Rockchip 提供 GMS 固件配置脚本，工程 source 和 lunch 后执行脚本即可完成 GMS 固件配置（主要是对本章各节相关宏的配置）：

```shell
source device/rockchip/common/scripts/GMS_Configuration.sh
```

## 内核编译要求

在编译 kernel 时，请确认使用 Clang 进行编译（一键编译命令 `./build.sh -CK`），否则 VTS 测试会产生如下 fail：

```shell
vts_kernel_toolchain
KernelVersionTest#IsClang
```

相关逻辑在 `Android_SDK/build.sh`：当 `BUILD_KERNEL_WITH_CLANG=true` 时，arm64 追加 `CROSS_COMPILE=aarch64-linux-gnu- LLVM=1 LLVM_IAS=1`，否则使用 `CC=clang LD=ld.lld`。

如果是编译 Android Go 版本，请使用 `android-10-go.config` 代替 `android-10.config`（Android 11/13 版本把 10 更换为 11/13 即可），例如：

```shell
make ARCH=arm64 rockchip_defconfig android-10-go.config rk3326.config
make ARCH=arm64 rockchip_defconfig android-11-go.config rk3326.config
```

如果提示 rkxxxx.config 不存在，可以不加。

**以下部分涉及 Android 编译，注意检查 `device/rockchip/rkxxxx/BoardConfig.mk` 的配置。**

## GMS 包使能

```makefile
device/rockchip/rk3588/BoardConfig.mk
BUILD_WITH_GOOGLE_MARKET := true
# 含radio的设备（即带有4G通讯功能）请配置以下配置，其余设备保持false
BUILD_WITH_GOOGLE_MARKET_ALL := true
# 编译user固件时，请把下面的宏设成false，RK的压力测试工具将会移除，否则无法正常启动
PRODUCT_HAVE_RKAPPS := false
```

如果需要使用 Android Go 的 2GB 版本，添加如下修改（Android 13 及以上版本 DDR 2GB 以下不能过 MADA/EDLA 认证）：

```diff
Android_SDK/device/rockchip/common$ git diff modules/gms.mk
   TMP_GMS_VAR := gms
   TMP_MAINLINE_VAR := mainline_modules
   ifeq ($(strip $(BUILD_WITH_GO_OPT)),true)
     # 2G A Go
-    #TMP_GMS_VAR := $(TMP_GMS_VAR)_go_2gb
+    TMP_GMS_VAR := $(TMP_GMS_VAR)_go_2gb
```

工程 source 和 lunch 后可通过命令查看 GMS 用哪个 mk 配置文件：

```shell
Android_SDK$ get_build_var TMP_GMS_VAR
gms-mandatory                       ## vendor/partner_gms/products/gms-mandatory.mk
```

若没有使用 GMS Express 分支（即未配置宏 BUILD_WITH_GOOGLE_GMS_EXPRESS := true）则默认使用 gms.mk。

## EEA 配置

针对欧盟出售的设备，只有做 EEA 的设备才需要配置，其他设备请留空。（[EEA 固件配置说明](https://docs.partner.android.com/gms/policies/regional/eea-builds)）

```makefile
BUILD_WITH_EEA := true
BUILD_WITH_EEA_TYPE := type1 (根据自己的EEA类型配置)
```

## Hardware Features

请仔细和硬件及驱动同事确认设备所支持的硬件，如果硬件不支持（如陀螺仪、BLE 等），软件上一定要移除。**注意：Android 11 及以上版本要求 Nearby Share，该功能依赖 BLE，设计硬件时务必注意！** 可以通过以下宏控制，没有对应宏的，请到 `frameworks/native/data/etc/` 下将对应的 feature.xml 删除：

```makefile
BOARD_GRAVITY_SENSOR_SUPPORT := true
BOARD_COMPASS_SENSOR_SUPPORT := true
```

例如，删除 BLE：

```makefile
BOARD_BLUETOOTH_LE_SUPPORT := false
```

若机器没有 GPS 功能，也不能移除下面两个 feature（网络定位需要使用）：

```text
android.hardware.location
android.hardware.location.network
```

若机器没有任何传感器（即 `pm list features | grep sensor` 查询为空），则软件上要移除传感器服务：

```diff
device/rockchip/common/device.mk:
-# Sensor HAL
-PRODUCT_PACKAGES += \
-    android.hardware.sensors@1.0-service \
-    android.hardware.sensors@1.0-impl \
-    sensors.$(TARGET_BOARD_HARDWARE)

device/rockchip/common/manifests/manifest_level_33.xml:
-    <hal format="hidl">
-        <name>android.hardware.sensors</name>
-        <transport>hwbinder</transport>
-        <version>1.0</version>
-        <interface>
-            <name>ISensors</name>
-            <instance>default</instance>
-        </interface>
-    </hal>
```

注：上述 manifests 配置文件生成目录 /vendor/etc/vintf/manifest.xml。

## FRP（Factory Reset Protection）

GMS 需要启用 FRP。有关此功能的详细介绍，请参阅随附的 SDK 文档：
`RKDocs/android/Rockchip_Introduction_Android_Factory_Reset_Protection_CN&EN.pdf`

```makefile
BUILD_WITH_GOOGLE_FRP := true
```

## AVB（Android Verified Boot）与 A/B 升级

GMS 需要启用 AVB。有关此功能的详细介绍，请参阅随附的 SDK 文档：
`RKDocs/common/security/Rockchip_Andoid15_SecurityBoot_AVB_Developer_Guide_CN.pdf`

```makefile
BOARD_AVB_ENABLE := true            ## 若没有启用AVB则不能锁定机器，否则会导致机器无法开机
```

为方便开发与调试，SDK 默认代码没有开启 AVB，也没有锁定 bootloader。这会导致通过认证后也无法显示已认证（见「通用问题」）。**量产前**请在 uboot 目录打上以下补丁，以确保刷 key 时能够同时锁定 bootloader、正常显示已认证；调试阶段建议先不加补丁，否则烧写不是同一套固件时会无法启动：

```shell
RKDocs/android/patches/gms/0001-libavb-Lock-the-device-when-the-device-init-or-write.patch
```

**虚拟 A/B：** Android 11 及以上版本需要启用虚拟 A/B，例如：

```makefile
BOARD_USES_AB_IMAGE := true
BOARD_ROCKCHIP_VIRTUAL_AB_ENABLE := true

# 下面这段在配置时如果没有，请一起添加
ifeq ($(strip $(BOARD_USES_AB_IMAGE)), true)
  include device/rockchip/common/BoardConfig_AB.mk
  TARGET_RECOVERY_FSTAB := device/rockchip/rk356x/rk3566_rgo/recovery.fstab_AB
endif
```

Android 13 使用 GKI 的平台，需要启用压缩虚拟 A/B：

```makefile
BOARD_ROCKCHIP_VIRTUAL_AB_COMPRESSION := true
```

如果编译时提示默认的分区大小不够，可以手动配置：

```diff
Android_SDK/device/rockchip/rk3588$ git diff rk3588_s/BoardConfig.mk
 ifeq ($(strip $(BOARD_USES_AB_IMAGE)), true)
   include device/rockchip/common/BoardConfig_AB.mk
   TARGET_RECOVERY_FSTAB := device/rockchip/rk356x/rk3566_rgo/recovery.fstab_AB
 endif

+ # 以下这段overlay必须要放到 include device/rockchip/common/BoardConfig_AB.mk 之后
+BOARD_SUPER_PARTITION_SIZE := 4294967296
+BOARD_ROCKCHIP_DYNAMIC_PARTITIONS_SIZE := $(shell expr $(BOARD_SUPER_PARTITION_SIZE) - 4194304)
```

开启 A/B 时，uboot 中也要一起打开 A/B 的配置，例如 RK3566/RK3568：

```diff
Android_SDK/u-boot$ git diff configs/rk3568_defconfig
+CONFIG_ANDROID_AB=y
 CONFIG_OPTEE_CLIENT=y
 CONFIG_OPTEE_V2=y
```

**状态确认与相关测试项：**

- 查看机器是否启用 AVB：`pm list features | grep android.software.verified_boot`。未启用时会有如下 fail：

  ```shell
  CtsSecurityTestCases
  android.security.cts.VerifiedBootTest#testVerifiedBootSupport
  测试报错：java.lang.AssertionError: Verified boot must be supported on the device
  ```

- 查看机器是否启用 A/B：`ls -l /dev/block/by-name/`。
- **注意**：若没有启用 AVB 但锁定机器（`fastboot oem at-lock-vboot`），会导致机器无法开机。报错关键字：`avb_slot_verify.c:763: ERROR: vbmeta: Error verifying vbmeta image: OK_NOT_SIGNED`。两种解锁开机方法：
  1. 固件烧写工具（RKDevTool.exe）→ 高级功能 → 擦除所有 → 机器重启；
  2. 开机串口按 `CTRL+C` 进入 cmdline 模式，串口输入 `fastboot usb 0` 进入 fastboot 模式，adb 口输入 `fastboot oem at-unlock-vboot`。

## SELinux

GMS 需要启用 SELinux。开启 SELinux 后可能会导致某些功能不正常，具体说明及修改方法请参考随附的 SDK 文档：
`RKDocs/android/Rockchip_Developer_Guide_Android_SELinux(Sepolicy)_CN.pdf`

```makefile
device/rockchip/common/BoardConfig.mk:
BOARD_SELINUX_ENFORCING ?= true
```

**SELinux 权限扫描工具**（Android 12 及以上版本提供，开始测试前务必在 userdebug 固件上反复扫描），工具位于 `RKTools/linux/Android_Devices_SELinux_Tool`，使用方法参照工具目录下 `README.md`，典型流程：

```shell
$ adb root
$ adb shell
console:/ $ chmod +x /data/local/tmp/rockchip_selinux_tools64
console:/ $ ./data/local/tmp/rockchip_selinux_tools64
## 将扫描结果添加到 genfs_contexts，例如：
genfscon sysfs /devices/platform/av1d-master/wakeup     u:object_r:sysfs_wakeup:s0
genfscon sysfs /devices/platform/es8388-sound/extcon    u:object_r:sysfs_extcon:s0
```

将扫描结果添加到宏 `BOARD_SEPOLICY_DIRS` 定义的权限文件（例如 `device/rockchip/rk3399/sepolicy_vendor/genfs_contexts`）。目录可通过工程 source 和 lunch 后执行 `get_build_var BOARD_SEPOLICY_DIRS` 查询。

- 检查修改是否添加成功：`cat /vendor/etc/selinux/vendor_sepolicy.cil`。
- MADA/EDLA 认证**不能修改 /system/sepolicy 目录下任何权限**，SELinux 权限相关修改请到 device/rockchip 目录。
- MADA/EDLA 认证**不能修改 user 固件默认 adb root 权限**（属性 ro.debuggable），否则可能会导致 adbd 进程挂死、阻塞测试进展和测试报告/日志丢失（报错关键字：`adbd ... Could not set SELinux context`）。

下面 fail 项处理需要用工具扫描 SELinux 权限；若添加权限后仍然测试 fail，可将机器"擦除所有"重新烧写固件再测试：

```shell
netd_integration_test
NetdSELinuxTest#CheckProperMTULabels

SuspendSepolicyTests
SuspendSepolicyTests#SuspendSepolicyTests

CtsSecurityHostTestCases
android.security.cts.SELinuxHostTest#testNoBugreportDenials      ## 需要打开宏 BOARD_SELINUX_ENFORCING ?= true
```

## 安全补丁等级（Security Patch Level）

- 安全补丁下载地址：[Partner_Security_Bulletin](https://drive.google.com/drive/u/0/folders/0B85mEDAGzAbsckRrZFhhV3YwTEk?resourcekey=0-6zNsbY0nWUmYsJO2TF-RZQ) 或附录 A 的 FTP 服务器。
- 安全补丁等级查询：`getprop | grep ro.build.version.security_patch`。
- 安全补丁指导文档：FTP 服务器 `/GMS-Test-Suite/xTS/tools/Rockchip_Android_Security_Patch_Guide.pdf`。
- 安全补丁有效期一般是 3 个月，送测时固件的安全补丁不能过旧，请留意认证窗口的要求（见「认证窗口与平台支持」）。补丁过旧时会有如下 fail：

  ```shell
  GtsOsTestCases
  com.google.android.os.gts.SecurityPatchTest#testSecurityPatchDate
  报错信息：ro.build.version.security_patch should be "2023-03" or later. Found "2022-07-05"
  ```

| Android 版本                | Google 安全补丁分支查询                                       |
| --------------------------- | ------------------------------------------------------------- |
| Android 12（包括 Android 12L）| [android12-security-release](https://cs.android.com/android/platform/superproject/+/android12-security-release:) |
| Android 13                  | [android13-security-release](https://cs.android.com/android/platform/superproject/+/android13-security-release:) |
| Android 14                  | [android14-security-release](https://cs.android.com/android/platform/superproject/+/android14-security-release:) |

按**时间顺序**打完安全补丁后，需要根据实际情况更新系统安全补丁等级属性：

```makefile
build/make/core/version_defaults.mk
PLATFORM_SECURITY_PATCH := 2020-03-05

Android15_SDK/build/make/core/version_util.mk
PLATFORM_SECURITY_PATCH := $(RELEASE_PLATFORM_SECURITY_PATCH)

## Android15_SDK 此处 "ap3a" 会跟着版本变动，可能是 "ap4a" 或 "ap5a"
Android15_SDK/build/release/flag_values/ap3a/RELEASE_PLATFORM_SECURITY_PATCH.textproto
name: "RELEASE_PLATFORM_SECURITY_PATCH"
value: {
  string_value: "2024-10-05"
}
```

**注意：安全补丁等级必须是完整"年-月-日"格式**，否则参数 `--rollback_index` 为空会导致 vbmeta.img 编译报错（`avbtool make_vbmeta_image: error: argument --rollback_index: expected one argument`）。

相关逻辑链：

```makefile
build/make/core/version_util.mk:
ifndef PLATFORM_SECURITY_PATCH_TIMESTAMP
  # Used to indicate the matching timestamp for the security patch string in PLATFORM_SECURITY_PATCH.
  PLATFORM_SECURITY_PATCH_TIMESTAMP := $(shell date -d 'TZ="GMT" $(PLATFORM_SECURITY_PATCH)' +%s)
endif

device/rockchip/common/modules/avb.mk:
BOARD_AVB_ROLLBACK_INDEX ?= $(PLATFORM_SECURITY_PATCH_TIMESTAMP)

build/make/core/Makefile:
ifdef BOARD_AVB_ROLLBACK_INDEX
  BOARD_AVB_MAKE_VBMETA_IMAGE_ARGS += --rollback_index $(BOARD_AVB_ROLLBACK_INDEX)
endif
```

## App 权限

编译 user 固件时，默认会有检查 App 权限的提示。如未配置宏 `BUILD_WITH_GOOGLE_GMS_EXPRESS := true`，会编译报错：

```txt
error: Please note that all your apps MUST be able to get permissions, Otherwise android cannot boot!
```

编译 user 版本必须确认自己的 app 都符合标准 api 且能获取对应的权限，否则会起不来。权限确认无误后可以把报错位置注释：

```diff
Android_SDK/device/rockchip/common$ git diff modules/gms.mk
   ifeq ($(strip $(TARGET_BUILD_VARIANT)), user)
     ifneq ($(strip $(BUILD_WITH_GOOGLE_GMS_EXPRESS)),true)
       $(warning ****************************************)
-      $(error Please note that all your apps MUST be able to get permissions, Otherwise android cannot boot!)
       $(warning After confirming your apps, please remove the above error line!)
       $(warning ****************************************)
```

通常权限问题会导致开机异常，可以将权限模式改为 log，开机时观察 logcat 打印，再将这些有问题的 app 删除或添加权限。**user 固件默认不能使用 adb**，可以烧写 `boot-debug.img` 到 boot 分区（A/B 固件烧到 `boot_a/boot_b`，GKI 则烧写 `vendor_boot-debug.img` 到 `vendor_boot_a/vendor_boot_b`）：

```makefile
device/rockchip/common/modules/gms.mk:
# Enforce privapp-permissions whitelist only for user build.
PRODUCT_PROPERTY_OVERRIDES += \
    ro.control_privapp_permissions=enforce  --> 改为ro.control_privapp_permissions=log
```

搜索 log 关键字 `not in privapp-permissions allowlist`，可以看到类似如下 log：

```shell
W PackageManager: Privileged permission android.permission.READ_WALLPAPER_INTERNAL for package com.google.android.apps.wallpaper (/system_ext/priv-app/WallpaperGoogle) not in privapp-permissions allowlist
...
```

根据 apk 的安装位置，添加对应权限。例如 GMS 包中 system_ext 下的 wallpaper：

```diff
Android_SDK/vendor/partner_gms$ git diff etc/permissions/privapp-permissions-google-system-ext.xml
+    <privapp-permissions package="com.google.android.apps.wallpaper">
+        <permission name="android.permission.READ_WALLPAPER_INTERNAL"/>
+        <permission name="android.permission.SET_WALLPAPER_COMPONENT"/>
+        <permission name="android.permission.CHANGE_OVERLAY_PACKAGES"/>
+        <permission name="android.permission.WRITE_SECURE_SETTINGS"/>
+    </privapp-permissions>
 </permissions>
```

注：请不要编译 RK 压力测试 apk（`RKDeviceTest/Lightning/StressTest/RKUpdateService`），GMS 认证不允许使用。

## GKI 要求

Android 12 及以上版本中，如果 Linux 内核版本大于等于 5.4，则必须使用 GKI（Generic Kernel Image），即：Android 12 仅 RK3588 需要，Android 13 起所有平台都需要。

```makefile
BOARD_BUILD_GKI := true
```

该功能较为复杂，详细的介绍与操作请参考随附的 SDK 文档：`RKDocs/android/Rockchip_Developer_Guide_GKI_CN.pdf`。

- GKI 固件需要使用 Google 官方 Release 的 boot.img 镜像（下载地址见附录 A），boot 分区大小固定 64MB：

```makefile
device/rockchip/common/build/rockchip/Partitions.mk:
  ifeq ($(BOARD_BUILD_GKI),true)
    BOARD_BOOTIMAGE_PARTITION_SIZE ?= 67108864
    BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE ?= 41943040
```

- 查看机器是否启用 GKI：`ls -l /dev/block/by-name/vendor_boot*`。
- GKI 相关测试项：

```shell
CtsHardwareTestCases
android.hardware.input.cts.tests.SonyDualSenseBluetoothTest#testAllKeys

StsHostTestCases
android.security.sts.KernelLtsTest#testRequiredKernelLts_ENFORCING
android.security.sts.KernelLtsTest#testRequiredKernelLts_WARN

vts_fs_test
fs#ErofsSupported

VtsBootconfigTest
VtsBootconfigTest#ProcCmdlineAndroidbootTest
```

---

# 产品客制化

## 机器 SN 码命名规范

烧写 SN 码时机器要进入 bootloader 状态，写号工具在 SDK 目录：

```shell
RKTools/windows/RKDevInfoWriteTool-1.3.0.7z
```

GMS 认证要求 SN 码以字母开头且长度为 7-bit ASCII，RK 限制长度为 6～14 字节。SN 码格式（[CDD 要求](https://source.android.com/docs/compatibility/13/android-13-cdd#32_soft_api_compatibility)）匹配正则表达式 `^[A-Za-z0-9]+$`，**且不能包含 "." "_" 等符号**：

```makefile
hardware/rockchip/drmservice/Android.mk:
# Verify sn with pattern "^[A-Za-z0-9]+$"
ifeq ($(BUILD_WITH_GOOGLE_MARKET), true)
LOCAL_CFLAGS += -DENABLE_SN_VERIFY
endif

hardware/rockchip/drmservice/drmservice.c:
#define SERIALNO_PATTERN "^[A-Za-z0-9]+$"
#define SERIALNO_BUF_LEN 33
```

相关 fail 项：

```shell
CtsAppSecurityHostTestCases
android.appsecurity.cts.AccessSerialNumberTest#testGetSerialReturnsExpectedFormat

CtsUsbTests
com.android.cts.usb.TestUsbTest#testUsbSerialReadOnDeviceMatches
```

## 修改系统 API 等级

通过属性 `getprop | grep first_api_level` 获取当前系统 API 等级，若需要修改参照下面：

```makefile
device/rockchip/rk3588/rk3588_t/rk3588_t.mk:     PRODUCT_SHIPPING_API_LEVEL := 34
build/make/core/main.mk:
    ifdef PRODUCT_SHIPPING_API_LEVEL
        ADDITIONAL_VENDOR_PROPERTIES += ro.product.first_api_level=$(PRODUCT_SHIPPING_API_LEVEL)
    endif

device/rockchip/rk3588/BoardConfig.mk:           BOARD_SHIPPING_API_LEVEL := 34
build/make/core/main.mk:
    ifdef BOARD_SHIPPING_API_LEVEL
        ADDITIONAL_VENDOR_PROPERTIES += ro.board.first_api_level=$(BOARD_SHIPPING_API_LEVEL)
    endif

编译生成目录：vendor/build.prop
```

LR 版本需要保持宏 `PRODUCT_SHIPPING_API_LEVEL` 值不变，比如 Android 13 版本 LR 升级到 Android 14 版本，配置宏 `PRODUCT_SHIPPING_API_LEVEL := 33`。

> 📖 **GRF 配置说明**：Android 14+ 版本的 GRF 功能配置方法请参考「Android 15 新要求（GRF）」。

## 修改系统 dpi 和 aapt 匹配

当系统 dpi 和 aapt 不匹配时会产生如下 fail 项，需要保证 `ro.sf.lcd_density` 和 `PRODUCT_AAPT_PREF_CONFIG` 匹配且符合 Google 标准：

```shell
CtsThemeHostTestCases
android.theme.cts.ThemeHostTest#testThemes

报错信息：FAILURE: junit.framework.AssertionFailedError: 36 failures in theme test
```

根据产品的屏幕物理尺寸和分辨率（`wm size`）计算系统最理想的 dpi 值：[dpi 在线计算器](https://ppi.ihei5.com/)。标准 dpi 值可查看 Google 在线文档：[dpi 和 aapt 匹配关系](https://source.android.com/docs/compatibility/12/android-12-cdd#37_runtime_compatibility)。例如计算出 dpi=200，则就近选择 213 dpi（tvdpi）按照下面配置，且需要同时保证 `PRODUCT_AAPT_CONFIG` 列表包含 tvdpi：

```makefile
device/rockchip/rk3588/rk3588_t/rk3588_t.mk:    PRODUCT_PROPERTY_OVERRIDES += ro.sf.lcd_density=213
device/rockchip/rk3588/rk3588_t/rk3588_t.mk:    PRODUCT_AAPT_PREF_CONFIG := tvdpi
device/rockchip/common/device.mk:   PRODUCT_AAPT_CONFIG ?= normal large xlarge hdpi tvdpi xhdpi xxhdpi
```

## 修改系统 clientidbase 属性

根据 MADA/EDLA 资质修改 ro.com.google.clientidbase 属性，**请不要使用我司的资质 "android-rockchip"**：

```diff
Android_SDK/vendor/rockchip/common$ git diff gms/gms.prop
+ro.com.google.clientidbase=android-xxx   ## 替换为客户自己的 MADA ID，不能用 android-rockchip

编译结果: out/target/product/rk3588s_t/system/build.prop
```

```makefile
device/rockchip/common/modules/gms.mk:
ifeq ($(strip $(BUILD_WITH_GOOGLE_MARKET)), true)
  ......
  $(warning Please set client id with your own MADA ID!)
  TARGET_SYSTEM_PROP += vendor/rockchip/common/gms/gms.prop
```

## 修改系统 ro.product.\*\*\* 属性

系统属性来源（示例值）：

```text
[ro.product.brand]: [rockchip]
[ro.product.device]: [rk3588_t]
[ro.product.manufacturer]: [rockchip]
[ro.product.model]: [rk3588_t]
[ro.product.name]: [rk3588_t]
```

属性由 build 系统根据以下宏生成（build/make/core/product.mk、sysprop.mk、product_config.mk），未定义时取默认值：

| 宏（可修改）                     | 未定义时默认取值   |
| -------------------------------- | ------------------ |
| PRODUCT_SYSTEM_NAME              | PRODUCT_NAME       |
| PRODUCT_SYSTEM_DEVICE            | PRODUCT_DEVICE     |
| PRODUCT_SYSTEM_BRAND             | PRODUCT_BRAND      |
| PRODUCT_SYSTEM_MODEL             | PRODUCT_MODEL      |
| PRODUCT_SYSTEM_MANUFACTURER      | PRODUCT_MANUFACTURER |
| TARGET_DEVICE                    | PRODUCT_DEVICE     |

修改产品 mk 即可：

```makefile
device/rockchip/rk3588/rk3588_t/rk3588_t.mk:
    PRODUCT_NAME := rk3588_t
    PRODUCT_DEVICE := rk3588_t
    PRODUCT_BRAND := rockchip                               ## 修改PRODUCT_BRAND值
    PRODUCT_MODEL := rk3588_t
    PRODUCT_MANUFACTURER := rockchip
```

编译结果：

```text
out/target/product/rk3588s_t/system/build.prop
out/target/product/rk3588s_t/vendor/build.prop
```

## 修改系统 Fingerprint 指纹

**Fingerprint 定义**（build/make/core/sysprop.mk）：

```makefile
# Android14
ifeq (,$(strip $(BUILD_FINGERPRINT)))
  ifdef ROCKCHIP_BUILD_NUMBER
    BF_BUILD_NUMBER := $(ROCKCHIP_BUILD_NUMBER)
  else
    ifeq ($(strip $(HAS_BUILD_NUMBER)),false)
      BF_BUILD_NUMBER := $(BUILD_USERNAME)$$($(DATE_FROM_FILE) +%m%d%H%M)
    else
      BF_BUILD_NUMBER := $(file <$(BUILD_NUMBER_FILE))
    endif
  endif
  BUILD_FINGERPRINT := $(PRODUCT_BRAND)/$(TARGET_PRODUCT)/$(TARGET_DEVICE):$(PLATFORM_VERSION)/$(BUILD_ID)/$(BF_BUILD_NUMBER):$(TARGET_BUILD_VARIANT)/$(BUILD_VERSION_TAGS)
endif

# Android15
BUILD_FINGERPRINT := $(PRODUCT_BRAND)/$(TARGET_PRODUCT)/$(TARGET_DEVICE):$(PLATFORM_VERSION)/$(BUILD_ID)/$(BUILD_NUMBER_FROM_FILE):$(TARGET_BUILD_VARIANT)/$(BUILD_VERSION_TAGS)
```

若需要修改各字段，按下面对应关系修改相关宏定义：

| Fingerprint 字段     | 修改位置                                                     |
| -------------------- | ------------------------------------------------------------ |
| PRODUCT_BRAND        | device/rockchip/rk3588/rk3588_t/rk3588_t.mk：`PRODUCT_BRAND := rockchip` |
| TARGET_PRODUCT       | build/make/envsetup.sh：`TARGET_PRODUCT=$product`（即 lunch 选项） |
| TARGET_DEVICE        | build/make/core/product_config.mk：`TARGET_DEVICE := $(PRODUCT_DEVICE)`；产品 mk：`PRODUCT_DEVICE` |
| PLATFORM_VERSION     | build/make/core/version_util.mk：`PLATFORM_VERSION := $(PLATFORM_VERSION_LAST_STABLE)`；version_defaults.mk：`PLATFORM_VERSION_LAST_STABLE := 16` |
| BUILD_ID             | build/make/core/build_id.mk：`BUILD_ID=TQ3C.230805.001.B2`   |
| BUILD_NUMBER         | 测试期可通过 ROCKCHIP_BUILD_NUMBER 固定（见下文）             |
| TARGET_BUILD_VARIANT | build/make/envsetup.sh：`TARGET_BUILD_VARIANT=$variant`（即 lunch 选项） |

**测试期固定 Fingerprint（推荐）**：在测试过程中可能需要调整固件。建议在测试之前用以下补丁固定指纹，以免在更新固件后无法继续 retry 测试（见「测试术语与通用命令」）：

```diff
Android_SDK/device/rockchip/common$ git diff prebuild.mk
 -include $(TARGET_DEVICE_DIR)/prebuild.mk
+ROCKCHIP_BUILD_NUMBER := 202001 (写一串数字即可，自己定)
```

**Google 要求**：

- 过 MADA/EDLA 认证产品的 Fingerprint 必须是唯一的（[相关说明](https://docs.partner.android.com/gms/building/integrating/gms-build#creating)），且拿到认证后 Fingerprint 不能修改。
- Fingerprint 长度为 7-bit ASCII，不能包含空格，且第一个字段 PRODUCT_BRAND 不能包含 "_" 下划线，否则 Google Play Store 识别失败：

```shell
CtsOsTestCases
android.os.cts.BuildVersionTest#testBuildFingerprint

当前Fingerprint值：Rockchip_Worship_Player/rk3399_t/rk3399_t:13/TQ2B.230505.005.A1/202303:user/release-keys
报错信息：junit.framework.ComparisonFailure: expected:<Rockchip[ Worship ]Player> but was:<Rockchip[_Worship_]Player>
错误说明：第一个字段 "PRODUCT_BRAND := Rockchip_Worship_Player" 不能包含 "_" 下划线
```

## 修改系统 data 分区文件格式

- MADA/EDLA 认证不支持 `ext4` 文件格式，需要保证 userdata 分区的文件格式为 `f2fs` 且分区加密：

```shell
$ adb shell cat vendor/etc/fstab.rk30board | grep userdata
```

- Android 14 版本且内核 kernel-5.15 以上要求 /metadata 分区和 /data 分区（即 userdata）必须使用 f2fs 文件格式（[分区文件格式要求](https://docs.partner.android.com/gms/policies/vsr/vsr-14#device-partition-requirements)）：

```shell
CtsSecurityHostTestCases
android.security.cts.MetadataEncryptionTest#testMetadataEncryptionIsEnabled

报错信息：java.lang.AssertionError: Metadata encryption must be enabled
解决方法：GMS认证要求userdata分区必须添加加密标识，默认userdata分区格式f2fs已经加密
fileencryption=aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized,keydirectory=/metadata/vold/metadata_encryption,checkpoint=fs

标识含义
fileencryption=aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized  表示加密算法和优化选项的组合
keydirectory=/metadata/vold/metadata_encryption  表示密钥文件的存储目录
checkpoint=fs  表示UDC机制(User Data Checkpoint)即支持data分区回滚
```

注意：开启虚拟 A/B 时，若 userdata 分区格式不一致，系统将无法开机（报错关键字：`credstore ... chdir: /data/misc/credstore: No such file or directory`）。解决方法：保证下面 3 个文件配置一致（同时为 f2fs 或 ext4）：

```makefile
device/rockchip/rk3588/device.mk:
BOARD_USERDATAIMAGE_FILE_SYSTEM_TYPE := f2fs

device/rockchip/rk3588/rk3588_t/recovery.fstab_AB:
/dev/block/by-name/userdata    /data    f2fs    defaults    defaults

device/rockchip/common/scripts/fstab_tools/fstab.in:
/dev/block/by-name/userdata    /data    f2fs    noatime,nosuid,nodev,discard,reserve_root=32768,resgid=1065
```

## Camera 相关修改

Camera 相关 feature 说明：

```shell
console:/ $ pm list features | grep camera
feature:android.hardware.camera                 ## 后摄Camera
feature:android.hardware.camera.any             ## 必须(只要有Camera必须申明该feature)
feature:android.hardware.camera.external        ## Usb Camera
feature:android.hardware.camera.front           ## 前摄Camera
```

若需要将 USB Camera 配成前摄或后摄，按照下面修改：

```diff
Android_SDK/hardware/interfaces/camera$ git diff device/3.4/default/ExternalCameraDevice.cpp
-    const uint8_t facing = ANDROID_LENS_FACING_EXTERNAL;
+    const uint8_t facing = ANDROID_LENS_FACING_FRONT;            ## 后摄配置ANDROID_LENS_FACING_BACK
     UPDATE(ANDROID_LENS_FACING, &facing, 1);
```

测试项 BYOD Managed Provisioning - Camera support cross profile video capture (with extra output path) 报错（空指针挂死）：

```diff
解决方法：Android_SDK/packages/apps/Camera2$ git diff src/com/android/camera/VideoModule.java
     if (mIsVideoCaptureIntent) {
         // if no file save is needed, we can show the post capture UI now
         showCaptureResult();
-    }
-    if (mVideoFileDescriptor != null) {
+    }else if (mVideoFileDescriptor != null) {
         saveVideo();
     }
```

测试项 BYOD Managed Provisioning - Camera support cross profile video capture (without extra output path) 报错：

```diff
解决方法：Android_SDK/packages/apps/Camera2$ git diff src/com/android/camera/VideoModule.java
     if (shouldAddToMediaStoreNow && !fail) {
-        if (mIsVideoCaptureIntent) {
+        if (mIsVideoCaptureIntent && mActivity.getIntent().getExtras() != null) {
             // if no file save is needed, we can show the post capture UI now
```

若机器没有 Camera，则 CTS-Verifier 要求不能出现下面 3 个测试项：

```text
BYOD Managed Provisioning - Camera support cross profile image capture
BYOD Managed Provisioning - Camera support cross profile video capture (with extra output path)
BYOD Managed Provisioning - Camera support cross profile video capture (without extra output path)
```

解决方法：移除上面 Camera 相关 feature 申明，移除 Camera2 应用：

```diff
Android_SDK/build/make$ git diff target/product/handheld_product.mk
 PRODUCT_PACKAGES += \
     Browser2 \
     Calendar \
-    Camera2 \

Android_SDK/device/rockchip/common$ git diff ./overlay/frameworks/base/core/res/res/values/config.xml
     <!-- Whether this device is supporting the software microphone toggle -->
     <bool name="config_supportsMicToggle">true</bool>
     <!-- Whether this device is supporting the camera toggle -->
-    <bool name="config_supportsCamToggle">true</bool>
+    <bool name="config_supportsCamToggle">false</bool>
```

上述修改可以通过命令查询：`adb shell cmd overlay lookup android android:bool/config_supportsCamToggle`。

## 机器不带电池（EDLA）需要打补丁

- EDLA 设备大多不带电池，若机器不带电池需要打 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/batteryless.diff`，相关文档说明 [Supporting Batteryless Devices](https://source.android.com/docs/core/power/batteryless)。
- 打完上述补丁编译 kernel 后，GKI 固件需要执行拷贝替换命令（"kernel-5.10" 根据实际 kernel 版本替换）：

```shell
mv kernel-5.10/drivers/power/supply/test_power.ko mkcombinedroot/vendor_ramdisk/lib/modules/test_power.ko
```

无电池设备相关的 fail 项处理：

**（1）CtsStatsdAtomHostTestCases 电池容量节点值必须大于 0：**

```shell
CtsStatsdAtomHostTestCases
android.cts.statsdatom.statsd.HostAtomTests#testFullBatteryCapacity
报错信息：FAILURE: expected to be greater than: 0      but was: 0
解决方法：保证电池驱动节点 /sys/class/power_supply/***battery/charge_full 值大于0，即配置 "battery_present=0"

CtsStatsdAtomHostTestCases
android.cts.statsdatom.statsd.HostAtomTests#testRemainingBatteryCapacity
解决方法：保证节点 /sys/class/power_supply/test_battery/charge_counter 值大于0

CtsStatsdHostTestCases
android.cts.statsd.validation.ValidationTests#testPartialWakelockDuration
报错信息：FAILURE: No wakelocks with uid 10163 in statsd
解决方法：无电池产品需要保证节点值为1：cat /sys/class/power_supply/test_usb/online
```

```diff
Android_SDK/kernel-5.10$ git diff drivers/power/supply/test_power.c
-static int usb_online                  = 0;
+static int usb_online                  = 1;
 static int battery_status              = POWER_SUPPLY_STATUS_UNKNOWN;
```

**（2）VtsHalHealthV2_1TargetTest 报错：**

```shell
VtsHalHealthV2_1TargetTest
PerInstance/HealthHidlTest#getHealthInfo_2_1/0_default

报错信息：batteryFullChargeDesignCapacityUah should be greater than 100 mAh, or 0 if unknown
```

```diff
解决方法：Android_SDK/kernel-5.10/drivers/power/supply$ git diff test_power.c
-static int battery_status              = POWER_SUPPLY_STATUS_DISCHARGING;
+static int battery_status              = POWER_SUPPLY_STATUS_UNKNOWN;
 static int battery_health              = POWER_SUPPLY_HEALTH_GOOD;
-static int battery_present             = 1; /* true */
+static int battery_present             = 0; /* true */       ## 该修改后电池图标显示"？"

        case POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN:
        case POWER_SUPPLY_PROP_CHARGE_FULL:
-               val->intval = 100;
+               val->intval = 0;
```

**（3）VtsHalHealthTargetTest 报错**（Status 为 DISCHARGING 且电源已连接等）：

```shell
VtsHalHealthTargetTest
Health/HealthAidl#getChargeCounterUah/0_android_hardware_health_IHealth_default
报错信息：Value of: value  Expected: is >= 0  Actual: -1000

Health/HealthAidl#getHealthInfo/0_android_hardware_health_IHealth_default
报错信息：Value of: value  Expected: is valid health info

Health/BatteryTest#ConnectedAgainstStatusFromHal/0_android_hardware_health_IHealth_default
Health/BatteryTest#ConnectedAgainstStatusInHealthInfo/0_android_hardware_health_IHealth_default
报错信息：Actual: false (BatteryStatus is DISCHARGING and power source is connected: ac=1, usb=1, wireless=0)
        You may want to try again later when battery_status becomes stable.
```

同样参考上面 test_power.c 的修改（battery_present=0、battery_status=UNKNOWN、CHARGE_FULL 值为 0）。

## 更新 GMS 包版本

```shell
Android_SDK$ unzip -o gms-oem-U-14-202403.zip -d vendor/
Android_SDK/vendor/partner_gms$ find . -name "*.apk" | xargs git add
Android_SDK/vendor/partner_gms$ git status ./           ## 查看本地修改差异，手动比对再合入
```

## 辅助工具

**查看系统配置项**：FTP 服务器 `/GMS-Test-Suite/xTS/tools/OverlayTools.apk` 可查看系统/应用相关配置项（注意选择 Data Type）：

```shell
am start -n cn.jcassistant.overlaytools/.MainActivity --es pkg android --es cfg config_automatic_brightness_available
```

**查看 RKSDK 版本**：获取属性 `getprop | grep ro.rksdk.version`：

```makefile
device/rockchip/common/device.mk:        ro.rksdk.version=ANDROID$(PLATFORM_VERSION)_RKR5
```

---

# Key配置

## Keymaster 与 Optee（sub-license）

申请 sub-license 填写 Trust OS 时注意：RK3326/RK3562/RK356x/RK3588 平台填写 Optee V2，其他平台均为 V1；RK3576/RK3572 等新平台请在申请时与 3PL 确认。

```makefile
PRODUCT_HAVE_OPTEE := true
```

## Attestation Key（Google Keybox）

> 📖 **版本要求**：
>
> - **Android 12-15**：**必须**烧写 Attestation key
> - **Android 16+**：不需要烧写 Attestation key

### 通过 3PL 向 Google 申请 keybox

| 材料名称     | 说明                          | 模板来源     |
| ------------ | ----------------------------- | ------------ |
| 测试报告     | 一条 case 即可（GtsEdiHostTestCases） | 自行测试 |
| 设备信息     | 设备详细参数                  | 向 3PL 要模板 |
| Device ID 列表 | 一行一个 Device ID          | 按格式要求   |

**Device ID 格式要求**：

```text
✅ 长度：1-32字符
✅ 字符：仅允许 [a-z][A-Z][0-9][_][-][.]
✅ 格式：ASCII文本，Unix格式
✅ 命名：Make_Model_Date_Quantity.txt
❌ 禁止：空行、重复、空格、注释
```

**关键说明**：

- **测试阶段**：使用通用 keybox（所有设备通用）。
- **量产阶段**：使用项目专用 keybox（每个 Device ID 一个）。
- **烧写位置**：eMMC security 分区（擦除 Flash 后需重新烧写）。

### 工具准备

| 工具名称           | 位置                                                        | 用途       |
| ------------------ | ----------------------------------------------------------- | ---------- |
| rkpacker           | `RKTools/linux/Linux_AttestationKeyboxPack_Tool.rar`        | 打包 keybox |
| RKDevInfoWriteTool | `RKTools/windows/RKDevInfoWriteTool-v1.2.8.zip`             | 烧写 keybox |
| 依赖库             | FTP 服务器 `/GMS-Test-Suite/xTS/tools/libcrypto.so.1.0.0`   | Ubuntu 依赖 |

> 💡 **提示**：RKDevInfoWriteTool 也可同时烧写 Attestation key 和提取 RKP CSR 信息（见「RKP（Android 13+）」）。

### 配置 U-Boot

编译固件前，需启用 U-Boot 中的 keybox 烧写功能（U-Boot 代码需更新到 2022-03 或之后版本）：

```diff
--- Android_SDK/u-boot/configs/rk3568_defconfig
+++ Android_SDK/u-boot/configs/rk3568_defconfig
@@ -1,3 +1,6 @@
  CONFIG_OPTEE_CLIENT=y
  CONFIG_OPTEE_V2=y
+CONFIG_ANDROID_WRITE_KEYBOX=y
+CONFIG_ANDROID_KEYMASTER_CA=y
+CONFIG_OPTEE_ALWAYS_USE_SECURITY_PARTITION=y    ## RK3399不配置该宏
```

> 📖 **说明**：RK3326/RK3562/RK356x/RK3588 使用 Optee V2；RK3576/RK3572 等新平台请在申请 sub-license 时与 3PL 确认。

### 打包 keybox（可选）

如果 Google 提供的是原始 keybox 文件，需要使用 rkpacker 打包。

**常规打包**：

```shell
$ chmod +x rkpacker
$ ./rkpacker attest_keyboxes.output -o keybox.kdb
```

**大批量打包（10 万+ keybox）**：

<details>
<summary>🔧 解决 "out of memory" 问题（点击展开）</summary>

当 keybox 数量超过 10 万时，直接打包可能报错：

```shell
Total Key Num : 100000
out of memory at line 1
```

解决方法：分拆后打包。

```shell
# 1. 解压并分割文件
gzip -cdk 2023-01-01_***.output.gz > attest_keyboxes.output
split -n 4 attest_keyboxes.output --additional-suffix=.xml

# 2. 统计keybox数量
cat xaa.xml | grep -w "</Keybox>" | wc -l

# 3. 修改XML头部
# 将统计结果赋值给 <NumberOfKeyboxes>
vi xaa.xml
# <NumberOfKeyboxes>25000</NumberOfKeyboxes>

# 4. 修改XML尾部
# 删除最后一个Keybox后的所有内容
# 添加结束标签 </AndroidAttestation>

# 5. 重新打包
./rkpacker xaa.xml -o keybox.kdb
```

XML 结构示例：

```xml
<?xml version="1.0"?>
<AndroidAttestation>
<NumberOfKeyboxes>25000</NumberOfKeyboxes>
<Keybox DeviceID="BW10RS23090001">
    <Key algorithm="ecdsa">
        <PrivateKey format="pem">...</PrivateKey>
    </Key>
    <Certificate>...</Certificate>
    <CertificateChain>...</CertificateChain>
</Keybox>
</AndroidAttestation>
```

</details>

### 烧写 keybox

1. 进入 bootloader 模式：

   ```shell
   adb reboot bootloader
   ```

2. 烧写 keybox：

   ```shell
   fastboot oem at-write-keybox keybox.kdb
   ```

3. 等待完成：
   - 烧写时间约 8 秒；
   - ⚠️ **重要**：提示完成后不要立即断电；
   - 确认方法：查看串口输出。

**串口确认信息**：

```shell
write_key key_file=PrivateKey.RSA ret=0    ## 0表示成功
write_key key_file=PrivateKey.EC ret=0
# 或
write attestation key: RSA ret_rsa=0
```

> ⚠️ 烧写失败时，尝试擦除设备后重新烧写。

### 验证结果

| 方法         | 命令/操作                        | 成功标识              |
| ------------ | -------------------------------- | --------------------- |
| **串口查看** | 开机查看 logcat                  | `Provision google keybox:yes` |
| **产线验证** | 应用补丁后查看 `ro.boot.deviceid` | 有属性值              |
| **测试验证** | 运行 CTS/GTS 测试                | 无 keystore 相关 fail |

### 相关测试项与常见问题

以下测试项需要烧写 Attestation key **并锁定设备**（`fastboot oem at-lock-vboot`，见「机器锁定与解锁」；仅 Android 12～15 适用，Android 16+ 无需烧写 key）：

| 测试模块                        | 测试项 |
| ------------------------------- | ------ |
| CtsAppSecurityHostTestCases     | 全部   |
| CtsDevicePolicyManagerTestCases | 全部   |
| CtsKeystorePerformanceTestCases | 全部   |
| CtsKeystoreTestCases            | 全部   |
| VtsAidlKeyMintTargetTest        | 全部   |

**常见问题**：

| 问题                              | 解决方法                                                                 |
| --------------------------------- | ------------------------------------------------------------------------ |
| rkpacker 缺少 libcrypto.so.1.0.0  | 从 FTP 下载 `/GMS-Test-Suite/xTS/tools/libcrypto.so.1.0.0`，复制到 `/usr/lib/x86_64-linux-gnu/` |
| 重新烧写固件后 keybox 丢失        | 擦除 Flash 会清除 security 分区，需重新烧写                              |
| 测试仍然 fail                     | 确认：① keybox 已烧写 ② 设备已锁定 ③ 尝试擦除后重新烧写                  |

## RKP（Android 13+）

Android 13+ 版本新增 RKP（Remote Key Provisioning）要求：测试前提取机器信息并上传到 Google 服务器。

**操作要点**：

| 步骤 | 操作                                   | 注意事项                     |
| ---- | -------------------------------------- | ---------------------------- |
| 1    | 申请账号 android-partner-api@company.com | 提前 1-2 周申请              |
| 2    | **烧写 SN 码**                          | **必须先烧写，否则 RKP 失败**（SN 码规范见「机器 SN 码命名规范」） |
| 3    | 提取 RKP CSR 信息                       | SN 码未修改时无需重新提取    |
| 4    | 上传 Google 服务器                      | 通过 RKP 账号上传            |

**工具位置**：

| 工具       | 路径                                                          |
| ---------- | ------------------------------------------------------------- |
| RKP 提取工具 | `/vendor/bin/rockchip_rkp_factory_extraction_tool`           |
| 组合工具   | `RKTools/windows/RKDevInfoWriteTool-v1.2.8.zip`（同时烧写 keybox 和提取 RKP） |

> 📖 **详细文档**：`RKDocs/android/Rockchip_Android_Remote_key_Provisioning_Guide.pdf`

未提取 RKP 上传 Google 服务器时，GTS 测试会 fail：

```shell
GtsGmscoreHostTestCases
├─ com.google.android.gts.security.AttestationRootHostTest#testEcAttestationChainRemProvLengt
├─ com.google.android.gts.security.AttestationRootHostTest#testRsaAttestationChainRemProvLength
├─ com.google.android.gts.security.AttestationRootHostTest#testEcAttestationChainRemProvLengthTee
└─ com.google.android.gts.security.AttestationRootHostTest#testRsaAttestationChainRemProvLengthTee
```

## Device ID Attestation（Android 14+）

Android 14+ 版本需要同时烧写 Device ID Attestation，**烧写后不可修改**；如需重新烧写，必须先擦除整机（工具 `RKDevTool.exe` → 升级固件 → 切换 → 高级功能 → 擦除所有）。

- 操作步骤请参考随附的 SDK 文档：`RKDocs/android/Rockchip_User_Guide_Android_Device_ID_Attestation_Flash_CN.pdf`。
- Device ID Attestation 烧写工具：FTP 服务器 `/GMS-Test-Suite/xTS/tools/RKDevInfoWriteTool-V1.2.1.7z`。
- 用工具烧写 Attestation key 和 Device ID Attestation 时，需要保证机器**提前烧写 SN 码，否则 RKP 提取失败**（报错：`ReadRkp[15]: reading sn from device fail`）。

Device ID Attestation 功能需要申请下面两个 features（Android 14 之前的版本 LR 升级不需要）：

```shell
pm list features | grep android.software.device_id_attestation
pm list features | grep android.hardware.device_unique_attestation
```

若没有烧写 Device ID Attestation 信息，会有下面几个 fail 项：

```shell
CtsKeystoreTestCases
android.keystore.cts.KeyAttestationTest#testRsaAttestation
android.keystore.cts.KeyAttestationTest#testEcAttestation
android.keystore.cts.DeviceOwnerKeyManagementTest#testAllVariationsOfDeviceIdAttestation
报错信息：java.lang.UnsupportedOperationException: Device does not support Device ID attestation.
```

## DICE（Android 16+）

Android 16 新平台必须开启 DICE，芯片需要烧写 DICE UDS。具体参考：
`RKDocs/common/security/Rockchip_Developer_Guide_Android_Security_CN.pdf`

## Widevine

> 📖 **版本要求**：
>
> - **Android 12-15**：L3 或者 L1
> - **Android 16+**：必须 L1

RK3326/RK3399/RK356X/RK3562/RK3572/RK3576/RK3588 都支持 Widevine L1。Express SDK 默认带 vendor/widevine 仓库；如需 L1 而仓库缺失，请联系我司获取 L1 补丁（Redmine）。

Widevine相关文档，参考SDK：RKDocs\android\video\Rockchip_Android_Widevine_L1_Guide.pdf

如果开启了 Widevine L1，需要同步开启 secure boot 功能，具体参考 SDK 文档：
`RKDocs/common/security/Rockchip_Developer_Guide_Android_SecurityBoot_AVB_CN.pdf`

Android 确认 Widevine 是否正常集成：

```shell
console:/ $ mount | grep widevine
/dev/block/loop6 on /apex/com.google.android.widevine@341310000 type ext4 (ro,dirsync,seclabel,nodev,noatime)
/dev/block/loop6 on /apex/com.google.android.widevine type ext4 (ro,dirsync,seclabel,nodev,noatime)
```

# 签名生成与替换

## 固件签名生成与替换

> 📖 Android 14～17 SDK 的签名与注册操作**优先参考**随附 SDK 文档 `RKDocs/android/Rockchip_Developer_Guide_Android_Package_Registration_CN.md`（APK/APEX 注册开发指南）。已有正确出货密钥时，使用 `rksignature_csv` 导出并核对签名。日常的固件/Apex 签名生成与替换推荐直接使用 SDK 内 `vendor/gms_tools` 脚本工具（见「签名脚本工具」），本节手工方法仅用于理解签名原理与特殊场景。

固件/apk 签名生成方法参考 SDK 说明：

```shell
build/target/product/security/README
```

签名信息请自行更换，例如：

```shell
development/tools/make_key testkey '/C=CN/ST=Fujian/L=Fuzhou/O=Rockchip/OU=Rockchip/CN=Rockchip/emailAddress=gms@rock-chips.com'
生成：testkey.pk8 testkey.x509.pem                        ## 文件在根目录下

openssl pkcs8 -inform DER -nocrypt -in testkey.pk8 -out testkey.pem
生成：testkey.pem
```

一般需要自己生成替换以下 4 组 key（分别是 `media platform shared testkey`），每组有 3 个文件（分别是 `pem/pk8/x509.pem`），共计 12 个文件。签名替换目录由宏 `OTA_KEY_DIR` 定义：

```shell
device/rockchip/common/mkimage.sh： OTA_KEY_DIR=device/rockchip/common/security

# Android 13 替换到如下目录
device/rockchip/common/security/

# Android 14 替换到如下目录
build/target/product/security/
```

**注意事项：**

- 替换签名生成 .pk8 和 .x509.pem 时**不要设置密码**，否则 openssl 命令生成 .pem 时会解密失败（报错关键字：`Error decrypting key`）。
- 若没有替换固件签名，则 BTS 测试时会产生如下 fail 项，需要替换 `platform.pk8` 和 `platform.x509.pem`：

  ```shell
  Blocked app /system/framework/framework-res.apk
  报错信息：This build contains pre-installed "android" at /system/framework/framework-res.apk which has been signed by a certificate that is known to be compromised and should be replaced.
  ```

- 自己生成后，请注意替换如下几个签名到 apk 目录，否则可能会导致蓝牙功能无法使用，即这几个文件要一致：

  ```shell
  device/rockchip/common/security/bluetooth.x509.pem
  packages/modules/Bluetooth/android/app/certs/com.android.bluetooth.x509.pem
  vendor/partner_modules/build/certificates/bluetooth.x509.pem
  ```

**应用签名密钥配置逻辑：**

```makefile
packages/apps/rkCamera2/Android.mk
LOCAL_CERTIFICATE := platform
或
packages/apps/Settings/Android.bp
certificate: "platform"

若应用没有指定 LOCAL_CERTIFICATE 或 certificate 值，则按照下面默认配置应用签名密钥：
device/rockchip/common/BoardConfig.mk
PRODUCT_DEFAULT_DEV_CERTIFICATE := build/make/target/product/security/releasekey

build/make/core/config.mk
# The default key if not set as LOCAL_CERTIFICATE
ifdef PRODUCT_DEFAULT_DEV_CERTIFICATE
  DEFAULT_SYSTEM_DEV_CERTIFICATE := $(PRODUCT_DEFAULT_DEV_CERTIFICATE)
else
  DEFAULT_SYSTEM_DEV_CERTIFICATE := build/make/target/product/security/testkey    ## 直接修改可能不生效
endif
.KATI_READONLY := DEFAULT_SYSTEM_DEV_CERTIFICATE
```

**查看应用签名密钥信息：**

```shell
Android_SDK$ apksigner verify --print-certs SearchLauncherQuickStep.apk
```

## Apex 签名生成与替换

一般来说，做 Regular GMS 设备需要修改 Apex 签名，否则会产生如下 fail。推荐使用「签名脚本工具」一键生成并替换（脚本已按 Android 版本内置需替换的 apex 清单），本节说明相关报错与手工替换方法：

```shell
CtsAppSecurityHostTestCases
android.appsecurity.cts.ApexSignatureVerificationTest#testApexPubKeyIsNotWellKnownKey
报错信息：java.lang.AssertionError: must not use well known pubkey

GtsPackageSignatureTest
android.security.cts.PackageSignatureTest#testPackageSignatures
报错信息：These packages should not be signed with a well known key: [com.android.bluetooth ...]

GtsPermissionTestCases
com.google.android.permission.gts.DefaultPermissionGrantPolicyTest#testDefaultGrantsWithRemoteExceptions
com.google.android.permission.gts.DefaultPermissionGrantPolicyTest#testPreGrantsWithRemoteExceptions
```

这里拿 `com.android.i18n` 举例说明替换方法（注意：工程 source 和 lunch 后再执行）。生成方法可在 [Google 官网](https://source.android.com/docs/core/ota/apex?authuser=2#vbmeta-signing)查看：

```shell
cd libcore/apex/
rm com.android.i18n.pem com.android.i18n.avbpubkey
openssl genrsa -out com.android.i18n.pem 4096            ## 注意换行
avbtool extract_public_key --key com.android.i18n.pem --output com.android.i18n.avbpubkey
```

通常需要修改以下几个 Apex，具体以测试结果的 log 为准（log 会直接打印在测试终端）：

| Apex module name           | Path（Android 16 为例） |
| -------------------------- | ---------------------------------------------------------- |
| apex_com.android.i18n      | packages/modules/RuntimeI18n/apex |
| apex_com.android.runtime   | bionic/apex            |
| apex_com.android.btservices| packages/modules/Bluetooth/apex |

**注意事项：**

- 替换 Apex 签名后若编译报错（`avbtool: Adding hashtree_footer failed: Key is wrong size for algorithm SHA256_RSA4096.`），需要 make clean 后编译固件。
- 替换 Apex 签名后仍然测试 fail，关闭 Ubuntu 主机终端再打开（Apex 签名文件缓存目录 `/tmp/ApexSignatureVerificationTest***`）。

## 签名脚本工具

Rockchip 在 SDK 内提供统一的签名工具 `vendor/gms_tools/vendorsetup.sh`，通过 `rksignature_*` 命令集完成固件签名、Apex 签名、AVB（vbmeta）密钥的生成与替换。

| 命令                   | 用途                                                         |
| ---------------------- | ------------------------------------------------------------ |
| `rksignature_all`      | 输入一次密码，依次完成 Apex + 固件签名生成与替换（推荐）     |
| `rksignature_apex`     | 按当前 Android 版本的 apex 清单生成并替换 Apex 签名（pk8/x509.pem/pem/avbpubkey），自动清理对应编译缓存 |
| `rksignature_firmware` | 生成并替换固件签名（media/platform/shared/testkey）          |
| `rksignature_vbmeta`   | 检查 AVB 密钥（avb.mk 配置与已编译 vbmeta/system/boot 镜像）是否为 Google 测试密钥，确认后生成 OEM 密钥并更新 `device/rockchip/rockchip_generic/configs/avb.mk`；加 `check` 参数仅检查不替换 |
| `rksignature_reset`    | 还原签名替换（git checkout）并删除配置 `.rksignature_config` 与编译缓存 |

**使用步骤**（需先完成工程 source/lunch，工具自动读取当前产品的 PLATFORM_VERSION 与签名目录）：

1. source 工具脚本后使用（命令常驻当前终端）：

```shell
Android_SDK$ source build/envsetup.sh
Android_SDK$ lunch rk3588_t-user
Android_SDK$ rksignature_all
```

或单次直接执行：

```shell
Android_SDK$ vendor/gms_tools/vendorsetup.sh all      ## 也可用 apex|firmware|vbmeta|reset
```

2. 首次执行会交互式要求配置客户信息（CFG_COUNTRY/CFG_PROVINCE/CFG_CITY/CFG_COMPANY/CFG_EMAIL），保存为工具目录下 `.rksignature_config`，之后自动复用；**不允许使用我司默认信息**。
3. 按提示输入签名密码（直接回车为不加密，与「固件签名生成与替换」的要求一致，建议不设密码）。

说明：

- 固件签名替换目录固定为 `build/make/target/product/security`。
- `rksignature_vbmeta` 替换的是 AVB 公钥（vbmeta/boot/system），完成后按提示**同步更新 bootloader 中的 root-of-trust 公钥**，否则锁定后无法通过 AVB 校验。
- 替换完成后工具会强制提示：**必须先 make clean 再编译固件**（增量编译会产生新旧签名混合的镜像，无法开机），烧写新固件时需擦除 userdata。
- 替换出错需要还原时执行 `rksignature_reset`。
- 签名更新后如仍出现相关签名测试 fail，按「Apex 签名生成与替换」的报错信息与注意事项排查。

---

# GMS Express

## 概述与平台支持

为建立良好的 Android 生态，使得市面上所有的 Android 设备均能及时应用到 Google 每月 release 的安全更新，Google 推出了 GMS Express Program。Rockchip 各芯片平台支持情况如下表，实际请以 Google 网址 [GMS Express/GO Ready Chipset](https://docs.google.com/spreadsheets/d/18cNgkWAlt6mYtZIgXS9yHflhMbE8pFB9CgYniqUsWR4/edit#gid=227777885) 查询内容为准。

| 芯片平台 | Android 14 (Regular/Go) | Android 15 (Regular/Go) | Android 16 (Regular/Go) | Android 17 (Regular/Go) |
| -------- | ----------------------- | ----------------------- | ----------------------- | ----------------------- |
| RK3326   | Y/Y                     | Y/Y                     | Y/Y                     | Y/Y                     |
| RK3399   | Y/N                     | Y/N                     | Y/N                     | Y/N                     |
| RK3562   | Y/Y                     | Y/Y                     | Y/Y                     | Y/Y                     |
| RK3566   | Y/Y                     | Y/Y                     | Y/Y                     | Y/Y                     |
| RK3572   |                         |                         | Y/Y                     | Y/Y                     |
| RK3576   | Y/N                     | Y/N                     | Y/N                     | Y/N                     |
| RK3588   | Y/N                     | Y/N                     | Y/N                     | Y/N                     |

> 说明：
>
> - Android 15～17 的支持基于各平台 GRF/SSI 认证版本（见「Android 15 新要求（GRF）」「Android 16 新要求（SSI）」）：RK3326/RK3399/RK356x/RK3562/RK3576/RK3588（GRF 14）覆盖 A15～A17，RK3572（GRF 16）从 A16 起。
> - 表中 RK3566 行即 RK356x 系列（含 RK3568），与 GRF/SSI 表中 RK356x 同义。

## 注意事项

- 使用 Rockchip GMS Express Baseline 的客户，请务必确保与 Google 有签署 MADA 协议；若是集成 Android Go，请务必确保有签署 Go 的补充 MADA；集成 EDLA 请确保签署 EDLA 协议。不按照协议滥用设备所造成的一切法律风险需自行承担。
- Rockchip GMS Express baseline 会按 Google 要求每月持续更新（包括安全更新、GMS 包的更新、Google 提供的 AOSP 重要补丁等），每个月的 baseline 正式发布后会正式通知，请务必跟进更新，并将更新按 ota 方式推送给终端用户。**若未及时更新我司将不予提供 GMS 相关技术支持。**
- GMS Express 的 SDK 不是 RK 常规发布的 SDK，如需开通下载权限，请联系 RK 业务对接人申请，请同时附上能够证明 MADA/EDLA 资质的材料。

## 工程下载与配置

Android 10 及以上版本中所有平台代码统一。获得 Rockchip SDK 后，更新至 Express baseline 的方法如下（不必重新下载）：

```shell
repo init -m Android14_Express.xml    # Android 14/15/16/17 分别使用对应版本的 xml
```

直接获取 Express baseline 的方法：

```shell
# Android 14
repo init --repo-url=https://gerrit.rock-chips.com:8443/repo-release/tools/repo \
  -u https://gerrit.rock-chips.com:8443/Android_U/manifests.git -m Android14_Express.xml
```

请确保产品目录 Makefile 中做如下配置：

```makefile
BUILD_WITH_GOOGLE_GMS_EXPRESS := true
```

这个宏配置打开后，**我们不预置任何 RK 的应用，有需要自行添加**。编译结束后，默认会配置 `com.google.android.feature.GMSEXPRESS_BUILD` 的 flag，我们的 baseline 满足 Express Plus 的要求。谷歌鼓励 Express Plus 的产品，过 GMS 认证时可以拿到相关补贴支持（不包括 EDLA 认证），详情请咨询 3PL。在具体项目二次开发后，请参考 [Google Exp+ 要求文档](https://docs.google.com/document/d/1SK2LvrqvTQDEvK8WlB-EujCVvyEogiz4O83gtNkd_sU/edit)确认是否满足 Express Plus 的要求。若满足，修改以下文件：

```diff
Android_SDK/vendor/rockchip/common$ git diff gms-express.xml
  <!-- These are configurations that should exist on GMS Express devices. -->
  <config>
-     <feature name="com.google.android.feature.GMSEXPRESS_BUILD " />
+     <feature name="com.google.android.feature.GMSEXPRESS_PLUS_BUILD" />
  </config>
```

## EDLA 设备 feature 配置

EDLA 客户无法使用 GMS Express，但可以在 gms-express.xml 中配置符合自己形态的 feature，前提是配置宏 `BUILD_WITH_GOOGLE_GMS_EXPRESS := true`：

```diff
Android_SDK/vendor/rockchip/common$ git diff gms-express.xml
  <!-- These are configurations that should exist on GMS Express devices. -->
  <config>
-     <feature name="com.google.android.feature.GMSEXPRESS_BUILD " />
+     <feature name="com.google.android.feature.ENTERPRISE_DEVICE" />
+     <feature name="com.google.android.feature.batteryless_device"/>
  </config>
```

EDLA 类型需要根据实际产品型态配置相关 features（[EDLA 类型配置 features 说明](https://docs.partner.android.com/gms/policies/edla/edla-other-form)）：

| Device type                                                             | Features definition to be included                              |
| ----------------------------------------------------------------------- | --------------------------------------------------------------- |
| device lacks a battery                                                  | com.google.android.feature.other_form_factor<br>com.google.android.feature.batteryless_device |
| device has a battery but the screen size is greater than 18 inches      | com.google.android.feature.other_form_factor<br>com.google.android.feature.large_display |
| device lacks a battery and the screen size is greater than 18 inches    | com.google.android.feature.other_form_factor<br>com.google.android.feature.batteryless_device<br>com.google.android.feature.large_display |
| device lacks a battery and is a headless unit with a separate display unit | com.google.android.feature.other_form_factor<br>com.google.android.feature.batteryless_device<br>com.google.android.feature.headless_device |

EDLA 设备大多不带电池，需要打 FTP 服务器补丁 `GMS-Test-Suite/Exp+/batteryless.diff`（详见「机器不带电池（EDLA）需要打补丁」）。

---

# 测试环境搭建

## Ubuntu 主机环境配置

**需要使用 Ubuntu 主机（不能使用 Windows 电脑）**，并自行配置好 java、Python、adb、fastboot、aapt 环境。

可以从 FTP 服务器获取工具包（地址见「资源下载渠道（FTP 服务器）」），解压后配置环境变量：

```shell
/GMS-Test-Suite/jdk-11.zip    android-sdk-linux.zip    platform-tools-latest-linux.zip
```

```shell
# Ubuntu下可以加载到 ~/.bashrc，或者编辑到文件（如 env）中，测试前 source env：
export JAVA_HOME=/home/Your_Name/Software/jdk-11               ## 注意替换Your_Name
export JRE_HOME=${JAVA_HOME}/jre
export CLASSPATH=.:${JAVA_HOME}/lib:${JRE_HOME}/lib
export PATH=${JAVA_HOME}/bin:$PATH
export PATH=/home/Your_Name/Software/android-sdk-linux/tools:$PATH
export PATH=/home/Your_Name/Software/platform-tools:$PATH
```

配置后，请按照下面「工具版本要求」与「主机环境常见问题」小节的方法升级 adb、aapt 及 fastboot 工具，如果不满足最低版本要求，测试时将会产生各种问题：

```shell
$ aapt version
$ adb --version
$ fastboot --version
$ java --version
```

其他依赖安装：

```shell
# aapt不可用请安装c++兼容库（aapt不可用会导致CtsDeqpTestCases测试失败）
$ sudo apt-get install lib32stdc++6 lib32z1

# 1. 安装Python开发包
$ sudo apt-get install python-dev

# 2. 安装Protocol Buffer工具
$ sudo apt-get install python-protobuf
$ sudo apt-get install protobuf-compiler

# 3. 安装Python虚拟环境相关工具
$ sudo apt-get install python-virtualenv
$ sudo apt-get install python-pip

# 4. 如果你是python3，可能需要单独装下面这个
$ sudo apt install virtualenv
```

若不想按上述流程搭建 Ubuntu 主机环境，可从 FTP 服务器 `GMS-Test-Suite/xTS/tools/Docker` 下载 Docker 容器直接测试。

## 工具版本要求

| Android 版本 | adb 版本最低要求 | fastboot 版本最低要求 |
| ------------ | ---------------- | --------------------- |
| Android 16   | 35               | 35                    |

**升级 adb、aapt 及 fastboot**：使用 SDK 中提供的工具替换，参考随附的 SDK 文档 `Rockchip_Android_*_development_guide_V*_CN.pdf`：

```shell
Q: 替换adb/fastboot
A: 以adb为例，在终端键入：
$ whereis adb
adb: /home/rockchip/Software/android-sdk-linux/platform-tools/adb
$ adb kill-server
得知adb/aapt/fastboot的位置后，替换其binary，binary可在FTP服务器 GMS-Test-Suite/sdk_tools.tar.gz 获取。

若fastboot工具版本过旧，在GSI烧写过程执行命令 'fastboot reboot fastboot' 时会报错：
报错信息：fastboot: usage: unknown reboot target fastboot
```

## 主机环境常见问题

**（1）无法创建虚拟环境**

VTS 测试时无法创建虚拟环境，可以尝试以下命令强制指定 pip 为 pip2 并通过 pip 安装 virtualenv：

```shell
$ sudo apt autoremove python-virtualenv
$ sudo apt autoremove virtualenv
$ sudo ln -sf ~/.local/bin/pip2 /usr/bin/pip
$ pip install --user virtualenv
```

**（2）新测试包需要使用 aapt2**

```shell
报错信息1：java.io.IOException: Cannot run program "aapt2": error=2, No such file or directory
报错信息2：E/AaptParser: aapt2 dump badging stderr: W/ziparchive(2284292): Unable to open 'badging': No such file or directory

解决方法：
$ which aapt
/home/rockchip/Software/sdk_tools/aapt
将SDK目录 out/host/linux-x86/bin/aapt2 文件添加到Ubuntu主机 /home/rockchip/Software/sdk_tools/aapt2 并给权限 chmod 775 aapt2
```

**（3）adb devices 查询设备状态提示 no permissions**

```shell
$ adb devices
List of devices attached
CKP0KUIQQ1  no permissions(missing udev rules? user is in the plugdev group)

解决方法步骤1：
$ lsusb
Bus 001 Device 070: ID 1f3a:1001 Onda (unverified)            ## 获取adb设备识别码1f3a:1001

解决方法步骤2：添加adb设备（注意替换1f3a:1001）
$ sudo vim /etc/udev/rules.d/android.rules
SUBSYSTEM=="usb",ATTRS{idVendor}=="1f3a",ATTRS{idProduct}=="1001",MODE="0666"

解决方法步骤3：插拔adb线后查询
$ adb devices
List of devices attached
CKP0KUIQQ1  device
```

相关 fail 项：

```shell
GtsUsbHostTestCases
com.google.android.gts.usb.AccessoryModeHostTest#usbAccessoryModeIsImplemented
com.google.android.gts.usb.AccessoryModeHostTest#switchToAccessoryModeFromOtherFunctions
```

**（4）fastboot devices 查询设备状态提示 no permissions**

```shell
解决方法：在fastboot模式下执行 'lsusb' 并添加fastboot设备识别码，注意fastboot模式下设备vid/pid和adb模式不同
```

**（5）测试模块 CtsUsesNativeLibraryTest 报错 A JNI error has occurred**

```shell
报错信息：java.lang.UnsupportedClassVersionError: ... has been compiled by a more recent version of the Java Runtime (class file version 55.0), this version of the Java Runtime only recognizes class file versions up to 52.0

解决方法：更新jdk工具版本（FTP服务器 /GMS-Test-Suite/openjdk-11+28_linux-x64_bin.tar.gz）
$ java --version
openjdk 11 2018-09-25
```

**（6）Ubuntu 主机堆内存不足**

```shell
报错信息：E/CommandScheduler: Java heap space
        java.lang.OutOfMemoryError: Java heap space

解决方法：Ubuntu主机需要内存16GB及以上，可以重启电脑后再测试
```

---

# 认证测试

## 测试术语与通用命令

**xTS**：对 CTS/GTS/VTS/STS 等测试套件的统称。执行对应目录下的 binary 后会进入 xTS-tradefed 命令行，此后执行测试命令或 retry 命令即可。具体可参考 Google 官方网站：<https://source.android.com/compatibility/cts/run>

**测试终端进入命令**：

```shell
Rockchip@Rockchip-pc:~/android-cts/tools$ ./cts-tradefed        ## CTS测试终端
Rockchip@Rockchip-pc:~/android-vts/tools$ ./vts-tradefed        ## VTS测试终端
Rockchip@Rockchip-pc:~/android-gts/tools$ ./gts-tradefed        ## GTS测试终端
Rockchip@Rockchip-pc:~/android-sts/tools$ ./sts-tradefed        ## STS测试终端
```

**retry（续测）**：在已有结果的基础上继续测试（Fingerprint 必须相同）。进入 tradefed 后，执行 `l r` 即可查看之前的测试结果，第一列为 `session id`；执行 retry 时接参数 `run retry --retry session_id` 即可续测指定的结果。**retry 测试时不要添加多余参数，例如：**`--retry-type`。

**单测**：单独测某些测试项，用于 debug，测试后会产生测试结果及 log，分别位于 `results` 及 `logs` 目录下：

```shell
报告：android-cts/logs/2023.05.04_14.13.15/inv_17873629097171453434/host_log_***.txt
日志：android-cts/logs/2023.05.04_14.13.15/inv_17873629097171453434/device_logcat_test_PH0BEXGDPG_***.txt
结果说明：若测试结果为 "ASSUMPTION_FAILURE" 表示跳过该测试项，即认定该测试项 Pass，Google 只统计 "FAILURE" 项
```

**多台机器协作测试**：测试命令添加参数 `--shard-count`：

```shell
run cts --shard-count 3 -s SN1 -s SN2 -s SN3                ## 3台机器同时跑CTS
```

> ⚠️ 注意：多台机器协作测试时，如果其中一台机器掉电或死机，则该台机器的报告将全部丢失，测试模块数量和总数量会异常。建议将机器调试稳定后，先以一台机器测试，测十分钟就拔掉生成一份完整报告，再基于这个报告多台机器 retry 测试。

**跳过某个测试模块/测试项**：

```shell
run cts --exclude-filter "CtsViewTestCases"
run cts --exclude-filter "CtsViewTestCases android.view.cts.SurfaceViewSyncTests#testEmptySurfaceView"
```

**压测某个测试模块**（有些测试项概率性 Pass 时循环压测）：

```shell
run cts -m module_name -t case_name --retry-strategy RETRY_ANY_FAILURE --max-testcase-run-count 20
```

## 测前准备

送到实验室正式测试之前，一定要按 GMS Requirements 仔细核对以下内容，以节约时间。**每次重新测试，都要将机器按如下配置。**

**（1）烧写固件**：按 Rockchip Android SDK 发布说明中的刷机方法，为测试机烧写固件。

**（2）开机向导设置**：由于集成了 GMS 包，烧写结束后第一次启动会比较慢，请耐心等待。开机启动后完成 GMS Setup Wizard 中的设置：

- 默认语言设置为 United States English；Wi-Fi 部分先跳过；时区选择美国；**不能登录账号**，进入 Home 主界面。
- 开始测试 CTS/GTS 之前，切记不要登录 GMS 账号，否则会有 fail。
- 例外：如果是 EEA Go 项目，其中 `GtsRegulationComplianceTestCases` 单项测试要求测试前登录 EEA 测试账号，并选择非 Google 搜索引擎（例如：DuckDuckGo）。具体请以 EEA 官方文档为准：
  <https://docs.partner.android.com/gms/policies/restricted/eea-builds?hl=en#choice-screen>

**（3）网络环境**：Settings→Wi-Fi 连接 Wi-Fi，并连接 VPN 网络环境；**Ubuntu 主机要直连 VPN，不能用 SSR 方式连接 VPN**。

**（4）锁屏**：Settings→Security→Screenlock 选择 None（CTS 测试前机器不能设置 PIN 锁屏密码，报错 `Device must have screen lock disabled`；注意 CTS-Verifier 部分测试项反而需要 PIN，见「CTS-Verifier」）。

**（5）物理键盘**：如果产品（如 laptop 类产品）带物理键盘，Languages & input→Physical keyboard→Show virtual keyboard，勾选该选项。

**（6）开发者选项**：连续点击 Settings→About tablet（phone）→Build Number 使被隐藏的 Developer Options 显示出来；Settings→Developer options→Stay awake，勾选该选项。

**（7）定位与显示**：Settings→Location 打开定位服务（默认是打开的，不要关闭）；Settings→Display→Sleep 设置成最长时间，将亮度调节到最暗（测试时间较长，以节省电量）；Settings→Display→Adaptive brightness 打开自适应亮度（Android 13 版本要求）。

**（8）媒体资源包**：需使用新版 android-cts-media 媒体资源包（Android 11 及以上版本为 media-1.5）。执行媒体包下的脚本 `source copy_media.sh && source copy_image.sh` 拷贝媒体文件（或将媒体包放到 `/tmp/android-cts-media/android-cts-media-1.5`）。详见「本地媒体包测试」。

**（9）Sensor 校准**：校准状态永久有效，如果该机器做过校准则不需要再做（**升级固件需要重新校验**），测试 VTS 前务必确认校准状态。查看校准状态，未校准的机器水平静止放置（user 固件烧 vendor_boot-debug.img）：

```shell
$ adb root
adbd is already running as root
$ adb shell
console:/ $ cat /sys/class/sensor_class/accel_calibration
read error                                       ## 未校准
console:/ $ echo 1 > /sys/class/sensor_class/accel_calibration    ## 机器水平静止放置
console:/ $ cat /sys/class/sensor_class/accel_calibration
accel calibration: 166, -309, -177                       ## 校准成功
```

**（10）放置方向**：物理竖屏的机器要竖屏放置，物理横屏的机器横屏放置。

**（11）SN 码**：测试前需**保证机器 SN 码固定（重启后不变）**，烧写规范见「机器 SN 码命名规范」。

**（12）功能检查**（部分 GMS Requirements 要求的检查方法）：

- **安全模式**：在开机动画阶段按住 `音量-`，或重启时按住重启的图标，即可进入安全模式。
- **Lockdown 模式**：需先设置锁屏密码；设置 → 安全和位置 → 锁屏偏好 → 打开"显示 lockdown 选项"。
- **磁盘加密/文件加密**：设备启动后查询加密状态：Settings→Security→More security settings→Encryption & credentials→Encrypt tablet。

## 机器锁定与解锁

**锁定/解锁状态判断**：

```shell
console:/ $ getprop | grep ro.boot.verifiedbootstate
[ro.boot.verifiedbootstate]: [orange]                  ## orange表示机器未锁定
[ro.boot.verifiedbootstate]: [green]                   ## green表示机器已锁定

console:/ $ getprop | grep ro.boot.vbmeta.device_state
[ro.boot.vbmeta.device_state]: [unlocked]              ## unlocked表示机器未锁定
[ro.boot.vbmeta.device_state]: [locked]                ## locked表示机器已锁定
```

**机器锁定方法**（Ubuntu 主机）：

```shell
adb reboot bootloader
fastboot oem at-lock-vboot                             ## RK3572 使用 fastboot oem board:lock
fastboot reboot fastboot
fastboot reboot
```

**机器解锁方法**（Ubuntu 主机）：

```shell
adb reboot bootloader
fastboot oem at-unlock-vboot                           ## RK3572 使用 fastboot oem board:unlock
fastboot reboot fastboot
fastboot reboot
```

**各测试套件的锁定状态要求**（根据 [Google GMS 文档](https://docs.partner.android.com/gms/testing/vts/treble-compliance?hl=en#sample-test-flor-without-dsu)）：

| 测试套件     | 锁定状态 | 说明                                                                 |
| ------------ | -------- | -------------------------------------------------------------------- |
| CTS / GTS    | 锁定     | 原有的 OEM 固件，即正常编译出的完整固件                               |
| CTS-ON-GSI   | 锁定     | 解锁机器，刷写 GSI，**锁定机器后**再测试；**Android 13+ 烧 GSI 后不需要再锁定** |
| VTS          | 不锁定   | 解锁机器，刷写 boot-debug 和 GSI 后测试                               |
| GTS Root     | 不锁定   | 解锁设备并烧写 vendor_boot-debug.img                                  |

注意事项：

- CTS-on-GSI 时务必确保 GSI 为签名（signed- 开头）版本，且 GSI 的安全补丁等级要**等于或高于** SDK 的安全补丁等级，否则烧写后再锁定设备，系统将无法启动。
- 烧写 GSI 镜像后 Security Patch 显示的是 GSI 镜像的安全补丁等级，而非原始固件的安全补丁等级。
- Android 11/12 版本测试 CTS 或 CTS-on-GSI 时，务必将设备按上表锁定，否则 KeyAttestation 相关测试会 fail（fail 列表见附录 C「测试锁定状态要求（Android 11/12）」）。

## GSI 烧写（Ubuntu 主机操作）

确认机器解锁后，进入 fastbootd，只需要烧写 GSI 中的 system.img 及**固件中的 misc.img**，烧写后会进入 recovery 进行恢复出厂设置。完整烧写流程：

```shell
# 1. 重启至bootloader，未解锁 -> 机器解锁
adb reboot bootloader
fastboot oem at-unlock-vboot        ## 对于烧写过avb公钥的客户，请参考对应的文档解锁

# 2. 恢复出厂设置，重启至fastbootd
fastboot reboot fastboot            ## 此时将进入fastbootd

# 3. 开始烧写GSI
## (可选)对于分区空间紧张的设备，可以先执行本条命令删除product分区后再烧写GSI
fastboot delete-logical-partition product
## 对于使用A/B、虚拟A/B的设备，需要同时删除product_a/product_b
fastboot delete-logical-partition product_a
fastboot delete-logical-partition product_b
fastboot flash system system.img
## 烧misc.img恢复出厂设置(否则机器开机可能卡在加载界面)，misc是固件一起编译出来的
fastboot flash misc misc.img

## VTS测试：GKI固件烧写vendor_boot-debug.img到vendor_boot分区；非GKI固件烧写boot-debug.img到boot分区
fastboot flash vendor_boot vendor_boot-debug.img
## 烧写成功后，重启
fastboot reboot
```

说明：

- 注 1：也可以使用 DSU（Dynamic System Updates）烧写 GSI，目前 Rockchip 平台已经默认支持 DSU。由于该功能需要消耗大量内存，不建议 2GB DDR 及以下的设备使用，有关 DSU 的说明和使用请参考 [Android 官网](https://source.android.com/devices/tech/ota/dynamic-system-updates)。
- 注 2：VTS 测试时，需要同时烧写编译出的 `boot-debug.img` 到 boot 分区；如果是 GKI，则烧 `vendor_boot-debug.img` 到 vendor_boot 分区（**机器不能锁定**）。
- 注 3：CTS-ON-GSI 测试时则不需要烧 `boot-debug.img` 或 `vendor_boot-debug.img`。
- 注 4：测试时请使用 Google 官方发布的、以 `signed-` 开头的 GSI 镜像和 Release build 版本的 GKI boot 镜像（下载地址见附录 A）。
- 注 5：刷完 GSI 无法启动时，请刷 boot-debug 或 vendor_boot-debug，刷完后 adb 和串口都可以输入，可以抓 logcat 分析启动失败的原因。

## 各测试套件说明

> 各套件使用的固件类型见「测试包获取」中的模块表，锁定/解锁要求见「机器锁定与解锁」，固件配置均需按「固件基础配置」章节完成并通过「配置检查脚本」核对。除特殊说明外，retry 命令均为 `run retry --retry 0`，单测命令格式为 `run <套件> -m module_name -t case_name`。

### CTS

| 测试包                             | 测试命令    | retry 命令              | 单测命令                                |
| ---------------------------------- | ----------- | ----------------------- | --------------------------------------- |
| android-cts-xxx-linux_x86-arm.zip | `run cts`   | `run retry --retry 0`   | `run cts -m module_name -t case_name`   |

### CTS-ON-GSI

需要额外烧写 signed 的 GSI 镜像（即 AOSP 的 system-xxx-signed.img，可从 Google 官网/3PL 或 FTP 服务器获取），烧写方法见「GSI 烧写（Ubuntu 主机操作）」。

Android 15+ 版本 OEM 厂商测试：

| 测试包                     | 测试命令           | retry 命令             | 单测命令                                       |
| -------------------------- | ------------------ | ----------------------- | ---------------------------------------------- |
| android-cts-xxx-arm_64.zip | `run cts-on-gsi`   | `run retry --retry 0`   | `run cts-on-gsi -m module_name -t case_name`   |

### CTS-ON-GSI-SOC

Android 15+ 版本 SOC 原厂测试，OEM 厂商不需要测试。烧写要求同「CTS-ON-GSI」：

| 测试包                     | 测试命令               | retry 命令             | 单测命令                                           |
| -------------------------- | ---------------------- | ----------------------- | -------------------------------------------------- |
| android-cts-xxx-arm_64.zip | `run cts-on-gsi-soc`   | `run retry --retry 0`   | `run cts-on-gsi-soc -m module_name -t case_name`   |

### VTS

需要额外烧写 GSI（即 AOSP 的 system-xxx-signed.img，可从 Google 官网/3PL 或 FTP 服务器获取，要使用 signed 的镜像）以及 boot-debug.img（开启 AVB 后打包固件会打包到 rockdev/Image-xxx 中）。

| 测试包                     | 测试命令    | retry 命令              | 单测命令                                |
| -------------------------- | ----------- | ----------------------- | --------------------------------------- |
| android-vts-xxx-arm_64.zip | `run vts`   | `run retry --retry 0`   | `run vts -m module_name -t case_name`   |

### CTS-Verifier

环境配置说明：<https://source.android.com/docs/compatibility/cts/verifier?authuser=2#setup>

| 测试包                                       | 测试命令 | retry 命令 | 单测命令 |
| -------------------------------------------- | -------- | ---------- | -------- |
| android-cts-verifier-xx_xx-linux_x86-arm.zip | 手动测试 | 手动测试   | 手动测试 |

安装与准备步骤：

1. 请在安装 CtsVerifier 前执行以下命令：

   ```shell
   adb shell settings put global hidden_api_policy 1
   ```

2. 安装 CtsVerifier，请务必使用这个命令安装，且在上一步执行之后：

   ```shell
   adb install -r -g CtsVerifier.apk
   ```

3. Android 10+ 版本需要执行下面命令：

   ```shell
   adb shell appops set com.android.cts.verifier android:read_device_identifiers allow
   ```

4. Android 11+ 版本需要执行下面命令：

   ```shell
   adb shell appops set com.android.cts.verifier MANAGE_EXTERNAL_STORAGE 0
   ```

5. Android 13+ 版本需要执行下面命令：

   ```shell
   adb shell am compat enable ALLOW_TEST_API_ACCESS com.android.cts.verifier
   ```

6. Android 14+ 版本需要执行下面命令：

   ```shell
   adb shell appops set com.android.cts.verifier TURN_SCREEN_ON 0
   ```

7. 设置好系统的时间。

8. CTS-Verifier 测试时烧完固件在开机向导要设置 PIN 密码，否则测试项 Notification Listener Test 会找不到条目而 fail（CTS-Verifier 与 CTS 对锁屏的要求不同，见「测前准备」）。

9. 测试报告路径：`/storage/emulated/0/VerifierReports/`。

另外，Controls Panel tests 测试前需要先设置 PIN 锁屏密码。

### GTS

使用完整编译的 user 固件测试，**开机向导时需要连接 VPN-Wi-Fi，不要登录 Google 账号**。

测试前务必确认好主机环境，是否配置好 gts key，可通过 `echo $APE_API_KEY` 查看。GTS key 从 3PL 获取（见「认证流程总览与前期准备清单」），配置方法：将 key.json 添加到环境变量中，如：

```shell
$ vi .bashrc
export APE_API_KEY=/path/to/key.json                     ## 注意替换/path/to
```

未配置时的报错：

```shell
Test failed due to failed service account authentication, please ensure service account key is installed and try again.
```

**EDI 白名单申请**：将下面模块测试报告 android-gts/results/2023.01.01_01.01.01.zip 发给 3PL，上传到 [谷歌服务器](https://partner.android.com/approvals/builds?a=1991659975&pli=1) 申请白名单：

```shell
run gts -m GtsEdiHostTestCases

机器报错: This device isn't Play Protect certified
测试报错: Test failed due to unrecognized service account for this product, please submit an initial GTS report for this product with full EDI (run gts -m GtsEdiHostTestCases) at https://partner.android.com/approvals/upload-report and try again.
```

| 测试包             | 测试命令    | retry 命令            | 单测命令                                |
| ------------------ | ----------- | --------------------- | --------------------------------------- |
| android-gts-xx.zip | `run gts`   | `run retry --retry 0` | `run gts -m module_name -t case_name`   |

机器未烧 Attestation key，开机向导连接 VPN-Wi-Fi 时可能会报错（关键字 `GoogleCertificatesRslt: Remote load failed`），详见「Attestation Key（Google Keybox）」。

### GTS-Verifier（仅 Android 13）

测试说明：<https://docs.partner.android.com/gms/testing/gts/gts-verifier?hl=en>。Android 14+ 版本不再测试 GTS-Verifier。

### GTS Interactive（Android 13+）

Android 13+ 版本新增要求，替代 GTS-Verifier 手动测试项，测试过程根据机器界面提示信息操作。

| 测试包             | 测试命令              | retry 命令            | 单测命令                                          |
| ------------------ | --------------------- | --------------------- | ------------------------------------------------- |
| android-gts-xx.zip | `run gts-interactive` | `run retry --retry 0` | `run gts-interactive -m module_name -t case_name` |

### GTS Root（Android 15+）

Android 15+ 版本新增要求：user 固件解锁设备（unlock devices）并烧写 `vendor_boot-debug.img`。没有烧写 `vendor_boot-debug.img` 跑测报错：

```shell
W/NativeDevice: 'adb root' on RK3326STB2 unsuccessful on attempt 1 of 3. Output: 'adbd cannot run as root in production builds
```

- GTS-12-R3 套件之前，**IR/LR** 版本都需要测试 GTS Interactive 和 GTS Root。
- GTS-12-R3 套件之后，**IR/LR/MR** 版本都需要测试 GTS Interactive 和 GTS Root。

| 测试包             | 测试命令       | retry 命令            | 单测命令                                   |
| ------------------ | -------------- | --------------------- | ------------------------------------------ |
| android-gts-xx.zip | `run gts-root` | `run retry --retry 0` | `run gts-root -m module_name -t case_name` |

### STS

使用 userdebug 固件测试。fail 项处理请参考随附的 SDK 文档"Android 安全补丁说明文档"。

| 测试包             | 测试命令                 | retry 命令            | 单测命令                                             |
| ------------------ | ------------------------ | ---------------------- | ---------------------------------------------------- |
| android-sts-xx.zip | `run sts-dynamic-full`   | `run retry --retry 0` | `run sts-dynamic-full -m module_name -t case_name`   |

注：

- STS 测试包 `android-sts-xx.zip` 解压密码：`sts`。
- 某 fail 项所需安全补丁查询网址：<https://source.android.com/docs/security/bulletin/asb-overview>
- 新测试套件要求下载最新的 Ghidra 工具，报错关键字：`Please manually download the latest version of Ghidra zip from: [https://github.com/NationalSecurityAgency/ghidra/releases] to /tmp/tradefed_ghidra/...`，按报错提示下载并重命名即可。

### APTS（Android 12+ Go 版本）

性能测试。Android 12 及以上版本的 Go 版本机器测试本项，不再测试 GOATS。

| 测试包             | 测试命令 | 单测命令                             |
| ------------------ | -------- | ------------------------------------ |
| android-gts-xx.zip | `run apts` | `run apts -m module_name -t case_name` |

### BTS

自 2018 年 4 月 1 日起，所有的设备过认证都要进行 Android BTS（Build Test Suite）测试，请参考 Google Partner 文档：
<https://support.google.com/androidpartners_gms/answer/9027630?hl=en>

**注意：上传固件给 Google 时，不要上传打包后的 `update.img`**，否则会出现 Google 无法解析镜像的问题，具体细节请自行查看文档和询问 3PL。

Rockchip 建议的 BTS 打包方法：将以下列表中的 *.img 镜像放到文件夹且命名为 "Fingerprint" 值（其中所有的 ":" 和 "/" 请更换为 "~"），然后再压缩为 zip 格式：

```shell
rockchip~rk3326_qgo~rk3326_qgo~10~QD1A.190821.014.C2~201911~user~release-keys$ ls
boot.img  dtbo.img  init_boot.img  misc.img  super.img  vbmeta.img  vendor_boot.img  vendor_boot-debug.img
```

- 注 1：GMS 固件启用虚拟 A/B，因此固件没有 recovery.img。
- 注 2：GKI 固件需要额外打包 vendor_boot.img/init_boot.img，上述 boot-debug.img 需要替换为 vendor_boot-debug.img。
- 关于 PHA：有客户曾经出现过 GMS 测试全部通过，但因 BTS 中检测出 PHA（有害应用）被拒绝的情况。根据 Google 香港峰会中安全会议所说，可以先将需要预置的 app 上传到 Google Play 进行检测，具体咨询 3PL 或 TAM，避免 BTS 出现类似的情况。

### Checklist

Checklist 为手动检查项，user 固件测试；**EDLA 认证也需要测试 Checklist**。常见 fail 项处理见「Checklist 常见 fail 项」。

## 本地媒体包测试

### CTS 本地媒体包

- 使用本地媒体包最大的好处是能够排除网络问题，实现视频秒播。
- CTS 测试中使用本地媒体包，可访问 [Google 说明源地址](https://source.android.com/docs/compatibility/cts/run-locally#sd-setup)或从 FTP 服务器下载 `GMS-Test-Suite/xTS/CTS_local_media_package`。

操作步骤：

1. 下载 [media 媒体包 1.5](https://dl.google.com/dl/android/cts/android-cts-media-1.5.zip) 及 [在线测试媒体包](https://storage.googleapis.com/cts_media/CtsMediaTestCases.zip)。
2. push 在线测试媒体包到机器 sdcard：

   ```shell
   $ adb push CtsMediaTestCases /sdcard/
   ```

3. 解压 media 媒体包 1.5 放到 Ubuntu 主机目录 /tmp/android-cts-media/android-cts-media-1.5。
4. 模块单测命令（路径以实际位置为准）：

   ```shell
   run cts -m CtsMediaTestCases \
   --module-arg CtsMediaTestCases:config-url:https://storage.googleapis.com/cts_media/DynamicConfig_local.json \
   --module-arg CtsMediaTestCases:local-media-path:/tmp/android-cts-media/android-cts-media-1.5
   ```

### GTS 本地媒体包

- GTS 测试中使用本地媒体包，可访问 [Google 说明源地址](https://docs.partner.android.com/gms/testing/gts/running-gts?hl=en#run-media-tests)或从 FTP 服务器下载 `GMS-Test-Suite/xTS/GTS_local_media_package`。

操作步骤：

1. 下载 [GtsExoPlayerTestCases](https://storage.googleapis.com/exoplayer-test-media-1/gen-4/exoplayer-gts-media.zip)、[GtsYouTubeTestCases](https://storage.googleapis.com/youtube-test-media/gts/GtsYouTubeTestCases-media-1.2.zip) 以及 [GtsMediaTestCases](https://storage.googleapis.com/gts_media/wvmedia-gts-media.zip)。
2. push 本地媒体包到机器 sdcard：

   ```shell
   $ adb push gts test wvmedia /sdcard/
   ```

3. 使用命令测试：

   ```shell
   run gts \
   --module-arg GtsExoPlayerTestCases:config-url:https://storage.googleapis.com/exoplayer-test-media-1/gen-4/dynamic-config-sdcard-1.0.json \
   --module-arg "GtsYouTubeTestCases:skip-media-download:true" \
   --module-arg "GtsYouTubeTestCases:instrumentation-arg:media-path:=/sdcard/test" \
   --module-arg "GtsMediaTestCases:instrumentation-arg:media-path:=file:///sdcard/wvmedia"
   ```

4. 模块单测命令（注意替换模块名，例如 `WvtsDeviceTestCases`）：

   ```shell
   run gts -m GtsExoPlayerTestCases \
   --module-arg GtsExoPlayerTestCases:config-url:https://storage.googleapis.com/exoplayer-test-media-1/gen-4/dynamic-config-sdcard-1.0.json \
   --module-arg "GtsExoPlayerTestCases:instrumentation-arg:media-path:=/sdcard/gts"

   run gts -m GtsYouTubeTestCases \
   --module-arg GtsYouTubeTestCases:config-url:https://storage.googleapis.com/exoplayer-test-media-1/gen-4/dynamic-config-sdcard-1.0.json \
   --module-arg "GtsYouTubeTestCases:instrumentation-arg:media-path:=/sdcard/test"

   run gts -m WvtsDeviceTestCases -t com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMCencSubSampleL3WithUHD60 \
   --module-arg WvtsDeviceTestCases:config-url:https://storage.googleapis.com/exoplayer-test-media-1/gen-4/dynamic-config-sdcard-1.0.json \
   --module-arg "WvtsDeviceTestCases:instrumentation-arg:media-path:=file:///sdcard/wvmedia"
   ```

常见 GTS 测试 fail 项需要用本地媒体包测试：

```shell
WvtsDeviceTestCases
com.google.android.wvts.WidevineH264PlaybackTests#testL3WithUHD60
com.google.android.wvts.WidevineH264PlaybackTests#testClearWithUHD60
com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMCencSuperFramesL3WithUHD30
com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMProfile210bitCencSuperFramesL3With1080P30
com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMCencSubSampleL3WithUHD60
```

## 测试操作技巧与调试方法

- 某些测试项可能跟页面布局或机器 dpi 值有关，测试时可先调节机器 dpi 值或切换横竖屏测试：

  ```shell
  wm density ***                                    ## 调节机器dpi

  settings get system user_rotation
  settings put system user_rotation 1               ## user_rotation值为0/1/2/3
  ```

  相关 fail 项：

  ```shell
  GtsPermissionControllerHostTestCases
  android.permissioncontroller.gts.PermissionControllerHostTest#testDenyAppPermissionFragment
  报错信息：FAILURE: java.lang.AssertionError: Expected four atoms reported
  ```

- CTS 测试过程会设置机器为 "Personal" 和 "Work" 两种工作模式，去掉方法：Personal→Settings→Passwords & accounts→Work→Remove work profile。

---

# 常见问题（FAQ）

## 编译问题

**（1）缺少 gms-mandatory.mk**：非 4G 设备配置 `BUILD_WITH_GOOGLE_MARKET_ALL := false` 编译报错（没有使用 RK 的 GMS Express 分支时）：

```shell
报错信息：device/rockchip/common/modules/gms.mk:100: error: ..."vendor/partner_gms/products/gms-mandatory.mk" does not exist.

解决方法1：脚本check_gms_env.sh检查错误但仍然配置 BUILD_WITH_GOOGLE_MARKET_ALL := true
```

```diff
解决方法2：Android_SDK/vendor/partner_gms/products$ cp gms.mk gms-mandatory.mk
         Android_SDK/vendor/partner_gms/products$ git diff gms-mandatory.mk
-# GMS comms suite
-$(call inherit-product, $(ANDROID_PARTNER_GMS_HOME)/products/google_comms_suite.mk)
```

**（2）BOARD_SUPER_PARTITION_WARN_LIMIT**：修改 super 分区大小（必须是 4MB 的整数倍）：

```shell
报错信息：RuntimeError: sum of sizes of ['system', 'system_dlkm', 'system_ext', 'vendor', 'vendor_dlkm', 'odm', 'odm_dlkm', 'product'] is greater than BOARD_SUPER_PARTITION_SIZE
```

```diff
解决方法：Android_SDK/device/rockchip/common$ git diff BoardConfig_AB.mk
    ifeq ($(PRODUCT_USE_DYNAMIC_PARTITIONS), true)
        ifneq ($(PRODUCT_RETROFIT_DYNAMIC_PARTITIONS), true)
            ifeq ($(BOARD_ROCKCHIP_VIRTUAL_AB_ENABLE), true)
                ifeq ($(BUILD_WITH_GO_OPT), true)
                    ifeq ($(strip $(TARGET_ARCH)), arm64) # arm64 go
                        BOARD_SUPER_PARTITION_SIZE := 2390753280
                    else # arm go
                        BOARD_SUPER_PARTITION_SIZE := 1971322880
                    endif
                else # non-go
-                    BOARD_SUPER_PARTITION_SIZE := 3932160000
+                    BOARD_SUPER_PARTITION_SIZE := 3963617280
                endif
                BOARD_ROCKCHIP_DYNAMIC_PARTITIONS_SIZE := $(shell expr $(BOARD_SUPER_PARTITION_SIZE) - 4194304)
```

**（3）uses-library mismatch**（例如 Go 版本的 FilesGoogle.apk）：

```shell
报错信息：error: mismatch in the <uses-library> tags between the build system and the manifest:
        - optional libraries in build system: [org.apache.http.legacy]
                         vs. in the manifest: [org.apache.http.legacy, androidx.window.extensions, androidx.window.sidecar]
```

```diff
解决方法1：Android_SDK/vendor/partner_gms$ git diff apps_go/FilesGoogle/Android.mk
-LOCAL_OPTIONAL_USES_LIBRARIES := org.apache.http.legacy
+LOCAL_OPTIONAL_USES_LIBRARIES := org.apache.http.legacy androidx.window.extensions androidx.window.sidecar

解决方法2：Android_SDK/vendor/partner_gms$ git diff apps_go/FilesGoogle/Android.mk
-LOCAL_OPTIONAL_USES_LIBRARIES := org.apache.http.legacy
+LOCAL_ENFORCE_USES_LIBRARIES := false
```

**（4）manifest_level_32.xml 缺失**：

```shell
报错信息：FAILED: ninja: 'device/rockchip/common/manifests/manifest_level_32.xml', needed by 'out/target/product/rk3588_s/gen/ETC/vendor_manifest.xml_intermediates/manifest.xml', missing and no known rule to make it

解决方法：first_api_level=31是Android12.0，first_api_level=32是Android12.1
Android_SDK/device/rockchip/common/manifests$ cp manifest_level_31.xml manifest_level_32.xml
```

**（5）集成 Mainline 包后报错 Target of symlink is not executable**：

```shell
报错信息1：warning:  Missing compilation artifacts. Dexpreopting is not working for some system server jars
报错信息2：out/host/linux-x86/obj/EXECUTABLES/dexdump_intermediates/dexdump: error: Target of symlink is not executable

解决方法：chmod a+x prebuilts/module_sdk/art/current/host-exports/x86_64/bin/*
       chmod a+x prebuilts/module_sdk/art/go/current/host-exports/x86_64/bin/*
```

## 通用问题

**（1）protobuf 报错**：

```shell
报错log：
java.lang.NoSuchMethodError: 'com.google.protobuf.Parser com.android.os.StatsLog$ConfigMetricsReportList.parser()'
	at android.media.mediaparser.cts.MediaParserHostSideTest.getAndClearReportList(...)
```

该问题和终端软件配置有关，且此配置可以通过 SSH 传到服务端。查看终端是否配置了 `LC_ALL` 环境变量（`env | grep LC_ALL`），如果有，请去掉此配置再进 xTS 测试包测试：

```shell
unset LC_ALL
./cts-tradefed
```

**（2）VTS 很多 module 没法跑测**：

```shell
报错log：xxx.config syntax error: unexpected 'newline'
```

可写权限或 Windows 格式编码会修改文件的结束符。请直接使用 Ubuntu 测试，**不要使用 WSL（Windows Subsystem Linux）或任何虚拟机测试**；测试包直接在 Ubuntu 中使用 unzip 命令解压，不要做包括修改权限（chmod 777）在内的任何操作。

**（3）开机向导 Wi-Fi 设置概率无法 skip**

性能差导致，可以打补丁：

```shell
patch/frameworks/base/increase_waiting_time_for_setup_wizard.diff
```

**（4）通过认证后无法显示已认证**

查看机器认证状态：Play Store → Settings → About → Play Protect certification。不能显示已认证一般有两种情况：

1. 机器未烧 key（见「Attestation Key（Google Keybox）」）；
2. 机器未锁定。为方便开发及调试，SDK 默认将机器状态设为解锁，量产前请按「AVB（Android Verified Boot）与 A/B 升级」打上锁机补丁（烧写 key 时自动锁定）。

**（5）机器 remount 失败**

若机器锁定状态下 remount 则会报下面错误，需要先解锁机器再 remount：

```shell
$ adb root
restarting adbd as root
$ adb remount
Skipping /system for remount
...
remount failed
或
$ adb remount
restarting adbd as root
Device must be bootloader unlocked
```

**（6）光感功能（自适应亮度）**

```shell
CtsDisplayTestCases
android.display.cts.BrightnessTest#testGetDefaultCurve
android.display.cts.BrightnessTest#testSetAndGetPerDisplay
测试报错：java.lang.AssertionError: Failed to fetch first slider event. Is the ambient brightness sensor working?

GtsFeaturesTestCases
com.google.android.features.gts.GoogleFeaturesTest#testFeatureTurboPreload
报错信息1：Device Health Services was missing but the "com.google.android.feature.TURBO_PRELOAD" feature was found.
报错信息2：Device Health Services was found but the "com.google.android.feature.TURBO_PRELOAD" feature was not, please reach out to your Google contact
```

解决方法：**同时集成**应用 Turbo.apk 和 TurboOverlay.apk，或**同时不集成**（两者是共存关系）。若同时不集成，则需要删除 `com.google.android.feature.TURBO_PRELOAD`：

```diff
Android_SDK/vendor/partner_gms$ git diff etc/sysconfig/Android.bp
-prebuilt_etc {
-    name: "sysconfig_turbo",
-    product_specific: true,
-    sub_dir: "sysconfig",
-    src: "turbo.xml",
-    filename_from_src: true,
-}
```

排查命令：

- 打开自适应亮度：Settings→Display→Adaptive brightness（Android 13 版本要求）——config_automatic_brightness_available。
- `dumpsys display | grep mAutoBrightnessAvailable` 查询结果是否为 true。
- `dumpsys display | grep MappingStrategy` 查询结果是否为 `PhysicalMappingStrategy`，若查询结果为空需要确保安装 TurboOverlay.apk。
- `pm list package -f | grep turbo` 查询是否安装应用：Turbo.apk、TurboOverlay.apk。

  ```shell
  package:/product/priv-app/Turbo/Turbo.apk=com.google.android.apps.turbo
  package:/product/overlay/TurboOverlay.apk=com.rockchip.android.overlay.turbo
  ```

- `pm list features | grep com.google.android.feature.TURBO_PRELOAD` 查询 feature 是否添加。
- 需要保证 config_autoBrightnessLevels 和 config_autoBrightnessDisplayValuesNits 数组长度相同（工具 OverlayTools.apk，见「辅助工具」）：

  ```shell
  cmd overlay lookup android android:array/config_autoBrightnessLevels
  cmd overlay lookup android android:array/config_autoBrightnessDisplayValuesNits
  ```

- 下面 6 个 fail 项需要：先调节环境光较亮测试，再调节环境光较暗 retry 测试：

  ```shell
  arm64-v8a CtsDisplayTestCases
  android.display.cts.BrightnessTest#testNoColorSampleData
  android.display.cts.BrightnessTest#testSliderEventsReflectCurves

  armeabi-v7a CtsDisplayTestCases
  android.display.cts.BrightnessTest#testSetAndGetPerDisplay
  android.display.cts.BrightnessTest#testBrightnessSliderTracking
  android.display.cts.BrightnessTest#testNoColorSampleData
  android.display.cts.BrightnessTest#testSliderEventsReflectCurves
  ```

- 若机器没有光感传感器，则需要删掉光感 feature android.hardware.sensor.light，即配置宏 `BOARD_LIGHT_SENSOR_SUPPORT := false`。

注意：应用 Turbo.apk 属于 [Google Device Health Services](https://docs.partner.android.com/gms/policies/domains/reqs?authuser=2&hl=zh-cn#app-standby-buckets) 功能，是 GMS Requirements 的可选功能。

**（7）网络环境问题（VPN/IPv6）**

下面测试项需要 VPN/IPv6 网络环境（主机网络要求见「测前准备」）：

```shell
## VPN
CtsNetTestCases
android.net.cts.MultinetworkApiTest#testResNApi

CtsLibcoreTestCases
libcore.java.net.ConcurrentCloseTest#test_connect_timeout
libcore.java.net.InetAddressTest#test_getByName_invalid
android.net.cts.MultinetworkApiTest#testNativeDatagramTransmission
NativeDnsAsyncTest#Async_NXDOMAIN

GtsExoPlayerTestCases
com.google.android.exoplayer.gts.DashDownloadTest#download       ## 该项不能使用本地媒体包
java.lang.ClassCastException: sun.net.www.protocol.file.FileURLConnection cannot be cast to java.net.HttpURLConnection

## IPv6
CtsNetTestCases
android.net.cts.DnsTest#testDnsWorks
android.net.cts.DnsResolverTest#testQueryForInetAddressIpv6Inline

CtsLibcoreTestCases
libcore.java.net.InetAddressTest#test_getByName_invalid[1]
libcore.java.net.SocketTest#testSocketTestAllAddresses
```

## CTS 常见 fail 项

**（1）ConfigurationContainerProto 报错：测试包版本不匹配**

```shell
报错信息：java.lang.NullPointerException: Attempt to read from field 'com.android.server.wm.nano.ConfigurationContainerProto ...' on a null object reference

解决方法：确认测试包版本是否正确，例如Android12L版本(ro.build.version.sdk=32)需要用12.1_r1测试包而不是12_r1测试包
```

**（2）testGetMemoryClass 报错：虚拟机内存不足**（dalvik.vm.heapgrowthlimit 不满足当前机器 dpi=640 值所需虚拟机内存）

```shell
CtsAppTestCases
android.app.cts.ActivityManagerMemoryClassTest#testGetMemoryClass

报错信息：AssertionFailedError: Expected to have at least 512mb of memory for screen density 640
解决方法：根据报错修改虚拟机内存dalvik.vm.heapgrowthlimit=512m，修改后串口查看 getprop | grep dalvik.vm.heap
```

```diff
Android_SDK/frameworks/native/build$ git diff tablet-10in-xhdpi-2048-dalvik-heap.mk
 PRODUCT_VENDOR_PROPERTIES += \
     dalvik.vm.heapstartsize?=16m \
-    dalvik.vm.heapgrowthlimit?=192m \
+    dalvik.vm.heapgrowthlimit?=512m \
```

**（3）testSensorFeatures 报错：Accelerometer sensor 软件/硬件/feature 不匹配**

```shell
CtsAppTestCases
android.app.cts.SystemFeaturesTest#testSensorFeatures

报错信息：PackageManager#hasSystemFeature(android.hardware.sensor.accelerometer) returns false but SensorManager#getSensorList(1) shows sensors [Accelerometer sensor]
解决方法：若硬件有 "Accelerometer sensor" 传感器则软件添加 feature:android.hardware.sensor.accelerometer；
        若硬件没有则软件关闭宏 BOARD_GRAVITY_SENSOR_SUPPORT := false
```

传感器软件宏控制（相关逻辑位于 hardware/rockchip/sensor/st/Android.mk 与 sensors.c）：

```makefile
BOARD_GRAVITY_SENSOR_SUPPORT := false
BOARD_COMPASS_SENSOR_SUPPORT := false
BOARD_GYROSCOPE_SENSOR_SUPPORT := false
BOARD_PROXIMITY_SENSOR_SUPPORT := false
BOARD_LIGHT_SENSOR_SUPPORT := false
BOARD_PRESSURE_SENSOR_SUPPORT := false
BOARD_TEMPERATURE_SENSOR_SUPPORT := false
```

**（4）testGenerateKeyWhenCredentialAndBiometricEnrolled 报错**：测试前需要保证机器 PIN 锁屏功能正常（正常锁屏和解锁）：

```shell
CtsBiometricsTestCases
android.server.biometrics.BiometricCryptoTests#testGenerateKeyWhenCredentialAndBiometricEnrolled

报错信息：java.lang.IllegalStateException: Secure lock screen must be enabled to create keys requiring user authentication
解决方法：不能禁用系统锁屏功能，即需要保留默认配置项 <bool name="def_lockscreen_disabled">false</bool>
```

**（5）testManagedProfileSupported 报错**：2GB 的 Go 版本需要配置 feature，1.5GB 及以下 Go 版本不需要配置：

```shell
CtsContentTestCases
android.content.pm.cts.FeatureTest#testManagedProfileSupported

报错信息：Device should support managed profiles, but android.software.managed_users is not enabled
```

```diff
Android_SDK/device/rockchip/common$ git diff device.mk
 ifneq ($(strip $(BUILD_WITH_GO_OPT)),true)
     PRODUCT_COPY_FILES += \
         frameworks/native/data/etc/tablet_core_hardware.xml:$(TARGET_COPY_OUT_VENDOR)/etc/permissions/tablet_core_hardware.xml
+else
+    PRODUCT_COPY_FILES += \
+        frameworks/native/data/etc/android.software.managed_users.xml:$(TARGET_COPY_OUT_VENDOR)/etc/permissions/android.software.managed_users.xml
```

**（6）CtsDeqpTestCases 报错 Abort: Test cannot be executed**：按「测试环境搭建」章节配置 aapt/aapt2 工具；相关报错请先查看 Mali 库版本 `getprop | grep sys.gmali.version`：

```shell
CtsDeqpTestCases
dEQP-EGL.info#version

报错信息：dEQP  : ERROR: Unable to open test log output file '/sdcard/TestLog.qpa'.
解决方法：按照「测试环境搭建」章节配置aapt/aapt2工具
$ aapt version
Android Asset Packaging Tool, v0.2-6739378
$ aapt2 version
Android Asset Packaging Tool (aapt) 2.19-eng.20249
```

**（7）setDefaultSmsApplication_notSmsCapable_unchanged 报错**：overlay 配置项 config_defaultSms：

```shell
CtsDevicePolicyTestCases
android.devicepolicy.cts.DefaultSmsApplicationTest#setDefaultSmsApplication_notSmsCapable_unchanged[IncludeRunOnDeviceOwnerUser]

报错信息：expected: com.android.messaging
        but was : com.android.bedstead.testapp.SmsApp
```

```diff
解决方法：Android_SDK/device/rockchip/common$ git diff overlay/frameworks/base/core/res/res/values/config.xml
 <resources>
+    <!-- The name of the package that will hold the SMS role by default. -->
+    <!-- Set it empty here -->
+    <string name="config_defaultSms" translatable="false"></string>
```

**（8）testOpenGlEsDeqpLevel 报错**：根据报错信息更新 android.software.opengles.deqp.level：

```shell
CtsGraphicsTestCases
android.graphics.cts.OpenGlEsDeqpLevelTest#testOpenGlEsDeqpLevel

报错信息：Feature android.software.opengles.deqp.level must be present and have at least version 132383489.
解决方法：pm list features | grep android.software.opengles.deqp.level
```

```diff
Android_SDK/device/rockchip/common$ git diff modules/gms.mk
 ifneq ($(filter true yes, $(BUILD_WITH_GOOGLE_MARKET) $(PRODUCT_USE_PREBUILT_GTVS)),)
   PRODUCT_COPY_FILES += \
-    frameworks/native/data/etc/android.software.opengles.deqp.level-2021-03-01.xml:$(TARGET_COPY_OUT_VENDOR)/etc/permissions/android.software.opengles.deqp.level-2020-03-01.xml
+    frameworks/native/data/etc/android.software.opengles.deqp.level-2022-03-01.xml:$(TARGET_COPY_OUT_VENDOR)/etc/permissions/android.software.opengles.deqp.level-2022-03-01.xml
```

**（9）testAllKeys 报错：Android13 平台开启 GKI**（需要开启 GKI 并在 gki_defconfig 使能下面三个宏）：

```shell
CtsHardwareTestCases
android.hardware.input.cts.tests.SonyDualSenseBluetoothTest#testAllKeys
android.hardware.input.cts.tests.SonyDualSenseBluetoothTest#testVibrator
android.hardware.input.cts.tests.SonyDualSenseBluetoothTest#testAllMotions
android.hardware.input.cts.tests.SonyDualSenseUsbTest#testAllKeys
android.hardware.input.cts.tests.SonyDualSenseUsbTest#testVibrator
android.hardware.input.cts.tests.SonyDualSenseUsbTest#testAllMotions

报错信息：java.lang.RuntimeException: Did not receive device added notification in time
解决方法：kernel-5.10/arch/arm64/configs/gki_defconfig
CONFIG_HID_SONY=y
CONFIG_LEDS_CLASS=y
CONFIG_NEW_LEDS=y
```

**（10）CtsMediaDecoderTestCases 报错**：根据报错信息修改 frame rate 帧率为实际测试帧率：

```shell
CtsMediaDecoderTestCases
android.media.decoder.cts.VideoDecoderPerfTest#testPerf[0(c2.rk.avc.decoder:qvga)]

报错信息：Expected achievable frame rates for c2.rk.avc.decoder video/avc 320x240: [600.0, 650.0].
        Measured frame rate: [134.16529367461462, 129.51021865979183].
解决方法：根据报错信息 "c2.rk.avc.decoder" 和 "320x240" 定位测试项，修改帧率范围要包含测试帧率
```

```diff
Android_SDK/vendor/rockchip/common/vpu/etc$ git diff media_codecs_performance_rk3588.xml
         <MediaCodec name="c2.rk.avc.decoder" type="video/avc" update="true">
-            <Limit name="measured-frame-rate-320x240" range="600-650" />
+            <Limit name="measured-frame-rate-320x240" range="125-140" />
注：修改文件生成目录 /vendor/etc/media_codecs_performance.xml
```

**（11）AHardwareBufferNativeTests 报错**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/AHardwareBufferNativeTests`：

```shell
CtsNativeHardwareTestCases
android.hardware.nativehardware.cts.AHardwareBufferNativeTests#SingleLayer_DepthTest_DepthAffectsDrawAcrossContexts_D32_FLOAT
android.hardware.nativehardware.cts.AHardwareBufferNativeTests#SingleLayer_DepthTest_DepthCanBeSampled_D32_FLOAT
android.hardware.nativehardware.cts.AHardwareBufferNativeTests#MultipleLayers_DepthTest_DepthCanBeSampled_D32_FLOAT
```

**（12）testSocketKeepaliveUnprivileged 报错**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/DisableKeepAliveMainlineBuild`：

```shell
CtsNetTestCases
android.net.cts.ConnectivityManagerTest#testSocketKeepaliveUnprivileged
android.net.cts.ConnectivityManagerTest#testCreateTcpKeepalive
android.net.cts.ConnectivityManagerTest#testSocketKeepaliveLimitWifi

CtsHostsideNetworkTests
com.android.cts.net.HostsideVpnTests#testAutomaticOnOffKeepaliveModeClose
com.android.cts.net.HostsideVpnTests#testAutomaticOnOffKeepaliveModeNoClose
```

```makefile
device/rockchip/common/device.mk:
PRODUCT_PACKAGES += \
    RockchipTetheringNoKeepAliveOverlay \
    RockchipTetheringNoKeepAliveMainlineOverlay
```

**（13）testPruneUnusedStaticSharedLibraries_reboot_fullMode 报错**：需要保证硬件 RTC 功能正常（见「硬件要求」）：

```shell
CtsOsHostTestCases
android.os.cts.StaticSharedLibsHostTests#testPruneUnusedStaticSharedLibraries_reboot_fullMode
android.os.cts.StaticSharedLibsHostTests#testPruneUnusedStaticSharedLibraries_reboot_instantMode

报错信息：java.lang.AssertionError: Library foo.bar.lib.recursive should be uninstalled
```

**（14）testProfiles 和 testRequestNotifications 报错**：把 BLE 蓝牙设备（如手表）设置成可发现状态放旁边测试：

```shell
CtsOsTestCases
android.os.cts.CompanionDeviceManagerTest#testProfiles
android.os.cts.CompanionDeviceManagerTest#testRequestNotifications

测试报错：FAILURE: java.lang.AssertionError: Test requires a discoverable bluetooth device nearby
```

**（15）SELinuxNeverallowRulesTest 报错**：MADA/EDLA 认证不能修改 /system/sepolicy 目录下任何权限（见「SELinux」），**且不能用 userdebug 固件测试**：

```shell
CtsSecurityHostTestCases
android.security.cts.SELinuxNeverallowRulesTest#testNeverallowRules199

报错信息：libsepol.report_failure: neverallow violated by allow hal_keymint_default serialno_prop:file { read getattr map open };
```

**（16）testNoRemovedCertificates 报错：缺失 CA 证书**（Google 安全补丁引入）：

```shell
CtsSecurityTestCases
android.security.cts.CertificateTest#testNoRemovedCertificates

报错信息：junit.framework.AssertionFailedError: Missing CA certificates
解决方法：回退Google安全补丁 bulletin_2023_08_preview/.../0001-Drop-TrustCor-certificates.bulletin.patch
```

**（17）watchdogd 进程异常挂死导致 Apex 相关 fail**：

```shell
CtsStagedInstallHostTestCases
com.android.tests.stagedinstall.host.StagedInstallTest#testGetInactiveApexFactoryPackagesAfterApexInstall_containsNoDuplicates
报错信息：APEX activation failed. Reason: Session reverted due to crashing native process: watchdogd

GtsBootHealthHostTestCases
android.boothealth.gts.BootHealthHostTest#testUpdatableProcessCrashNotDetected
报错信息：Upadatable process crash detected: watchdogd
```

```diff
检查dts中是否有添加wdt
Android_SDK/kernel-6.1/arch/arm64/boot/dts/rockchip$ git diff rk3576-android.dtsi
 &vop {
        support-multi-area;
 };
+
+&wdt {
+       status= "okay";
+};
```

**（18）testSystemMemoryAtom 报错**：

```shell
CtsStatsdAtomHostTestCases
android.cts.statsdatom.memory.SystemMemoryStatsTests#testSystemMemoryAtom

报错信息：FAILURE: expected to be at least: 0      but was: -1
```

```diff
解决方法：若为kernel-4.19则关掉dmabuf（Android 13及以上版本不适用）
Android_SDK/kernel-4.19$ git diff arch/arm64/configs/rockchip_defconfig
-CONFIG_DMABUF_HEAPS=y
-CONFIG_DMABUF_HEAPS_SYSTEM=y
-CONFIG_DMABUF_HEAPS_CMA=y
```

**（19）testRestart 和 testMultipleActivations 报错**：主板必须有硬件 RTC（不能是虚拟 RTC）且存在节点 /sys/class/rtc/rtc0/（见「硬件要求」）。根据实际节点状态添加 SELinux 权限（或用工具 Android_Devices_SELinux_Tool 扫描，见「SELinux」），且需要保证 `date -u` 和 `hwclock -r` 查询时间一致：

```shell
CtsStatsdHostTestCases
android.cts.statsd.metric.MetricActivationTests#testRestart
android.cts.statsd.metric.MetricActivationTests#testMultipleActivations

console:/ $ ls -laZ /sys/class/rtc/
lrwxrwxrwx  1 root root u:object_r:sysfs:s0      0 2023-08-12 18:53 rtc0 -> ../../devices/platform/feaa0000.i2c/i2c-2/2-0051/rtc/rtc0
```

```diff
Android_SDK/device/rockchip/rk3588$ git diff sepolicy_vendor/genfs_contexts
 genfscon sysfs /devices/platform/fe2e0000.mmc/mmc_host/mmc0            u:object_r:sysfs_mmc:s0
+genfscon sysfs /devices/platform/feaa0000.i2c/i2c-2/2-0051/rtc/rtc0    u:object_r:sysfs_rtc:s0
```

**（20）testRefreshRate 报错：屏幕帧率不够**

```shell
CtsViewTestCases
android.view.cts.DisplayRefreshRateTest#testRefreshRate

报错信息：D DisplayRefreshRateTest: claimed 75.0 fps, achieved 65.0 fps
```

帧率计算公式（示例 60fps、1200x1920）：`(1200+40+40+4)*(1920+150+40+4)*60=162862560`，取整配置 `clock-frequency = <162000000>`：

```shell
clock-frequency = (hactive + hfront-porch + hback-porch + hsync-len) * (vactive + vfront-porch + vback-porch + vsync-len) * fps

disp_timings0: display-timings {
	native-mode = <&dsi_timing0>;
	dsi_timing0: timing0 {
		clock-frequency = <162000000>;
		hactive = <1200>;
		vactive = <1920>;
		hback-porch = <40>;
		hfront-porch = <40>;
		vback-porch = <40>;
		vfront-porch = <150>;
		hsync-len = <4>;
		vsync-len = <4>;
		hsync-active = <0>;
		vsync-active = <0>;
		de-active = <0>;
		pixelclk-active = <0>;
	};
};
```

**（21）AnrTests 报错：不能去掉系统 ANR 弹框和修改 ANR 时间**

```shell
CtsWindowManagerDeviceTestCases
android.server.wm.AnrTests#slowUiThreadWithKeyEventTriggersAnr
android.server.wm.AnrTests#slowOnCreateWithKeyEventTriggersAnr
android.server.wm.AnrTests#slowOnTouchEventHandleTriggersAnr
android.server.wm.AnrTests#slowOnKeyEventHandleTriggersAnr
android.server.wm.AnrTests#embeddedWindowTriggersAnr
android.server.wm.KeyguardLockedTests#testDismissKeyguardPipActivity
报错信息：FAILURE: java.lang.AssertionError: Could not find anr dialog

CtsWallpaperTestCases
android.app.cts.wallpapers.WallpaperManagerTest#testSystemAndLockWallpaperVisibility_onLockScreen
报错信息：FAILURE: System wallpaper is showing on lock screen
```

```shell
解决方法：
console:/ $ cmd overlay lookup android android:bool/config_disableLockscreenByDefault
false

console:/ $ cmd overlay lookup com.android.providers.settings com.android.providers.settings:bool/def_lockscreen_disabled
false
```

**（22）testSystemUiVisibilityCallbackCausedByInsets 报错**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/12.1_CtsWindowManagerDeviceTestCases`：

```shell
CtsWindowManagerDeviceTestCases
android.server.wm.WindowInsetsControllerTests#testSystemUiVisibilityCallbackCausedByInsets
```

**（23）ActivityTransitionTests 报错：需要修改 window 动画参数为 1.0**

```shell
CtsWindowManagerDeviceTestCases
android.server.wm.ActivityTransitionTests#testTaskTransitionOverride
android.server.wm.ActivityTransitionTests#testActivityTransitionDurationNoShortenAsExpected
android.server.wm.ActivityTransitionTests#testTaskTransitionOverrideDisabled

报错信息：java.lang.AssertionError: Actual transition duration should be in the range <1900, 2900> ms, actual=1012
```

```diff
解决方法：Android_SDK/device/rockchip/rk3588$ git diff ./
--- a/overlay/frameworks/base/packages/SettingsProvider/res/values/defaults.xml
+++ b/overlay/frameworks/base/packages/SettingsProvider/res/values/defaults.xml
@@ -36,6 +36,6 @@
     <integer name="def_wifi_sleep_policy">2</integer>

     <!-- Decrease animation duration. -->
-    <fraction name="def_window_animation_scale">50%</fraction>
-    <fraction name="def_window_transition_scale">50%</fraction>
+    <fraction name="def_window_animation_scale">100%</fraction>
+    <fraction name="def_window_transition_scale">100%</fraction>
```

**（24）testMaxAspectRatioPreOActivity 报错：屏幕宽高比不满足要求**：切换横竖屏测试或调小导航栏高度 navigation_bar_height：

```shell
CtsWindowManagerSdk25TestCases
android.server.wm.AspectRatioSdk25Tests#testMaxAspectRatioPreOActivity

报错信息：Expected: a value less than or equal to <1.87F>
             but: <1.9047619F> was greater than <1.87F>
解决方法：1.9047619 = 1920/(1080-72)    1.87 = 1920/(1080-53)
console:/ $ wm size
Physical size: 1920x1080
console:/ $ dumpsys SurfaceFlinger | grep NavigationBar
... | 1080 (   0) x   72 | ... | NavigationBar0#0
```

```diff
Android_SDK/frameworks/base$ git diff core/res/res/values/dimens.xml
     <!-- Height of the bottom navigation / system bar. -->
-    <dimen name="navigation_bar_height">72dp</dimen>
+    <dimen name="navigation_bar_height">53dp</dimen>
```

## CTS-Verifier 常见 fail 项

**（1）Companion Device Service Test**：需要将辅助机（BLE 蓝牙设备、如手表）设置成可发现状态并放在测试机旁边：

```shell
com.android.cts.verifier.companion.CompanionDeviceServiceTestActivity

解决方法：FTP服务器/GMS-Test-Suite/xTS/tools/nrfconnect_v4.24.3_itmop.com.apk
1.在辅助机上安装应用nrfconnect
2.点击 "nRF Connect" 应用图标并进入到ADVERTISER选项
3.点击右下角 "+" 按钮添加蓝牙设备："Display name" 随便填写，选择 "ADD RECORD" 并选择第一项 "Complete Local Name"，勾选 "Connectable" 后点击 "OK" 按钮
4.点击右边使能开关，在 "Advertisement duration" 弹框界面直接选择 "OK"
5.在测试机器执行测试项 "Companion Device Service Test"
6.测试过程等待蓝牙设备消失可能需要2分钟时间
提示：测试过程必须要能弹框 "Device appeared" 和 "Device disappeared"
```

**（2）Device Suspend Tests**：机器要进入深度休眠 2 秒且能够唤醒（测试时不接 adb 线）：

```shell
com.android.cts.verifier.sensors.DeviceSuspendTestActivity#testTimestampClockSource

报错信息：SensorTest: [TestExecution] Delta between clock sources too small (0mS), device must sleep more than 2 seconds
```

**（3）Notification Listener Test**：开机向导设置 PIN 密码，或设置 PIN 密码后 `System→Reset options→Reset app preferences`（见「CTS-Verifier」）。

**（4）USB Accessory Test / USB Device Test**：建议使用 Google 手机作为辅助机：

```shell
测试项USB Accessory Test
1.辅助机点击 "Start accessory test companion"，测试机点击 "USB Accessory Test"
2.辅助机作为HOST(接OTG口)，测试机作为DEVICE(接USB口)
3.辅助机弹框选择 "OK"

测试项USB Device Test
1.辅助机点击 "Start device test companion"，测试机点击 "USB Device Test"
2.辅助机作为DEVICE(接USB口)，测试机作为HOST(接OTG口)
3.测试机弹框选择 "OK"
```

## GTS 常见 fail 项

**（1）GtsAssistantHostTestCases 报错**：根据产品 Camera 情况把多余的 camera feature 去掉（**测试前先打开 Camera 授权拍照后退出再测试**）：

```shell
GtsAssistantHostTestCases
com.google.android.assistant.gts.AssistantTest#testAssistantTakePhotoWithVoiceInteraction
com.google.android.assistant.gts.AssistantTest#testAssistantOpenRearCameraWithoutVoiceInteraction
com.google.android.assistant.gts.AssistantTest#testAssistantTakePhotoWithoutVoiceInteraction
com.google.android.assistant.gts.AssistantTest#testAssistantOpenRearCameraWithVoiceInteraction
```

**（2）soundDoseReached_showsWarning 报错：缺少 android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED 权限**

```shell
GtsAudioTestCases
com.google.android.audio.gts.SoundDoseTest#soundDoseReached_showsWarning
com.google.android.audio.gts.SoundDoseTest#momentaryExposure_showsWarning

报错信息：com.android.bedstead.nene.exceptions.NeneException: Can not get required permission
Permission: android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED
```

```diff
解决方法：参考 https://android-review.googlesource.com/c/platform/frameworks/base/+/1261388
Android_SDK/frameworks/base$ git diff data/etc/privapp-permissions-platform.xml
     <privapp-permissions package="com.android.shell">
+        <permission name="android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED"/>
         <!-- Needed for test only -->
         <permission name="android.permission.MODIFY_DAY_NIGHT_MODE"/>

Android_SDK/frameworks/base$ git diff packages/Shell/AndroidManifest.xml
     <!-- Permission required for testing system audio effect APIs. -->
     <uses-permission android:name="android.permission.MODIFY_DEFAULT_AUDIO_EFFECTS"/>
+    <uses-permission android:name="android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED"/>
```

**（3）testTelephonyAudioAvailable 报错**：若机器不带通话功能（非 4G），需要把通话组件去掉：

```shell
GtsGmscoreHostTestCases
com.google.android.gts.audio.AudioHostTest#testTelephonyAudioAvailable

GtsNmgiarcTestCases
com.google.android.comms.MessagesTests#testMessagesVersionCheck
报错信息：java.lang.RuntimeException: AM should be a privileged system app   ## 应用Messages.apk
```

```diff
解决方法：Android_SDK/vendor/partner_gms$ git diff products/gms.mk
-# GMS comms suite
-$(call inherit-product, $(ANDROID_PARTNER_GMS_HOME)/products/google_comms_suite.mk)
```

**（4）testDisablingDeviceProvisioningPackage 报错**：Android 12 以上版本不能集成应用 [OobConfig.apk](https://docs.partner.android.com/gms/building/enterprise/zero-touch/implementing?hl=en#remove-oobconfig)：

```shell
GtsGmscoreHostTestCases
com.google.android.gts.provisioning.ProvisioningHostTest#testDisablingDeviceProvisioningPackage

报错信息：android.content.pm.PackageManager$NameNotFoundException: com.google.android.apps.work.oobconfig
```

**（5）testSerialNumberAttestation 报错**：机器必须烧 Attestation key 且锁定（`fastboot oem at-lock-vboot`，见「Attestation Key（Google Keybox）」、「机器锁定与解锁」）：

```shell
GtsGmscoreHostTestCases
com.google.android.gts.security.DeviceIdAttestationHostTest#testSerialNumberAttestation

报错信息：junit.framework.AssertionFailedError: The verified boot key must be non-trivial, at least 32 bytes long.
报错信息：junit.framework.AssertionFailedError: The device's bootloader must be locked.
```

**（6）testMbaPrivilegedPermission 报错**：应用 AndroidManifest.xml 不能申明 android:debuggable="true"：

```shell
GtsMbaPrivilegedPermissionTestCases
com.google.android.mbaprivilegedpermission.gts.GtsDebugCertificateTest#testMbaPrivilegedPermission

报错信息：java.lang.RuntimeException: Violation of the Debug certificate policy
        [com.rockchip.mirror] is debuggable.
```

**（7）testPolicy 报错**：根据报错信息修改应用包名（不能使用包含 Google 字样且非 Google 拥有的包名）：

```shell
GtsMbaPrivilegedPermissionTestCases
com.google.android.mbaprivilegedpermission.gts.GtsPackageNamespaceTest#testPolicy

报错信息：java.lang.RuntimeException: Violation of the Package Namespace
        [Package Name: com.google.android.apps.customization.pixel, ...] contains Google, but not owned by Google.
解决方法：修改应用包名 com.google.android.apps.customization.pixel --> com.rockchip.android.apps.customization.pixel
```

**（8）testNetworkStack 报错**：

```shell
GtsNetworkStackHostTestCases
com.google.android.gts.networkstack.NetworkStackHostTest#testNetworkStack

报错信息：com.google.android.go.captiveportallogin does not have android.permission.POST_NOTIFICATIONS permission. Check that its package name was configured in config_defaultCaptivePortalLoginPackageName (typically via overlay).
```

```diff
解决方法1：集成CaptivePortalLoginFrameworkOverlayGo.apk应用Overlay配置项 "config_defaultCaptivePortalLoginPackageName"
Android_SDK/vendor/rockchip/common/gms/CaptivePortalLoginFrameworkOverlayGo$ cat res/values/config.xml
<string name="config_defaultCaptivePortalLoginPackageName" translatable="false">com.google.android.go.captiveportallogin</string>

解决方法2：默认授予应用com.google.android.go.captiveportallogin权限
Android_SDK/vendor/partner_gms$ git diff etc/default-permissions/default-permissions-google.xml
+
+  <exception
+    package="com.google.android.go.captiveportallogin"
+    sha256-cert-digest="5F:A4:22:12:AD:40:3E:22:DD:6E:FE:75:F3:F3:11:84:05:1F:EF:74:4C:0B:05:BE:5C:73:ED:F6:0B:F6:2C:1E">
+    <!-- Notifications -->
+    <permission name="android.permission.POST_NOTIFICATIONS" fixed="false"/>
+  </exception>
 </exceptions>
```

**（9）testDefaultGrantsWithRemoteExceptions 报错**：根据报错信息删除应用对应权限：

```shell
GtsPermissionTestCases
com.google.android.permission.gts.DefaultPermissionGrantPolicyTest#testDefaultGrantsWithRemoteExceptions

报错信息：java.lang.AssertionError: packageName: com.google.android.contacts {
  ...
  message: cannot be granted by default to package {
    permission: android.permission.POST_NOTIFICATIONS
  }
}
```

**（10）testPreloadedAppsTargetSdkVersion 报错**：根据报错信息修改应用 `android:targetSdkVersion`：

```shell
GtsPermissionTestCases
com.google.android.permission.gts.PreloadAppsTargetSdkVersionTest#testPreloadedAppsTargetSdkVersion

报错信息：All apps preloaded on DEVICEs launching with Android 12 or 12L MUST target API level 30 or higher.
        com.android.launcher3 must target 30 or higher, but targets 29

若修改android:targetSdkVersion且生效但测试项仍然fail，可修改compileSdkVersion到最新ro.product.first_api_level属性值
变量关系：minSdkVersion(lowest possible) <= targetSdkVersion <= compileSdkVersion(latest SDK)
```

```diff
解决方法：Android_SDK/vendor/partner_gms$ git diff apps/SearchLauncher/AndroidManifest.xml
-    <uses-sdk android:targetSdkVersion="29" android:minSdkVersion="28"/>
+    <uses-sdk android:targetSdkVersion="30" android:minSdkVersion="28"/>
```

**（11）testSystemAppsInstalled 报错**：非 4G 设备不集成应用 AndroidAutoStub.apk：

```shell
GtsPlacementTestCases
com.google.android.placement.gts.InstalledAppsTest#testSystemAppsInstalled

报错信息：Message [0]: com.google.android.projection.gearhead should not be installed on devices without Telephony
```

```diff
解决方法：Android_SDK/vendor/partner_gms$ git diff products/gms.mk
 # GMS mandatory core packages
 PRODUCT_PACKAGES := \
-    AndroidAutoStub \
```

**（12）testWidgetPresence 报错：不能删掉桌面 Google Search widget 组件**：

```shell
GtsSearchHostTestCases
com.google.android.search.gts.GoogleSearchWidgetTest#testWidgetPresence

报错信息：FAILURE: java.lang.AssertionError: Launcher from package com.android.launcher3 does not contain search widget provided by com.google.android.googlequicksearchbox (Google App).
解决方法：相关修改变量 packages/apps/Launcher3/src_build_config/com/android/launcher3/BuildConfig.java --> QSB_ON_FIRST_SCREEN
```

**（13）testZeroTouch_zeroTouchWrapperLaunched 报错**：开机向导时需要连接 VPN-Wi-Fi，不要登录 Google 账号（务必确保机器烧 Attestation key）：

```shell
GtsSetupWizardHostTestCases
com.google.android.gts.setupwizard.SetupWizardZeroTouchTest#testZeroTouch_zeroTouchWrapperLaunched

报错信息：FAILURE: junit.framework.AssertionFailedError: SetupWizard didn't launch ZeroTouchWrapper.
```

**（14）testWidevineVersion 报错**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/WvtsDeviceTestCases`：

```shell
WvtsDeviceTestCases
com.google.android.wvts.WidevineBusinessLogicTests#testWidevineVersion

报错信息：FAILURE: java.lang.AssertionError: Unknown build number with cdm version 16.1.0
```

## STS 常见 fail 项

```shell
StsHostTestCases
android.security.sts.Bug_258188673#testPocBug_258188673

报错信息：java.lang.AssertionError: PoC exited with bad exit code.. Actual: 113
解决方法：FTP服务器补丁 /GMS-Test-Suite/Exp+/testPocBug_258188673
```

## VTS 常见 fail 项

**（1）ProcCmdlineAndroidbootTest 报错**：需要开启 GKI（宏 BOARD_BUILD_GKI，见「GKI 要求」），不再使用 androidboot.\*\*\*：

```shell
VtsBootconfigTest
VtsBootconfigTest#ProcCmdlineAndroidbootTest

报错信息："androidboot" parameters are not allowed in the kernel cmdline for devices using kernel version 5.10 or greater with Android S and beyond. These parameters are to be placed in bootconfig.
```

**（2）audioPolicyConfigurationValidation 报错**：根据报错信息修改 audio_policy_configuration.xml：

```shell
VtsHalAudioV7_1TargetTest
CheckConfig#audioPolicyConfigurationValidation

报错信息：Error: Element 'devicePort', attribute 'type': 'AUDIO_DEVICE_OUT_HDMI_1' is not a valid value of the union type 'extendableAudioDevice'.

解决方法：配置宏 "BOARD_SUPPORT_MULTIAUDIO ?= false" 关闭多声卡输出，不集成audio_policy_configuration_multiaudio.xml
```

**（3）KernelReleaseFormat 报错**：需使用 Google 官方 Release 的 boot.img 镜像（[GKI Release boot.img](https://source.android.com/docs/core/architecture/kernel/gki-release-builds)，下载地址见附录 A）：

```shell
vts_generic_boot_image_test
GenericBootImageTest#KernelReleaseFormat
GenericBootImageTest#GenericRamdisk

报错信息：Kernel release '5.10.168-maybe-dirty' does not have generic kernel image (GKI) release format.
```

**（4）GkiComplianceV2 报错**：需使用 Google 官方 Release 的 boot.img 镜像：

```shell
vts_gki_compliance_test
GkiComplianceTest#GkiComplianceV2
GkiComplianceTest#GkiComplianceV2_kernel
KernelVersionTest#AgainstPlatformRelease

报错信息：The GKI image descriptor is not signed by an official key.
```

**（5）VtsHalSensorsV1_0TargetTest 报错**：校准传感器（见「测前准备」）：

```shell
VtsHalSensorsV1_0TargetTest
PerInstance/SensorsHidlTest#AccelerometerStreamingOperationSlow/0_default
PerInstance/SensorsHidlTest#AccelerometerStreamingOperationNormal/0_default

报错信息：Event @ ... (8.6287, -0.603339, 1.13006) has norm 8.72328, which is beyond range [8.80665, 10.8067]
解决方法：echo 1 > /sys/class/sensor_class/accel_calibration
```

**（6）vts_kernel_net_tests 报错**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/vts_kernel_net_tests`：

```shell
vts_kernel_net_tests
vts_kernel_net_tests#vts_kernel_net_tests

报错信息：testVtiRekey_IPv4_in_IPv4 (xfrm_tunnel_test.XfrmVtiTest) ... ERROR
        testVtiRekey_IPv4_in_IPv6 ...
```

**（7）Enabled 和 vts_virtual_ab_test 报错**：需要启用虚拟 A/B 和压缩虚拟 A/B，保证属性 `ro.virtual_ab.userspace.snapshots.enabled=true`（见「AVB（Android Verified Boot）与 A/B 升级」）：

```shell
vts_libsnapshot_test
SnapshotUpdateTest#FullUpdateFlow
SnapshotUpdateTest#MergeCannotRemoveCow

vts_ota_config_test
VAB#Enabled

vts_virtual_ab_test
VirtualAbRequirementTest#EnabledOnLaunchT
```

```makefile
build/make/target/product/virtual_ab_ota/compression.mk:
PRODUCT_VENDOR_PROPERTIES += ro.virtual_ab.userspace.snapshots.enabled=true

build/make/target/product/virtual_ab_ota/compression_with_xor.mk:
$(call inherit-product, $(SRC_TARGET_DIR)/product/virtual_ab_ota/compression.mk)

BOARD_ROCKCHIP_VIRTUAL_AB_ENABLE := true
BOARD_ROCKCHIP_VIRTUAL_AB_COMPRESSION := true
BOARD_BOOT_HEADER_VERSION := 4                        ## BOARD_BUILD_GKI := true
```

**（8）vts_treble_vintf_vendor_test 报错**：根据报错信息 `has an empty hash` 需要 Frozen current：

```shell
vts_treble_vintf_vendor_test
DeviceManifest/SingleManifestTest#InterfacesAreReleased/0

测试报错：rockchip.hardware.tv.input@1.0::ITvInput has an empty hash. This is because it was compiled without being frozen in a corresponding current.txt file.

解决方法：
hidl-gen -L hash \
    -r rockchip.hardware:vendor/rockchip/hardware/interfaces \   ## 替换hidl_package_root定义的name:path
    -r android.hardware:hardware/interfaces \
    -r android.hidl:system/libhidl/transport \
    rockchip.hardware.tv.input@1.0::ITvInput              ## 根据测试报错替换该行

将上述命令执行结果添加到 hidl_package_root 同级目录 current.txt，文件可能是 /vendor/rockchip/hardware/interfaces/current.txt
若编译报错，根据报错信息将缺少项按照上述命令添加 current.txt
```

## Checklist 常见 fail 项

**M14 - Placement of Google Collections Folder**：需要集成应用 GmsSampleIntegration.apk：

```shell
vendor/partner_gms/apps/GmsSampleIntegration/res_dhs_full/xml/partner_default_layout.xml    <folder title=......</folder>
```

注意：Duo.apk 和 Meet.apk 包名都是 `package="com.google.android.apps.tachyon"` 但图标不同，系统只能集成一个应用，否则会出现两个应用图标：

```diff
Android_SDK/vendor/partner_gms$ git diff products/gms.mk
 PRODUCT_PACKAGES += \
     Chrome \
     Drive \
     Gmail2 \
-    Duo \
+    Meet \
```

注意：Google 文件夹需要包含 "Google TV" 图标（旧名称 "Play Movies"），即应用 Videos.apk：

```diff
package:/product/app/Videos/Videos.apk=com.google.android.videos

Android_SDK/vendor/partner_gms$ git diff apps/GmsSampleIntegration/res_dhs_full/xml/partner_default_layout.xml
-    <favorite packageName="com.google.android.videos" className="com.google.android.youtube.videos.EntryPoint"/>
+    <favorite packageName="com.google.android.videos" className="com.google.android.videos.GoogleTvEntryPoint"/>
     <favorite packageName="com.google.android.apps.tachyon" className="com.google.android.apps.tachyon.MainActivity"/>
```

**M30 - Restore Experience in the Setup Wizard**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/M30_A13_USB Data`。

**M33 - Location Privacy**：若机器没有 GPS 则跳过测试。

**M43 - Enterprise Setup Experience - QR Code provisioning**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/M58_Code scanner`（FTP 上目录名即为 M58_Code scanner，与测试项编号无对应关系，以实际目录为准）：

```diff
Android_SDK/frameworks/base$ git diff core/res/res/values/config.xml
     <!-- Default component for QR code scanner -->
-    <string name="config_defaultQrCodeComponent"></string>
+    <string name="config_defaultQrCodeComponent">com.google.android.gms/.mlkit.barcode.ui.PlatformBarcodeScanningActivityProxy</string>

Android_SDK/frameworks/base$ git diff packages/SystemUI/res/values/config.xml
     <!-- The default tiles to display in QuickSettings -->
     <string name="quick_settings_tiles_default" translatable="false">
-        wifi,bt,dnd,flashlight,rotation,battery,cell,airplane,night,screenrecord
+        wifi,bt,dnd,flashlight,rotation,battery,cell,qr_code_scanner,airplane,night,screenrecord
     </string>
```

```shell
机器adb端查询
cmd overlay lookup android android:string/config_defaultQrCodeComponent
cmd overlay lookup com.android.systemui com.android.systemui:string/quick_settings_tiles_default
```

状态栏显示 "Scan QR Code" 或 "QR code scanner" 图标需要机器申请 `feature:android.hardware.camera`，若机器只有前摄或 USB Camera 则修改：

```diff
Android_SDK/frameworks/base$ git diff packages/SystemUI/src/.../qrcodescanner/controller/QRCodeScannerController.java
@@ -237,7 +237,7 @@ public class QRCodeScannerController implements
     public boolean isCameraAvailable() {
         if (mIsCameraAvailable == null) {
             mIsCameraAvailable = mContext.getPackageManager().hasSystemFeature(
-                    PackageManager.FEATURE_CAMERA);
+                    PackageManager.FEATURE_CAMERA_FRONT);
         }
         return mIsCameraAvailable;
```

排查方法：下拉状态栏点击右下角"笔"图标，进去后点击"RESET"：

```shell
console:/ $ logcat -v time | grep QSTileHost
D/QSTileHost(1256):Destroying not available tile: qr_code_scanner
```

**M53 - Safety and Emergency settings**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/M53_Emergency`。

**M56 - Monochrome app icons**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/M56_A13_0828.zip`：

```diff
Android_SDK/vendor/partner_gms$ git diff products/gms.mk
 PRODUCT_PACKAGES += \
     GmsSampleIntegration \
-    SearchLauncherQuickStep
+    SearchLauncherQuickStep \
+    WallpaperGoogle

Android_SDK/vendor/partner_gms$ git diff etc/permissions/privapp-permissions-google-system-ext.xml
+    <privapp-permissions package="com.google.android.apps.wallpaper">
+        <permission name="android.permission.READ_WALLPAPER_INTERNAL"/>
+        <permission name="android.permission.SET_WALLPAPER_COMPONENT"/>
+        <permission name="android.permission.CHANGE_OVERLAY_PACKAGES"/>
+        <permission name="android.permission.WRITE_SECURE_SETTINGS"/>
+        <permission name="android.permission.MODIFY_DAY_NIGHT_MODE"/>
+        <permission name="android.permission.BIND_WALLPAPER"/>
+    </privapp-permissions>
```

**M60 - Long press on power to Assistant Education**：使用 FTP 服务器补丁 `/GMS-Test-Suite/Exp+/M60_Assistant Education`。

**EEA-V2 固件 SearchSelector**：SearchSelector app has no icon and cannot be disabled（[EEA 固件配置说明](https://docs.partner.android.com/gms/policies/regional/eea-builds?hl=en#v2-build-reqs)）：

```diff
Android_SDK/packages/apps/Settings$ git diff src/com/android/settings/applications/ApplicationFeatureProviderImpl.java
         keepEnabledPackages.add(euicc.packageName);
     }
+    keepEnabledPackages.add("com.google.android.apps.setupwizard.searchselector");
     keepEnabledPackages.addAll(getEnabledPackageAllowlist());
```

## 必须使用 user 固件测试的测试项

下面相关 fail 项需要使用 user 固件测试，而不能使用 userdebug 固件：

```shell
CtsDrmTestCases
android.drm.cts.DRMTest#testForwardLockAccess
报错信息：FAILURE: java.lang.RuntimeException: setDataSource failed: status = 0x80000000

CtsOsHostTestCases
android.os.cts.BuildHostTests#testIsSecureUserBuild
报错信息：FAILURE: org.junit.ComparisonFailure: Must be a user build expected:<user[debug]> but was:<user[]>

CtsOsTestCases
android.os.cts.BuildVersionTest#testBuildFingerprint
报错信息：FAILURE: junit.framework.ComparisonFailure: Variant expected:<user[]> but was:<user[debug]>

CtsPermission2TestCases
android.permission2.cts.PrivappPermissionsTest#privappPermissionsMustBeEnforced
报错信息：java.lang.AssertionError: ro.control_privapp_permissions is not set to enforce expected:<enforce> but was:<null>

CtsPermissionPolicyTestCases
android.permissionpolicy.cts.PrivappPermissionsTest#privappPermissionsMustBeEnforced
报错信息：java.lang.AssertionError: ro.control_privapp_permissions is not set to enforce expected:<enforce> but was:<null>
```

---

# 豁免申请

若机器产品型态不满足某个测试用例条件，可考虑向 Google 申请豁免，流程如下：

1. 单测某个 fail 项的测试用例，并提供单测报告 results 和 logs（见「测试术语与通用命令」）。
2. 命令 `adb bugreport` 抓取信息并提供报告（例如 bugreport-rk3399_Android12-SQ3A.220705.003.A1-2023-05-10-04-58-08.zip）。
3. 登录 \*\*\*\*@*\*\*.corp-partner.google.com 账号向 Google 提交豁免申请 [IssueTracker](https://issuetracker.google.com/)。

**豁免条件说明**：能申请豁免的前提是 **CDD 没有 "MUST" 强制要求**但测试套件测了导致的 fail 测试项，与 CDD 不符的可以申请豁免；**CDD 有 "MUST" 明确要求的无法申请豁免**，除非贵司出货量非常大可以从商务端找 Google 谈判，否则无法申请豁免。

---

# 附录 A 下载地址汇总

| 测试包    | 下载地址                                                                       | 需要 MADA/EDLA |
| --------- | ------------------------------------------------------------------------------ | -------------- |
| GMS       | <https://docs.partner.android.com/gms/building/integrating/gms-download>       | Y              |
| Mainline  | <https://drive.google.com/drive/folders/1gxxMalTC99Y2SvyRDUfiDFvY_k4OzjO5>     | Y              |
| CTS/CTSV  | <https://source.android.com/docs/compatibility/cts/downloads>                  | N              |
| VTS/GSI   | <https://docs.partner.android.com/gms/testing/vts>                             | Y              |
| STS       | <https://drive.google.com/drive/folders/1xqPTtC6MWiQizfFVdG7Ho0f2oGsmH0e->     | Y              |
| GTS       | <https://docs.partner.android.com/gms/testing/gts?hl=en>                       | Y              |
| GTSV      | <https://docs.partner.android.com/gms/testing/gts/gts-verifier?hl=en#download> |                |
| GKI       | <https://source.android.com/docs/core/architecture/kernel/gki-release-builds>  | N              |
| APTS      | <https://docs.partner.android.com/gms/testing/apts?hl=en>                      | Y              |
| PAB       | <https://ci.android.com/builds/branches/aosp-master/grid>                      | N              |
| Checklist | <https://docs.partner.android.com/gms/policies/overview/manual-checklist?hl=en#> | Y           |
| 安全补丁  | <https://drive.google.com/drive/u/0/folders/0B85mEDAGzAbsckRrZFhhV3YwTEk?resourcekey=0-6zNsbY0nWUmYsJO2TF-RZQ> |  |

各 Android 版本 PAB 测试包下载地址：

| Android 版本                 | PAB 测试包下载地址                                       |
| ---------------------------- | -------------------------------------------------------- |
| aosp-android11-tests-release | [Android11 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/aosp-android11-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| aosp-android12L-tests-release | [Android12 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/aosp-android12L-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| aosp-android13-tests-release | [Android13 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/aosp-android13-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| aosp-android14-tests-release | [Android14 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/aosp-android14-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| aosp-android15-tests-release | [Android15 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/aosp-android15-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| partner-android16-tests-release | [Android16 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/partner-android16-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |
| partner-android17-tests-release | [Android17 PAB版CTS/VTS测试套件下载地址](https://ci.android.com/builds/branches/partner-android17-tests-release/grid?legacy=1&selected-targets=test_suites_arm64) |

# 附录 B 已通过认证的 Camera / WiFi 型号

已知通过 MADA/EDLA 认证的型号：

| Modules | Sensors                       |
| ------- | ----------------------------- |
| Camera  | AR0230 / 索尼 IMX179          |
| WiFi    | AP6275P(PCIE) / ap6275S(sdio) |

# 附录 C Android 12 及更早版本说明

## 内核版本使用说明

Android 12 同时支持 RK3588，但内核版本与其他平台有所不同。内核源码目录如下表：

| 平台   | kernel-4.19 | kernel-5.10 |
| ------ | ----------- | ----------- |
| RK3326 | Y           | N           |
| RK356x | Y           | N           |
| RK3399 | Y           | N           |
| RK3588 | N           | Y           |
| RK3288 | Y           | N           |

编译、修改内核源码驱动时，请注意要在正确的目录下操作，Android 13 内核均为 kernel-5.10。

## incrementalfs（仅 Android 12 需要）

Android 12 版本中（**有且仅有 Android 12 版本需要此步骤**），GMS 认证要求支持 `incrementalfs v2`，这需要内核驱动支持。为保证兼容所有平台，我司没有将 V2 的更新合并到 kernel-4.19 的主线，而是将 `incrementalfs_v2` 编译成了 ko，放在以下目录：

```shell
vendor/rockchip/common/modular_kernel/4.19
├── user/incrementalfs.ko
└── userdebug/incrementalfs.ko
```

内核版本更新后 ko 有可能更新不及时，导致无法正确被加载。可以用以下方法确认驱动是否被正确加载，列表中包含 `incrementalfs` 即加载成功：

```shell
$ adb shell lsmod
Module                  Size  Used by
bcmdhd               1150976  0
incrementalfs          77824  0
```

如果没有被正确加载，则需要手动更新。所有 V2 的补丁 `*.patch` 以及补丁基于的提交点 `base.txt`，都可以在以下位置找到：

```shell
vendor/rockchip/common/modular_kernel/4.19/incrementalfs_patch
```

kernel-4.19 目录下确认 `base` 提交点的方法：`git log fs/incfs/`。打补丁需要先把该目录提交点切到补丁包 `base.txt` 提交点。如果您不考虑兼容 Android 12 以前的版本，也可以将这些补丁默认合并到自己的主线中，做 `built-in` 编译。确认编译时是否做了 `built-in` 的方法如下：显示 `is not set` 即未做 `built-in`，显示 `=y` 则做了 `built-in`（这时可以不需要编译 ko）：

```shell
cat kernel-4.19/.config | grep CONFIG_INCREMENTAL_FS
# CONFIG_INCREMENTAL_FS is not set
```

查看 incfs 功能是否正常：判断 `/sys/fs/incremental-fs/features/v2` 节点是否存在，或查看 `pm list features | grep incremental`：

```shell
feature:android.software.incremental_delivery=2
```

相关 fail 项（关键字 `[incfs] Feature is not enabled`）：

```shell
GtsIncrementalInstallProxyHostTestCases
com.google.android.packageinstallerv2proxy.host.gts.ConcurrentInstallationHostTest#testConcurrentInstallWithOneFailure

报错信息：java.lang.AssertionError: expected:<SUCCESS> but was:<FAILURE>
关键打印：W incfs   : [incfs] Feature is not enabled
E IncrementalService: Vold::mountIncFs() failed
```

## 测试锁定状态要求（Android 11/12）

Android 11/12 版本测试 CTS 或 CTS-on-GSI 时，务必将设备按「机器锁定与解锁」中的锁定状态要求锁定，否则会产生如下 fail 项：

```shell
CtsKeystoreTestCases
android.keystore.cts.KeyAttestationTest#testEcAttestation
android.keystore.cts.KeyAttestationTest#testRsaAttestation
android.keystore.cts.KeyAttestationTest#testEcAttestation_DeviceLocked
android.keystore.cts.KeyAttestationTest#testRsaAttestation_DeviceLocked
```
