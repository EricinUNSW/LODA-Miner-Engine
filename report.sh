#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
report=$(python3 engine.py --config "${1:-config.json}" report)
[[ -r "$report" ]] || { printf '请先启动搜索生成报告。\n' >&2; exit 1; }
exec xdg-open "$report"
