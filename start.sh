#!/usr/bin/env bash
export PYTHONUTF8=1
set -euo pipefail
cd -- "$(dirname -- "$0")"
config=${1:-config.json}
if (( $# )); then shift; fi
state=$(python3 engine.py --config "$config" state)
mkdir -p -- "$state"
exec 8>"$state/control.lock"
flock 8
if ! flock -n "$state/worker.lock" true; then
  printf '搜索已经运行。\n'
  exit 0
fi
rm -f -- "$state/ready"
nohup nice -n 10 python3 -u engine.py --config "$config" search "$@" >"$state/search.log" 2>&1 < /dev/null 8>&- &
pid=$!
for ((i=0; i<300; i++)); do
  if [[ -e "$state/ready" ]]; then
    printf '搜索已启动。报告位置为 %s/atlas.html\n' "$state"
    exit 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    cat -- "$state/search.log" >&2
    exit 1
  fi
  sleep 0.1
done
printf '仍在初始化，请查看 %s/search.log\n' "$state" >&2
exit 1
