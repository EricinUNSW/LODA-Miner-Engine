#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
config=${1:-config.json}
state=$(python3 engine.py --config "$config" state)
if [[ -d "$state" ]] && ! flock -n "$state/worker.lock" true; then
  printf '搜索进程正在运行。\n'
else
  printf '搜索未运行。\n'
fi
python3 engine.py --config "$config" status
