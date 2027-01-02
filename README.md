# Alpha — A-Share Quantitative Screening & Limit-Board Terminal

<p align="center">
  <strong>A-share quant screening &amp; limit-board research terminal · PostgreSQL 16 · React 19 + TradingView · Hermes Agent (MCP)</strong><br>
  <em>A 股自进化量化选股与打板复盘金融终端 · PostgreSQL 16 百倍提速 · React 19 + TradingView 暗色终端 · Hermes Agent (MCP)</em>
</p>

<p align="center">
  <a href="https://github.com/Shadowell/Alpha/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/Shadowell/Alpha?style=social"></a>
  <a href="https://github.com/Shadowell/Alpha/network/members"><img alt="GitHub Forks" src="https://img.shields.io/github/forks/Shadowell/Alpha?style=social"></a>
  <a href="https://github.com/Shadowell/Alpha/releases/latest"><img alt="GitHub Release" src="https://img.shields.io/github/v/release/Shadowell/Alpha"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow.svg"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-blue">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-111_Routes-009688?logo=fastapi&logoColor=white">
  <img alt="React" src="https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black">
  <img alt="TradingView" src="https://img.shields.io/badge/TradingView-Lightweight_Charts-131722">
</p>

<p align="center">
  <a href="#english-overview">English</a> ·
  <a href="#中文简介">中文</a> ·
  <a href="#性能基准performance-benchmarks">Benchmarks</a> ·
  <a href="#快速开始">Quick Start</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="https://github.com/Shadowell/Alpha/issues/new/choose">Report Issue</a>
</p>

<p align="center">
  <img src="docs/screenshots/01-market.png" alt="Alpha 暗色金融终端 — 市场总览与情绪雷达" width="100%">
</p>

## English Overview

**Alpha** is an open-source, self-evolving quantitative stock screening and limit-board research terminal for the Chinese A-share market. Built on **PostgreSQL 16** (4 schemas, 34 tables, 5.2M+ local daily bars), **FastAPI**, **React 19 + TradingView Lightweight Charts**, and **Hermes Agent (MCP)**, it closes the loop from market ingestion and intraday screening to sentiment timing, hot-money tracking, and paper validation.

| Pillar | What you get |
|---|---|
| **PostgreSQL 16 & 100× Speed** | 4 schemas / 34 tables, `kline_stats_cache` (`<1 ms` cold / `0.0016 ms` hot), vectorized 5,045-stock scan (~225 ms cold / ~20 ms hot), and `GZip` single-request BFF overview |
| **10× Data Richness** | 180-day limit board & ladder history, 6-stage sentiment cycle, hot-money seat tiers (institution / northbound / famous hot money / broker), PIT factor matrix, and 360° stock profile drawer |
| **Three-Pool Funnel & Strategies** | 12 composable atomic rules, 3 built-in strategies, intraday scoring with promotion/demotion rules, Hot Stock AI + TradingAgents multi-agent debate, announcement screening, and daily history archive |
| **10× Operational Resilience** | `LoopSupervisor` exponential-backoff self-healing for 6 background loops, PG `check_connection` + `statement_timeout` + slow-tx observability, external I/O circuit breakers, and `NO_PROXY` domestic direct routing |
| **Hermes Agent + MCP** | Scheduled post-market review, announcement review, intraday theme radar, and **20 MCP tools** grounded strictly in real database queries |
| **Paper Trading & Dark Terminal** | A-share rules (100-share lot, advisory-locked cash check, `FOR UPDATE` sell lock, T+1 enforcement) inside a 6-workspace React 19 + TradingView Lightweight Charts + ECharts 5 terminal with `Cmd+K` search |

**Why it matters for the OSS ecosystem:** most open quant stacks are US/crypto-centric. Alpha fills a practical gap for A-share research—reproducible local PostgreSQL pipelines, limit-board & sentiment analytics, LLM-agent workflows, and a fast institutional-style web terminal under MIT.

```bash
# Quick start (Docker Compose, recommended — includes internal postgres:16-alpine)
cp .env.example .env   # optional: add Tushare / LLM keys (all can stay empty)
docker compose up -d   # http://127.0.0.1:18888

# Or run from source (requires Python 3.11+ and a reachable PostgreSQL via DATABASE_URL in .env)
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-base.txt
cp .env.example .env   # configure DATABASE_URL (+ optional Tushare / LLM keys)
./start.sh             # http://127.0.0.1:18890
```

Full install options, API map, and architecture details are below. Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

## 中文简介

Alpha 是一个面向 A 股市场的**自进化量化选股与打板复盘金融终端**。它基于 **PostgreSQL 16 全市场数据底座**（4 个 Schema / 34 张表 / 520 万+ 日 K 线，毫秒级统计缓存与全市场扫描）、**打板与六阶段情绪周期/游资复盘体系**、**三池漏斗自适应策略中心 + TradingAgents 多代理热门股分析** 以及 **Hermes Agent (MCP) 自进化智能体**，并配套全新重构的 **React 19 + TradingView Lightweight Charts 暗色专业终端**，形成 **观察 → 思考 → 校验 → 进化** 的完整量化研究闭环。

