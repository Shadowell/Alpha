"""项目数据/日志绝对路径统一入口。

所有需要读写本地产物（模型权重、策略导出、pg_dump 热备、日志）的模块都应从这里
取路径，禁止写相对路径——否则从其他 cwd 启动时文件会落到别处（参见 issue #21）。

业务数据库已全面迁移至 PostgreSQL（见 ``app.services.pg_pool``）；下方保留的
``*_DB_PATH`` 仅作为历史 SQLite 离线迁移源路径常量（供
``scripts/migrate_sqlite_to_pg.py`` 与兼容调用引用）。

可通过环境变量覆盖：

- ``ALPHA_DATA_DIR``：数据/产物/备份目录，默认 ``<project>/data``
- ``ALPHA_LOG_DIR``：日志目录，默认 ``<project>/logs``
"""

from __future__ import annotations

import os
from pathlib import Path

# app/services/paths.py -> app/services -> app -> <project>
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_dir(env_name: str, default: Path) -> Path:
    raw = os.environ.get(env_name, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return default


DATA_DIR = _resolve_dir("ALPHA_DATA_DIR", PROJECT_ROOT / "data")
LOGS_DIR = _resolve_dir("ALPHA_LOG_DIR", PROJECT_ROOT / "logs")


def data_path(name: str | Path) -> Path:
    """返回数据文件的绝对路径；已是绝对路径时原样返回。"""
    path = Path(name).expanduser()
    if path.is_absolute():
        return path
    return DATA_DIR / path


BACKUPS_DIR = data_path("backups")

# 历史 SQLite 迁移源路径常量（业务运行时已全面切换 PostgreSQL，仅供离线迁移与兼容调用）
FUNNEL_DB_PATH = data_path("funnel_state.db")
KLINE_DB_PATH = data_path("market_kline.db")
FUNNEL_STATE_JSON_PATH = data_path("funnel_state.json")
JOBS_DB_PATH = data_path("jobs.db")
ALT_SENTIMENT_DB_PATH = data_path("alt_sentiment.db")
