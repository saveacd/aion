# AION 3.0 工程交接与接续指南（HANDOFF）

> **目标分支**：`v2.16.1-dev`（`saveacd/aion`）  
> **受保护基线**：`main`（`e032a804`）—— **严禁直接向 `main` 提交或强推**，所有研发与验收一律在 `v2.16.1-dev` 进行。  
> **当前状态**：`v3.0.0-rc`（代码与三端契约已收口，待独立外部宿主机执行集成与真机验收）  
> **Alembic 迁移头**：`d318f9b53c21`（线性单头：`f216c17a203b` → `bd214e849e35` → `c317e8a42b10` → `d318f9b53c21`）  
> **核心总工程书**：[`docs/Aion 3 0 Master Task Book V2 6.md`](Aion%203%200%20Master%20Task%20Book%20V2%206.md)

---

## 1. 仓库规模与基线事实

| 维度 | 当前实测统计 |
|---|---|
| 核心代码总量 | **60,580 行**（Python `46,845` · Kotlin `10,962` · HTML/JS `2,360` · YAML/Shell `413`） |
| REST API 路由 | **116** 个 `/api/v1/*` 端点 |
| 自动化测试文件 | **51** 个测试文件（`backend/tests/test_*.py`） |
| Android 页面 | **16** 个 Compose Screen（`android/app/src/main/java/dev/aion/app/ui/screens/*Screen.kt`） |
| 默认运行模式 | `PAPER`（`AION_MAINNET_ENABLED=false`、`AION_AUTONOMOUS_LOOP_ENABLED=false`） |

---

## 2. 不可突破的安全与架构红线（接手必读）

1. **三权分立边界**：
   - **研究与 AI 层**（`agents/`、`quant/`、`services/autonomous_loop.py`、`services/research_worker.py`）只产出研究任务、统计证据与交易意图提案，**严禁直接创建交易所订单或绕过风控**。
   - **独立风控引擎**（`backend/aion/risk/engine.py`、`risk/service.py`、`risk/portfolio.py`）拥有服务端硬上限与最高否决权；组合风控或数据源异常时对新开仓执行安全阻断（`RISK_ENGINE_UNAVAILABLE` / `VENUE_ISOLATED`），同时保留 `EXIT`/`REDUCE` 减仓逃生通道。
   - **交易执行与凭据隔离**（`exchange/`、`execution/`、`services/live_trading.py`）：LLM 与前端/APK **绝不可读取 Binance API Secret**；既有 USDⓈ-M 签名传输与订单对账链路必须保持无损。
2. **数据与复算确定性**：
   - 保留 `v2.16` 纯 OHLCV `discover` 的 SHA-256 数据集指纹与 `/api/v1/factors/research/tasks/{task_id}/replay` 归档复算确定性；扩展特征（盘口、逐笔、强平、跨品种）通过 `discover_extended` 与独立快照字段接入，不污染原有基线。
   - 所有表达式搜索与实验室算子必须经过白名单/AST 校验（`quant/factors.py`、`quant/factor_discovery.py`、`agents/research_network.py:validate_lab_sandbox_expression`），禁止任意 Python/SQL 执行。

---

## 3. AION 3.0 核心模块索引

### 3.1 自主研究与治理闭环（PHASE 09）
- `backend/aion/services/autonomous_loop.py`
  - `assess_closed_loop_readiness`：聚合数据质量与生产观测告警，存在 `CRITICAL` 告警或行情不可用时触发 `HALTED_SAFETY_GATE`。
  - `run_autonomous_closed_loop_tick`：串联「安全门禁 → 六大实验室盲测与对照复验 → 研究谱系落库 → Champion–Challenger 竞技场 → 交易结果归因立项 → 动态研究配额优化」。
  - `load_lab_contributions` / `save_lab_contributions`：基于 `SystemSetting` 持久化各实验室历史验证贡献度。
  - `run_forever`：受 Redis 分布式锁保护的后台定时循环，通过 `AION_AUTONOMOUS_LOOP_ENABLED` 在 `main.py` 挂载。
- 路由：`GET /api/v1/system/autonomous-loop`、`POST /api/v1/system/autonomous-loop/tick`（`backend/aion/api/v1/system.py`）。

### 3.2 多智能体研究网络与研究谱系（v2.18）
- `backend/aion/agents/research_network.py`：三部门权限沙盒（研究/验证/执行管理）与 6 大异质实验室（微观结构、统计异常、行为情绪、跨市场传导、衍生品、反共识），支持 `run_blind_arena_cycle` 密封盲测提交与跨资产复验（无对照资产通过时标 `AWAITING_REPLICATION`，不直接晋级）。
- `backend/aion/services/research_lineage.py`：基于 PostgreSQL 原子 `INSERT ... ON CONFLICT` 的全链路研究谱系图谱（`假设 → 数据集 → 因子/策略 → 归因`）。
- `backend/aion/gateway/router.py` & `services/agent_service.py`：跨供应商对抗路由（多供应商环境下将 `adversarial_review` 路由至独立模型供应商）。
- `backend/aion/services/learning.py`：`attribute_outcomes_and_spawn_research` 按 `(mode, strategy_ref, symbol, regime)` 严格分桶并以 `evidence_hash` 幂等去重，自动针对负期望桶派生新 `FactorResearchTask`。
- 路由：`GET /api/v1/agents/research-network`、`POST /api/v1/agents/research-network/arena`、`GET /api/v1/agents/lineage`、`POST /api/v1/learning/attribution?symbol=...`。

