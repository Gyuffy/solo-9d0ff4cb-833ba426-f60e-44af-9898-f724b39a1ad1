#!/usr/bin/env bash
# 直接在宿主机启动补绣台（无需 Docker；仅需 Python 3.9+ 标准库）。
set -euo pipefail
cd "$(dirname "$0")"
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8000}"
echo "GSB 绣花断线补绣台: http://localhost:${PORT}"
exec python3 -m app.server --host "${HOST}" --port "${PORT}" "$@"
