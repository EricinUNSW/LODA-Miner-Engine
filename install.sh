#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
mkdir -p bin
export TMPDIR="$PWD/bin"
python3 -c 'import sqlite3,sys; assert sys.version_info >= (3, 10)'
make -C vendor/src -j"${BUILD_JOBS:-2}" CXXFLAGS="-I. -std=c++17 -O2 -pthread" LDFLAGS="-pthread"
mapfile -t objects < <(find vendor/src -name '*.o' ! -path '*/cmd/main.o' | sort)
g++ -std=c++17 -O2 -pthread -Ivendor/src worker.cpp "${objects[@]}" -lcurl -lz -o bin/worker
cp vendor/src/loda bin/loda
g++ -std=c++17 -O2 -pthread -Ivendor/src legacy/probe.cpp "${objects[@]}" -lcurl -lz -o bin/probe
g++ -std=c++17 -O2 -shared -fPIC safe_host.cpp -o bin/safe_host.so
printf '编译完成。运行 ./init-data.sh 初始化数学数据。\n'
