<p align="center">
  <img src="assets/aion-icon.png" alt="AION Logo" width="220">
</p>

# AION｜自主量化研究与 24 小时 AI 自动交易系统

**AION（Autonomous Intelligence & Optimization Network）** 是一个面向加密合约市场（Binance USDⓈ-M Futures）的 **“因子研究系统 + 多智能体 AI 决策系统 + 独立风控引擎”** 协同交易平台。

项目的核心目标，是让**确定性量化研究**与 **LLM 多智能体决策**在严格的风控边界内形成 24 小时闭环：**研究系统持续发现并验证有统计优势的因子与策略，AI 交易系统结合实时行情、账户仓位与因子信号 24 小时自主开平仓和保护仓位，交易结果再通过定量归因反哺下一轮因子研究。**

> 当前版本 **v2.16.1.dev0**，正在进行 AION 3.0 集成验证。研发使用 [`v2.16.1-dev`](https://github.com/saveacd/aion/tree/v2.16.1-dev)，`main` 用于正式发布。
> 核心文档：[AION 3.0 总任务书 v2.6](docs/Aion%203%200%20Master%20Task%20Book%20V2%206.md) · [工程交接与验收指南](docs/HANDOFF.md) · [Android 客户端文档](android/README.md) · [官网源码](backend/aion/web/site/)

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.165-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![Kotlin](https://img.shields.io/badge/Kotlin-Jetpack%20Compose-7F52FF?logo=kotlin&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

---

## 1. 核心闭环：因子与 AI 如何协同工作

AION 将“发现规律、验证证据、风险裁决、交易执行、复盘进化”拆分为互相制衡的四大子系统：

```text
  [1] 行情与微观结构采集 (K线 / 盘口深度 / 逐笔成交 / 资金费率 / 强平流 / 数据质量评分)
         │
         ▼
  [2] 自主研究实验室 & 6 大异质实验室 (AST 表达式搜索 / 样本外 & 反过拟合裁判 / QD 优胜档案)
         │  输出：ACTIVE 因子信号 + 策略候选 + 市场状态权重
         ▼
  [3] 六个 AI 协同决策 & 24h 自动驾驶 (Autopilot)
         │  结合：共享市场研究 + 实时因子信号 + 个人仓位 / 资金 / 历史经验
         │  动作：开仓 / 撤单 / 限价改单 / 止盈止损 Algo 保护 / 减仓平仓
         ▼
  [4] 独立硬风控引擎 (单账户限额 + 组合 VaR/ES/压力测试 + 多市场隔离 + 急停)
         │  通过后交由 Execution / Binance USDⓈ-M 适配器执行与对账
         ▼
  [5] 交易归因与自主闭环 (PHASE 09)
         │  按 (模式 / 策略 / 品种 / 市场状态) 定量归因亏损或衰减 → 自动立项挖新因子 → 优化算力配额
         └──────────────────────────────────────────────────────────────────────► 回到 [2]
```

### 1.1 自主因子研究与反过拟合引擎（`quant/` & `agents/research_network.py`）
- **六大异质实验室**：按微观结构订单流、数学统计异常、行为情绪、跨市场传导、衍生品结构与反共识对抗分工探索，避免单一模型同质化。
- **受控数学表达式生成**：在白名单公式（11 种基础公式 + 6 类衍生品/微结构算子 + 跨品种算子 `CROSS_ASSET_SPREAD`）与因果 AST 空间内搜索，支持符号回归与演化搜索，禁止任意代码执行与未来函数。
- **严格统计学门禁**：内置 Purged K-Fold CV + Embargo、PBO/CSCV 过拟合概率、Deflated Sharpe Ratio（DSR）、FDR 多重检验校正及跨资产复验（如 BTC 验证后须在 ETH 等对照资产复验）。
- **三层去重与 MAP-Elites QD 档案**：按 AST 规范指纹、结构新颖度与行为相关性去重，按生态位保留真正有增量收益的 `ACTIVE` 因子，并支持 `replay` 确定性复算。

### 1.2 六个 AI 协同决策与 24 小时自动驾驶（`agents/` & `services/autopilot.py`）
- **六智能体分工**：
  - 全局研究层（每 10 分钟共享更新）：`market_regime`（市场状态）、`technical_analysis`（技术结构）、`derivatives`（衍生品）、`strategy_research`（策略假设）。
  - 个人决策层（按账户实时运行）：`chief_decision`（首席决策，汇总因子信号与仓位形成交易意图）、`adversarial_review`（对抗审查，支持跨模型供应商独立复核与一票否决）。
- **24 小时自主交易执行**：在 `PAPER`（模拟盘）、`TESTNET`（币安测试网）或 `MAINNET`（实盘，需显式授权 + TOTP）模式下，Autopilot 无需人工逐笔审批，可通过标准 `Trading Tools` 自主完成开仓、撤单、限价改单（`amend_order`）、Algo 止盈止损保护单管理与平仓，并具备持仓保护巡检与重启对账恢复能力。

### 1.3 独立风控引擎与多市场安全边界（`risk/` & `exchange/venue.py`）
- **单账户与组合级双层风控**：校验杠杆、单笔亏损、日亏损、最大回撤、保证金率、行情新鲜度与强制止损；同时计算 UTC 时间戳对齐的 95%/99% Portfolio VaR、Expected Shortfall、有效独立押注与五情景极端压力测试。
- **安全不变量**：研究模块与 AI **绝不可读取 Binance API Secret**，也**绝不可绕过 `risk/engine.py` 直接下单**。数据源异常、时钟偏差过大、对账失败或市场隔离时自动阻断新开仓，但始终保留减仓/平仓逃生通道。

新策略版本可关联研究候选。独立审批从该候选的样本外回测和自动 PAPER 成交记录核验成绩，审批日志保留原始证据 ID。自动 PAPER 观察将已公布的资金费计入净收益，支持迟到结算补记，Web 和 Android 研究账本均可查看每笔净支出。交易结果保留决策使用的策略版本和执行模式。

生产观测支持按交易对查看 24 小时 K 线断档率，并通过 Prometheus 和 Alertmanager 投递故障及恢复通知。隔离数据库演练和七天监控样本核验方法见[工程交接指南](docs/HANDOFF.md)。

### 1.4 交易归因与自主进化闭环（`services/autonomous_loop.py` & `learning.py`）
- 每一笔已平仓交易都会记录结果并按 `(模式, 策略, 交易对, 市场状态)` 分桶归因，自动提炼经验注入后续六 AI 对话上下文；针对负期望场景自动幂等派生新的因子研究任务，并将全链路记录持久化到研究谱系图谱（`假设 → 数据集 → 因子/策略 → 归因`）。

---

## 2. 系统架构与多端生态

```text
Android App (Kotlin / Compose · 16 Screens) ──┐
Web 控制台 (/ui/) · 官网 (/site/) ────────────┴──► FastAPI REST / WebSocket (/api/v1 · 116 路由)
                                                            │
                        ┌───────────────────────────────────┼───────────────────────────────────┐
                        ▼                                   ▼                                   ▼
             Autopilot & 六 AI 网关               研究实验室 & 3.0 闭环编排              独立风控 & 交易执行引擎
         (全局研究 + 个人决策 + 24h 托管)      (6 实验室盲测 / QD / 谱系 / 归因)     (组合 VaR / 多市场隔离 / 对账)
                        │                                   │                                   │
                        └───────────────────────────────────┴───────────────────────────────────┘
                                                            │
                                    ┌───────────────────────┼───────────────────────┐
                                    ▼                       ▼                       ▼
                              PostgreSQL 16              Redis 7            Binance USDⓈ-M Futures
                         (账本 / 研究 / 谱系 / 迁移)   (行情 / 锁 / 队列)     (行情流 / 合约交易 / Algo 单)
```

### 技术栈与仓库规模

| 组件 | 技术栈与当前规模 |
|---|---|
| **后端服务** | Python 3.12 · FastAPI · SQLAlchemy 2 · Pydantic · Alembic（`d318f9b53c21`）· 116 个 `/api/v1` 路由 |
| **量化与研究** | NumPy · Pandas · 确定性回测/因子/反过拟合/组合风控引擎 · 51 个测试文件 |
| **数据与协调** | PostgreSQL 16 · Redis 7 · 自动化备份恢复脚本（`scripts/backup.sh`、`restore.sh`） |
| **Web 与官网** | 原生 HTML/CSS/JS 单页控制台（`/ui/`）+ 静态官网（`/site/`） |
| **Android 客户端** | Kotlin · Jetpack Compose · Material 3（16 个完整页面，连接同一后端 API） |
| **部署与运维** | Docker Compose · Caddy HTTPS · Prometheus `/metrics` 与 8 类生产告警 |

---

## 3. 目录结构

```text
aion/
├── backend/
│   ├── aion/
│   │   ├── agents/       # 六智能体编排、提示词与 6 大异质研究网络
│   │   ├── api/v1/       # 116 个 REST API 路由
│   │   ├── core/         # 配置、安全加密、数据库与 Redis
│   │   ├── exchange/     # Binance USDⓈ-M 适配器、多市场契约与预算调度
│   │   ├── execution/    # 订单状态机、模拟撮合与对账
│   │   ├── gateway/      # 多供应商大模型路由与预算控制
│   │   ├── models/       # SQLAlchemy 数据模型
│   │   ├── quant/        # 因子引擎、DSL、QD 档案、反过拟合、回测与策略进化
│   │   ├── risk/         # 单账户硬风控与组合级 VaR/ES/压力测试
│   │   ├── services/     # Autopilot、实盘托管、研究 Worker、3.0 闭环、归因与观测
│   │   └── web/          # Web 控制台（index.html）与官网（site/index.html）
│   ├── alembic/          # 数据库线性迁移脚本（最新 head: d318f9b53c21）
│   ├── tests/            # 51 个自动化测试套件
│   └── .env.example      # 环境变量模板（另提供 .env.paper.example）
├── android/              # 原生 Android 客户端（详情见 android/README.md）
├── deploy/               # Docker Compose 部署脚本与 Caddy 配置
├── scripts/              # PostgreSQL 备份与原子演练恢复脚本
├── docs/                 # 核心总工程书与工程交接文档
├── compose.yaml
└── README.md
```

---

## 4. 快速部署与运行

### 4.1 Docker Compose 一键部署

需预先安装 Docker Engine 与 Docker Compose 插件：

```bash
git clone -b v2.16.1-dev https://github.com/saveacd/aion.git
cd aion

# 本机部署（默认映射 8080 端口）
./deploy/deploy.sh

# 绑定域名（自动通过 Caddy 签发 HTTPS）
./deploy/deploy.sh trade.example.com
```

部署完成后访问（将 `<host>` 替换为服务器 IP 或域名）：
- **Web 控制台**：`http://<host>:8080/ui/`
- **官方网站**：`http://<host>:8080/site/`
- **API 文档**：`http://<host>:8080/docs`
- **健康检查**：`http://<host>:8080/healthz`、`http://<host>:8080/readyz`

### 4.2 本地运行后端

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env      # 或使用 .env.paper.example 快速体验模拟盘
# 编辑 .env：填写 AION_SECRET_KEY、PostgreSQL 16 与 Redis 7 连接串

alembic upgrade head
python bootstrap_admin.py
uvicorn aion.main:app --reload --host 0.0.0.0 --port 8080
```

### 4.3 开启 24 小时全自动循环（PAPER / 实盘）

1. **服务端后台开关（`backend/.env`）**：
   - `AION_INGEST_ENABLED=true`：开启行情与微观结构采集。
   - `AION_RESEARCH_WORKER_ENABLED=true`：开启后台因子/策略研究与 PAPER 观察。
   - `AION_AUTOPILOT_ENABLED=true`：开启 24 小时 AI 交易巡航循环（默认已开启）。
   - `AION_AUTONOMOUS_LOOP_ENABLED=true`：开启 AION 3.0 自主研究与治理闭环巡检（默认 `false`，按需开启）。
2. **账户级托管授权（Web / Android 托管页或 `PUT /api/v1/autopilot`）**：
   - 服务端 worker 启动后，仍需在对应账号下开启 `enabled=true` 与 `auto_execute=true`；默认运行在 `PAPER` 模拟盘。
   - 切换 `TESTNET` 或 `MAINNET` 时需配置 Binance API 凭据、完成显式实盘授权及首次 TOTP 校验（`AION_MAINNET_ENABLED` 默认关闭）。

### 4.4 Android 客户端构建

环境要求：JDK 17、Android SDK 35（`compileSdk 35`，`minSdk 26`）、Gradle 8.7+ 或 Android Studio。在 `android/app/build.gradle.kts` 将 `AION_BASE_URL` 指向你的后端地址后执行：

```bash
cd android
gradle assembleDebug
```

---

## 5. 常用环境变量与核心 API

<details>
<summary>点击展开：核心环境变量与 `/api/v1` 主要接口索引</summary>

### 核心环境变量（完整模板见 `backend/.env.example`）

| 变量 | 默认 / 说明 |
|---|---|
| `AION_SECRET_KEY` | 应用签名与密钥加密主密钥（生产环境必须设为高强度随机串） |
| `AION_DATABASE_URL` | PostgreSQL 16 异步连接串 |
| `AION_REDIS_URL` | Redis 7 连接串 |
| `AION_TRADING_MODE` | 默认 `PAPER`（可选 `TESTNET` / `MAINNET`） |
| `AION_MAINNET_ENABLED` | 主网总开关，默认 `false` |
| `AION_AUTOPILOT_ENABLED` | 是否启动 24 小时 Autopilot 巡航循环 |
| `AION_RESEARCH_WORKER_ENABLED` | 是否启动后台研究与 PAPER 观察 worker |
| `AION_AUTONOMOUS_LOOP_ENABLED` | 是否启动 3.0 自主闭环调度（默认 `false`） |
| `AION_AUTONOMOUS_LOOP_INTERVAL_SECONDS` | 3.0 闭环巡检间隔（默认 `1800` 秒） |

### 核心 API 路径（前缀 `/api/v1`）

| 领域 | 路径示例 | 用途 |
|---|---|---|
| 托管交易 | `GET/PUT /autopilot`、`GET /autopilot/status` | 配置与监控 24 小时 AI 自动交易 |
| 六 AI 决策 | `POST /agents/analyze`、`GET /agents/runs` | 发起并查看六智能体分析合议 |
| 因子与研究 | `POST /factors/research/tasks`、`POST .../replay` | 提交研究任务、查看验证与复算归档 |
| 研究网络 | `GET /agents/research-network`、`POST .../arena` | 查看 6 大异质实验室与执行盲测竞技场 |
| 档案与谱系 | `GET /factors/qd-archive`、`GET /agents/lineage` | 查询 QD 优胜档案与全链路研究谱系 |
| 策略与竞技 | `GET /research-lab/compare`、`GET /research-lab/arena` | 策略横向对比与 Champion–Challenger 排行 |
| 组合风控 | `GET /risk/portfolio`、`POST /risk/stress-test` | 组合 VaR/ES 相关性与五情景压力测试 |
| 策略预算 | `POST /system/venues/allocate-budgets`、`GET /system/venues/strategy-budgets?mode=TESTNET` | 按交易模式分配额度并查看订单与仓位占用 |
| 归因与闭环 | `POST /learning/attribution?symbol=...`、`POST /system/autonomous-loop/tick` | 触发交易归因立项与 3.0 安全闭环巡检 |
| 观测与市场 | `GET /system/observability`、`GET /system/venues` | 滚动 24h 生产告警与多市场隔离控制 |

</details>

---

## 6. 测试、当前边界与免责声明

```bash
cd backend
python -m compileall -q aion alembic/versions
pytest -q
ruff check aion
```

- **验收状态**。开发分支已进入集成验证。按交接文档核对可复现的本地结果，以及 Binance Testnet、长期运行和 Android 真机等现场验收。 [验收清单](docs/HANDOFF.md)
- **免责声明**：本项目采用 MIT License（详见 [`LICENSE`](LICENSE)），仅用于软件工程与量化研究学习，不构成投资建议或盈利保证。加密合约交易具有极高风险，在未完成独立环境验收与安全审查前，请勿直接用于真实资金自动交易。

---

## 7. 文档索引

- [`README.md`](README.md)：项目整体介绍、闭环原理、系统架构与快速部署指南。
- [`docs/Aion 3 0 Master Task Book V2 6.md`](docs/Aion%203%200%20Master%20Task%20Book%20V2%206.md)：AION 3.0 核心总工程书（总体战略、架构规范与验收标准）。
- [`docs/HANDOFF.md`](docs/HANDOFF.md)：AION 3.0 工程交接文档（模块索引、已修复缺陷 `A01–A18` 与外部验收清单）。
- [`android/README.md`](android/README.md)：Android 客户端构建、配置与功能说明。
