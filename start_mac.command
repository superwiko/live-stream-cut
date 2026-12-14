#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Finder double-click launches with minimal PATH; prepend standard macOS tool paths if present.
for p in /opt/homebrew/bin /usr/local/bin; do
  if [[ -d "$p" && ":$PATH:" != *":$p:"* ]]; then
    export PATH="$p:$PATH"
  fi
done

if [[ ! -x "$SCRIPT_DIR/backend/.venv/bin/uvicorn" || ! -d "$SCRIPT_DIR/frontend/node_modules" ]]; then
  echo "未检测到完整运行环境（backend/.venv 或 frontend/node_modules 缺失）。"
  echo "请先在仓库目录执行：make install"
  exit 1
fi

BACKEND_PORT="${LIVE_CUT_PORT:-8790}"
FRONTEND_PORT="${LIVE_CUT_FRONTEND_PORT:-5175}"
RUN_MODE="${LIVE_CUT_MODE:-real}"
FRONTEND_URL="http://127.0.0.1:${FRONTEND_PORT}/"
HEALTH_URL="http://127.0.0.1:${BACKEND_PORT}/api/health"

# 释放残留端口进程
stale_pids=$(lsof -tiTCP:"${BACKEND_PORT}" -tiTCP:"${FRONTEND_PORT}" -sTCP:LISTEN,CLOSED 2>/dev/null || true)
if [[ -n "$stale_pids" ]]; then
  echo "正在清理残留端口进程 (${BACKEND_PORT}/${FRONTEND_PORT})..."
  kill -9 ${=stale_pids} 2>/dev/null || true
  sleep 0.3
fi

BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
  trap - INT TERM EXIT
  echo ""
  echo "正在停止前后端服务..."
  if [[ -n "$FRONTEND_PID" ]]; then
    kill "$FRONTEND_PID" 2>/dev/null || true
  fi
  if [[ -n "$BACKEND_PID" ]]; then
    kill "$BACKEND_PID" 2>/dev/null || true
  fi
  wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

echo "正在启动直播原画录制与实时切片工具 (live-stream-cut, mode=${RUN_MODE})..."
echo "前端地址: ${FRONTEND_URL}"
echo "后端地址: http://127.0.0.1:${BACKEND_PORT}"
echo "按 Ctrl+C 优雅停止前后端服务。"
echo ""

(
  cd "$SCRIPT_DIR/backend"
  exec env LIVE_CUT_MODE="$RUN_MODE" "$SCRIPT_DIR/backend/.venv/bin/uvicorn" \
    app.main:app \
    --host 127.0.0.1 \
    --port "$BACKEND_PORT" \
    --timeout-graceful-shutdown 3
) &
BACKEND_PID=$!

(
  cd "$SCRIPT_DIR/frontend"
  exec npx vite --host 127.0.0.1 --port "$FRONTEND_PORT"
) &
FRONTEND_PID=$!

# 等待前后端就绪后自动在默认浏览器打开工作台
(
  ready=0
  for _ in {1..40}; do
    if curl -fsS --max-time 1 "$HEALTH_URL" >/dev/null 2>&1 \
      && curl -fsS --max-time 1 "$FRONTEND_URL" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.5
  done
  if [[ "$ready" -eq 1 ]]; then
    open "$FRONTEND_URL" >/dev/null 2>&1 || true
  fi
) &

wait "$BACKEND_PID" "$FRONTEND_PID"
