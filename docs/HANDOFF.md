# AION 3.0 工程交接与接续指南（HANDOFF）

> **目标分支**：`v2.16.1-dev`（`saveacd/aion`）  
> **受保护基线**：`main`（`e032a804`）—— **严禁直接向 `main` 提交或强推**，所有研发与验收一律在 `v2.16.1-dev` 进行。  
> **当前状态**。运行版本为 `v2.16.1.dev0`，正在进行 3.0 集成验证。
> **Alembic 迁移头** 为 `c3233a115b75`。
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
- **官网**：`backend/aion/web/site/index.html`（已同步至 AION 3.0 集成开发能力说明并保留 §10.5 诚实边界）。
- **Android 客户端**：
  - `data/AionApi.kt`、`data/AionRepository.kt`：完整对齐 v2.15–v3.0 接口（含 `@Query("symbol")` 归因接口、`runResearchArena`、`portfolioStressTest`）。
  - `ui/screens/SystemScreen.kt`：闭环状态、生产观测指标、市场隔离状态与「执行一轮安全闭环巡检（不下单）」按钮。
  - `ui/screens/RiskScreen.kt`：组合 VaR/ES、`worst_loss_usd` 与「运行五情景压力测试」按钮。
  - `ui/screens/ResearchLabScreen.kt`：AION 3.0 研究观测中心卡片与「执行盲测竞技场」「触发交易归因」交互按钮。

---

## 4. 审查修复记录（A01–A18 与联调契约）

以下是此前合入的修复及对应测试。发布前仍需核对正常调用入口和真实环境。
- `backend/tests/test_batch1_a01_a06_fixes.py`：A01 首单/改单组合风控、A02 回测与 PAPER 方向一致、A03 衰退回滚幂等与账本绑定、A04 `restore.sh` 临时库原子切库、A05 共享持久化市场隔离接入风控、A06 预算严格守恒与跨市场原子预留。
- `backend/tests/test_batch2a_a07_a11_fixes.py`：A07 折内拟合与 PBO 强制门禁、A08 组合扣费净收益与时间戳对齐、A09 权重上限现金留存、A10 竞技场同交易对冠军健康与独立基准、A11 VaR/相关性 UTC 时间戳交集对齐。
- `backend/tests/test_batch2b_a12_a14_fixes.py`：A12 时钟漂移与延迟分离及 `UNVERIFIED` 告警、A13 微结构冻结与 `aggTrades` 游标补齐、A14 QD 档案 `ACTIVE + passed=True` 门禁。
- `backend/tests/test_batch3_a15_a18_fixes.py`：A15 盲测强制对照资产与跨供应商对抗路由、A16 归因分桶与 `evidence_hash` 去重、A17 谱系原子幂等写入、A18 按品种延迟、24h 滚动窗口与活跃止损单校验。
- `backend/tests/test_phase09_v3_closed_loop.py`：PHASE 09 闭环安全门禁、贡献度持久化、以及 Arena `leaderboard`/`winner` 契约回归。
- 三端契约修复：统一 `current_var_es`、`effective_uncorrelated_bets`、`leaderboard`/`winner`、`elites`、`research_eligible`/`staleness_seconds`、`StressTestIn` 合法负载与 `POST /learning/attribution?symbol=` 查询参数。

---

## 5. 集成验证与剩余事项

### 本地验证

- 后端使用 Python 3.12、PostgreSQL 16.2 和 Redis 7.4.8。Alembic 在独立数据库升级到 `c3233a115b75`。ORM 与迁移仍有旧的默认值、索引和外键删除行为差异，不能直接用自动生成的迁移覆盖。
- 监控按账户、模式、品种和方向匹配交易所止损编号。已配置的每模式策略预算在发单前与订单或改单请求一起检查并提交。同策略并发、任务重启及撤单通过账本核对。未知委托保留额度，部分成交转入仓位占用，确认撤销或平仓后释放相应额度。Web 和安卓可按模式查看。
- 扩展发现和旧发现均可从保存的版本及数据复算。盘口已按实际模型字段读入，缺少足够样本的实验保留可查询的结果。新增快照按收盘时间对齐对照品种和逐笔成交流，研究、PAPER 和决策复用点时特征。扩展特征缺测时保留空值。
- 主网可显式开启发布冻结或灰度敞口上限。组合和个别交易的原有硬风控继续生效，测试网及减仓平仓可以用于验证。
- 闭环巡检检查 AI 暂停、急停、所属市场数据和共享隔离状态。暂停时不触发盲测或归因立项，巡检使用同一事务，避免并发重入。Web 与 Android 显示暂停原因和行情研究任务状态。数据足够时，巡检按最新收盘 K 线创建可复算研究任务，同一时间窗的重复巡检复用任务。研究预算接近上限时只运行确定性研究。
- 浏览器在本地 PAPER 环境走通官网、管理员登录、控制台监控、暂停状态巡检和组合同类压力测试。Android 运行 `:app:compileDebugKotlin`，交付源码。
- 宿主机 PostgreSQL 备份恢复通过成功和失败演练。截断归档保留旧库，完整归档恢复到 `d318f9b53c21` 共 58 张表，原库默认留存。可设置 `AION_RESTORE_EXPECTED_REVISION` 约束恢复版本。切库前要停止占用目标数据库的服务连接。

