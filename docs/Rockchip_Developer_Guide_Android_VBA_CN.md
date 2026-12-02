# Rockchip Android VBA 区域化配置使用说明

文件标识：RK-KF-YF-E82

发布版本：V1.0.0

日期：2026-10-16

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

**前言**

本指南介绍 Rockchip Android17 VBA 区域化配置的构建、烧写、切换与验证方法。

**概述**

VBA 支持在同一镜像中预置多个区域所需的产品属性、GMS feature 规则和 APK，再由出厂或售后流程指定设备区域。本文说明当前实现的配置入口、行为边界及扩展方式。

**产品版本**

| **软件平台** | **适用范围** |
| ------------ | ------------ |
| Android17 | Rockchip 标准产品及 SSI 产品，需集成本文涉及仓库的 VBA 改动 |

**读者对象**

本文档主要适用于以下人员：

- 产品配置工程师
- Android 系统与 BSP 开发工程师
- 产线及售后技术支持工程师

**修订记录**

| 版本号  | 作者   | 修改日期    | 修改说明      |
| ------ | ----- | ---------- | ------------ |
| V1.0.0 | 黄超群 | 2026-10-16 | 发布初稿      |

文档问题反馈：chaoqun.huang@rock-chips.com

---

**目录**

[TOC]

---

## 名词解释

- **VBA（Variable Build Architecture）**：单镜像多区域兼容方案。镜像预置所需区域 APK 和规则，启动时按区域设置产品属性、处理 feature 和过滤 APK 扫描。

- **vendor storage ID 21**：存放大写区域码，由产线/售后使用 RKDevInfoWriteTool 写入。U-Boot 校验后将合法值作为 `androidboot.vba.regional` 启动参数传给 Android，可在 `/proc/bootconfig` 查看。未写入或非法时不注入；VBA 启用后将空区域按 ROW 处理，但不会将 `ro.boot.vba.regional` 自动补写为 `ROW`。

- **区域白名单（8 个）**

  | 区域码 | 含义 | 默认语言 | 默认时区 | 产品名后缀 |
  |--------|------|----------|----------|------------|
  | ROW | Rest of World（默认） | en-US | America/New_York | 无 |
  | EEA | 欧洲经济区 | en-US | Europe/London | `_EEA` |
  | NEU | 非欧盟欧洲 | en-US | Europe/London | `_NEU` |
  | JP | 日本 | ja-JP | Asia/Tokyo | 无 |
  | RU | 俄罗斯 | ru-RU | Europe/Moscow | `_RU` |
  | IND | 印度 | en-IN | Asia/Kolkata | `_IND` |
  | TUR | 土耳其 | tr-TR | Europe/Istanbul | `_TUR` |
  | US | 美国 | en-US | America/New_York | `_US` |

产品名后缀与默认语言、时区相互独立；表中为当前生成器内置值，量产前需按目标市场确认。

## 架构图与调用流程

### 构建期（Android17 编译树）

```text
BoardConfig.mk（以 device/rockchip/rk3588 为例）
    │
    │  BUILD_WITH_VBA := true        ← 总开关
    ▼
build/make/core/soong_extra_config.mk
    │
    │  导出 Soong 配置变量 BuildWithVBA
    ▼
build/soong:product_config
    │  提供构建配置
    ▼
vendor/rockchip/platform/configs ──── 构建期生成器（均读取 product_config）
    │
    ├── rockchip_customer.mk    ← 客户定制：品牌/型号/时区/display id
    │       ├── generate_vba_header.py
    │       │       └── rockchip_vba_product_info.h ─→ init（system/core）
    │       └── generate_rk_system_prop.py
    │               └── system build.prop footer ────→ build/soong
    │
    └── vba_region_rules.json   ← 区域规则：feature 开关 / APK 关键字
            └── generate_vba_java_config.py
                    └── VbaBuildConfig / VbaRegionConfigData → frameworks

产品 Make 配置（负责模块打包）：
device/rockchip/common/modules/gms.mk 或
device/rockchip/rockchip_generic/configs/gms.mk
    └── vendor/gms_express/products/vba.mk（区域 APK / sysconfig）
```