欢迎通过 [Issue](https://github.com/Shadowell/Alpha/issues/new/choose) / [PR](https://github.com/Shadowell/Alpha/pulls) 参与贡献，详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 系统架构

```
┌──────────────────────────────────────────────────────────────────────┐
│                         Alpha 系统架构                               │
│                                                                      │
│  ┌─────────────┐    ┌─────────────────────────────────────────────┐  │
│  │  数据层      │    │                 服务层                       │  │
│  │             │    │                                             │  │
│  │  Tushare Pro│───▶│  KlineCacheService    K线并发同步            │  │
│  │  东财/新浪  │───▶│  MarketDataClient     主源降级/实时行情      │  │
│  │  同花顺     │───▶│  ConceptEngine        概念热度评分           │  │
│  │  AkShare    │───▶│  StrategyEngine       盘中实时评分           │  │
│  │             │    │  NoticeService        公告抓取+双引擎打分     │  │
│  └─────────────┘    │  FunnelService        三池漏斗状态管理       │  │
│                     │  PaperTradingService   模拟交易引擎           │  │
│  ┌─────────────┐    │  HotStockAIService     热门股智能分析        │  │
│  │  存储层      │    │  HermesRuntime         Agent调度+LLM推理     │  │
│  │             │    │  HermesMemory          任务/监控记忆持久化  │  │
│  │  PostgreSQL │◀──▶│  JobStore/Manager      长任务队列与进度       │  │
│  │  16 (4Schema│    │  MarketEnrichment      指数/宽度/360°/游资   │  │
│  │  34 表：    │    │  PerfCache/Supervisor  TTL单飞缓存+循环自愈  │  │
│  │  market /   │    │  LimitBoard/AltSent    打板数据与另类情绪     │  │
│  │  funnel /   │    │                                             │  │
│  │  jobs / alt)│    │                                             │  │
│  └─────────────┘    └───────────────┬─────────────────────────────┘  │
│                                     │                                │
│  ┌─────────────┐    ┌───────────────▼─────────────────────────────┐  │
│  │  Hermes     │    │               接口层                         │  │
│  │  Agent      │◀──▶│  FastAPI REST API（111 条路由，15 领域 Router）│  │
│  │  (LLM / MCP)│    │  GZip + /api/health + /api/metrics + 请求 ID │  │
│  └─────────────┘    │  WS /ws/realtime · MCP Server (20 tools)     │  │
│                     └───────────────┬─────────────────────────────┘  │
│                                     │                                │
│                     ┌───────────────▼─────────────────────────────┐  │
│                     │               前端层                         │  │
│  ┌─────────────┐    │                                             │  │
│  │  飞书通知    │◀───│  React 19 + TS + Vite + Tailwind CSS v4     │  │
│  │  Webhook    │    │  Lightweight Charts v5 + ECharts 5 + Query  │  │
│  └─────────────┘    │  6 大金融终端工作区 + 360°抽屉 + Cmd+K 快搜  │  │
│                     │  / 托管 dist 产物 · /legacy 保留旧版兜底     │  │
│                     └─────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────┘
```

### 后台调度引擎

系统启动后由服务容器与 **`LoopSupervisor`** 统一托管 6 个后台循环和 1 个启动回填任务：单个循环发生未捕获异常时自动按指数退避重启并记录心跳/重启计数，`/api/health`（`supervisor` 字段）与 `/api/metrics`（`loops`、`pg_pools`）实时暴露运行状态：

| 循环 | 频率 | 职责 |
|------|------|------|
| **启动回填** | 一次性 | 补齐缺失的股票名称并刷新本地 symbol name cache |
| **Ticker Loop** | 60s | 调用 `FunnelService.tick()` 无锁刷新热门股/概念与漏斗评分，变更时 WebSocket 广播快照 |
| **K线同步 Loop** | 每日 15:20 / 20:00 | 自动检测是否需要同步，仅补最新交易日缺口，盘后封账后自动串联涨停板/情绪周期回算；每日 20 点后执行 `pg_dump -Fc` 热备（保留最近 7 份） |
| **分钟线 Loop** | 60s | 基于交易日历（识别法定节假日）仅在开盘时段为买入池标的同步 1 分钟 K 线，非交易时段空转 |
| **Hermes 调度 Loop** | 300s | 仅交易日执行：15:30 盘后复盘 · 21:00 公告复盘 |
| **智能监控 Loop** | 30s | 仅交易日盘中按配置间隔（5~30min）执行 LLM 监控 tick，结果 WebSocket 推送 |
| **热门智能 Loop** | 60s 检查 / 5min 执行 | 检查热门股票智能分析是否过期，按配置自动刷新 Top20 个股，并对前排标的触发 TradingAgents 多代理讨论 |

---

## 性能基准（Performance Benchmarks）

基于本地 PostgreSQL 16 真实全市场库（**5,045 只 A 股 / 5,208,871 行日 K**），通过 `python3 scripts/benchmark_perf.py` 与冷/热压测实测优化前后对比：

| 指标 / 路径 | 优化前（Before） | 优化后（冷查 / 缓存未命中） | 优化后（热查 / TTL 命中） | 加速倍数 |
|---|---|---|---|---|
| `market.kline_daily` 存储与索引 | `1,318.30 MB` | `1,116.72 MB` | — | 回收 `201.58 MB` 冗余索引 |
| `kline_store.get_stats()` | `1,180.0 ms` | `0.42 ms`（PG 统计表） | `0.0016 ms` | **2,823x**（冷）/ **737,500x**（热） |
| `get_all_symbols()`（5,045 股） | `250.0 ms` | `25.75 ms`（松散索引扫描） | `0.0051 ms` | **9.7x**（冷）/ **49,019x**（热） |
| `get_kline_batch(35)`（5,033 股 / 17.5 万行） | `1,300.0 ms` | `178.20 ms`（单次批量 SQL） | `0.0164 ms` | **7.3x**（冷）/ **79,268x**（热） |
| `CustomStrategyScanner`（5,045 全市场） | `3,647.0 ms`（冷名称 `14,600 ms`） | `224.92 ms`（向量化扫描） | `19.71 ms` | **16.2x**（冷）/ **185x–741x**（热） |
| `QuietBreakoutScanner`（5,045 全市场） | `1,500.0 ms` | — | `6.19 ms` | **242.2x** |
| `GET /api/daban/overview` | `4,052.0 ms` | `155.0 ms`（按上榜标的裁剪） | `3.3 ms` | **26.1x**（冷）/ **1,228x**（热） |

核心优化手段：PostgreSQL `market v5` 移除与主键重复的 `idx_kline_symbol_date`、新增 `kline_stats_cache` 统计缓存表与覆盖索引、递归 CTE 松散索引扫描、全市场批量 K 线查询 + 向量化策略扫描、`TTLCache` 分层单飞缓存、全局 `GZipMiddleware` 与首屏聚合 BFF `/api/dashboard/overview`。

---

## 金融终端工作区（界面概览）

Alpha 前端已全面重构为 **React 19 + TypeScript + Vite 6 + Tailwind CSS v4 + TradingView Lightweight Charts v5 + ECharts 5 + TanStack Query/Table** 专业暗色金融终端（编译产物输出至 `app/static/dist/` 由 FastAPI 单进程直接托管在 `/`，旧版无构建静态页保留在 `/legacy` 兜底）。

- **全局终端外壳**：44px 实时行情顶栏（大盘指数、交易时段、WS 连通状态、写口令解锁按钮）+ 左侧 6 大工作区导航 + **`Cmd+K` 全局搜股/概念** + **780px 个股 360° 抽屉**（TradingView Lightweight Charts 专业日 K + MA5/10/20/60 + 成交量 + MACD/RSI/BOLL + 估值市值 + 主力资金流 + 所属概念 + 龙虎榜 + 公告）。

<p align="center">
  <img src="docs/screenshots/03-stock-drawer.png" alt="个股 360° 全景抽屉 — TradingView 日 K 与 MACD/估值盘口" width="49%">
  <img src="docs/screenshots/09-cmdk-search.png" alt="全局 Cmd+K 极速搜股弹窗" width="49%">
</p>

### 1. 市场总览与情绪雷达

> 单请求 BFF `/api/dashboard/overview` 驱动（预览图见顶部 Hero），一眼掌握指数走势、市场宽度、情绪周期与热点方向。

- **4 大指数走势与市场宽度**：上证/深证/创业板/沪深 300 迷你走势、全市场涨跌家数与涨跌幅分布直方图、北向资金流向
- **六阶段情绪周期雷达**：冰点/修复/发酵/高潮/分歧/退潮状态与近 180 日情绪周期曲线、最高连板高度与晋级率
- **热门概念 Top10 & 热门个股 Top30**：实时热度排序，展示当日真实单日涨幅（断档防护）与 10 日累计涨幅，点击任意标的直接滑出 **780px 个股 360° 抽屉**；外部实时源不可用时自动降级本地 PostgreSQL 最新交易日快照
- **实时双通道**：TanStack Query 智能轮询 + WebSocket `/ws/realtime` 服务端主动推送

### 2. 打板与游资复盘台

> 激活本地 520 万行 PG 日线与打板研究资产，一站式完成连板梯队、游资席位与情绪择时复盘。

![打板与游资复盘台](docs/screenshots/02-daban.png)

- **涨停 / 跌停 / 炸板与连板天梯**：展示封板质量、首末封板时间、连板晋级阶梯，支持通过 `scripts/backfill_local_enrichment.py --days 180` 或 `POST /api/jobs/daban-backfill` 基于本地 PG 日线回填近 180 个交易日历史（约 12.7s 生成近 2 万条打板记录、720 条连板梯队与 180 日情绪序列，且自动保留既有 Tushare 精细字段）
- **情绪择时仓位风控计划**：`/api/daban/timing/plan` 输出当前情绪阶段的建议仓位上限、主线进攻/防守方向与去重后的风控红线
- **龙虎榜与游资席位画像**：`/api/daban/hotmoney/summary` 区分「知名游资 / 机构席位 / 沪深股通 / 普通营业部」分层角色与净买入排行
- **PIT 因子能力矩阵**：实时呈现资金流、题材生命周期、竞价分时与筹码事件四套因子覆盖状态

### 3. 数据与系统运维中心

> K 线健康度、增强数据覆盖、后台循环自愈与 PG 连接池可观测中枢。

![数据与系统运维中心](docs/screenshots/08-data.png)

- **健康仪表盘与 KPI 指标卡**：覆盖率环形图、股票数、K 线总条数、最早/最新日期、数据库大小（毫秒级读取 `kline_stats_cache`）
- **同步与回填操作**：全量补缺 · 增量同步 · 完整性检查 · 180 日打板与情绪历史回填（`POST /api/jobs/daban-backfill`）
- **系统可观测面板**：实时展示 `LoopSupervisor` 6 个后台循环心跳与自动重启计数、PG 连接池利用率与慢事务统计、外部 I/O 熔断器状态与任务队列日志
- **自动同步与盘后串联**：每日 15:20 自动补最新交易日缺口，封账后自动串联涨停板/连板天梯/市场情绪回算；配置 Token 时以 Tushare 为主源，未配置或失败时显式降级东财 / 新浪；历史全量补缺仅由手动按钮触发
- **数据增强与来源可追溯**：日线封账后按交易日增量同步估值/换手/量比/市值、涨跌停价、复权因子、个股资金流、北向资金和 4 个基准指数；盘中每分钟同步买入池分钟线；持久化 `source` / `fallback_reason` 便于追溯

### 数据源与格式

| 场景 | 主源 | 降级源 | Alpha 内部格式 |
|------|------|--------|----------------|
| 股票主数据 | Tushare `stock_basic` | 东方财富全市场 spot | `symbol -> name`，股票代码统一为 6 位字符串 |
| 交易日历 | Tushare `trade_cal` | Sina，最后使用 PostgreSQL 本地新鲜日期 | `YYYY-MM-DD` |
| 历史/日线 | Tushare `daily` / `pro_bar` | 东方财富 K 线 | PostgreSQL `market.kline_daily`：`symbol, trade_date, open, high, low, close, volume, amount, source, fallback_reason` |
| 日频增强 | Tushare `daily_basic` / `stk_limit` / `adj_factor` | — | PostgreSQL `market.kline_daily_extras`：估值、换手、量比、市值、涨跌停价、复权因子 |
| 个股资金流 | Tushare `moneyflow` | — | PostgreSQL `market.moneyflow_daily`：小/中/大/超大单买卖额与净流入 |
| 北向资金 | Tushare `moneyflow_hsgt` | — | PostgreSQL `market.market_capital_flow`：沪股通、深股通、北向/南向合计 |
| 基准指数 | Tushare `index_daily` | — | PostgreSQL `market.index_daily`：上证/深证/创业板/沪深300 |
| 分钟线 | Tushare `rt_min` | Tushare `realtime_quote` 单点兜底 | PostgreSQL `market.kline_minute`：仅买入池，1 分钟 bar |
| 实时行情 | 东方财富 spot | 业务层既有降级路径 | Pandas DataFrame 中文列名；FastAPI 对外返回 JSON |

Tushare `daily.vol` 以“手”为单位，直接映射为 `volume`；`daily.amount` 以“千元”为单位，写入 Alpha 前乘以 1000，统一为人民币“元”。`daily_basic.total_mv/circ_mv` 与资金流字段以“万元”为单位，写入前乘以 10000。`rt_min` 直接返回股数与人民币。策略产物仍按各模块使用 CSV / JSON。

> **国内行情直连（NO_PROXY）**：`start.sh` 与 `AkshareDataProvider` 默认启用 `ALPHA_MARKET_NO_PROXY=1`，自动将东财/新浪/同花顺/Tushare/腾讯国内行情域名合并到进程 `NO_PROXY`/`no_proxy` 直连，同时完整保留 `HTTP_PROXY`/`HTTPS_PROXY` 供外网 LLM API 使用；当连接/代理故障连续触发阈值时自动熔断并快速降级本地 PostgreSQL 快照。

### 4. 选股工作台（策略 / 热门智能 / 公告三通道）

> 将「自适应策略三池漏斗」「热门股票智能分析」「公告事件选股」统一整合至单一选股工作区，自由切换通道并共享个股 360° 抽屉与三池历史归档。

![自适应策略中心与三池协同](docs/screenshots/04-screening-strategy.png)

- **复合候选池** → **重点关注池** → **买入池**（上限 5 只），支持跨日自动归档历史快照并通过 `GET /api/funnel/history/dates` 与 `GET /api/funnel?trade_date=...` 回溯历史三池
- **盘中评分**：突破强度（35%）+ 量能（25%）+ VWAP/开盘/回撤结构分 — 减分项（高开/冲高回落/近涨停）
- **自动迁池**：评分 ≥ 60 连续 3 分钟或 ≥ 70 立即候选→重点；重点池评分 ≥ 78 且量比 ≥ 1.3、突破确认连续 2 分钟才自动升买入；买入池评分连续 5 分钟 < 65 自动降回重点。手动迁池仍可即时覆盖，自动升买入受 `buy_pool_max_size` 限制并写 trigger log
- **自适应策略中心**：将选股逻辑抽象为"规则组合"，用户可自由启用 / 关闭单条规则并调参
  - **12 条原子规则**（`app/services/strategy_rules.py`）：价格区间、排除板块、当日涨跌幅、当日涨停、箱体横盘（振幅+量能 CV）、缩量倍数、放量倍数、突破 N 日高、低于 N 日高、站上均线、均线多头排列、距高点回撤
  - **3 条内置策略**（启动时自动写入，不可删除）：
    - `builtin_quiet_breakout` 缩量启动（默认）：价格区间 + 主板 + 箱体 + 放量涨停
    - `builtin_adjustment_box` 调整期横盘：价格区间 + 主板 + 箱体（更宽松）+ 回撤 ≥ 15% + MA60 上方
    - `builtin_breakout_volume` 放量突破新高：价格区间 + 主板 + 均线多头 + 放量 + 突破 60 日新高
  - **规则采用 AND 组合**：所有启用规则全部命中才入选；合成分数 = 匹配率 + 量能/振幅等连续指标加权
  - **毫秒/亚秒级扫描全 A 股**：基于批量 K 线查询 + 向量化引擎，5,045 只全 A 股冷查约 **0.22 秒**、热查约 **20 毫秒**，结果快照按策略持久化到 PostgreSQL `funnel.kv_store`；重启后仍可读取，并返回 `stale` / `latest_data_date` 以标识数据已落后最新 K 线日期
  - **一键 180 天回测**：复用 `BacktestLab.run_custom_strategy`，返回信号数 / 胜率 / 累计收益 / 最大回撤
  - **点击命中卡片**：直接滑出个股 360° 抽屉（无跳转 / 无刷新 / 无 `window.open`）
  - 旧 `/api/strategy/quiet-breakout` 端点保留兼容，供 Hermes Agent 工具链和回归用例复用
- **概念筛选**：按板块过滤候选池，聚焦特定赛道

#### 通道二：公告选股

> 利好公告驱动的事件型选股，规则 + AI 双引擎打分（位于选股工作台第三个通道 Tab，支持关键词过滤与一键运行筛选）。

- **公告抓取**：自动拉取当日 A 股主板公告（排除 ST / 创业板 / 科创板）
- **规则打分**：7 类利好关键词加权匹配 + 利空关键词压分
- **LLM 打分**（可选）：大模型深度理解公告内容，覆盖规则分数
- **关键词标签**：业绩预增 · 高额分红 · 股份回购 · 重大合同 · 资产重组 · 融资获批 · 产品突破
- **三池管理**：≥ 80 入买入池，≥ 65 入重点池，其余候选

#### 通道三：热门股票智能分析

> 以实时热门股 Top20 为输入，逐股打分并拆成三池，专门服务情绪龙头和高热度主线。

![热门股票智能分析与三池](docs/screenshots/05-screening-hotai.png)

- **实时输入**：直接复用 `/api/market/hot-stocks` 的实时热门股接口，默认取前 20
- **逐股分析**：结合热度排名、当日涨幅、趋势位置与 20 日量额比进行四维基础打分
- **深度讨论**：对命中的热门股调用 [TradingAgents](https://github.com/Shadowell/TradingAgents) 项目，通过 `DeepSeek API` 产出多代理讨论结论，再映射为加减分
- **命令行调用方式**：Alpha 通过 `uv run python -m cli.main analyze --ticker ... --date ... --provider deepseek --quick-model deepseek-chat --deep-model deepseek-reasoner` 调用 `TradingAgents`，不再直接 import 图对象
- **解释性评分**：每只股票都输出分数组成、风险扣分、标签和一段摘要分析
- **数据新鲜度防线**：评分禁止实时价与陈旧 K 线混算——K 线恰好缺决策当日且实时价昨收口径可对账（偏差 ≤2%）时追加当日实时 bar 统一计算均线/振幅；落后超过容忍交易日窗口或对账失败的标的整只跳过并计入 `meta.skipped_stale`；快照暴露 `meta.realtime_trade_date` / `meta.kline_max_date` / `meta.stale_kline_count`，逐股暴露 `kline_max_date` / `stale_kline` / `realtime_bar_appended` / `amount_base_date`
- **候选池评价**：`TradingAgents` 返回结果会落到第一池候选池展示，并明确给出 `买入 / 卖出 / 观望` 评价
- **三池拆分**：默认阈值 `6.5 / 9.0 / 11.0` 分，对应候选 / 重点关注 / 买入候选（基于四维基础分分布校准）
- **手动迁池与同日保留**：候选池卡片复用普通候选池样式，迁池与策略池/公告池共用逐级晋升与买入池容量限制（`max_buy_pool_size`）；同日 5 分钟自动刷新会保留用户当日手动迁池结果（超买入池上限时自动降回重点池），讨论缓存自动按 7 天窗口与 200 条上限裁剪
- **自动刷新**：默认每 5 分钟自动扫描一次；为保证站点响应，后台自动任务走轻量模式（缩小样本并跳过 `TradingAgents`），页面手动触发仍执行完整分析

### 5. Hermes AI 监控与进化

> Hermes Agent 驱动的自进化智能体，系统的"大脑"。

![Hermes AI 监控](docs/screenshots/07-agent.png)

- **智能监控工作区**：
  - 可配置间隔（5/10/15/30 分钟），盘中定时 LLM 分析市场主线
  - 消息按主线分框展示（如"医药链共振"、"电力设备链"），含确信度等级
  - 每条主线下列出关注个股及操作建议，点击标的标签即可滑出 360° 专业 K 线抽屉
  - 支持手动触发和编辑系统提示词
- **运行记录**：
  - 监控页直接展示最近任务执行结果和状态
  - 支持手动触发 `full_diagnosis`，输出诊断结论但不再触发任何自动变更链路

### 6. 模拟交易终端

> 遵循 A 股真实规则，零风险验证选股策略效果。

![模拟交易终端](docs/screenshots/06-paper.png)

- **账户总览与资金利用率**：总资产（初始 100 万）、`available_cash` 可用现金、`cash_utilization_pct` 仓位利用率、持仓市值、浮动盈亏、已实现盈亏、总费用、最大回撤
- **A 股风控约束**：强制 100 股整数倍买入、PostgreSQL Advisory Lock 原子可用现金校验（防止并发超买）、`FOR UPDATE` 行锁保护并发平仓、默认启用 T+1 卖出校验（可通过 `ALPHA_PAPER_ENFORCE_T1=0` 关闭）
- **统计指标与持仓卡片**：持仓数、交易数、胜率、胜/负比；成本/现价/数量/市值/盈亏，一键模拟卖出与快速加仓
- **费用模型**：佣金（默认万 2.5，最低 5 元）+ 印花税 + 滑点，均可自定义并持久化到 PostgreSQL `funnel.kv_store`（重启不丢失）
- **交易时段校验与读取降级**：下单与盘中刷新联动交易日历（`resolve_market_session`），准确识别周末与法定节假日；下单 / 持仓刷新走东财 spot（失败降级新浪 spot），响应附带 `price_source`（`em_live` / `db_fallback` / `stale_cache`），行情超时不阻塞历史持仓与成交记录展示

---

## Hermes Agent — 自进化智能体

### 运行模式

Hermes Agent 支持两种运行模式，自动探测并切换：

| 模式 | 条件 | 工作方式 |
|------|------|---------|
| **Agent 模式** | `HERMES_AGENT_URL` 可达 | 发送任务描述 → Agent 自主通过 MCP 工具调用 Alpha API → 返回 JSON 结论 |
| **降级模式** | Agent 不可用 | 内部并行采集数据 → 单次 LLM 调用（OpenAI API）→ 解析 JSON 产出诊断与建议 |

无论哪种模式，都有**并发限制（2）**、**熔断保护（连续 3 次失败冷却 1 小时）**和**超时控制（180s）**。

### 定时任务

| 时间 | 任务 | 说明 |
|------|------|------|
| **15:30** | `daily_review` | 盘后复盘：分析漏斗三池变化、评分表现，输出诊断与后续建议 |
| **21:00** | `notice_review` | 公告复盘：审视当日公告筛选效果，输出规则观察与优化建议 |
| **盘中** | 智能监控 | 按间隔执行 LLM 市场分析，推送主线动态到前端 |

### 智能监控数据采集

每次监控 tick 通过以下方式采集市场快照：

1. 热门概念 Top10 + 热门个股 → 板块动向
2. 漏斗池所有个股的评分和实时行情 → 持仓视角
3. 公告漏斗关键词和入池个股 → 事件驱动信号
4. K 线缓存健康状态 → 数据完备性确认

采集数据 + 系统提示词 → LLM → 结构化市场主线分析 → WebSocket 推送前端。

### MCP 工具集

Alpha MCP Server（`app/mcp_server.py`）通过 stdio 协议暴露 **20 个工具**，确保 Agent **只能基于真实数据分析，禁止编造**：

| 类别 | 工具 | 说明 |
|------|------|------|
| **漏斗** | `get_funnel_snapshot` · `get_strategy_profile` | 三池状态 + 策略参数快照 |
| **行情** | `get_hot_concepts` · `get_hot_stocks` · `get_stock_detail` · `get_stock_realtime` | 概念/个股/详情/实时 |
| **情绪与全景** | `get_market_sentiment` · `get_market_breadth` · `get_daban_overview` · `get_stock_profile_360` · `get_paper_summary` | 六阶段情绪周期、全市场宽度、打板/游资全景、个股 360° 档案与模拟盘汇总 |
| **K 线** | `get_kline` · `get_kline_sync_status` · `get_kline_cache_stats` | 历史 K 线 + 数据健康 |
| **公告** | `get_notice_funnel` · `get_notice_keywords` · `get_notice_detail` | 公告筛选数据 |
| **执行** | `get_agent_status` · `list_agent_tasks` · `trigger_notice_screen` | 查询 Agent 状态 / 最近任务 / 主动触发公告筛选 |

### 记忆系统

| 层级 | 存储 | 内容 |
|------|------|------|
| **任务记忆** | PostgreSQL `funnel.agent_tasks` | 任务生命周期：输入、输出、观测数据、工具调用记录 |
| **监控配置** | PostgreSQL `funnel.agent_monitor_config` | 监控提示词、间隔、启停状态 |
| **监控消息** | PostgreSQL `funnel.agent_monitor_messages` | 盘中主线消息流与推送记录 |

### 自进化闭环

```
   ┌────────────────────────────────────────────┐
   │                                            │
   │   ① 盘中监控 / 盘后复盘                     │
   │   (数据采集 → LLM 分析)                     │
   │          │                                  │
   │          ▼                                  │
   │   ② 发现问题 · 产出洞察                     │
   │   (主线变化/评分异常/策略失效)               │
   │          │                                  │
   │          ▼                                  │
   │   ③ 输出结构化建议                          │
   │   (参数观察 / 风险提示 / 主线复核)          │
   │          │                                  │
   │          ▼                                  │
   │   ④ 人工验证与策略迭代                      │
   │   (结合回测 / 盘中表现自行调整)             │
   │          │                                  │
   │          └──────────▶ 反馈到 ① ─────────────┘
   │
   └────────────────────────────────────────────┘
```

---

## 策略引擎详解

策略选股入口由自适应策略中心负责，全 A 股扫描结果进入复合候选池；`StrategyEngine` 仅保留三池盘中评分和迁池逻辑。

### 盘中实时评分（满分 100）

| 维度 | 权重 | 说明 |
|------|------|------|
| 突破强度 | 35% | 价格突破箱体上沿的力度 |
| 量能 | 25% | 成交量相对昨日均额×时间进度 |
| VWAP 之上 | 8% | 高于成交量加权均价 |
| 收 ≥ 开 | 6% | 阳线确认 |
| 回撤可控 | 6% | 未深度回落 |
| 减分：高开 | -8% | 跳空过大，追高风险 |
| 减分：冲高回落 | -6% | 上影线过长 |
| 减分：近涨停 | -6% | 接近涨停板（≥9.2%） |

### 迁池规则

| 方向 | 条件 |
|------|------|
| 候选 → 重点 | 评分 ≥ 60 且连续 3 分钟，或评分 ≥ 70 立即升级 |
| 重点 → 买入 | 评分 ≥ 78 + 量比 ≥ 1.3 + 突破 ×1.003 确认，连续 2 分钟 |
| 买入 → 重点（降级） | 评分连续 5 分钟 < 65 |

---

## FirstLimit Alpha

`FirstLimit Alpha` 是新增的后端策略模块，目标是识别 A 股短线场景下“前期震荡后第一次涨停”的标的，并在首板收盘后给出次日介入评分。

当前版本已在仓库内落地完整研发链路：

- **数据与标签工程**：基于 PostgreSQL `market` Schema（`kline_daily` / 打板表）扫描首板样本，产出 `连板延续`、`3 日强势`、`断板风险` 三类标签
- **特征工程**：生成 70+ 个结构化特征，覆盖价格行为、量能、K 线质量、市场情绪和交互项
- **baseline 训练**：默认优先使用 `LightGBM`，自动回退到 `RandomForest`，输出统一 `first_limit_score`
- **时序模型升级**：提供 `GRU` 序列训练入口，用于验证多日序列是否带来增量
- **回测评估**：按交易日 TopK 选股回测，支持持有天数、止盈止损、手续费和滑点
- **FastAPI 接口**：支持数据集构建、特征生成、baseline 训练、序列训练、推理和回测

模块默认预测时点为：

`首板收盘后决策，次日开盘价作为回测介入价`

这样可以在第一版中严格避免未来函数，并且和现有日线数据能力保持一致。

---

## 打板 / 短线 Alpha 研究层

数据底座（Tushare Pro，权限启动探测 + 无权限自动降级，失败隔离不影响主 K 线同步；支持通过 `scripts/backfill_local_enrichment.py --days 180` 基于本地 PG 日线回填）：

| 数据集 | 表 | 只读 API |
| --- | --- | --- |
| 涨停 / 跌停 / 炸板（封单额、首末封板时间、开板次数、连板数） | `limit_board_daily` | `GET /api/data/limit-board/{trade_date}` |
| 连板天梯与晋级 | `limit_ladder_daily` | `GET /api/data/limit-board/status` |
| 龙虎榜与营业部席位 | `dragon_tiger_daily`、`dragon_tiger_seat_daily` | `GET /api/data/dragon-tiger/{trade_date}` |
| 游资席位名录 | `hot_money_seat` | `GET /api/data/tushare-capabilities`（能力矩阵，含未探测说明） |

计算层（离线研究，全部 Point-in-Time、缺数显式 `None` + `missing_flags`，禁止填 0 当信号）：

- `strategy/first_limit_alpha/label_engine.py`：T 日涨停排队 / T+1 竞价两种入场场景的多 horizon 标签，含晋级、炸板、断板、大面与可成交性。
- `strategy/first_limit_alpha/microstructure_features.py`：封板强度、板型、股性共 46 个因子（108 列），代理口径带 `*_is_proxy`。
- `app/services/sentiment_factors.py` + `app/services/market_regime.py`：市场情绪分与六阶段 regime（冰点/修复/发酵/高潮/分歧/退潮），盘中估算以 `intraday_` 前缀结构性隔离。
- `app/services/limit_up_backtest.py`：可成交性回测（一字买不到、涨停排队、跌停顺延、动态滑点、5% 参与率容量上限），strict / loose 双口径。
- `app/services/alt_sentiment/`：互动易与全市场关注度另类情绪因子，已装配至容器并挂载 `/api/alt-sentiment/{sources,sync,factors/{symbol},coverage,offline-report}`，总开关 `ALPHA_ALT_SENTIMENT_ENABLED` 默认关闭，数据统一存储于 PostgreSQL `alt` Schema。
- `strategy/model_validation/`：基线 vs 候选模型的 walk-forward + embargo 增量验证脚手架，样本外无增量自动判「不保留」。
- `strategy/daban_factors/`：资金流向、题材生命周期、竞价分时、筹码解禁与事件风险四套 PIT 因子族。
- `strategy/first_limit_alpha/tiered_model/`：五档（首板/1进2/2进3/高位/反包）分层晋级概率模型、校准、因子评估与模型卡。
- 打板与情绪研究路由：`POST /api/data/limit-board/sync`、`GET/POST /api/market/sentiment/{latest,history,compute}`（`market_sentiment_daily` 表）、`POST /api/daban/backtest`、`GET /api/daban/microstructure/quality`、`POST /api/daban/labels/build`、`POST /api/daban/validation/run`。

---

## 飞书卡片推送

所有飞书通知统一使用**交互式卡片**（`msg_type=interactive`），通过 `app/services/feishu_notify.py` 的 `CardBuilder` 构建，视觉风格统一简洁：**色带标题 + KV 网格 + 关键正文 + 灰色备注**。

| 场景 | 触发 | 卡片样式 |
|------|------|---------|
| **周报** | 周五 15:30 或手动触发 | 🔵 靛蓝 · 标题 + 市场/系统概述 + 热门概念 + 下周关注清单 + 风险提示 |

K 线同步完成类消息只写入服务日志，`notify_sync_complete()` 在通知函数源头直接跳过，不再推送飞书，避免盘后补缺任务产生过多通知。

`CardBuilder` 支持 `add_markdown` / `add_kv_grid` / `add_kv_inline` / `add_hr` / `add_note` / `add_link_button`，业务代码引入后可快速自定义新卡片。

---

## 技术栈

| 层级 | 技术 |
|------|------|
| **后端** | Python 3.11+ · FastAPI · Uvicorn · asyncio |
| **策略建模** | FirstLimit Alpha · LightGBM · scikit-learn · GRU（可选 PyTorch 序列训练） |
| **智能体** | Hermes Agent（CLI `hermes chat -q` / HTTP API）· MCP 协议 · OpenAI 兼容 LLM |
| **数据源** | Tushare Pro（股票主数据 / 交易日历 / 日线 / 估值 / 涨跌停 / 复权 / 资金流 / 北向 / 指数 / 分钟线）· 东财 async HTTP（实时行情与降级 K 线）· 新浪（交易日历降级）· AkShare / 同花顺（公告、概念等业务路径）；国内行情默认 `NO_PROXY` 直连 |
| **存储** | PostgreSQL 16（`psycopg3` + `psycopg-pool`），4 个业务 Schema 共 **34 张表**：`market`（20 表：K 线、增强数据、`kline_stats_cache` 统计缓存与打板/情绪表，Schema v5）+ `funnel`（11 表：漏斗/`funnel_state_history` 历史归档/公告/持仓/费用配置/Agent 记忆，Schema v4）+ `jobs`（1 表：长任务状态，v1）+ `alt`（2 表：另类情绪因子，v1）；支持连接探活、`statement_timeout`/慢事务监控、版本化迁移与每日 20 点 `pg_dump -Fc` 热备 |
| **前端** | React 19 + TypeScript 5.8 + Vite 6 + Tailwind CSS v4 + TradingView Lightweight Charts v5 + ECharts 5 + TanStack Query/Table（构建产物输出至 `app/static/dist/`，FastAPI 单进程托管 `/` 与 `/assets`，`/legacy` 保留旧版无构建静态页兜底） |
| **通知** | 飞书 Webhook **交互式卡片**（周报） |

## 项目结构

```
Alpha/
├── app/
│   ├── main.py                        # FastAPI 装配、中间件与 lifespan（领域路由已拆分）
│   ├── container.py                   # 服务容器、PostgreSQL 迁移装配、后台循环与连接池回收
│   ├── dependencies.py                # FastAPI 依赖注入入口
│   ├── logging_config.py              # 结构化文本/JSON 日志与 request ID
│   ├── config.py                      # StrategyConfig 盘中评分/迁池参数（19 项）
│   ├── models.py                      # Pydantic 请求/响应与写接口边界
│   ├── mcp_server.py                  # Alpha MCP Server（20 个工具 → Hermes Agent）
│   ├── routers/
│   │   ├── dashboard.py               # ★ 首屏聚合 BFF、4 大指数、市场宽度、个股 360°、快搜、打板/游资/择时全景与回填
│   │   ├── market.py                  # 漏斗（含历史归档日期）、热点概念/个股、个股详情、实时行情、交易时段、入池/移出
│   │   ├── predict.py                 # 热门股票智能分析 API 路由
│   │   ├── strategy.py                # 规则目录、自定义策略、扫描、回测
│   │   ├── notice.py                  # 公告漏斗、关键词、筛选与迁池
│   │   ├── agent.py                   # Hermes Agent、监控配置/消息/触发
│   │   ├── paper.py                   # 模拟盘买卖、持仓、汇总、费用设置（含 100 股/现金/T+1/节假日校验）
│   │   ├── system.py                  # /api/health（含 LoopSupervisor）、/api/metrics（含 external_io/loops/pg_pools）
│   │   ├── jobs.py                    # 通用任务提交/列表/状态查询
│   │   ├── realtime_ws.py             # /ws/realtime WebSocket
│   │   ├── kline.py                   # K 线缓存、增强数据、同步、分钟线循环与每日 pg_dump 热备
│   │   ├── limit_board.py             # 涨跌停/连板天梯/龙虎榜/游资席位与 Tushare 能力探测
│   │   ├── daban.py                   # 市场情绪周期、打板可成交性回测、微观结构质量、标签与模型验证（支持 async_mode）
│   │   ├── alt_sentiment.py           # 互动易/全市场关注度另类情绪因子 API
│   │   └── first_limit_alpha.py       # FirstLimit Alpha API 路由（支持 async_mode 202 异步）
│   └── services/
│       ├── perf_cache.py              # ★ 分层 TTL 内存缓存 + Single-Flight 去重（PERF_CACHE）
│       ├── market_enrichment_service.py # ★ 4 大指数、市场宽度、个股 360° 技术指标、打板/游资/择时汇总与本地 180 日回填
│       ├── first_limit_alpha_service.py # FirstLimit Alpha 服务编排（数据/特征/训练/推理/回测）
│       ├── limit_board_service.py     # 打板与龙虎榜数据同步/查询服务（权限探测与降级）
│       ├── sentiment_factors.py       # 市场情绪周期与连板梯队因子计算
│       ├── market_regime.py           # 六阶段市场情绪 Regime 划分
│       ├── limit_up_backtest.py       # 打板可成交性与容量约束回测引擎
│       ├── alt_sentiment/             # 另类情绪因子采集、归一化、存储（PG alt Schema）与报告
│       ├── market_session.py          # 交易日历与 A 股盘中/休市/节假日会话解析
│       ├── hermes_runtime.py          # Agent 调度（双模式·熔断·定时任务·监控tick）
│       ├── hermes_memory.py           # Agent PostgreSQL 持久化（funnel Schema）
│       ├── funnel_service.py          # 三池漏斗核心（无锁 single-flight 行情刷新·状态管理·tick·迁池）
│       ├── hot_stock_ai_service.py    # 热门股智能分析（Top20·四维基础评分·TradingAgents讨论·三池拆分·K线新鲜度校验）
│       ├── trading_day_utils.py       # ★ 交易日窗口计算（K线新鲜度判定；日历缺失回退工作日近似）
│       ├── pool_transition.py         # ★ 策略池/公告池共享手动迁池层级校验（逐级晋升·统一4xx文案）
│       ├── tradingagents_adapter.py   # TradingAgents 适配层（A股代码映射 / 讨论结果抽取）
│       ├── strategy_engine.py         # 三池盘中实时评分 + 迁池规则
│       ├── strategy_rules.py          # ★ 自定义策略：12 条原子规则（注册表 + 参数 schema + 评估器）
│       ├── custom_strategy.py         # ★ 自定义策略数据模型 + 3 条内置预设 + CustomStrategyScanner
│       ├── backtest_lab.py            # 自定义策略历史回测
│       ├── quiet_breakout_scanner.py  # 缩量启动扫描（兼容保留，供 legacy API / Hermes 工具复用）
│       ├── concept_engine.py          # 概念热度评分 + 个股板块映射
│       ├── notice_service.py          # 公告抓取 + 规则/LLM 双引擎打分
│       ├── paper_trading.py           # 模拟盘（买入/卖出/持仓/费用计算）
│       ├── kline_cache_service.py     # K 线并发同步调度 + 日频增强/买入池分钟线
│       ├── kline_store.py             # K 线 + 增强数据 PostgreSQL 存储（market Schema）
│       ├── market_data_client.py      # 东财/新浪 async HTTP 客户端（硬超时·有限重试）
│       ├── tushare_market_data_client.py # Tushare 主源 + 显式东财/新浪降级与格式规范化
│       ├── data_provider.py           # 多数据源适配（国内行情 NO_PROXY 直连·同花顺/新浪/AkShare·PG 热门股降级）
│       ├── blocking_io.py             # 外部阻塞调用统一超时、网络/代理故障熔断、独立线程池与降级计数
│       ├── job_store.py               # 通用任务 PostgreSQL 持久化（jobs Schema）
│       ├── jobs.py                    # 任务提交、去重、进度、超时与重启恢复
│       ├── observability.py           # 请求/任务/外部降级指标、LoopSupervisor 异常自愈监管与 PG 探活
│       ├── error_response.py          # 5xx 通用消息 + error_id，异常细节仅写日志
│       ├── deployment_guard.py        # TRUST_EDGE / 端口暴露面 / 写令牌启动校验
│       ├── pg_pool.py                 # PostgreSQL 连接池（探活/超时/慢事务监控）、4 Schema 路由与脱敏底座
│       ├── pg_migrations.py           # PostgreSQL 4 Schema 34 表版本化迁移引擎（funnel v4 / market v5）
│       ├── pg_reader.py               # PostgreSQL 只读查询与 DataFrame/元数据封装
│       ├── paths.py                   # 项目绝对数据/日志/备份路径（ALPHA_DATA_DIR 可覆盖）
│       ├── realtime.py                # WebSocket 广播（snapshot + monitor_update）
│       ├── time_utils.py              # 交易日/时段/CST aware 时间工具
│       └── feishu_notify.py           # 飞书 Webhook（交互式卡片 + CardBuilder 构建器）
├── frontend/                          # ★ React 19 + TS + Vite + Tailwind v4 金融终端源码
│   ├── package.json                   # pnpm/npm 依赖（Lightweight Charts v5 / ECharts 5 / TanStack Query & Table）
│   └── src/
│       ├── components/                # 顶栏/侧边栏/Cmd+K/写口令弹窗/Lightweight K线/ECharts/780px 个股 360° 抽屉
│       ├── workspaces/                # 6 大工作区（market / daban / screening / paper / agent / data）
│       ├── context/ & lib/            # TerminalContext、API 客户端（自动附 X-Alpha-Token）、WS 客户端
├── app/static/
│   ├── dist/                          # Vite 生产构建产物（由 FastAPI 托管于 / 与 /assets）
│   ├── index.html                     # 旧版无构建静态应用（保留在 /legacy 兜底）
│   ├── app.js                         # 旧版启动入口（拆分至 js/）
│   ├── js/                            # 旧版前端模块
│   └── styles.css                     # 旧版暗色主题
├── docs/screenshots/                  # 界面截图
├── tests/
│   └── e2e/                           # Playwright：UI、前端模块与安全回归
├── data/                              # pg_dump 热备与策略产物目录（运行时生成，Git 忽略）
├── scripts/
│   ├── backfill_local_enrichment.py   # ★ 基于本地 PG 日线回填近 180 天涨停板/连板梯队/市场情绪周期
│   ├── benchmark_perf.py              # ★ 核心查询与 5,045 股扫描性能压测脚本
│   ├── migrate_sqlite_to_pg.py        # 历史 SQLite 4 库 → PostgreSQL 16 高速 COPY 迁移与三层校验工具
│   └── repair_market_cache.py         # PostgreSQL market 行情缓存异常日期巡检与安全修复脚本
├── legacy/daban/                      # 旧版打板脚本归档（不参与运行）
├── strategy/
│   ├── first_limit_alpha/
│   │   ├── README.md                  # 首板介入连板预测模块设计文档
│   │   ├── AI_PROMPTS.md              # 可直接交给 AI 的分阶段实施提示词
│   │   ├── data_builder.py            # 首板样本扫描 + 标准化训练样本集
│   │   ├── labeling.py                # 连板延续 / 3日强势 / 断板风险标签
│   │   ├── label_engine.py            # T 日涨停排队 / T+1 竞价多 horizon 可执行标签
│   │   ├── microstructure_features.py # 封板强度/板型/股性 46 微观结构因子
│   │   ├── features.py                # 结构化特征工程（70+ 特征）
│   │   ├── modeling.py                # baseline 训练、时间切分、评分融合
│   │   ├── backtest.py                # TopK 回测 + 风控规则
│   │   ├── inference.py               # 模型加载与在线打分
│   │   ├── sequence_dataset.py        # 时序样本构建
│   │   ├── sequence_model.py          # GRU 时序模型
│   │   ├── train_sequence.py          # 时序训练入口
│   │   └── tiered_model/              # 五档分层晋级概率模型、PIT 对齐、校准与评估
│   ├── daban_factors/                 # 资金流/题材生命周期/竞价分时/筹码事件四套 PIT 因子族
│   ├── daban_hotmoney/                # 游资席位画像、跟随信号与增量验证入口
│   ├── daban_timing/                  # 盘中择时与约束拒绝分析
│   └── model_validation/              # Walk-forward + embargo 基线 vs 候选模型增量验证
├── deploy/deploy.sh                   # 服务器端 Docker Compose 构建、启动与健康检查
├── .github/workflows/                 # tests / model-tests / e2e / deploy
├── pyproject.toml                     # ruff / mypy / pytest / coverage 配置
├── logs/                              # 日志文件
├── start.sh / stop.sh / restart.sh    # 本地开发服务管理（线上以 CI 部署为准）
├── Dockerfile                         # 非 root 容器镜像（entrypoint + gosu + postgresql-client）
├── docker-compose.yml                 # 一键部署（alpha + postgres:16-alpine 内网通信 + healthcheck）
├── .dockerignore                      # 镜像构建排除（.git/data/logs/tests 等）
└── requirements.txt                   # 分档依赖（基础/MCP/训练）
```

## 快速开始

### 安装依赖

```bash
# 完整安装：基础 API / 数据源 + MCP + 训练后端
pip3 install -r requirements.txt
```

也可以按部署角色选择更小的依赖档位：

| 安装档位 | 命令 | 用途 |
|----------|------|------|
| 基础运行 | `pip3 install -r requirements-base.txt` | FastAPI、行情数据、策略与本地缓存；MCP / 训练后端保持惰性可选 |
| MCP | `pip3 install -r requirements-base.txt -r requirements-mcp.txt` | 增加独立 MCP Server |
| 策略训练 | `pip3 install -r requirements-base.txt -r requirements-training.txt` | 增加 FirstLimit Alpha 首选的 LightGBM 训练后端；未安装时自动使用 RandomForest |
| 完整功能 | `pip3 install -r requirements.txt` | 安装上述全部能力 |

CI 使用 `requirements-ci.txt` 执行基础单元/API 回归；只有 FirstLimit Alpha 时序模型代码或依赖变化时，才运行独立的 CPU Torch 序列训练测试。

### 启动服务

```bash
./start.sh          # 后台启动（默认 RELOAD=0）
```

打开浏览器访问 http://127.0.0.1:18890（新版 React 金融终端；如需访问旧版静态页面可打开 `/legacy`）。默认端口为 18890，可通过 `PORT=xxxx ./start.sh` 覆盖；如果端口被不可用的旧进程占用，`start.sh` 会直接失败并提示先释放端口。

### 前端构建与本地数据回填

仓库已内置最新的 `app/static/dist/` 构建产物，普通运行无需 Node.js。若需二次开发前端：

```bash
cd frontend
pnpm install            # 安装依赖（亦支持 npm install）
pnpm run dev            # 本地 Vite 开发模式（代理 /api 与 /ws 至 18890）
pnpm exec tsc --noEmit  # TypeScript 严格类型检查
pnpm build              # 构建静态产物至 ../app/static/dist/
```

基于本地已同步的 PostgreSQL 日 K 线，一键回填近 180 个交易日的涨停板、连板天梯与六阶段市场情绪周期（并自动保留已有 Tushare 精细字段）：

```bash
set -a && source .env && set +a
python3 scripts/backfill_local_enrichment.py --days 180
```

### Docker 部署（推荐新手）

```bash
cp .env.example .env    # 按需填入 POSTGRES_PASSWORD / Token / LLM 配置（其余可留空）
docker compose up -d    # 启动 postgres:16-alpine + 构建并启动轻量 alpha 镜像
docker compose logs -f  # 查看启动日志
```

访问 http://127.0.0.1:18888。默认仅映射 `alpha` 的本机回环端口 `127.0.0.1:18888`；`alpha-postgres` 容器**不映射宿主机 5432 端口**（避免与本机或服务器原生 PostgreSQL 冲突），应用与数据库仅通过 Docker Compose 内网 `postgres:5432` 通信（亦可在 `.env` 中配置 `DATABASE_URL` 指向外部 PostgreSQL 实例）。

**数据卷与 PostgreSQL 4 Schema 说明**：
- `alpha_pg_data`：持久化 PostgreSQL 16 主数据，应用启动时由 `app/services/pg_migrations.py` 自动完成 4 个业务 Schema 共 **34 张表**的版本化迁移（`market` 20 表含 `kline_stats_cache`、`funnel` 11 表含 `funnel_state_history`、`jobs` 1 表、`alt` 2 表）；
- `alpha_data`：挂载至 `/app/data`，存放模型产物、每日 `pg_dump -Fc` 热备（`/app/data/backups/alpha-*.dump`）以及历史 SQLite 只读迁移源。

**自动热备与健康检查**：每天 20 点后自动通过 `pg_dump -Fc --no-owner --no-acl` 执行 PostgreSQL 热备到 `<ALPHA_DATA_DIR>/backups/`（默认 `data/backups/alpha-YYYYMMDD-HHMMSS.dump`），保留最近 7 份，DSN 密码通过 `PGPASSWORD` 传递避免暴露在进程命令行中。容器健康检查与部署探针均使用 `/api/health`，同时检查 PostgreSQL 连通性（返回脱敏 DSN 与延迟）、6 个后台循环（含 `minute_sync_task` 分钟线同步）、K 线新鲜度与任务队列状态。

**历史 SQLite 数据迁移（从旧版本升级）**：仓库提供一次性高速迁移工具 `scripts/migrate_sqlite_to_pg.py`（只读打开历史 4 个 `.db` 文件，不改动原件，经 `COPY ... FROM STDIN` 批量导入并重置自增序列，内置 32 表行数、`kline_daily` 按年聚合与核心状态小表逐行三层强校验）：

```bash
# 容器内从历史 alpha_data 卷迁入 PostgreSQL 并执行三层校验
docker compose up -d postgres
docker compose run --rm alpha \
  python3 scripts/migrate_sqlite_to_pg.py --source-dir /app/data --verify
```

完整停写窗口迁移与 30 秒零丢失回滚流程见 [deploy/README.md](deploy/README.md)。

### 零配置体验矩阵

不配置任何 Token / API Key 也能完整跑通核心链路：

| 配置状态 | 可用功能 | 不可用 |
|----------|----------|--------|
| 全空 | 三池漏斗选股、K线缓存同步、数据中心、模拟盘、Web UI | LLM 公告打分、Hermes 复盘与监控、Tushare 兜底源 |
| + Ollama（本地免费） | 公告 LLM 打分、Hermes 复盘/监控（降级模式） | — |
| + Tushare Token | 日线主源 + 日频增强、资金流、北向、基准指数、买入池分钟线 | — |

首次使用建议：打开「数据中心」Tab，空库时会出现**一键初始化**引导卡；初始化完成前，「策略选股」页会显示去初始化的引导横幅。

### 环境变量

建议先复制示例文件：`cp .env.example .env`。`.env` 已被 Git 忽略，真实 Token 不应写入 README、Issue、日志或提交历史。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `POSTGRES_DB` | `alpha` | Docker Compose PostgreSQL 数据库名 |
| `POSTGRES_USER` | `alpha` | Docker Compose PostgreSQL 用户名 |
| `POSTGRES_PASSWORD` | `alpha` | Docker Compose PostgreSQL 密码（生产部署请替换为强密码） |
| `DATABASE_URL` | 裸机 `postgresql://alpha:alpha@127.0.0.1:5432/alpha`；Compose 内网 `postgres:5432` | PostgreSQL 连接串；Docker Compose 留空时自动连接内网 `postgres:5432`，显式配置则覆盖指向外部 PG |
| `ALPHA_PG_MIN_SIZE` | `1` | 进程内 `psycopg_pool` 连接池最小连接数 |
| `ALPHA_PG_MAX_SIZE` | `20` | 进程内 `psycopg_pool` 连接池最大连接数 |
| `ALPHA_PG_STATEMENT_TIMEOUT_MS` | `30000` | PostgreSQL 单条 SQL 语句超时（毫秒，最小 `100`），防止慢查询拖垮连接池 |
| `ALPHA_PG_IDLE_IN_TX_TIMEOUT_MS` | `60000` | PostgreSQL 空闲事务自动终止超时（毫秒，最小 `1000`） |
| `ALPHA_PG_SLOW_QUERY_MS` | `500.0` | PostgreSQL 慢事务告警与指标记录阈值（毫秒） |
| `ALPHA_PAPER_ENFORCE_T1` | `1` | 模拟盘是否强制执行 A 股 T+1 卖出规则（当日买入次日方可卖出；设为 `0` 可关闭） |
| `PORT` | `18890` | 服务端口，可通过环境变量覆盖 |
| `HOST` | `127.0.0.1` | 监听地址；如需局域网访问改为 `0.0.0.0` 并阅读下方「安全提示」。Docker 内固定 `0.0.0.0`，暴露面由 compose 端口映射控制 |
| `RELOAD` | `0` | 热重载（开发模式设为 `1`） |
| `ALPHA_WRITE_TOKEN` | — | 写操作令牌。配置后所有 POST/PUT/DELETE 需携带 `X-Alpha-Token` 头（Web UI 可点击顶栏「写口令」按钮配置，仅存当前标签页 `sessionStorage`；MCP Server 会自动读取同一变量附加请求头）；留空时写操作仅允许本机回环来源 |
| `TRADINGAGENTS_REPO_PATH` | — | TradingAgents 本地仓库路径（用于热门股票智能分析多代理讨论）；留空时跳过外部仓库硬编码并在触发讨论时给出清晰配置提示 |
| `ALPHA_ALT_SENTIMENT_ENABLED` | `false` | 是否启用互动易/全市场关注度另类情绪在线采集（默认关闭，只读查询与离线评估不受影响） |
| `ENABLE_TUSHARE` | `false`（示例文件默认） | 是否启用 Tushare（日线主源与增强数据）；不配置时系统通过东财 / 新浪完整运行 |
| `TUSHARE_TOKEN` | — | Tushare Pro Token；留空时日线走东财，增强数据同步自动跳过 |
| `ENABLE_LIVE_MARKET_DATA` | `true` | 是否允许实时外部行情请求；CI / 离线环境设为 `false` 时快速使用本地缓存 |
| `PYTHON_BIN` | 自动探测 Python 3.11+ | 启动服务使用的 Python 可执行文件；默认优先 `$HOME/arm-python/python/bin/python3.11`、`/opt/homebrew/bin/python3.11` |
| `OPENAI_API_KEY` | — | 启用 LLM 打分 + 智能监控 + Agent 降级模式 |
| `OPENAI_BASE_URL` | — | 自定义 LLM API 端点 |
| `HERMES_MODEL` | — | LLM 模型名称 |
| `HERMES_AGENT_URL` | `http://127.0.0.1:8642/v1` | Hermes Agent HTTP 端点 |
| `FEISHU_WEBHOOK_URL` | — | 飞书群通知 Webhook |
| `FEISHU_APP_ID` | — | 飞书图片上传应用 ID，仅通过环境变量配置 |
| `FEISHU_APP_SECRET` | — | 飞书图片上传应用密钥，仅通过环境变量配置，禁止提交到 Git |
| `ALPHA_CORS_ORIGINS` | 本机 18888/18890 | CORS 允许来源白名单（逗号分隔） |
| `ALPHA_EDGE_EXPOSURE` | `loopback` | 部署暴露面：`loopback` 仅宿主机回环发布；`public` 表示局域网/公网可达，必须同时配置 `ALPHA_WRITE_TOKEN`，未知值按 public fail-closed |
| `ALPHA_DATA_DIR` | `<项目根>/data` | `pg_dump` 热备、模型产物与离线迁移数据目录；服务器/Docker 可显式绝对化，避免 cwd 漂移 |
| `ALPHA_LOG_DIR` | `<项目根>/logs` | 日志目录 |
| `ALPHA_LOG_LEVEL` | `INFO` | 结构化日志级别 |
| `ALPHA_LOG_FORMAT` | `text` | `text` 或 `json`；JSON 包含 request_id、task、symbol、duration_ms |
| `ALPHA_EXTERNAL_TIMEOUT_SECONDS` | `12` | AkShare/Tushare 等外部阻塞调用默认超时；实时快照上限 8s |
| `ALPHA_EXTERNAL_MAX_WORKERS` | `8` | 外部数据源专用有界线程池 worker 数 |
| `ALPHA_EXTERNAL_BREAKER_THRESHOLD` | `3` | 连续超时或代理/连接类网络故障达到阈值后打开对应数据源熔断 |
| `ALPHA_EXTERNAL_BREAKER_COOLDOWN_SECONDS` | `60` | 熔断冷却时间 |
| `ALPHA_MARKET_NO_PROXY` | `1` | 国内行情域名（东财/同花顺/新浪/Tushare/腾讯）默认追加到 `NO_PROXY`/`no_proxy` 直连，避免被本机外网代理阻断，同时保留外网 LLM API 代理 |
| `ALPHA_FOREGROUND_REFRESH_TIMEOUT_SECONDS` | `4` | 热门概念/热门个股前台单飞刷新的紧凑超时预算；超时立即降级返回缓存或空结构并在后台继续完成 |

### 安全提示

- **默认仅本机可用**：裸机启动监听 `127.0.0.1`；Docker compose 默认端口映射只绑定 `127.0.0.1:18888`，并显式声明 `ALPHA_EDGE_EXPOSURE=loopback`。
- **写操作防护与 Web UI 解锁**：未配置 `ALPHA_WRITE_TOKEN` 时，所有写请求（POST/PUT/DELETE）仅接受本机回环来源，局域网/外网返回 403。远程写入需在 `.env` 配置令牌并让请求携带 `X-Alpha-Token: <token>` 头（使用 `hmac.compare_digest` 常量时间比较）。Web UI 顶栏提供「写口令」按钮与设置弹窗，将令牌仅保存在当前标签页 `sessionStorage('alpha_write_token')`（关闭页面自动清除），并在所有非 `GET`/`HEAD` 请求自动附带 `X-Alpha-Token`；若遇 403 令牌拒绝会高亮提示解锁。
- **Docker 暴露边界**：`ALPHA_TRUST_EDGE=1` 只信任宿主机端口绑定。若改为 `18888:18888` 对局域网/公网开放，必须同时设置 `ALPHA_EDGE_EXPOSURE=public` 和 `ALPHA_WRITE_TOKEN`；缺少令牌会在启动期由 `deployment_guard` fail-fast，不再静默开放写接口。
- **容器非 root**：Dockerfile 创建 uid/gid `10001` 的 `alpha` 用户；root entrypoint 仅修复命名卷/日志目录权限，随后通过 gosu 降权运行 uvicorn。默认部署不要添加 compose `user:`，否则会绕过权限修复。
- **外部输入与 CSP**：公告标题/类型/理由/风险、板块名、个股名及 LLM 输出均按不可信输入转义，外链只允许 http(s)；`javascript:` 等伪协议降级为文本。两个页面均声明 CSP，内联脚本被阻断；MCP 工具对股票代码强制 6 位数字校验。
- **错误信息脱敏**：5xx 返回通用 `detail` 与可检索 `error_id`，原始异常和堆栈只进入服务端日志，避免内部路径/依赖细节泄露。
- **超时与降级**：AkShare/Tushare 等外部阻塞调用统一走有界线程池和超时/熔断；上游卡死时 API 会降级读取本地 PostgreSQL 缓存或返回可识别的 degraded 结果，不再占满默认执行器。
- 如需将服务暴露到局域网或公网，请务必配置 `ALPHA_WRITE_TOKEN`，并建议前置反向代理加 TLS、访问控制与速率限制。

### 服务管理

```bash
./start.sh      # 启动（后台运行）
./stop.sh       # 停止
./restart.sh    # 重启：先调用 /api/admin/shutdown-prepare 检查状态，再优雅停止并启动默认 18890
```

日志文件：默认 `logs/server-18890.log`，随 `PORT` 变化。

### 行情缓存维护

**同步数据保护语义**（重要）：

- **盘中不写当日K线**：目标交易日未收盘定型（上海时间 < 15:05）时，增量/全量同步会跳过当日，避免把未完成行情经 `(symbol, trade_date)` 唯一键永久固化；盘后调度（15:20）自动补上。
- **比例封账**：补缺完成度 ≥ 90% 才写入 `last_success_trade_date`（封账）；未达标记为 `partial` 状态且不封账，次日自动补缺可自愈。同日重试有 30 分钟冷却节流。
- **报告自动重检**：任何封账成功的同步完成后，服务自动重跑 30 天完整性检查；数据中心对"早于最近同步"的过期报告只显示琥珀色提示，不会拿旧数字误报"严重缺失"。
- **历史深度**：全量同步 `window_days` 上限 1095 自然日（约 3 年）；一键初始化默认 120 天保证快速冷启动，需要更深历史时手动传大窗口即可。
- 历史解析缺陷或错误补数可能污染 PostgreSQL `market` Schema 中的行情表。维护命令默认只做只读预检；只有显式传入 `--apply` 才会先通过 `pg_dump -Fc` 创建并校验完整备份，再用单一事务清理早于 2000 年或无法解析的交易日期及其关联同步状态。

```bash
# 1. 只读预检，不改数据库
python3 scripts/repair_market_cache.py

# 2. 执行修复（自动在 data/backups/ 下生成 pg_dump 备份并在事务内清理）
python3 scripts/repair_market_cache.py --apply

# 3. 重复 dry-run，确认 total_affected_rows 为 0
python3 scripts/repair_market_cache.py
```

如需回滚，先停服再使用 `pg_restore --clean --if-exists --no-owner --no-acl -d "$DATABASE_URL" <backup_path>` 恢复热备文件并重启服务。`data/` 已被 Git 忽略，备份和 Token 均不得提交。

---

## API 接口

### 首屏聚合 BFF 与数据全景（`dashboard.py`）

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/dashboard/overview` | 首屏聚合 BFF（指数/市场宽度/情绪周期/热门概念与个股/三池/模拟盘摘要，单区块异常静默降级至 `degraded_sections`） |
| GET | `/api/market/indices` | 上证/深证/创业板/沪深 300 四大指数走势与涨跌幅 |
| GET | `/api/market/breadth` | 全市场涨跌家数、涨跌幅分布直方图与赚钱效应统计 |
| GET | `/api/stock/{symbol}/profile` | 个股 360° 全景档案（日 K + MA/MACD/RSI/BOLL 技术指标 + 估值市值 + 主力资金流 + 概念 + 龙虎榜 + 公告） |
| GET | `/api/stocks/search` | 全局股票/概念低延迟模糊搜索（供 `Cmd+K` 使用） |
| GET | `/api/daban/overview` | 打板与情绪复盘全景（当日涨跌炸板、连板天梯、情绪周期与游资净买概览） |
| GET | `/api/daban/timing/plan` | 基于六阶段情绪周期的仓位上限、主线进攻建议与去重风控红线 |
| GET | `/api/daban/hotmoney/summary` | 龙虎榜席位与游资角色分层（知名游资/机构/沪深股通/营业部）汇总 |
| GET | `/api/daban/factors/capability` | 资金流/题材周期/竞价分时/筹码事件四套 PIT 因子覆盖能力矩阵 |
| GET | `/api/daban/factors/{symbol}` | 个股 PIT 因子明细快照 |
| POST | `/api/jobs/daban-backfill` | 提交本地 PG 近 N 日涨停板/连板天梯/市场情绪回填后台任务（202 Accepted） |

### 大盘行情

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/market/hot-concepts` | 热门概念 Top10 |
| GET | `/api/market/hot-stocks` | 热门个股 Top30（含当日涨幅与 10 日累计涨幅） |
| GET | `/api/market/session` | 当前 A 股交易时段与交易日历状态（识别周末/法定节假日） |
| GET | `/api/stock/{symbol}/realtime` | 盘中实时行情 |
| GET | `/api/strategy/profile` | 策略配置快照 |

### 策略选股

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/funnel` | 漏斗三池状态；传 `trade_date` 支持回溯 `funnel.funnel_state_history` 历史归档快照，不会重置当前池 |
| GET | `/api/funnel/history/dates` | 返回已归档三池历史快照的交易日列表 |
| POST | `/api/pool/move` | 股票迁池（手动覆盖自动推荐）；与公告池/热门智能池共享层级校验：逐级晋升（候选→重点→买入）、跨级/非法迁移返回 400 |
| POST | `/api/pool/enroll` | 校验标的存在性与名称后手动入池 |
| POST/DELETE | `/api/pool/remove` · `/api/pool/{symbol}` | 将指定标的移出漏斗池 |
| POST | `/api/score/recompute` | 重算评分（满足阈值时自动升/降池） |
| GET | `/api/stock/{symbol}/detail` | 个股详情（含 K 线）；历史日期不匹配当前池时返回 404 |
| GET | `/api/strategy/rules` | 原子规则目录（12 条，含参数 schema） |
| GET | `/api/strategy/custom` | 自定义策略列表（3 条内置 + 用户创建） |
| GET | `/api/strategy/custom/{id}` | 单条策略详情（含规则引用） |
| POST | `/api/strategy/custom` | 新建 / 更新自定义策略（body 带 `id`/`name`/`description`/`rules`） |
| DELETE | `/api/strategy/custom/{id}` | 删除策略（内置策略返回 403） |
| POST | `/api/strategy/custom/{id}/default` | 将策略设为默认 |
| GET | `/api/strategy/custom/{id}/scan` | 读取最近一次扫描快照（重启后从 PostgreSQL 恢复，含 `stale` / `latest_data_date`） |
| POST | `/api/strategy/custom/{id}/scan` | 提交全 A 股扫描任务（默认 202 + `job_id`；`?sync=true` 保留旧同步响应） |
| POST | `/api/strategy/custom/{id}/backtest` | 提交自定义策略回测任务（默认 202 + `job_id`；`?sync=true` 保留旧同步响应） |
| GET | `/api/strategy/hot-stock-ai` | 热门股票智能分析快照（Top20 基础评分 + TradingAgents 讨论增强 + 三池结果） |
| POST | `/api/strategy/hot-stock-ai/run` | 手动触发热门股票智能分析 |
| POST | `/api/strategy/hot-stock-ai/pool/move` | 手动迁移热门智能三池个股（复用 `symbol` / `target_pool` 请求结构） |
| GET | `/api/strategy/hot-stock-ai/config` | 读取热门股票智能分析配置（含 TradingAgents 开关 / TopN / 超时 / 模型） |
| POST | `/api/strategy/hot-stock-ai/config` | 更新热门股票智能分析配置（含 TradingAgents 开关 / TopN / 超时 / 模型） |
| GET | `/api/strategy/quiet-breakout` | **（兼容保留）** 缩量启动最近一次扫描快照 |
| POST | `/api/strategy/quiet-breakout/scan` | **（兼容保留）** 触发全 A 股缩量启动扫描（参数：`lookback_days`/`amp_threshold`/`vol_cv_threshold`/`vol_spike_ratio`/`require_limit_up`） |

### FirstLimit Alpha

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/strategy/first-limit-alpha/status` | 查看最新数据集 / 特征 / 模型产物状态 |
| POST | `/api/strategy/first-limit-alpha/dataset/build` | 构建首板样本数据集（支持 `start_date` / `end_date`；支持 `?async_mode=true` 返回 `202 + job_id`） |
| POST | `/api/strategy/first-limit-alpha/features/build` | 基于最新样本集生成特征文件（支持 `?async_mode=true`） |
| POST | `/api/strategy/first-limit-alpha/train/baseline` | 训练 baseline 模型并输出 `first_limit_score`（支持 `?async_mode=true`） |
| POST | `/api/strategy/first-limit-alpha/train/sequence` | 训练 GRU 时序模型并输出对比结果（支持 `?async_mode=true`） |
| POST | `/api/strategy/first-limit-alpha/inference/run` | 对最新或指定交易日样本执行模型打分（支持 `?async_mode=true`） |
| POST | `/api/strategy/first-limit-alpha/backtest` | 基于最近一次 baseline 结果执行 TopK 回测（支持 `?async_mode=true`） |

### 公告选股

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/notice/funnel` | 公告漏斗状态 |
| GET | `/api/notice/keywords` | 关键词规则列表 |
| POST | `/api/jobs/notice-screen` | 公告筛选（支持 `keywords` 过滤） |
| POST | `/api/notice/pool/move` | 公告迁池（与 `/api/pool/move` 同一层级校验、容量口径与 4xx 文案） |
| GET | `/api/notice/{symbol}/detail` | 公告个股详情 |

### K 线缓存

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/kline/{symbol}` | 个股 K 线（`days`=30） |
| GET | `/api/kline/{symbol}/extras` | 日频增强：估值、换手、量比、市值、涨跌停价、复权因子 |
| GET | `/api/kline/{symbol}/moneyflow` | 个股资金流（小/中/大/超大单与净流入） |
| GET | `/api/kline/{symbol}/minute` | 买入池分钟线（`trade_date`、`limit`） |
| GET | `/api/market/capital-flow` | 北向资金（沪股通/深股通/北向/南向） |
| GET | `/api/market/index-daily` | 基准指数日线（`ts_code` 默认 `000001.SH`） |
| POST | `/api/jobs/kline-cache/enrichment-sync` | 手动触发增强数据同步（指定 `trade_date`，同步返回各数据集结果） |
| GET | `/api/jobs/kline-cache/enrichment-status` | 增强数据覆盖状态（最新日期/行数/状态） |
| POST | `/api/jobs/kline-cache/sync` | 提交全量补缺后台任务（202 Accepted） |
| POST | `/api/jobs/kline-cache/incremental-sync` | 提交增量同步后台任务（202 Accepted） |
| POST | `/api/jobs/kline-cache/batch-incremental-sync` | 按日期范围批量提交增量同步后台任务（202 Accepted） |
| POST | `/api/jobs/kline-cache/initialize` | 冷启动一键初始化：回补全市场近 `window_days`（默认120，30~1095，上限约3年）个自然日K线，返回 `already_initialized` 标志（202 Accepted） |
| POST | `/api/jobs/kline-cache/check` | 完整性检查 |
| GET | `/api/jobs/kline-cache/stats` | 数据库统计 |
| GET | `/api/jobs/kline-cache/status` | 同步状态 |
| GET | `/api/jobs/kline-cache/data-source` | 数据源配置、主/降级关系与最近一次实际来源 |
| GET | `/api/jobs/kline-cache/progress` | 同步进度 |
| GET | `/api/jobs/kline-cache/report` | 完整性报告 |
| GET | `/api/jobs/kline-cache/logs` | 同步日志（分页） |

### 智能监控（Hermes Agent）

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/agent/status` | Agent 运行状态 |
| POST | `/api/agent/run` | 提交 Agent 任务（daily_review / notice_review / full_diagnosis；默认 202 + `job_id`，`?sync=true` 兼容旧响应） |
| GET | `/api/agent/tasks` | 最近任务列表 |
| GET/POST | `/api/agent/monitor/config` | 监控配置读写 |
| GET | `/api/agent/monitor/messages` | 监控消息流 |
| POST | `/api/agent/monitor/trigger` | 手动触发监控 tick |
| POST | `/api/agent/monitor/stop` | 停止监控 |

### 模拟盘

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/paper/buy` | 模拟买入（校验 100 股整数倍、交易日历与原子可用现金） |
| POST | `/api/paper/sell` | 模拟卖出（`FOR UPDATE` 并发防超卖锁 + 可选 T+1 卖出校验） |
| GET | `/api/paper/positions` | 当前持仓 |
| GET | `/api/paper/history` | 平仓历史 |
| GET | `/api/paper/summary` | 盈亏汇总（含 `available_cash` 可用现金与 `cash_utilization_pct` 仓位利用率） |
| GET | `/api/paper/trades` | 成交记录 |
| GET/POST | `/api/paper/settings` | 费用设置（请求模型校验费率、佣金、滑点边界） |

### 打板数据、市场情绪与另类情绪

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/data/tushare-capabilities` | Tushare 权限能力探测矩阵 |
| GET | `/api/data/limit-board/status` | 涨跌停 / 连板天梯 / 龙虎榜落库状态 |
| POST | `/api/data/limit-board/sync` | 手动同步指定交易日打板与龙虎榜数据 |
| GET | `/api/data/limit-board/{trade_date}` | 指定交易日涨停 / 跌停 / 炸板明细 |
| GET | `/api/data/dragon-tiger/{trade_date}` | 指定交易日龙虎榜与营业部席位明细 |
| GET | `/api/data/hot-money/seats` | 游资席位名录 |
| GET/POST | `/api/market/sentiment/{latest,history,compute}` | 市场情绪周期与连板梯队快照 / 历史 / 计算落库 |
| GET | `/api/daban/microstructure/quality` | 涨停微观结构与股性因子质量报告 |
| POST | `/api/daban/labels/build` | 构建打板可执行标签数据集与分布报告（支持 `?async_mode=true` 返回 `202 + job_id`） |
| POST | `/api/daban/backtest` | 打板可成交性、容量与真实交易约束回测（`strict` / `loose`；支持 `?async_mode=true`） |
| POST | `/api/daban/validation/run` | 序列与多模态模型 walk-forward 增量验证（支持 `?async_mode=true`） |
| GET | `/api/alt-sentiment/sources` | 另类情绪数据源评估与开关状态 |
| POST | `/api/alt-sentiment/sync` | 触发另类情绪日频采集（需 `ALPHA_ALT_SENTIMENT_ENABLED=true`） |
| GET | `/api/alt-sentiment/factors/{symbol}` | 查询个股另类情绪日频因子 |
| GET | `/api/alt-sentiment/coverage` | 查询另类情绪覆盖率统计 |
| GET | `/api/alt-sentiment/offline-report` | 获取另类情绪离线评估报告（Markdown） |

### 通用任务与健康检查

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/jobs` | 最近任务列表（`kind`、`limit`） |
| GET | `/api/jobs/{job_id}` | 任务状态/进度/结果；重启后运行中任务标记 interrupted |
| GET | `/api/health` | PostgreSQL 16 连通性与延迟（脱敏 DSN）、`LoopSupervisor` 6 个后台循环心跳与自动重启计数、K 线新鲜度、任务队列；ok/degraded 返回 200，核心依赖故障返回 503 |
| GET | `/api/metrics` | 请求、外部超时/降级、任务失败计数与 `external_io` / `loops` / `pg_pools` 实时可观测指标 |
| POST | `/api/admin/shutdown-prepare` | 停服前检查 PostgreSQL 连通性并准备优雅停服 |

### 实时推送

| 方法 | 路径 | 事件类型 | 说明 |
|------|------|---------|------|
| WS | `/ws/realtime` | `snapshot` | 漏斗三池 + 热门概念 + 热门个股 |
| | | `monitor_update` | 智能监控消息推送 |

## 自动化测试

项目自动化分为后端回归、前端 E2E 和质量门禁三层：

### 1. 后端回归（pytest + httpx）

- `tests/test_api_regression.py`：**95 个**端点/契约用例，覆盖新旧静态页面、首屏 BFF 与数据全景、行情、策略、热门智能、K 线增强、公告、Agent、模拟盘风控、三池历史归档、任务 API、已移除接口和性能巡检。
- 其余单元测试：**1,129 个**用例，覆盖 PostgreSQL 4 Schema 34 表迁移（v4/v5）与「零 SQLite」架构守卫、百倍性能缓存与批量扫描（`test_perf_engine.py`）、180 日数据回填与 360° 档案/游资画像（`test_data_richness.py`）、`LoopSupervisor`/PG 超时与高并发混沌稳定性（`test_stability_resilience.py`）、部署安全、无锁漏斗并发与国内行情 `NO_PROXY`、外部调用熔断、任务生命周期、前端模块结构与精简架构约束守卫等。
- 当前集成验证：**1,129** 个非 API 单元测试通过，API 回归 **95/95** 通过（合计 **1,224 passed, 0 failed**）。
- 视觉与端到端真机验收：新版 React 19 金融终端已通过 Playwright 10 屏全链路视觉审计（6 大工作区 + 780px 个股 360° 抽屉 + `Cmd+K` 全局搜股 + 写口令弹窗），`pageerror=0`、`console.error=0`、`HTTP >= 400 = 0`。

启动本地 API（连接 PostgreSQL）后运行：

```bash
DATABASE_URL=postgresql://alpha:alpha@127.0.0.1:5432/alpha_test \
  ENABLE_TUSHARE=false ENABLE_LIVE_MARKET_DATA=false \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 18890 &
DATABASE_URL=postgresql://alpha:alpha@127.0.0.1:5432/alpha_test \
  TEST_DATABASE_URL=postgresql://alpha:alpha@127.0.0.1:5432/alpha_test \
  ALPHA_TEST_BASE_URL=http://127.0.0.1:18890 python3 -m pytest -q
```

### 2. 前端 E2E（Playwright）

`tests/e2e` 覆盖 `/legacy` 静态兼容层与全站安全回归（共 26 个用例），而新版 React 19 6 大工作区由 `tsc --noEmit`、Vite 生产构建及 Playwright 10 屏真机视觉审计（含个股 360° 抽屉与 `Cmd+K` 全局搜股）回归覆盖：

- `/legacy` 侧边栏切换、核心数据渲染和全站关键 JS 错误巡检
- 存储型 XSS 回归：恶意公告标题/板块名/个股名不创建可执行节点，`javascript:` 链接不生成可点击 href
- CSP 实际阻断内联脚本
- 前端模块完整性、统一轮询调度器、WebSocket 页面稳定性
- `requestJob()` 对 202 + `/api/jobs/{id}`、409 现有 `job_id` 和旧版同步响应的兼容
- 自定义策略区块尺寸、命中卡片不触发页面跳转、数据中心任务表格布局

```bash
cd tests/e2e
npm ci                         # 首次
npx playwright install chromium # 首次
ALPHA_TEST_BASE_URL=http://127.0.0.1:18890 npx playwright test
```

### 3. CI 质量门禁

- `ruff check app strategy scripts tests`：覆盖 `app/`、`strategy/`、`scripts/`、`tests/` 全库 lint，并在 `push` / `pull_request`（main）自动触发。
- `ruff format --check`：PostgreSQL 底座、迁移、部署、模拟盘等已规范化模块。
- `mypy`：models/config 与 PostgreSQL 底座、部署、存储模块的 scoped 类型门禁。
- `pytest --cov=app --cov-fail-under=45`：连接 CI `postgres:16-alpine` 服务容器并按单测独立 Schema 隔离执行，覆盖率 XML 作为 artifact 上传。
- 自动部署门禁（`Deploy Alpha`）：仅在 `main` 分支的 `Python Tests` 通过后经 `workflow_run` 自动触发（校验 `head_branch == main`、同仓库且拒绝 `pull_request` 事件，保留 `workflow_dispatch` 手动入口）；服务器脚本与部署冒烟均校验 `/api/health` HTTP 200 且状态非 `error`。
- E2E workflow：每日定时 + `workflow_dispatch`，带 `run-e2e` label 的 PR 可手动触发。
- 依赖：`requirements*.txt` 直接依赖精确 pin，CI 执行 `pip check`，Dependabot 覆盖 pip/npm/Actions。

### 4. 一键运行

```bash
./tests/run_all_tests.sh
```

自动检查后端在线 → 跑 API 回归 → 跑 E2E → 汇总报告（输出到 `tests/test_report.txt`，已 gitignore）。

## License

本项目采用 [MIT License](LICENSE) 开源许可。

- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- 安全报告：[SECURITY.md](SECURITY.md)
- 版本发布与维护记录：[GitHub Releases](https://github.com/Shadowell/Alpha/releases) · [CHANGELOG.md](CHANGELOG.md)

## Maintainers

- Primary maintainer: [@Shadowell](https://github.com/Shadowell) (Jie Feng)
