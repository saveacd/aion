# AION Android 客户端

AION Android **v2.16.1.dev0**（3.0 集成开发分支 `v2.16.1-dev`）使用 **Kotlin、Jetpack Compose 和 Material 3**。项目架构和后端部署说明见根目录 [`README.md`](../README.md) 与 [`docs/HANDOFF.md`](../docs/HANDOFF.md)。

## 环境要求

- JDK 17
- Android SDK 35（`compileSdk 35`，`minSdk 26`）
- Gradle 8.7 或兼容版本
- Android Studio（推荐）

项目未内置 Gradle Wrapper。可使用 Android Studio 打开本目录并完成 Gradle Sync，或在本机安装 Gradle 后执行：

```bash
gradle assembleDebug
```

Debug APK 预期输出位置：

```text
app/build/outputs/apk/debug/app-debug.apk
```

只有命令实际构建成功后，才能认定 APK 已生成。

## 配置后端地址

后端地址通过 `app/build.gradle.kts` 中的 `AION_BASE_URL` 配置：

```kotlin
buildConfigField("String", "AION_BASE_URL", "\"http://10.0.2.2:8080\"")
```

`10.0.2.2` 用于 Android 模拟器访问开发机。真机使用的构建应将对应构建类型中的 `AION_BASE_URL` 设置为实际 HTTPS 后端地址。数据库密码、模型密钥和交易所凭据保存在服务端。

## 客户端功能说明

客户端包含首页、交易、行情、信号和个人中心共 16 个页面，并已接入 AION 3.0 核心接口：

- **研究实验室（`ResearchLabScreen`）**：展示 AION 3.0 研究观测中心（异质实验室数量、研究谱系节点、QD 优胜档案、数据质量评级与当前冠军策略），支持提交研究任务、查看跨资产与样本外验证、复算已归档实验，以及触发「执行盲测竞技场」和「触发交易归因」。
- **风控中心（`RiskScreen`）**：展示账户级风控状态、组合级风控（95% VaR / Expected Shortfall / 有效独立押注 / 最差压力亏损）并支持「运行五情景压力测试」，以及硬上限配置与紧急控制开关。
- **系统状态（`SystemScreen`）**：展示交易模式、服务健康、交易所凭据状态、AION 3.0 自主闭环总体状态、生产观测指标与多市场隔离状态，并支持「执行一轮安全闭环巡检（不下单）」。
- **订单与托管（`OrdersScreen` / `AutopilotScreen`）**：支持撤销 TESTNET / MAINNET 未完成入场委托、查看持仓保护单状态及平仓确认；托管配置与 Web 共用 `/api/v1/autopilot`。

## AI 自动驾驶与安全边界

开启实盘自动执行（`TESTNET` / `MAINNET`）需要明确授权和首次 TOTP 验证，授权持续至关闭托管、关闭自动执行或切换模式。研究与闭环巡检功能仅生成研究记录，不具备绕过风控引擎直接下单的权限。
