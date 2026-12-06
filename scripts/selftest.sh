#!/usr/bin/env bash
# 一键自检：1) pytest 单元/API 测试；2) 临时库起服务并跑端到端演示脚本。
# 用法：bash scripts/selftest.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== [1/2] pytest =="
python3 -m pytest tests/

echo
echo "== [2/2] 启动临时服务并运行端到端演示 =="
TMP_DB="$(mktemp -d)/selftest.db"
DB_PATH="$TMP_DB" python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8011 \
    >"${TMP_DB}.uvicorn.log" 2>&1 &
SRV_PID=$!
cleanup() { kill "$SRV_PID" 2>/dev/null || true; }
trap cleanup EXIT

python3 - <<'PY'
import time, urllib.request, sys
for _ in range(60):
    try:
        urllib.request.urlopen("http://127.0.0.1:8011/api/health", timeout=2)
        sys.exit(0)
    except Exception:
        time.sleep(0.5)
print("server did not become ready")
sys.exit(1)
PY

BASE_URL="http://127.0.0.1:8011" python3 scripts/demo_flow.py http://127.0.0.1:8011

echo
echo "全部自检通过。"
