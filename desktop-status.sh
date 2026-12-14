#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
if command -v zenity >/dev/null; then
  ./status.sh | zenity --text-info --title='LODA Miner 2.0'
else
  exec x-terminal-emulator -e bash -c './status.sh; read -r -p "Enter 关闭"'
fi