`VbaBuildConfig` 保存编译期开关，`VbaRegionConfigData` 保存 JSON 规则；运行时由 `VbaRegionConfig` 读取并作区域判断。

### 运行期（设备每次开机）

```text
[出厂/售后] RKDevInfoWriteTool 写 vendor storage ID 21 = "EEA"
    │
    ▼ 每次开机
U-Boot：vendor_storage_read(21)
    │  白名单校验（ROW/EEA/NEU/JP/RU/IND/TUR/US）
    │  合法值通过 bootconfig 传递（Android17 可在 /proc/bootconfig 查看）
    ▼
androidboot.vba.regional=EEA
    │  init 导入 ro.boot 属性
    ▼
ro.boot.vba.regional=EEA
    ├── init（property_service）：加载 build.prop 时改写对应属性
    │     ├── ro.product.brand / device / manufacturer / model / name
    │     ├── ro.build.fingerprint 及 system/product/vendor 等分区 fingerprint
    │     ├── ro.build.description / ro.build.flavor（由产品名派生）
    │     ├── ro.build.display.id / ro.build.version.base_os（有配置值时）
    │     └── ro.product.locale / persist.sys.timezone
    │
    └── VbaRegionConfig（供 system_server 与应用进程调用）
          ├── SystemConfig：按区域处理 feature
          ├── PMS 扫描：跳过区域规则排除的 APK / 包目录
          ├── Activity.finish：RU MiniMarket 首次触发退出钩子时尝试拉起 VK 商店
          ├── Settings：EEA/IND 区域限制用户停用 SearchSelector
          └── Launcher3：RU 区域的默认搜索、overlay 与 widget 选择
```

## 涉及仓库与职责

| 仓库 | 职责 |
|------|------|
| `build/make` | 导出 Soong 配置变量 `BuildWithVBA` |
| `build/soong` | 提供 `product_config`，将 RK footer 加入 system build.prop |
| `system/core` | init 按区域改写属性 |
| `frameworks/base` | AOSP 接入点：feature、APK 扫描和应用行为钩子 |
| `vendor/rockchip/platform` | 客户模板、区域规则、生成器及 `VbaRegionConfig` 核心逻辑 |
| `vendor/gms_express` | 区域 GMS 模块、sysconfig 和 overlay |
| `device/rockchip/common` | 标准产品引入 `vba.mk` |
| `device/rockchip/rockchip_generic` | SSI 产品引入 `vba.mk` |
| `u-boot` | 读取 ID 21，校验并注入区域参数 |
| `packages/apps/Launcher3` | RU 搜索适配 |
| `packages/apps/Settings` | EEA/IND 区域的 SearchSelector 停用限制 |

> **GRF 混合固件**：Android 侧改动位于 Android17 树，旧树 bootloader 需同步 VBA U-Boot 改动。区域读取还要求启用 `CONFIG_ROCKCHIP_VENDOR_PARTITION`，且 U-Boot 识别到的版本不低于 Android16。

## 机制生效开关

以下以 RK3588 为例，其产品 makefile 提前包含 BoardConfig。其他产品也须在 GMS 配置解析前确定开关：

```makefile
# 例：device/rockchip/rk3588/BoardConfig.mk
BUILD_WITH_VBA := true
```

SSI 应在产品 `ssi_*.mk` 包含 `configs/*.mk` 前设置开关；仅在正常加载的 BoardConfig 中设置会太晚。