### 3.3 行情微结构、因子引擎与 QD 档案（v2.15-B / v2.16-B）
- `backend/aion/quant/data_quality.py`：分离测算时钟漂移（`exchange_time` vs `snapshot_captured_at`）与行情延迟（`now` vs `snapshot_captured_at`），缺失交易所时间显式标 `UNVERIFIED`；输出 `A/B/C/BLOCKED` 评级与 `research_eligible`。
- `backend/aion/services/market_ingest.py` & `market_stream.py`：归档盘口深度、游标分页 `aggTrades`、多空比与实时 `forceOrder` 强平流水。
- `backend/aion/quant/factors.py` & `quant/factor_discovery.py`：11 种基础白名单公式 + 6 类衍生品/微结构算子 + `CROSS_ASSET_SPREAD` 跨品种算子。
- `backend/aion/quant/qd_archive.py`：三层去重（AST 规范指纹、结构新颖度距离、序列秩相关行为距离）+ MAP-Elites 质量多样性档案（严格校验 `status == "ACTIVE"` 且裁判 `passed == True` 才可入档）。
- 路由：`GET /api/v1/market/microstructure/{symbol}`、`GET /api/v1/market/quality/{symbol}`、`GET /api/v1/factors/qd-archive`。

### 3.4 反过拟合裁判、组合回测与策略进化（v2.17）
- `backend/aion/quant/overfitting.py`：Purged K-Fold CV + Embargo、CSCV/PBO 过拟合概率、Deflated Sharpe Ratio（DSR）、Benjamini–Hochberg FDR 与 Bonferroni 多重检验校正；缺 PBO/Purged CV 证据返回 `PENDING_EVIDENCE`（`passed=False`）。
- `backend/aion/quant/strategy_research.py` & `quant/portfolio_backtest.py`：样本内折内拟合、共线性剔除、ICIR 收缩权重、受约束策略参数搜索、`regime_adaptive_blend` / `asymmetric_long_short` 策略族、扣费净值组合回测与留一法边际贡献评估。
- `backend/aion/quant/strategy_evolution.py` & `services/strategy_governance.py`：Champion–Challenger 竞技场（返回 `champion`、`leaderboard`、`winner`）与幂等衰退回滚（`expected_version_id` + `evaluation_window` + 账本指标绑定）。
- 路由：`GET /api/v1/research-lab/arena`、`POST /api/v1/strategies/{id}/decay-check`。

### 3.5 组合级风控、生产观测与多市场隔离（v2.19–v2.21）
- `backend/aion/risk/portfolio.py`：按 UTC 时间戳交集对齐的多资产相关性矩阵、有效独立押注（`correlation.effective_uncorrelated_bets`）、95%/99% VaR & ES（`current_var_es`）及五类极端情景压力测试（`stress_testing`）。
- `backend/aion/services/observability.py`：按品种分组最大行情延迟、滚动 24h 模型花费与拒单率、活跃止损保护单校验、Prometheus `/metrics` 与 8 类生产告警。
- `backend/aion/exchange/venue.py`：`ExchangeVenueAdapter`、`BinanceUsdmVenueAdapter`、`BinanceSpotVenueAdapter`、基于 `SystemSetting` 持久化的市场隔离，以及 `ROUND_DOWN` 严格守恒的多策略预算原子预留/释放。
- `scripts/backup.sh` & `scripts/restore.sh`：支持 `RESTORE_MODE=docker|host`，在独立临时库 `--exit-on-error` 恢复校验表与 `alembic_version` 后原子 `ALTER DATABASE RENAME` 切库。
- 路由：`GET /api/v1/risk/portfolio`、`POST /api/v1/risk/stress-test`、`GET /api/v1/system/observability`、`GET /api/v1/system/venues`、`POST /api/v1/system/venues/isolate`、`POST /api/v1/system/venues/allocate-budgets`。

