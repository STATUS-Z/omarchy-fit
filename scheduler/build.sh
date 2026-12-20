#!/bin/sh
# Build the sched_ext loader and report what this kernel will accept.
#
#   ./scheduler/build.sh            build
#   ./scheduler/build.sh --check    report the toolchain and the kernel's state
set -eu

HERE=$(CDPATH= cd -- "$(dirname "$0")" && pwd)

command -v cargo >/dev/null 2>&1 || {
  echo "cargo is required to build the scheduler loader" >&2
  exit 1
}

if [ "${1:-}" = "--check" ]; then
  echo "cargo:    $(cargo --version)"
  echo "libbpf:   $(ldconfig -p 2>/dev/null | grep -m1 'libbpf\.so' || echo 'not found')"
  if [ -d /sys/kernel/sched_ext ]; then
    echo "sched_ext: present, state=$(cat /sys/kernel/sched_ext/state 2>/dev/null || echo unreadable)"
  else
    echo "sched_ext: absent (this kernel has no CONFIG_SCHED_CLASS_EXT)"
  fi
  exit 0
fi

cd "$HERE"
# `--offline` because crates.io is not reachable here and there are no
# dependencies to fetch; without it cargo still tries to update the index.
cargo build --release --offline
echo "built $HERE/target/release/omarchy-fit-sched"
