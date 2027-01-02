#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-18890}"

prepare_app_shutdown() {
  echo "重启准备: 通知应用检查数据库连接并准备优雅停服..."
  if curl --max-time 5 -fsS -X POST "http://127.0.0.1:${PORT}/api/admin/shutdown-prepare?reason=restart" >/dev/null 2>&1; then
    echo "重启准备: 应用已就绪"
  else
    echo "重启准备: 应用未响应，继续执行停服与重启"
  fi
}

prepare_app_shutdown
PORT="$PORT" "$ROOT_DIR/stop.sh"
PORT="$PORT" "$ROOT_DIR/start.sh"
