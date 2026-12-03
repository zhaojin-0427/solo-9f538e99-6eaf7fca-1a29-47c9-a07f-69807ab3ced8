#!/usr/bin/env bash
# 正交偏光测量端到端冒烟的 shell 入口（实际编排见 scripts/smoke_measure.py）。
# 用法:
#   1) 先启动服务:  docker compose up --build        （或 python -m uvicorn app.main:app --port 8000）
#   2) 本脚本:      bash scripts/smoke_measure.sh [BASE_URL] [IMG_DIR]
# 默认 BASE=http://127.0.0.1:8013，IMG_DIR=demo-images/measure（不存在会自动生成）。
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE="${1:-${BASE:-http://127.0.0.1:8013}}"
IMG="${2:-$SCRIPT_DIR/../demo-images/measure}"
PY="${PYTHON:-python3}"
exec "$PY" "$SCRIPT_DIR/smoke_measure.py" "$BASE" "$IMG"
