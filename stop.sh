#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
state=$(python3 engine.py --config "${1:-config.json}" state)
if [[ ! -d "$state" ]]; then
  printf '搜索未运行。\n'
  exit 0
fi
exec 8>"$state/control.lock"
flock 8
if flock -n "$state/worker.lock" true; then
  printf '搜索未运行。\n'
  exit 0
fi
touch -- "$state/stop"
printf '等待当前批次完成并保存断点。\n'
flock "$state/worker.lock" true
printf '搜索已停止。\n'
