#!/bin/bash
# Build omafit 2.0. Needs cmake, g++ with C++23, and nothing else: the JSON reader
# and the fabric box are in-tree, so there is no dependency to fetch.
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
cd "$root"
if [ ! -d build ]; then
  cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF
fi
cmake --build build -j"$(nproc 2>/dev/null || echo 2)"
echo "built $root/build/btop"