| 开关状态 | 效果 |
|----------|------|
| `true` | init / frameworks 核心区域逻辑生效；`vba.mk` 中的模块另需 `BUILD_WITH_GOOGLE_MARKET=true` |
| 未设置 / false | 核心区域逻辑不生效，VBA 条件打包分支不增加模块；其他影响见[关闭开关后的影响](#关闭开关后的影响) |

生成器据此设置 init 的 `kVbaBuildEnabled` 和 Java 的 `VbaBuildConfig.ENABLED`。

Launcher3 通过 `VbaRegionConfig.getRegion()` 获取区域，仅在 VBA 启用且区域为 `RU` 时执行 RU 搜索适配。

U-Boot 的区域参数注入不受 `BUILD_WITH_VBA` 控制；区域属性存在不代表 Android 侧 VBA 逻辑已启用。

APK / sysconfig 是否打包还取决于产品继承的 GMS 配置；JSON 只控制规则，不负责打包。

GMS 包选择在 VBA 启用时使用 mandatory 方案；未启用时保留旧的 `BUILD_WITH_EEA` / `BUILD_WITH_GOOGLE_MARKET_ALL` 选择逻辑，Go 和 64 位后缀规则保持原样。

### 生效通路与排查

```text
BUILD_WITH_VBA（BoardConfig.mk）
    ├── BuildWithVBA（Soong 配置）
    │     ├── kVbaBuildEnabled → init 属性改写
    │     └── VbaBuildConfig.ENABLED → frameworks feature / APK 逻辑
    └── 产品 GMS 配置 → 区域 APK / sysconfig 打包
```

排查时分别核对生成配置、区域注入和实际打包内容。

## 客户定制指南

- 产品属性：`vendor/rockchip/platform/configs/rockchip_customer.mk`；
- feature / APK 规则：`vendor/rockchip/platform/configs/vba_region_rules.json`。

customer.mk 使用 `:=` 赋值，注释单独成行；当前生成器不执行一般 Make 表达式，仅展开[完整定制示例](#完整定制示例)中列出的日期/时间表达式。init 仅在 VBA 启用且区域存在于生成器 `REGIONS` 时，改写属性文件中已有的对应键。

### 客户变量字段参考

**全局变量：**

| 变量 | 作用 | 留空时的回退值 |
|------|------|----------------|
| `VBA_PRODUCT_BRAND` | 产品品牌及 fingerprint 品牌段 | 产品配置的 ProductBrand |
| `VBA_PRODUCT_NAME` | 产品名及 fingerprint 产品名段的基准值 | 产品配置的 DeviceProduct |
| `VBA_PRODUCT_DEVICE` | 设备名及 fingerprint 设备段 | 产品配置的 DeviceName |
| `VBA_PRODUCT_MODEL` | ro.product.model | ProductModel；为空时回退到设备名 |
| `VBA_PRODUCT_MANUFACTURER` | ro.product.manufacturer | ProductManufacturer；为空时回退到品牌 |
| `VBA_DISPLAY_ID` | display id 全局基准值 | 区域值也为空时，沿用产品默认值 |
| `VBA_BASE_OS` | ro.build.version.base_os | 区域值也为空时，保留原属性值 |
| `PRODUCT_CUSTOMER_TIMEZONE` | VBA footer 初始时区；空区域按 ROW 覆盖，非空且未匹配 `REGIONS` 时保留初值 | `Asia/Shanghai` |

**区域变量：**

| 变量模式 | 示例 | 作用 |
|----------|------|------|
| `VBA_PRODUCT_NAME_<区域码>` | `VBA_PRODUCT_NAME_EEA := myprod_EEA` | 指定完整区域产品名，不再追加后缀；ROW/JP 除外 |
| `VBA_DISPLAY_ID_<区域码>` | `VBA_DISPLAY_ID_EEA := MyEEA_1.0` | 优先于全局基准值派生的 display id |
| `VBA_TIMEZONE_<区域码>` | `VBA_TIMEZONE_RU := Europe/Kaliningrad` | 覆盖区域默认时区 |
| `VBA_DEFAULT_LOCALE_<区域码>` | `VBA_DEFAULT_LOCALE_US := en-GB` | 覆盖区域默认语言；此例将 US 的默认 en-US 改为 en-GB |
| `VBA_BASE_OS_<区域码>` | `VBA_BASE_OS_EEA := aosp_eea` | 优先于全局 `VBA_BASE_OS` |

品牌、设备名、型号和制造商使用全局配置，各区域共用，不支持对应的区域覆盖变量。

- **产品名**：有区域显式值时直接使用，否则由全局基准名加区域表后缀生成。ROW/JP 共用全局 `VBA_PRODUCT_NAME`，不读取 `VBA_PRODUCT_NAME_ROW` / `VBA_PRODUCT_NAME_JP`。
- **Display ID**：区域显式值（含 ROW/JP）优先；否则由非空全局值派生为 `<基准值>-<区域码>`，ROW/JP 不追加区域码；两者都为空时保留产品默认值。生成时先去掉全局基准值或区域显式值末尾连续的 `-` / `_`，再确定最终值。
- **语言和时区**：未配置区域变量时使用区域表默认值。RU 的 `Europe/Kaliningrad` 仅为覆盖示例，默认仍为 `Europe/Moscow`。实际语言和时区还受用户持久化设置影响。

### 定制 fingerprint（重点）

**fingerprint 组成公式：**

```text
ro.build.fingerprint =
    <brand>/<product_name>/<device>:<version>/<build_id>/<build_number>:<variant>/<tags>
    └──────────────┬──────────────┘ └─────────────────────────┬────────────────────────┘
          使用 VBA 配置值替换                         构建信息原样保留
```

- 冒号**前**三段（`brand` / `product_name` / `device`）由 VBA 配置替换。`brand`、`device` 各区域共用全局值；`product_name` 按区域确定，并与 `ro.product.name` 使用同一值；
- 冒号**后**（`17/CP2A.260605.016/202609:user/release-keys`）为构建信息，保持不变。`202609` 仅为 build number 示例，实际值来自构建配置，与 display id 中的日期文本没有联动。

`ro.build.description` / `ro.build.flavor` 没有独立 VBA 变量；原值符合标准 `<product>-...` 格式时，随区域产品名更新产品名前缀，其余构建信息保留。

**定制方法（全部在 rockchip_customer.mk 中填写，与 JSON 无关）：**

```makefile
# rockchip_customer.mk
VBA_PRODUCT_BRAND := mycompany
VBA_PRODUCT_DEVICE := myboard
# ROW / JP 共用基准名
VBA_PRODUCT_NAME := myprod
# EEA 显式完整值
VBA_PRODUCT_NAME_EEA := myprod_EEA
```

| 区域 | ro.build.fingerprint 示例 |
|------|--------------------------|
| EEA | `mycompany/myprod_EEA/myboard:17/CP2A.260605.016/202609:user/release-keys` |
| ROW | `mycompany/myprod/myboard:17/CP2A.260605.016/202609:user/release-keys` |

### 区域规则字段参考

`vba_region_rules.json` 控制 feature 和 APK 扫描规则，不控制 fingerprint，也不负责将 APK 打入镜像。

所有区域 `enabled_features` / `removed_features` 的并集构成受控 feature 集合。VBA 启用时，规则仅启用当前区域 enabled 中且未列入 removed 的受控项；区域未在 JSON 中配置时，受控项均不启用。VBA 关闭时或对未受控 feature，沿用系统逻辑。

| 字段 | 作用 |
|------|------|
| `enabled_features` | 当前区域启用的完整受控 feature 集合 |
| `removed_features` | 当前区域排除的 feature；与 enabled 同时配置时排除优先 |
| `apk_keywords` | APK 文件或包目录名的允许规则；首个匹配关键字的允许区域集合决定是否扫描 |
| `deny_apk_keywords` | 当前区域排除的 APK 文件或包目录名关键字 |

**RU 规则节选：**

```json
{
  "regions": {
    "RU": {
      "enabled_features": [
        "com.google.android.feature.RU"
      ],
      "removed_features": [
        "com.google.android.feature.GEMINI_EXPERIENCE"
      ],
      "apk_keywords": [
        "AssistantShell", "litebrowser", "com.yandex.browser",
        "ru.vk.store", "searchapp"
      ],
      "deny_apk_keywords": [
        "Gemini"
      ]
    }
  }
}
```

`searchapp` 是 `vba_region_rules.json` 中配置的文件/目录名匹配关键字；接入对应 APK 时，应核对实际扫描名称的大小写。

- feature 使用完整名称，并同时配置 sysconfig 声明，见[feature 查询与清单](#feature-查询与清单)；
- APK 关键字按文件或包目录名做区分大小写的子串匹配；deny 优先，命中当前区域的禁止项即跳过；
- allow 规则按遍历 `regions` 及各 `apk_keywords` 时关键字首次出现的顺序生成，同名关键字合并允许区域。仅采用首个匹配结果，未命中时保留；不同关键字应避免重叠；
- 文件为纯 JSON，不支持注释。新增区域需同步其他配置，见[新增区域](#新增区域)。

### 完整定制示例

以下以 EEA 客户为例：

```makefile
# rockchip_customer.mk
VBA_PRODUCT_BRAND := acme
VBA_PRODUCT_NAME := acme_tab17
VBA_PRODUCT_DEVICE := acme_tab17
VBA_PRODUCT_MODEL := ACME Tab 17
# 全局 display id 基准
VBA_DISPLAY_ID := AcmeOS_1.0_202609
# EEA 显式覆盖
VBA_DISPLAY_ID_EEA := AcmeOS_EEA_1.0
VBA_TIMEZONE_EEA := Europe/Paris
```

EEA 产品名自动生成为 `acme_tab17_EEA`，fingerprint 为 `acme/acme_tab17_EEA/acme_tab17:17/...:user/release-keys`；首次启动时区为 `Europe/Paris`，覆盖内置的 `Europe/London`。

当前配置结果及配置变化后的回退行为如下：

| 区域 / 条件 | `ro.build.display.id` | 来源 |
|-------------|-----------------------|------|
| EEA | `AcmeOS_EEA_1.0` | 区域显式值 |
| NEU | `AcmeOS_1.0_202609-NEU` | 全局基准值加区域码 |
| ROW / JP | `AcmeOS_1.0_202609` | 全局基准值，不追加区域码 |
| 删除 `VBA_DISPLAY_ID_EEA` 后的 EEA | `AcmeOS_1.0_202609-EEA` | 回退到全局基准值派生 |
| 全局值及对应区域值都留空 | 产品默认 display id | 不做 VBA display id 改写 |

示例中的 `AcmeOS_1.0_202609` 是手工填写的固定字符串，格式可自定义。若需动态日期/时间，可使用 `$(shell date +%Y%m%d)`、`$(shell date +%y%m%d)`、`$(shell date +%H%M)`；使用构建时间会降低产物可复现性。

### 新增区域

新增国家、市场或省份区域时，按所需功能同步下表配置，再按需设置 customer.mk 区域覆盖值。

| 修改位置 | 内容 | 适用条件 |
|----------|------|----------|
| `u-boot/arch/arm/mach-rockchip/bootargs.c` 的 `valid_regions[]` | 加入新区域码 | 通过 ID 21 选择该区域时 |
| `vba_region_rules.json` 的 `regions` | 增加同名区域及 feature / APK 规则 | 需要该区域的 frameworks 规则时 |
| `generate_vba_header.py` 的 `REGIONS` | 增加区域码、产品名后缀、默认语言、时区和描述 | 需要 init 按该区域改写产品属性时 |

例如新增 `CN_BJ`，在 U-Boot 的现有数组中追加该值并保留原有区域：

```c
static const char * const valid_regions[] = {
    "ROW", "EEA", "NEU", "JP", "RU", "IND", "TUR", "US", "CN_BJ",
};
```

生成器位于 `vendor/rockchip/platform/configs/`。`REGIONS` 每项格式为 `(区域码, 产品名后缀, 默认语言, 默认时区, 描述)`，例如：

```python
("CN_BJ", "_CN_BJ", "zh-CN", "Asia/Shanghai", "Beijing"),
```

生成器按 `VBA_PRODUCT_NAME` 加 `REGIONS` 中的产品名后缀查找覆盖变量。例如后缀为 `_CN_BJ` 时，变量名为 `VBA_PRODUCT_NAME_CN_BJ`；其变量值是完整产品名，不再追加后缀。未加入 `REGIONS` 时，init 不按该区域改写产品属性。

修改后需重新构建并更新相关镜像；U-Boot 改动还需更新 bootloader。

区域码宜用大写字母、数字和下划线，最多 31 字节（当前 U-Boot 读取长度）。

## 区域设置与切换

### 流程一：标准产线流程（首次启动前设置）

1. 烧写镜像后保持首次启动前状态；已使用设备先清除用户数据；
2. 进入 Loader 状态，使用 RKDevInfoWriteTool 的 **Vendor Storage** 功能，向 **ID 21** 写入大写区域码，如 `EEA`；
3. 启动设备，完成目标区域的首次设置；GMS 产品再完成相应激活流程。

### 流程二：已激活使用的设备换区（必须恢复出厂）

1. 备份用户数据；
2. 向 ID 21 写入新区域码；
3. 通过 Settings 或 Recovery **恢复出厂设置**；
4. 重启，完成新区域的首次设置。

### 通用说明

- 目前支持的合法值为 `ROW` `EEA` `NEU` `JP` `RU` `IND` `TUR` `US`，大小写敏感；
- U-Boot 每次开机重新读取 ID 21；未写入或非法值的处理见[名词解释](#名词解释)；
- ID 21 为 VBA 专用。换区后的 APK 和数据处理见[行为边界与注意事项](#行为边界与注意事项)。

## 烧写后验证清单

在设备 shell 执行，并对照目标区域的预期值：

```bash
# 1. 区域注入：与预写区域核对
getprop ro.boot.vba.regional

# 2. 产品属性：与该区域的客户配置或默认值核对
getprop ro.product.name                 # 区域产品名
getprop ro.product.device
getprop ro.product.brand
getprop ro.product.manufacturer
getprop ro.product.model
getprop ro.build.fingerprint            # 品牌 / 产品名 / 设备段
getprop ro.build.display.id             # 区域显式值、全局派生值或产品默认值
getprop ro.product.locale
getprop persist.sys.timezone

# 3. feature 清单：对照 JSON 及 sysconfig 声明
pm list features

# 4. APK 状态：先将示例包名替换为项目已知包名
pm path com.example.allowedapp          # 核对本区域允许的预装包路径
pm path com.example.otherregionapp      # 核对本区域排除的应用状态
```

以首次启动或恢复出厂设置后的结果为准。APK 按实际文件/目录名匹配规则，再用已知包名核对安装状态。

构建机选择目标产品的 lunch 组合，并完成 init 模块或相关镜像构建后，可核对生成头。模块 `rockchip_vba_region_header` 定义于 `vendor/rockchip/platform/configs/Android.bp`，输出文件为 `rockchip_vba_product_info.h`。以下示例使用默认 `out/` 目录，具体以当前构建产物为准：

```bash
cat out/soong/.intermediates/vendor/rockchip/platform/configs/rockchip_vba_region_header/gen/rockchip_vba_product_info.h
```

## 使用场景与扩展

VBA 适用于一份镜像覆盖多个出货区域：产线向 vendor storage ID 21 写入区域码，U-Boot 在启动时传入；init 按区域改写产品属性，frameworks 按区域处理 feature 和 APK 扫描规则。各区域所需 APK 必须预先打入镜像，JSON 不负责添加安装包。

例如，同一固件可分别用于 EEA、RU、US 市场：通过 customer.mk 配置区域产品名、fingerprint 产品名段、默认语言和时区，通过 JSON 配置区域 feature 与应用差异。SearchSelector、RU 本地应用和 US feature 等具体规则，以当前 JSON 及实际打包配置为准。

属性和规则配置见[客户定制指南](#客户定制指南)与[区域规则字段参考](#区域规则字段参考)；区域默认值见[名词解释](#名词解释)。OTA 和 GMS 验证要求见[行为边界与注意事项](#行为边界与注意事项)。

新增国家或市场区域的配置步骤见客户定制指南中的[新增区域](#新增区域)。

### 国内运营商省份定制

省份定制可复用 ID 21 的区域选择通路，新增 `CN_BJ`、`CN_GD` 等区域码。在 U-Boot 白名单和 JSON `regions` 中加入对应省份，即可按省份选择 APK / feature 规则；若还需要改写产品属性，再将省份加入生成器 `REGIONS`。仅配置前两项时，init 不按该省份改写品牌、产品名、fingerprint 等属性。

同一省份需要区分运营商时，可采用 `CMCC_BJ`、`CUCC_BJ` 等组合码，并为各组合配置规则。仅在 APK 文件名中加入运营商标识不会新增选择维度；如需独立存储、分别选择运营商和省份，则需要扩展读取与规则实现。

APK 规则适合控制应用集合，布局与资源差异需另行实现 RRO。

国内无 GMS 产品可设置 `BUILD_WITH_VBA := true` 使用核心属性和 frameworks 能力，同时关闭 GMS 产品配置。区域写入和换区流程见[区域设置与切换](#区域设置与切换)。

## 行为边界与注意事项

### 关闭开关后的影响

最终 `BUILD_WITH_VBA` 未设置或为 false 时，init 的 VBA 属性改写、frameworks 区域规则和 Launcher3 RU 专用适配不生效。但本改动集还有以下不受此开关控制的改动，合入后不能据此保证与合入前一致：

| 改动 | 影响范围 |
|------|----------|
| Launcher3 通用资源 | 默认搜索包和 overlay 列表改为 Google App，实际影响取决于使用的桌面、已安装应用和产品资源覆盖 |
| GMS framework overlay | 引入该 overlay 时，超长按电源键默认行为配置为显示电源菜单；还可能被其他资源或系统设置覆盖 |

构建期仍依赖新增生成器、customer.mk 和 JSON；关闭时 RK footer 仅输出注释，不新增 VBA 属性。上述影响与核心区域逻辑的关闭状态需分别核对。

### fingerprint 与 OTA / GMS

fingerprint 在 init 加载属性时改写。当前 VBA 方案已验证第三方 OTA 升级正常，仅支持使用第三方 OTA，不能使用 GOTA（Google OTA）。第三方 OTA 的具体支持范围以项目已验证的升级工具、版本和通路为准，量产时应覆盖各出厂区域的升级验证。

### APK 区域过滤与区域切换

APK 过滤是在 PMS 扫描时跳过条目，不负责显式卸载或清除用户数据。换区应恢复出厂设置，并核对应用清单；包名与文件/目录名不能直接等同。

### feature 查询与清单

JSON 规定区域启用规则，sysconfig 提供系统 feature 声明，两者应配套配置；JSON 本身不会向系统清单新增 feature。

区域 feature 的启用判定见[区域规则字段参考](#区域规则字段参考)。

区域过滤统一在 SystemConfig 加载 feature 声明时执行，PackageManager 使用过滤后的实际 feature 表。`hasSystemFeature(String)` 委托给版本为 0 的查询，与 `hasSystemFeature(String, 0)`、`getSystemAvailableFeatures()` 和 `pm list features` 保持一致；带版本参数的查询继续按实际声明版本判断，不按 JSON 直接返回 true。

## FAQ

**Q1：不预置区域会怎样？**

VBA 启用时按 ROW 处理，默认值见[名词解释](#名词解释)。定制值和用户持久化设置按各自规则生效。

**Q2：如何确认 VBA 区域逻辑是否生效？**

确认构建时启用 `BUILD_WITH_VBA`，再核对区域属性、fingerprint、feature 和 APK 清单，命令见[烧写后验证清单](#烧写后验证清单)。区域属性非空只说明注入成功；ROW/JP 产品名无后缀也不代表 VBA 未生效。

**Q3：改了 customer.mk / JSON 后需要整个重编吗？**

通常增量构建即可。customer.mk 影响 init 和 system 属性，JSON 影响 frameworks；APK / sysconfig 改动还需更新对应安装分区。按实际改动更新相关镜像，涉及 U-Boot 时同步更新 bootloader。

**Q4：user 版如何读取 VBA 属性？**

直接使用 `adb shell getprop <属性名>`，无需 `adb root`。值异常时检查区域注入、属性配置及必要的 SELinux 读取权限。

**Q5：如何确认镜像中有哪些区域 APK？**

对照 JSON 关键字检查实际 APK 文件或包目录。输出根目录为 `out/target/product/<device>/`，区域 GMS APK 常见于 `product/app/`、`product/priv-app/`，sysconfig 常见于 `system/etc/sysconfig/` 或 `product/etc/sysconfig/`；以模块实际安装位置为准。

**Q6：国内无 GMS 项目可以用 VBA 吗？**

可以。开启 `BUILD_WITH_VBA` 使用核心逻辑，并关闭 GMS 产品配置；省份扩展见[国内运营商省份定制](#国内运营商省份定制)。
