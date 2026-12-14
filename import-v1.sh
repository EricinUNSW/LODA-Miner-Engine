#!/usr/bin/env bash
set -euo pipefail
source_db=$(realpath -- "${1:?需要 1.0 run/search.sqlite3 的路径}")
cd -- "$(dirname -- "$0")"
exec python3 engine.py --config "${2:-config.json}" import-v1 "$source_db"
