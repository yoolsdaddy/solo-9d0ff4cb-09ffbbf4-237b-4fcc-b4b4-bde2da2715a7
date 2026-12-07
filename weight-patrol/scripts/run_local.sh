#!/usr/bin/env bash
# 本地（无 Docker）端到端演示：用 venv 同时拉起 supervisor 与 uvicorn。
# 用法: scripts/run_local.sh [start|stop|status|demo]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/../.venv/bin/python"
[ -x "$PY" ] || PY="python3"
RUN_DIR="${WP_LOCAL_RUN:-/tmp/weight-patrol-local}"
LOG_DIR="$RUN_DIR/logs"
DATA_DIR="$RUN_DIR/data"
PID_DIR="$RUN_DIR/pids"
PORT="${WP_PORT:-8080}"

mkdir -p "$LOG_DIR" "$DATA_DIR" "$PID_DIR"

start() {
  if [ -f "$RUN_DIR/supervisor.pid" ] && kill -0 "$(cat "$RUN_DIR/supervisor.pid")" 2>/dev/null; then
    echo "已在运行 (supervisor pid=$(cat "$RUN_DIR/supervisor.pid"))"
  else
    WP_WEIGHT_PATH="$DATA_DIR/model.bin" WP_WEIGHT_MB=16 WP_REWRITE_MB=4 \
    WP_PID_DIR="$PID_DIR" WP_LOAD_MAX="${WP_LOAD_MAX:-3}" \
    WP_LOAD_WINDOW_S="${WP_LOAD_WINDOW_S:-30}" \
      "$PY" -m weight_patrol.supervisor >"$LOG_DIR/supervisor.log" 2>&1 &
    echo $! > "$RUN_DIR/supervisor.pid"
  fi
  if [ -f "$RUN_DIR/api.pid" ] && kill -0 "$(cat "$RUN_DIR/api.pid")" 2>/dev/null; then
    :
  else
    WP_PROC_ROOT=/proc WP_WEIGHT_PATHS="$DATA_DIR/model.bin" \
    WP_WEIGHT_PATH="$DATA_DIR/model.bin" \
    WP_PID_DIR="$PID_DIR" WP_DEADLINE_MS=1500 WP_EXCLUDE_SELF=1 \
      "$PY" -m uvicorn weight_patrol.api:app --host 127.0.0.1 --port "$PORT" \
      >"$LOG_DIR/api.log" 2>&1 &
    echo $! > "$RUN_DIR/api.pid"
  fi
  for i in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
      echo "API 就绪: http://127.0.0.1:$PORT (run=$RUN_DIR)"
      return 0
    fi
    sleep 0.5
  done
  echo "API 启动失败，见 $LOG_DIR/api.log" >&2
  return 1
}

stop() {
  # 先停 supervisor，再终止其样例子进程与 API；按 pidfile 精确操作，
  # 不用宽泛的 pkill -f，避免匹配到脚本自身的 shell
  local f pid
  f="$RUN_DIR/supervisor.pid"
  if [ -f "$f" ]; then
    pid="$(cat "$f")"
    kill "$pid" 2>/dev/null || true
    # 等待 supervisor 退出，它的 SIGTERM 处理器会终止全部 worker 子进程
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
    kill -9 "$pid" 2>/dev/null || true
  fi
  for role in reader rewriter restarted; do
    f="$PID_DIR/$role.pid"
    if [ -f "$f" ]; then
      kill "$(cat "$f")" 2>/dev/null || true
      rm -f "$f"
    fi
  done
  f="$RUN_DIR/api.pid"
  if [ -f "$f" ]; then
    kill "$(cat "$f")" 2>/dev/null || true
    rm -f "$f"
  fi
  rm -f "$RUN_DIR/supervisor.pid"
  echo "已停止"
}

status() {
  for name in supervisor api; do
    f="$RUN_DIR/$name.pid"
    if [ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; then
      echo "$name: running pid=$(cat "$f")"
    else
      echo "$name: stopped"
    fi
  done
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  demo) start; WP_BASE_URL="http://127.0.0.1:$PORT" bash "$ROOT/scripts/demo.sh" ;;
  *) echo "用法: $0 [start|stop|status|demo]"; exit 2 ;;
esac
