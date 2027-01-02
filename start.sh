#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_DIR="$ROOT_DIR/.run"
LOG_DIR="$ROOT_DIR/logs"

# 自动加载 .env（类 dotenv：行内注释用 # 开头；KEY=VALUE；支持引号；跳过空行）
if [[ -f "$ROOT_DIR/.env" ]]; then
  set -o allexport
  # shellcheck disable=SC1090
  source "$ROOT_DIR/.env"
  set +o allexport
  echo "已加载 .env"
fi

# 默认将国内行情域名合并追加到 NO_PROXY / no_proxy，避免本机外网代理阻断东财/新浪/同花顺/Tushare
ALPHA_MARKET_NO_PROXY="${ALPHA_MARKET_NO_PROXY:-1}"
_market_no_proxy_flag="$(printf '%s' "$ALPHA_MARKET_NO_PROXY" | tr '[:upper:]' '[:lower:]')"
if [[ "$_market_no_proxy_flag" != "0" && "$_market_no_proxy_flag" != "false" && "$_market_no_proxy_flag" != "no" && "$_market_no_proxy_flag" != "off" ]]; then
  _domestic_no_proxy="localhost,127.0.0.1,::1,eastmoney.com,.eastmoney.com,push2.eastmoney.com,82.push2.eastmoney.com,10jqka.com.cn,.10jqka.com.cn,sina.com.cn,.sina.com.cn,sinajs.cn,.sinajs.cn,tushare.pro,.tushare.pro,gtimg.cn,.gtimg.cn"
  _existing_raw=""
  if [[ -n "${NO_PROXY:-}" && -n "${no_proxy:-}" ]]; then
    _existing_raw="${NO_PROXY},${no_proxy}"
  elif [[ -n "${NO_PROXY:-}" ]]; then
    _existing_raw="${NO_PROXY}"
  elif [[ -n "${no_proxy:-}" ]]; then
    _existing_raw="${no_proxy}"
  fi
  if [[ "${NO_PROXY:-}" == "*" || "${no_proxy:-}" == "*" ]]; then
    export NO_PROXY="*"
    export no_proxy="*"
  else
    _merged_no_proxy=""
    _combined_raw="${_existing_raw:+${_existing_raw},}${_domestic_no_proxy}"
    IFS=',' read -r -a _no_proxy_parts <<< "$_combined_raw"
    for _item in "${_no_proxy_parts[@]}"; do
      _item="${_item#"${_item%%[![:space:]]*}"}"
      _item="${_item%"${_item##*[![:space:]]}"}"
      [[ -z "$_item" ]] && continue
      case ",${_merged_no_proxy}," in
        *",${_item},"*) ;;
        *) _merged_no_proxy="${_merged_no_proxy:+${_merged_no_proxy},}${_item}" ;;
      esac
    done
    export NO_PROXY="$_merged_no_proxy"
    export no_proxy="$_merged_no_proxy"
  fi
fi

PORT="${PORT:-18890}"
HOST="${HOST:-127.0.0.1}"
RELOAD="${RELOAD:-0}"
if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x "$HOME/arm-python/python/bin/python3.11" ]]; then
    PYTHON_BIN="$HOME/arm-python/python/bin/python3.11"
  elif [[ -x "/opt/homebrew/bin/python3.11" ]]; then
    PYTHON_BIN="/opt/homebrew/bin/python3.11"
  elif [[ -x "/opt/homebrew/bin/python3" ]]; then
    PYTHON_BIN="/opt/homebrew/bin/python3"
  else
    PYTHON_BIN="python3"
  fi
fi
LOG_FILE="${LOG_FILE:-$LOG_DIR/server-${PORT}.log}"

mkdir -p "$PID_DIR" "$LOG_DIR"

is_running() {
  local pid="$1"
  if [[ -z "$pid" ]]; then
    return 1
  fi
  kill -0 "$pid" >/dev/null 2>&1
}

is_service_pid() {
  local pid="$1"
  if ! is_running "$pid"; then
    return 1
  fi

  local cmd
  cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  if [[ "$cmd" == *"uvicorn app.main:app"* ]]; then
    return 0
  fi

  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -a -p "$pid" -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1
  else
    return 1
  fi
}

listening_pid() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true
  fi
}

if command -v lsof >/dev/null 2>&1; then
  CURRENT_LISTENER="$(listening_pid)"
  if [[ -n "$CURRENT_LISTENER" ]] && ! is_service_pid "$CURRENT_LISTENER"; then
    echo "启动失败: 端口 $PORT 已被其他进程占用 PID=$CURRENT_LISTENER"
    echo "请先释放端口 ${PORT} 后再执行 ./start.sh"
    exit 1
  fi
fi

PID_FILE="$PID_DIR/funnel-${PORT}.pid"

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if is_service_pid "$OLD_PID"; then
    echo "服务已在运行: PID=$OLD_PID, PORT=$PORT"
    echo "日志: $LOG_FILE"
    exit 0
  else
    rm -f "$PID_FILE"
  fi
fi

cd "$ROOT_DIR"
UVICORN_ARGS=(app.main:app --host "$HOST" --port "$PORT")
if [[ "$RELOAD" == "1" ]]; then
  UVICORN_ARGS+=(
    --reload
    --reload-dir "$ROOT_DIR"
    --reload-include "*.py"
    --reload-include "*.html"
    --reload-include "*.css"
    --reload-include "*.js"
    --reload-include "*.json"
  )
fi

if [[ "${BASH_VERSION:-}" ]]; then
  set +m
fi

UVICORN_ARGS_STR="$(printf '%s\x1f' "${UVICORN_ARGS[@]}")"

BOOT_PID="$(
ROOT_DIR="$ROOT_DIR" LOG_FILE="$LOG_FILE" UVICORN_ARGS_STR="$UVICORN_ARGS_STR" PYTHON_BIN="$PYTHON_BIN" "$PYTHON_BIN" - <<'PY'
import os
import subprocess

root_dir = os.environ["ROOT_DIR"]
log_file = os.environ["LOG_FILE"]
uvicorn_args = [arg for arg in os.environ.get("UVICORN_ARGS_STR", "").split("\x1f") if arg]
args = [os.environ.get("PYTHON_BIN", "python3"), "-m", "uvicorn", *uvicorn_args]

with open(log_file, "ab", buffering=0) as fh:
    proc = subprocess.Popen(
        args,
        cwd=root_dir,
        stdin=subprocess.DEVNULL,
        stdout=fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
        env=os.environ.copy(),
    )
print(proc.pid)
PY
)"

NEW_PID="$BOOT_PID"
for _ in {1..20}; do
  PORT_PID="$(listening_pid)"
  if [[ -n "$PORT_PID" ]]; then
    if is_service_pid "$PORT_PID"; then
      NEW_PID="$PORT_PID"
      break
    fi
  fi
  if is_running "$BOOT_PID"; then
    NEW_PID="$BOOT_PID"
  fi
  sleep 0.5
done

disown "$BOOT_PID" >/dev/null 2>&1 || true
echo "$NEW_PID" > "$PID_FILE"

if is_running "$NEW_PID"; then
  echo "启动成功: PID=$NEW_PID"
  echo "访问地址: http://127.0.0.1:$PORT"
  echo "自动重启: $([[ "$RELOAD" == "1" ]] && echo 开启 || echo 关闭)"
  echo "日志文件: $LOG_FILE"
  for _ in {1..10}; do
    if curl --max-time 2 -fsS "http://127.0.0.1:$PORT/" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
else
  echo "启动失败，请检查日志: $LOG_FILE"
  rm -f "$PID_FILE"
  exit 1
fi
