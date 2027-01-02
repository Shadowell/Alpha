# Alpha 自动部署说明

推送 `main` 后由 GitHub Actions 自托管 Runner 在 tokyo 服务器（64.83.43.61）本机完成部署，
不经过 GitHub 托管机 SSH。

## 运行位置

- Runner 目录：`/opt/actions-runner/Alpha`
- Runner 名称：`alpha-prod-64-83-43-61`，标签 `alpha-production`
- systemd 服务：`actions.runner.Shadowell-Alpha.alpha-prod-64-83-43-61.service`
- 部署目录：`/opt/alpha`（`.env`、`data/`、`logs/`、`.git/` 与 `deploy/last_deployed_sha` 不参与同步覆盖）
- 容器与存储：
  - `alpha`：镜像 `alpha:latest`，端口仅绑定 `127.0.0.1:18888`
  - `alpha-postgres`：镜像 `postgres:16-alpine`，**不映射宿主机 5432 端口**（宿主机 5432 已被原生 postgres 占用），仅容器内网 `postgres:5432` 通信
  - 命名卷：`alpha_pg_data`（PostgreSQL 16 主数据）、`alpha_data`（每日 `pg_dump -Fc` 热备、模型产物与历史 SQLite 只读迁移源）、`alpha_hf_cache`（Kronos 模型缓存）
- 对外入口：`https://alpha.notenap.com`（Nginx SNI 分流 → `127.0.0.1:8461`，启用 Basic Auth）

## 重新注册 Runner

服务器上的 Runner 以 root 运行，`config.sh` 需要显式允许：

```bash
TOKEN=$(gh api -X POST repos/Shadowell/Alpha/actions/runners/registration-token --jq .token)
cd /opt/actions-runner/Alpha
RUNNER_ALLOW_RUNASROOT=1 ./config.sh \
  --url https://github.com/Shadowell/Alpha \
  --token "$TOKEN" \
  --name alpha-prod-64-83-43-61 \
  --labels alpha-production \
  --unattended --replace
./svc.sh install && ./svc.sh start
```

Runner 版本需与机队其他 Runner 一致（当前 2.337.0），下载源：
`https://github.com/actions/runner/releases/download/v2.337.0/actions-runner-linux-x64-2.337.0.tar.gz`

## 手动触发与跳过判定

- `workflow_dispatch` 勾选 `force_deploy` 可强制重新部署同一 SHA。
- 常规 push 只在 `GITHUB_SHA` 与 `/opt/alpha/deploy/last_deployed_sha` 不同时执行。

## 历史 SQLite → PostgreSQL 一次性迁移（停写窗口 3～5 分钟）

建议在交易日 19:00 后（避开收盘补数与 20:00 定时热备）执行；迁移全程只读挂载 `alpha_data` 内的历史 `.db` 文件，不修改任何原文件：

```bash
cd /opt/alpha

# 1. 停旧版 alpha 容器，冻结写入
docker compose stop alpha

# 2. 留存 4 个历史 SQLite 文件快照（可选但推荐）
mkdir -p /opt/alpha/backups/sqlite-pre-pg-$(date +%Y%m%d-%H%M%S)
docker run --rm -v alpha_data:/src:ro -v /opt/alpha/backups:/dst alpine \
  sh -c 'cp -a /src/*.db /dst/sqlite-pre-pg-*/ 2>/dev/null || true'

# 3. 拉起 PostgreSQL 16 并等待就绪
docker compose up -d postgres
docker compose exec -T postgres sh -c 'until pg_isready -U "${POSTGRES_USER:-alpha}" -d "${POSTGRES_DB:-alpha}"; do sleep 1; done'

# 4. 在容器内执行高速 COPY 迁移 + 三层强校验（32 表行数、kline_daily 按年聚合、核心状态小表逐行核对）
docker compose build alpha
docker compose run --rm alpha \
  python3 scripts/migrate_sqlite_to_pg.py --source-dir /app/data --verify

# 5. 校验全绿后启动新版 alpha 并执行冒烟检查
docker compose up -d --remove-orphans
```

## 冒烟检查

```bash
curl -fsS http://127.0.0.1:18888/ >/dev/null                       # 前端入口
curl -fsS http://127.0.0.1:18888/api/health | python3 -m json.tool  # PG 连通性/状态
curl -fsS http://127.0.0.1:18888/api/jobs/kline-cache/stats | python3 -m json.tool
curl -fsS http://127.0.0.1:18888/api/jobs/kline-cache/enrichment-status >/dev/null
# WebSocket 必须用 HTTP/1.1 验证，HTTP/2 下 Upgrade 头无效会返回 404
curl -sS -i --http1.1 -u "$USER:$PASS" \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
  https://alpha.notenap.com/ws/realtime | head -1
```

## 回滚

### 1. 迁移期 30 秒零丢失回滚（切回历史 SQLite 版本）

由于 `alpha_data` 卷中的原 SQLite 文件在整个迁移过程中只读未改动，若上线验收发现异常，可在 30 秒内零丢失回退：

```bash
cd /opt/alpha
docker compose down                                # 保留 alpha_data 与 alpha_pg_data 命名卷
git checkout <pre-pg-commit-sha>                   # 或恢复旧版镜像 tag
docker compose up -d                               # 立即恢复旧版 alpha（继续读 alpha_data SQLite）
```

### 2. 日常 PostgreSQL 版本回滚与热备恢复

```bash
cd /opt/alpha && docker compose down               # 保留 alpha_pg_data / alpha_data 命名卷
git -C /opt/alpha revert <sha>                     # 代码回滚后 push main 触发重新部署
```

如需从每日 20:00 自动生成的 `pg_dump -Fc` 热备（`/app/data/backups/alpha-*.dump`）恢复：

```bash
docker compose stop alpha
docker compose exec -T alpha sh -c 'pg_restore --clean --if-exists --no-owner --no-acl -d "$DATABASE_URL" /app/data/backups/alpha-<timestamp>.dump'
docker compose up -d alpha
```
