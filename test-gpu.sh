#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
if command -v nvidia-smi >/dev/null; then
  nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,utilization.gpu --format=csv
fi
./test.sh --gpu "$@"
if command -v nvidia-smi >/dev/null; then
  nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv
fi
