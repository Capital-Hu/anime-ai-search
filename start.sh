#!/bin/bash
# 一键启动：Redis → 数据和知识库（首次）→ 服务
set -e
cd "$(dirname "$0")"; mkdir -p data logs
[ -d .venv ] || { uv venv --python 3.12 .venv; uv pip install --python .venv/bin/python -r requirements.txt; }
PY=.venv/bin/python
if ! $PY -c "import redis;redis.Redis(port=6399,socket_timeout=1).ping()" 2>/dev/null; then
  "$($PY -c 'import redislite;print(redislite.__redis_executable__)')" --port 6399 --bind 127.0.0.1 --dir "$PWD/data" \
    --dbfilename redis.rdb --save 60 1 --daemonize yes --logfile "$PWD/logs/redis.log" >/dev/null
  sleep 0.5
fi
[ -f data/raw_station.jsonl ] || $PY scripts/fetch_catalog.py
[ -f data/catalog.db ] || $PY scripts/build_kb.py
[ "$1" = "--prepare" ] && exit 0
exec $PY -m uvicorn ai_search.app:app --host 127.0.0.1 --port "${PORT:-8020}"
