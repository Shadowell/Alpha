# 全量替换 SQLite 为 PostgreSQL（Postgres 16 + psycopg3）

## 背景 / 目标

Alpha 当前依赖 4 个本地 SQLite 数据库（`funnel_state.db` 10 表、`market_kline.db` 19 表含 ~520 万行 K 线、`jobs.db` 1 表、`alt_sentiment.db` 2 表，共 32 张表 + 17 索引），在 macOS Docker VirtioFS、多并发写入与 WAL 强杀场景下存在页级损坏与 UEs 风险。

本次实施**全量彻底替换**：
- **数据库与驱动**：Docker Compose 内置 `postgres:16-alpine`（仅容器内网 `postgres:5432`，规避宿主机 5432 端口冲突），支持外部 `DATABASE_URL` 覆盖；Python 统一使用 `psycopg[binary]==3.3.11` + `psycopg-pool==3.3.4`。
- **单库多 Schema 布局**：生产单库 `alpha` 下划分 4 Schema（`funnel` / `market` / `jobs` / `alt`），连接默认 `search_path=market,funnel,jobs,alt,public`；测试通过 `ALPHA_PG_SCHEMA` 环境变量实现每用例独立临时 Schema 隔离，彻底消除并发冲突。
- **全覆盖范围**：`app/` 全部 4 个库 + `strategy/` 所有 14 个只读分析文件 + CI（GitHub Actions `postgres:16-alpine` service container）+ Docker/部署脚本 + 全部 90 个测试文件，**彻底移除 `app/` 与 `strategy/` 中的 `sqlite3` 运行依赖**。
- **历史数据无损迁移**：新增 `scripts/migrate_sqlite_to_pg.py`（全仓唯一允许读取源 SQLite 文件的脚本），基于 psycopg3 `COPY ... FROM STDIN` 25–60 秒高速导入 ~520 万行 K 线与状态表，并内置逐表行数、按年金额/收盘汇总与序列 `setval` 强校验。

## 任务分解（checklist）

- [x] **Wave 0（`pg-foundation`）：连接池、版本化迁移、统一只读适配与测试隔离夹具**
  - `requirements-base.txt` 精确锁定 `psycopg[binary]==3.3.11` 与 `psycopg-pool==3.3.4`。
  - 新增 `app/services/pg_pool.py`（进程内 `ConnectionPool`、`resolve_database_url`、`pg_connection`、`ro_connection`、`close_all_pools`、`check_pg_readable`）。
  - 新增 `app/services/pg_migrations.py`（`schema_migrations` 表 + `pg_advisory_xact_lock` + 4 namespace 32 表全部 DDL，所有浮点列用 `DOUBLE PRECISION`，`jobs` 新增 `seq IDENTITY` 替代 `rowid`，`kline_daily` 新增 `idx_kline_daily_trade_date` 索引）。
  - 新增 `app/services/pg_reader.py`（供 `strategy/` 与只读服务使用的 `open_readonly`、`query_frame`、`table_exists`、`available_columns`，无 SQLAlchemy 依赖）。
  - 更新 `tests/conftest.py`（支持 `ALPHA_PG_SCHEMA` 懒创建与测试后 `DROP SCHEMA ... CASCADE` 隔离）与 `pyproject.toml`，新增 `tests/test_pg_migrations.py`。

- [x] **Wave 1A（`slice-kline-store`）：行情与打板数据存储层切 PG**
  - 迁移 `app/services/kline_store.py`、`app/services/data_provider.py`、`app/routers/kline.py`（含 `pg_dump -Fc` 每日热备与 `pg_total_relation_size` 统计、`ON CONFLICT` / `ILIKE` / `UPDATE ... FROM VALUES` 适配）。
  - 迁移并跑通 `tests/test_kline_*.py` 与 `tests/test_limit_board_*.py`。

- [x] **Wave 1B（`slice-state-stores`）：状态、模拟盘、Hermes、任务与另类情绪存储切 PG**
  - 迁移 `app/services/sqlite_store.py`、`app/services/paper_trading.py`、`app/services/hermes_memory.py`（`RETURNING id`）、`app/services/job_store.py`（`seq` 替 `rowid`）、`app/services/alt_sentiment/store.py`、`app/services/funnel_service.py`、`app/services/predict_funnel_service.py`。
  - 迁移并跑通 `tests/test_sqlite_store.py`、`test_paper_*.py`、`test_jobs*.py`、`test_alt_sentiment_*.py`、`test_funnel_*.py`、`test_custom_strategy_*.py`、`test_notice_service.py`、`test_hot_stock_ai_service.py`、`test_pool_*.py`、`test_market_session.py`、`test_time_consistency.py`。

- [x] **Wave 1C（`slice-daban-strategy`）：打板分析、回测与 `strategy/` 全量切 PG**
  - 迁移 `app/routers/daban.py`、`app/services/limit_up_backtest.py`、`app/services/sentiment_factors.py`、`app/services/first_limit_alpha_service.py`。
  - 迁移 `strategy/daban_factors/{_base,capital_flow}.py`、`strategy/daban_hotmoney/{source,profile,factors,follow,validation,sample_data}.py`、`strategy/first_limit_alpha/{data_builder,features,label_engine,microstructure_features,sequence_dataset,train_sequence}.py` 统一走 `pg_reader`。
  - 迁移并跑通 `tests/test_daban_*.py`、`test_limit_up_backtest.py`、`test_sentiment_factors.py`、`test_first_limit_alpha.py`。