### 发布前仍待完成

1. 用真实 Binance Testnet 验证保护单下单、撤销、触发、断线恢复和对账阻断。测试应使用独立测试账户及现有授权。
2. 做 7×24 运行验证，覆盖研究、数据采集和多实例任务恢复，并核验监控报警投递和灰度回滚。
3. 策略预算的占用、释放与重启恢复已在 PostgreSQL、PAPER 和模拟交易所回执中验证。部署后需在真实 Testnet 核对交易所最终数量和部分成交。未配置计划的模式沿用独立风控。已有无模式计划按 PAPER 解读；TESTNET 和 MAINNET 使用各自计划。同账户同品种的真实净持仓只允许一个预算策略占用，现货适配和虚拟策略分账仍待验证。
4. 继续验证因子特征由档案到回测、PAPER 和决策的时点一致性，以及市场研究到策略执行和归因的端到端证据。
5. 完成 Android 真机和移动端 Web 流程验证，并根据验收记录更新版本。日常开发继续使用 `v2.16.1-dev`，正式发布从 `main` 进行。

### Prometheus 投递与验证

生产观测 API 和指标端点对订阅品种逐个核验快照。缺少任一订阅品种的快照会触发关键告警。15 分钟 K 线断档率使用最近 96 个应当收盘的时段，预留两分钟入库时间，只计入对齐时段的最终 K 线。任一品种缺失率达到 5% 产生警告。Web 风控页和 Android 系统页显示各品种的比例。指标采集失败时，进程仍可响应，`aion_business_metrics_up` 降为零。

- 在 AION 后端设置 `AION_METRICS_TOKEN`，把相同值以只读文件挂载到 Prometheus 的 `/run/secrets/aion_metrics_token`。将内部抓取主机名加入后端 `AION_TRUSTED_HOSTS`，同时保留已有域名。
- 将 `deploy/monitoring/prometheus.yml` 和 `alerts.yml` 放在同一目录。示例服务名为 `backend:8000` 和 `alertmanager:9093`。Alertmanager 使用 `alertmanager.example.yml`，从 `/run/secrets/aion_alert_webhook_url` 读取值班接收器地址。
- 在 `deploy/monitoring` 执行 `promtool test rules alerts.test.yml`。完整投递演练使用项目 Python 环境，从仓库根目录执行 `python scripts/drill_monitoring.py`。PATH 需包含 PostgreSQL 客户端、Prometheus、promtool、Alertmanager 和 amtool。用 PGHOST、PGUSER 选择可创建临时数据库的本地 PostgreSQL。脚本在空库上触发业务采集告警，应用实际迁移，等待本机 webhook 收到恢复事件并清理临时库。已核验版本为 PostgreSQL 16.2、Prometheus 3.5.0 和 Alertmanager 0.28.1。
- 在监控目标运行七天后执行 `python scripts/check_monitoring_window.py --instance backend:8000`。结果包含两个原始指标的样本数、最长间隔、失败计数和 UTC Unix 时间。抓取间隔可通过 `--scrape-seconds` 指定。两个指标贯穿七天且都成功才会返回零。正式稳定性验收还需提供同一时段的研究任务、行情、恢复与订单对账记录。


### PAPER 成交与归因核对

