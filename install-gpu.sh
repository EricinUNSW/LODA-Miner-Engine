#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
python3 -m pip install --target .cuda 'nvidia-cuda-nvrtc-cu12==12.8.93'
