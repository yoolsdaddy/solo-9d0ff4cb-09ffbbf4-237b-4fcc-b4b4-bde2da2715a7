#!/usr/bin/env bash
# 自测：单元 + API + 真实 procfs 集成测试。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/../.venv/bin/python"
[ -x "$PY" ] || PY="python3"
cd "$ROOT"
exec "$PY" -m pytest tests/ -v "$@"