止损跳价时，PAPER 使用本次观测到的价格，并按买卖方向计入既有滑点。两个事务同时处理同一仓位时，行锁保证只产生一笔退出和一条归因。交易净收益及 R 倍数包含开平两侧实际手续费，当日已实现盈亏按手续费发生日记账。数据库迁移 `e319c6f2987a` 按既有 PAPER 成交账本重算可唯一关联的历史归因。历史跳价缺少当时的可成交报价，保留当时记录的成交价。回归验证涵盖多空双向跳价、并发平仓、账本和归因收益一致性，以及旧口径迁移后重复执行的结果。

决策输入按已选策略 ID 读取所属账户或公共策略的当前版本，独立于提示词中的最近 20 项摘要。输入包括实际版本号和版本 ID。PAPER 撮合重新核对持久化意图与风控决策的账户、模式、交易对和有效期，并用意图行锁串行化重复提交。回归测试验证了较旧的自有策略、公共策略和同一意图的并发请求。


### 按执行模式归因

旧模型缺少交易结果的执行模式，归因时会默认归入 PAPER。当前 PAPER 和交易所平仓路径在生成结果时保存实际模式。迁移 `f320e4890b32` 使用所属账户、交易对、方向和原始意图或已平仓位核对旧记录，缺证据或证据冲突的标记为 UNKNOWN。此类样本可查看，自动衰退立项只使用来源已知的样本。此前基于旧归因生成的研究任务与谱系保留历史含义。

`POST /api/v1/learning/attribution` 可用 `mode` 限定取样模式，按模式过滤后再选最近 200 笔。Web 和 Android 显示本次实际评估笔数及各执行模式所占笔数。隔离测试覆盖 TESTNET、MAINNET 的本地平仓记账、超过 200 条其他模式记录时的取样，以及历史来源回填。测试用交易所持仓由测试夹具创建。

### 策略版本与衰退巡检

迁移 `a321b7840df1` 在交易意图与交易结果中保存决策输入携带的策略版本。旧数据无法从当前激活版本推定历史版本，保留空值。衰退巡检读取当前版本和所选执行模式最近 200 笔已结算账本，按成交先后计算连续亏损。默认读取 PAPER，可显式选 TESTNET 或 MAINNET。缺少对应账本的请求返回 `PENDING_EVIDENCE`。历史接口仍支持显式选择 `use_ledger_metrics=false` 提交人工指标，此时审计记录标为 request。版本创建、状态切换与回滚使用同一策略的行锁。 提交新的自动开仓和增加挂单敞口时，执行器在写入订单或改价请求的事务内对策略加共享锁。决策后若切换版本或停用策略，会记录拒绝原因。交易所模式还会核对版本审批记录。

### 新版本独立审批

创建版本的 `POST /api/v1/strategies/{id}/versions` 接受 `research_candidate_id`。系统从同一账户的候选读取已回测的参数，并核对交易对和周期。在创建草案与提请审批之间，版本需要关联通过反过拟合裁判的研究、已完成的样本外回测及自动 PAPER 观察记录。审批会重新计算实际观察跨度、平仓数量与净收益，并读取该次模拟的最大回撤。原有 14 天、30 笔和独立管理员要求继续适用。用户提交的样本数和收益不能替代账本。审批记录保存研究任务、候选、回测、观察会话与正式版本的 ID。

自动观察会话专用于市场驱动的观察器。历史上通过手工接口增改过成交的自动会话不能作为新审批凭据。此前已经人工批准的版本保留原审批记录；复核老版本时需核对当时留下的材料。开发测试使用隔离数据库中的带日期夹具验证审批逻辑，真实观察周期按前向账本计算。

### 自动 PAPER 观察的资金费

观察器用交易方向、持仓数量、所在 K 线的收盘价和市场已发布的结算费率计算资金费。每笔记录的 `funding_paid` 为净支出，负值表示收入。Web 和 Android 的研究账本可以查看已停止会话。观察器会补记迟到的结算，以成交 ID 和结算时间去重。已停止的自动会话每隔至少八小时复查一次。审批要求结算历史覆盖观察成交首尾，相邻结算间隔最多八小时两分钟，并且持仓期间每个已公布的结算都有入账记录。

资金费采用回测的 K 线收盘估价。旧会话缺失 K 线时无法补记对应费用。补记会修正当前权益和成交净收益，既有历史峰值与最大回撤保留当时观测轨迹。隔离 PostgreSQL 上已验证多空双向收付、平仓边界、迟到结算、重复扫描、缺少入账凭证时拒绝审批，以及带资金费账本的降级和再升级。
