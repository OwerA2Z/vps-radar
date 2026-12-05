#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"

if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

echo "[1/3] 准备后端 Python 环境 (uv)..."
cd "$BACKEND_DIR"
uv sync --python 3.12

echo "[2/3] 检查并构建前端资源..."
cd "$FRONTEND_DIR"
if [[ ! -d "node_modules" ]]; then
  npm install
fi
if [[ ! -d "dist" ]] || [[ "${REBUILD_FRONTEND:-0}" == "1" ]]; then
  npm run build
fi

echo "[3/3] 启动 VPS 行情雷达服务 -> http://${HOST}:${PORT}"
cd "$BACKEND_DIR"
exec uv run uvicorn app.main:app --host "$HOST" --port "$PORT" --no-proxy-headers
