#!/bin/sh
# Build the vpower monitor.
#
# No crates.io access is assumed: the binary has no external dependencies and
# talks to perf_event_open through syscall(2) directly. That is deliberate — a
# PyO3 extension cannot be built here (crates.io returns 403 and the local
# registry has no pyo3), and a monitor that only exists as an unbuildable
# manifest is worse than no monitor.
#
#   ./monitor/build.sh          build
#   ./monitor/build.sh --check  report the toolchain and what the PMU exposes
set -eu

HERE=$(CDPATH= cd -- "$(dirname "$0")" && pwd)

command -v cargo >/dev/null 2>&1 || {
  echo "cargo is required to build the monitor" >&2
  exit 1
}

if [ "${1:-}" = "--check" ]; then
  echo "cargo: $(cargo --version)"
  echo "perf_event_paranoid: $(cat /proc/sys/kernel/perf_event_paranoid 2>/dev/null || echo unknown)"
  echo "cpu PMU events: $(ls /sys/bus/event_source/devices/cpu/events/ 2>/dev/null | tr '\n' ' ' || echo none)"
  exit 0
fi

cd "$HERE"
cargo build --release --offline
echo "built $HERE/target/release/vpower"
