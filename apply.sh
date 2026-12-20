#!/bin/sh
# Install the fit on the OS. POSIX sh, LF line endings.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
LIB=/usr/local/lib/omarchy-fit
STATE=/var/lib/omarchy-fit
# Every module in the tree is installed, not a hand-maintained list.
#
# The list used to be explicit and drifted four times: deadline_workload.py,
# dht_backend.py, policy.py, and power.py all shipped in the repo and were never
# installed, so the daemon imported fine while its execution plane was partly
# absent. A list that must be edited whenever a file is added will be wrong
# again; deriving it cannot be.
MODULES=""
for f in "$ROOT"/*.py; do
  base=$(basename "$f")
  case "$base" in
    verify*.py) continue ;;   # tools are installed below with exec permissions
  esac
  MODULES="$MODULES $base"
done
TOOLS=""
for f in "$ROOT"/verify*.py; do
  [ -f "$f" ] && TOOLS="$TOOLS $(basename "$f")"
done

install -d "$LIB" "$STATE" /etc/omarchy-fit
for m in $MODULES; do
  install -m 0644 "$ROOT/$m" "$LIB/$m"
done
install -m 0644 "$ROOT/systemd/omarchy-fit.service" /etc/systemd/system/omarchy-fit.service
install -m 0644 "$ROOT/systemd/omarchy-fit-induction.service" /etc/systemd/system/omarchy-fit-induction.service
for t in $TOOLS; do
  [ -f "$ROOT/$t" ] && install -m 0755 "$ROOT/$t" "$LIB/$t"
done

# /tmp on tmpfs. Tagged so a re-run is a no-op and so removal is obvious.
if ! grep -q 'omarchy-fit tmpfs' /etc/fstab 2>/dev/null; then
  printf '\n# omarchy-fit tmpfs\ntmpfs /tmp tmpfs rw,nosuid,nodev,noatime,size=1G,mode=1777 0 0\n' >> /etc/fstab
fi
if ! findmnt -n /tmp | grep -q tmpfs; then
  mount -t tmpfs -o rw,nosuid,nodev,noatime,size=1G,mode=1777 tmpfs /tmp || true
fi

systemctl daemon-reload
systemctl enable --now omarchy-fit.service

if python3 "$LIB/verify.py" --quiet; then
  if [ -f "$ROOT/bpf/npc.o" ]; then
  install -d /usr/local/lib/omarchy-fit/bpf
  install -m 0644 "$ROOT/bpf/npc.o" /usr/local/lib/omarchy-fit/bpf/npc.o
  # The daemon pins its NPC map here. Without the directory, pinning fails with
  # E2BIG and the bundle reports the population as unavailable for a reason that
  # was fixable at install time.
  install -d /sys/fs/bpf/omarchy-fit 2>/dev/null || true
  echo "installed the NPC BPF object"
else
  echo "note: bpf/npc.o not built; run bpf/build.sh to enable NPC observation"
fi

echo "omarchy-fit installed; module self-check passed"
else
  echo "omarchy-fit installed; module self-check FAILED (run: python3 $LIB/verify.py)"
fi

echo "reboot the OS once so /tmp mounts from fstab"