### 3.6 多端同步（Web Console / 官网 / Android）
- **Web 控制台**：`backend/aion/web/index.html`（风险页接入组合 VaR/ES、五情景压力测试、多市场隔离与 PHASE 09 闭环巡检；研究实验室接入六大实验室盲测、交易归因、研究谱系、数据质量评分、QD 档案与 Champion–Challenger 竞技场）。
- **官网**：`backend/aion/web/site/index.html`（已同步至 AION 3.0-RC 能力说明并保留 §10.5 诚实边界）。
- **Android 客户端**：
  - `data/AionApi.kt`、`data/AionRepository.kt`：完整对齐 v2.15–v3.0 接口（含 `@Query("symbol")` 归因接口、`runResearchArena`、`portfolioStressTest`）。
  - `ui/screens/SystemScreen.kt`：闭环状态、生产观测指标、市场隔离状态与「执行一轮安全闭环巡检（不下单）」按钮。
  - `ui/screens/RiskScreen.kt`：组合 VaR/ES、`worst_loss_usd` 与「运行五情景压力测试」按钮。
  - `ui/screens/ResearchLabScreen.kt`：AION 3.0 研究观测中心卡片与「执行盲测竞技场」「触发交易归因」交互按钮。

---

## 4. 已完成的关键审查修复（A01–A18 与联调契约）

历史全部审查缺陷与联调契约对齐均已合并代码并附带回归测试：
- `backend/tests/test_batch1_a01_a06_fixes.py`：A01 首单/改单组合风控、A02 回测与 PAPER 方向一致、A03 衰退回滚幂等与账本绑定、A04 `restore.sh` 临时库原子切库、A05 共享持久化市场隔离接入风控、A06 预算严格守恒与跨市场原子预留。
- `backend/tests/test_batch2a_a07_a11_fixes.py`：A07 折内拟合与 PBO 强制门禁、A08 组合扣费净收益与时间戳对齐、A09 权重上限现金留存、A10 竞技场同交易对冠军健康与独立基准、A11 VaR/相关性 UTC 时间戳交集对齐。
- `backend/tests/test_batch2b_a12_a14_fixes.py`：A12 时钟漂移与延迟分离及 `UNVERIFIED` 告警、A13 微结构冻结与 `aggTrades` 游标补齐、A14 QD 档案 `ACTIVE + passed=True` 门禁。
- `backend/tests/test_batch3_a15_a18_fixes.py`：A15 盲测强制对照资产与跨供应商对抗路由、A16 归因分桶与 `evidence_hash` 去重、A17 谱系原子幂等写入、A18 按品种延迟、24h 滚动窗口与活跃止损单校验。
- `backend/tests/test_phase09_v3_closed_loop.py`：PHASE 09 闭环安全门禁、贡献度持久化、以及 Arena `leaderboard`/`winner` 契约回归。
- 三端契约修复：统一 `current_var_es`、`effective_uncorrelated_bets`、`leaderboard`/`winner`、`elites`、`research_eligible`/`staleness_seconds`、`StressTestIn` 合法负载与 `POST /learning/attribution?symbol=` 查询参数。

---

## 5. 外部环境待验收清单（A19 及编译真机项）

受限于无守护进程沙盒，以下 **5 项** 仍需在具备真实数据库、Gradle 与交易所测试网的宿主机完成最终签收，**未实测前不得宣称通过**：

1. **PostgreSQL 16 + Redis 7 全量集成测试（A19）**
   ```bash
   cd backend
   alembic upgrade head && alembic heads   # 确认唯一头 d318f9b53c21
   pytest -q --tb=short
   ruff check aion
   ```
   *(注：沙盒内 Python 3.11 对 `quant/metrics.py` 的 3.12 `type` 别名语法需真实 Python 3.12 环境运行。)*
2. **`scripts/restore.sh` 实库备份恢复演练**：在独立演练库验证 `backup.sh → restore.sh` 原子切库与 `d318f9b53c21` 全部业务表完整性。
3. **Binance Testnet 真实故障注入演练**：验证 Algo Order 保护单下单/撤单/触发、网络超时查询恢复与对账阻断。
4. **7×24 稳定性压测**：开启 `AION_AUTOPILOT_ENABLED=true`、`AION_RESEARCH_WORKER_ENABLED=true`、`AION_INGEST_ENABLED=true` 观察长期内存、Redis 锁与延迟指标。
5. **Android 客户端编译与真机联调**：
   ```bash
   cd android
   gradle assembleDebug
   ```
   核对 `app/build/outputs/apk/debug/app-debug.apk` 生成并在真机/模拟器走通登录、风控压力测试、研究实验室盲测与系统闭环巡检。

---

## 6. 后续接手建议（给下一位工程师 / GPT）

1. 先在目标主机跑通 **第 5 节** 的全量 `pytest`（Python 3.12 + PG16 + Redis7）与 `gradle assembleDebug`，把所有真实失败项逐一清零。
2. 如需开启无人值守闭环研究，在 `backend/.env` 中显式设置 `AION_AUTONOMOUS_LOOP_ENABLED=true` 并配置合理的 `AION_AUTONOMOUS_LOOP_INTERVAL_SECONDS`（默认 `1800`）与大模型每日预算上限。
3. 所有提交继续保持在 `v2.16.1-dev` 分支，待 **第 5 节** 全部验收项签收后，再由仓库维护者发起向 `main` 的合并发布。