- [x] **Wave 1D（`slice-migration-tools`）：520 万行高速迁移脚本与缓存修复工具**
  - 新增 `scripts/migrate_sqlite_to_pg.py`（`COPY FROM STDIN`、清洗 `\x00`/`NaN`、6 张自增表 `setval`、`--verify` 逐表行数与校验和强比对）及 `tests/test_migrate_sqlite_to_pg.py`。
  - 迁移 `scripts/repair_market_cache.py` 与 `tests/test_repair_market_cache.py` 到 PG（`strpos` 替 `instr`）。

- [x] **Wave 2（`slice-runtime-infra`）：容器装配、健康检查、Docker/CI/运维与文档收口**
  - 迁移 `app/container.py`、`app/main.py`、`app/services/observability.py`、`app/services/paths.py`、`app/routers/system.py`，删除 `app/services/sqlite_migrations.py` 与 `tests/test_sqlite_migrations.py`。
  - 更新 `docker-compose.yml`（新增 `postgres:16-alpine`，内网通信不占宿主机 5432）、`Dockerfile`（补 `postgresql-client`）、`.env.example`、`deploy/deploy.sh`、`.github/workflows/{tests,e2e,model-tests,deploy}.yml`（增加 `services.postgres`）、`start.sh`/`stop.sh`/`restart.sh`、`AGENTS.md`、`README.md`。
  - 迁移并跑通 `tests/test_health.py`、`test_paths.py`、`test_p1_runtime_fixes.py`、`test_dependency_profiles.py`、`tests/benchmark_kronos.py`。

- [x] **Wave 3（终验与本地部署验收）**
  - [x] 合并全部分支，跑通全仓 `ruff check app strategy scripts tests`、`ruff format --check`（14 文件）、`mypy`、`pytest`（1106 单元 + 84 API 回归）、零 `import sqlite3` 守卫断言及真实 `data/` 5,308,660 行 `migrate_sqlite_to_pg.py --verify` 端到端压测校验（46.7s 全绿），并推送至 `origin/main`。
  - [x] 按用户明确指示**仅执行本地部署、不改动远程服务器**（tokyo 服务器原有 12 个容器完好未动、无 `/opt/alpha` 部署）：在本机 PostgreSQL 17（`127.0.0.1:5432/alpha`）完成建库、`data/` 5,308,660 行真实历史数据无损迁移与 `--verify` 强校验（49.5s，32 表 / 19 非空表，`failures=[]`），通过 `./start.sh`（`RELOAD=0`）启动本机 `http://127.0.0.1:18890` 并通过全部 9 项端点冒烟与日志核验（`GET /api/health` 全绿，520 万+ 行 K 线在线且已自动增量补齐至 `2026-12-31`）。

## 验收标准

1. `grep -rn "import sqlite3" app/ strategy/` 返回空（彻底移除运行期 SQLite 依赖）。
2. `ruff check app strategy tests` 0 errors，`ruff format --check` 白名单全过。
3. 全部单元测试、PG 迁移测试及 `tests/test_api_regression.py` 在真实 PostgreSQL 上 100% 通过。
4. `scripts/migrate_sqlite_to_pg.py --verify` 端到端通过（行数、金额校验和、JSON 文本、序列 `setval` 全部匹配）。
5. 代码合并并推送 `origin/main`，按用户指示完成本机 PostgreSQL 部署与 530 万行历史数据迁移验收（未改动远程服务器），本机 `/api/health`、520 万+ 行 K 线统计与核心页面/API 冒烟全部通过。

## 风险与回滚

- **生产 5432 端口冲突**：已核实本机 Mac 与 tokyo 服务器宿主机 5432 均被原生 Postgres 占用，因此 `docker-compose.yml` 中 `postgres:16-alpine` 仅走容器内网 `postgres:5432`，绝不映射宿主机 5432。
- **浮点精度回退**：PG `REAL` 为 32 位，全部浮点列强制使用 `DOUBLE PRECISION`（64 位）。
- **回滚**：线上迁移过程只读访问原 `alpha_data` 卷内 SQLite 文件；若异常，停止新容器并回退至旧版镜像即可 30 秒内零数据丢失回滚。

## 关键决策记录

- 驱动选型：`psycopg[binary]==3.3.11` + `psycopg-pool==3.3.4`（同步连接池匹配现有 `asyncio.to_thread` 架构，且全平台 wheel 齐全）。
- Schema 与测试隔离：生产 4 Schema（`funnel` / `market` / `jobs` / `alt`）+ 测试单 Schema 环境变量覆盖（`ALPHA_PG_SCHEMA`），业务 SQL 保持无前缀统一写法，零侵入、支持并发测试。
- 关联前序计划：[20270102-14_集中修复P0P1缺陷并加固CI部署.plan.md](file:///Users/jie.feng/Dev/Github/Private/Alpha/.cursor/plans/20270102-14_集中修复P0P1缺陷并加固CI部署.plan.md)（已合入 `origin/main` `a537271`）。
