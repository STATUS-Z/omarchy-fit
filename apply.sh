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
# /run is tmpfs, so this must be created on every install rather than once. The unit
# also declares RuntimeDirectory= for the boot case; this covers the case where the
# unit is started before systemd has rebuilt its runtime directory.
install -d /run/omarchy-fit
for m in $MODULES; do
  install -m 0644 "$ROOT/$m" "$LIB/$m"
done
# The reading contract. The daemon publishes it beside the bundle from this source, so
# without it every consumer silently falls back to its compiled defaults -- which is the
# exact drift the contract exists to end. Not installing it made that fallback the
# normal case rather than the exceptional one.
if [ -f "$ROOT/contract.json" ]; then
  install -m 0644 "$ROOT/contract.json" "$LIB/contract.json"
fi
install -m 0644 "$ROOT/systemd/omarchy-fit.service" /etc/systemd/system/omarchy-fit.service
install -m 0644 "$ROOT/systemd/omarchy-fit-induction.service" /etc/systemd/system/omarchy-fit-induction.service

# ---- the compositor environment -------------------------------------------
#
# `fitd.py` asks `hyprctl activewindow -j` which window is focused. A system unit
# starts with no session environment, so `hyprctl` fails and the loop returns
# before writing any model while the unit still reports `active`. The drop-in
# supplies the instance signature, which changes on every compositor restart.
#
# It used to be written by hand and drifted: a stale signature points at a socket
# that no longer exists, so the daemon looks healthy and observes nothing. Deriving
# it here is what makes `apply.sh` a re-run rather than a ritual.
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u "${SUDO_USER:-$(id -u)}" 2>/dev/null || echo 1000)}"
INSTANCE=""
if [ -d "$RUNTIME_DIR/hypr" ]; then
  # The directory name *is* the signature. Sorted and last-taken, because a
  # restarted compositor leaves its predecessor behind for a moment.
  INSTANCE=$(ls -1 "$RUNTIME_DIR/hypr" 2>/dev/null | tail -1)
fi

install -d /etc/systemd/system/omarchy-fit.service.d
if [ -n "$INSTANCE" ]; then
  cat > /etc/systemd/system/omarchy-fit.service.d/20-hyprland-env.conf <<CONF
[Service]
# Written by apply.sh from the live compositor. Re-run apply.sh after a compositor
# restart: the instance signature changes and a stale one points at a dead socket.
Environment=HYPRLAND_INSTANCE_SIGNATURE=$INSTANCE
Environment=XDG_RUNTIME_DIR=$RUNTIME_DIR
Environment=WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-wayland-1}
CONF
  echo "compositor drop-in written for instance $INSTANCE"
else
  # No compositor running is not an install failure: a headless or freshly booted
  # machine has no session, and the daemon is designed to run without one. The
  # existing drop-in, if any, is left alone so a re-run does not erase a good one.
  echo "note: no compositor instance under $RUNTIME_DIR/hypr; drop-in left unchanged"
fi

for t in $TOOLS; do
  [ -f "$ROOT/$t" ] && install -m 0755 "$ROOT/$t" "$LIB/$t"
done

# ---- the upgrade bracket --------------------------------------------------
#
# Hooks go to /etc/pacman.d/hooks, NOT /usr/share/libalpm/hooks. Omarchy ships its
# own ALPM guard hook under the latter, and a package update replaces that whole
# directory — so a hook of ours placed there would vanish during the very upgrade
# it exists to bracket.
install -d /etc/pacman.d/hooks
install -d "$LIB/hooks"
for hook in "$ROOT"/hooks/*.hook; do
  [ -f "$hook" ] || continue
  install -m 0644 "$hook" "/etc/pacman.d/hooks/$(basename "$hook")"
done
for script in "$ROOT"/hooks/*.sh; do
  [ -f "$script" ] || continue
  install -m 0755 "$script" "$LIB/hooks/$(basename "$script")"
done

# The hook bodies call $LIB/omarchy-fit-pre.sh, but they are installed under
# $LIB/hooks/. Link them at the top level so the hook's Exec path resolves, and
# so a reader can find them without knowing the subdirectory.
for script in "$ROOT"/hooks/*.sh; do
  [ -f "$script" ] || continue
  ln -sf "$LIB/hooks/$(basename "$script")" "$LIB/$(basename "$script")"
done

# The runtime directories the bracket writes. Both are under /run, so they are
# cleared on boot — which is correct: a transaction record from a previous boot
# describes a transaction that can no longer be in flight.
install -d /run/omarchy-fit
install -d /var/lib/omarchy-fit/upgrade


# /tmp on tmpfs. Tagged so a re-run is a no-op and so removal is obvious.
if ! grep -q 'omarchy-fit tmpfs' /etc/fstab 2>/dev/null; then
  printf '\n# omarchy-fit tmpfs\ntmpfs /tmp tmpfs rw,nosuid,nodev,noatime,size=1G,mode=1777 0 0\n' >> /etc/fstab
fi
if ! findmnt -n /tmp | grep -q tmpfs; then
  mount -t tmpfs -o rw,nosuid,nodev,noatime,size=1G,mode=1777 tmpfs /tmp || true
fi

# The trace buffer. 1410 KB is the kernel default on some builds and is far too
# small for a feed that emits 16k events/sec: the ring overflows and the reader is
# woken for nearly every event. 4096 KB is the value that made the earlier
# behavioural gate produce entries instead of `entries-written: 0/0`.
#
# This has to happen at install time because /sys/kernel/tracing is not persistent —
# every boot resets it, which is why the value kept reverting after a snapshot boot.
if [ -w /sys/kernel/tracing/buffer_size_kb ]; then
  echo 4096 > /sys/kernel/tracing/buffer_size_kb 2>/dev/null || true
  echo "trace buffer set to $(cat /sys/kernel/tracing/buffer_size_kb 2>/dev/null) KB"
else
  echo "note: /sys/kernel/tracing not writable; trace buffer left at default"
fi

systemctl daemon-reload
systemctl enable --now omarchy-fit.service

# Build the BPF objects if they are not already present. `apply.sh` used to only
# *install* `bpf/npc.o`, never build it, so a fresh clone -- or a CI runner, where the
# object is gitignored -- installed a daemon with no NPC observation and printed
# "note: bpf/npc.o not built" as though that were a normal state. The whole policy path
# depends on this object, so building it at install time when the toolchain is present
# is what makes a fresh install actually work.
#
# A missing toolchain is still not an install failure: the daemon falls back to the
# portable backend and the gate reports which loader it used.
if [ ! -f "$ROOT/bpf/npc.o" ] && [ -x "$ROOT/bpf/build.sh" ]; then
  if command -v clang >/dev/null 2>&1 && command -v pahole >/dev/null 2>&1; then
    echo "building the BPF objects"
    ( cd "$ROOT/bpf" && ./build.sh ) || echo "note: bpf/build.sh failed; the gate will name why"
  else
    echo "note: clang or pahole missing; cannot build the BPF objects"
  fi
fi

if python3 "$LIB/verify.py" --quiet; then
  if [ -f "$ROOT/bpf/npc.o" ]; then
  install -d /usr/local/lib/omarchy-fit/bpf
  install -m 0644 "$ROOT/bpf/npc.o" /usr/local/lib/omarchy-fit/bpf/npc.o
  # The scheduler object is installed beside the NPC map object, so the loader
  # can find both without knowing where the repository lives.
  if [ -f "$ROOT/bpf/npc-sched_ext.o" ]; then
    install -m 0644 "$ROOT/bpf/npc-sched_ext.o" /usr/local/lib/omarchy-fit/bpf/npc-sched_ext.o
  fi
  # An older install wrote a differently-named scheduler object. It is removed
  # rather than left in place: a stale object at the old path loads successfully
  # and registers nothing, so the loader would report a refusal that looks benign
  # while the real program was never tried.
  rm -f /usr/local/lib/omarchy-fit/bpf/sched_ext.bpf.o
  # The daemon pins its NPC map here. Without the directory, pinning fails with
  # E2BIG and the bundle reports the population as unavailable for a reason that
  # was fixable at install time.
  install -d /sys/fs/bpf/omarchy-fit 2>/dev/null || true
  echo "installed the NPC BPF object"
else
  echo "note: bpf/npc.o not built; run bpf/build.sh to enable NPC observation"
fi

# The Rust binaries. Both are optional: the daemon falls back to the Python paths
# when they are absent, and the harness reports which loader it used.
for binary in \
  "$ROOT/monitor/target/release/vpower" \
  "$ROOT/monitor/target/release/boost_probe" \
  "$ROOT/scheduler/target/release/omarchy-fit-sched"; do
  if [ -f "$binary" ]; then
    install -m 0755 "$binary" "/usr/local/bin/$(basename "$binary")"
    echo "installed $(basename "$binary")"
  fi
done

# The boost probe is also installed where `config.BOOST_PROBE` looks, because the
# daemon reads that path rather than searching PATH: a service unit's PATH is not
# the operator's, and a probe found only by luck is a probe that disappears on the
# next boot.
if [ -f "$ROOT/monitor/target/release/boost_probe" ]; then
  install -d "$LIB/monitor"
  install -m 0755 "$ROOT/monitor/target/release/boost_probe" "$LIB/monitor/boost_probe"
  echo "installed the boost probe at $LIB/monitor/boost_probe"
else
  echo "note: boost_probe not built; the boost layer will record local headroom as unavailable"
fi

# ---- visualization --------------------------------------------------------
#
# omafit and the bar plugin live in this tree. The plugin belongs in the user's
# Omarchy plugin dir, never /usr/share/omarchy.
USER_NAME="${SUDO_USER:-$(id -un)}"
USER_HOME=$(getent passwd "$USER_NAME" 2>/dev/null | cut -d: -f6)
[ -n "$USER_HOME" ] || USER_HOME="${HOME:-/root}"
PLUGIN_SRC="$ROOT/plugins/local.omafit.omafit"
PLUGIN_DST="$USER_HOME/.config/omarchy/plugins/local.omafit.omafit"
if [ -d "$PLUGIN_SRC" ]; then
  install -d "$PLUGIN_DST"
  cp -a "$PLUGIN_SRC/." "$PLUGIN_DST/"
  if [ "$(id -u)" -eq 0 ] && [ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ]; then
    chown -R "$USER_NAME:" "$PLUGIN_DST"
  fi
  echo "installed the omafit bar plugin at $PLUGIN_DST"
fi

omafit_prefix="${OMAFIT_PREFIX:-$USER_HOME/.local}"
if [ -f "$ROOT/omafit-tui/Cargo.toml" ] && command -v cargo >/dev/null 2>&1; then
  # Build as the user, not as root. `cargo build` under sudo leaves root-owned
  # files in target/ and in the user's cargo registry, and the next plain
  # `cargo build` then fails with EACCES on its own build lock.
  if [ "$(id -u)" -eq 0 ] && [ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ]; then
    sudo -u "$USER_NAME" env HOME="$USER_HOME" \
      cargo build --release --manifest-path "$ROOT/omafit-tui/Cargo.toml" >/dev/null
  else
    cargo build --release --manifest-path "$ROOT/omafit-tui/Cargo.toml" >/dev/null
  fi
  install -d "$omafit_prefix/bin"
  install -m 0755 "$ROOT/omafit-tui/target/release/omafit" "$omafit_prefix/bin/omafit"

  # A TUI needs a terminal to draw into. The old Qt entry said Terminal=false and
  # `Exec=omafit %f`; launched from the app grid it would open a window that owns
  # no pty. Terminal=true hands it a terminal, which is the whole point.
  install -d "$omafit_prefix/share/applications"
  cat > "$omafit_prefix/share/applications/omafit.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Omarchy Fit
Comment=The execution plane: reader, siphon, boost, fabric
Exec=omafit
Icon=utilities-system-monitor
Terminal=true
Categories=System;Monitor;
Keywords=omarchy;fit;monitor;btop;
DESKTOP

  if [ "$(id -u)" -eq 0 ] && [ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ]; then
    chown -R "$USER_NAME:" "$omafit_prefix/bin/omafit" "$omafit_prefix/share/applications/omafit.desktop"
  fi
  echo "installed omafit TUI (ratatui) to $omafit_prefix/bin/omafit"
else
  echo "note: omafit not built (need cargo); the bar plugin still watches bundle.json"
fi

# ---- omafit 2.0 -----------------------------------------------------------
#
# The successor UI: btop++ with the execution plane added. Installed as a separate
# binary so the ratatui fallback above stays available -- `omafit2` is the one to
# run, `omafit` is the one that still works if this fails to build or to start.
if [ -f "$ROOT/omafit2/CMakeLists.txt" ] && command -v cmake >/dev/null 2>&1; then
  # The destination directory is created here rather than assumed. The ratatui branch
  # above creates it, but only inside its own `if` -- and on a machine with no cargo that
  # branch never runs, so `install` failed with
  #   install: invalid target '/home/runner/.local/bin/omafit2': No such file or directory
  # and aborted the rest of apply.sh. That is why CI's daemon came up without the BPF
  # objects and reported a zero-zero conservation.
  install -d "$omafit_prefix/bin" "$omafit_prefix/share/applications"
  if [ ! -d "$ROOT/omafit2/build" ]; then
    ( cd "$ROOT/omafit2" && cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF >/dev/null )
  fi
  ( cd "$ROOT/omafit2" && cmake --build build -j"$(nproc 2>/dev/null || echo 2)" >/dev/null )
  install -m 0755 "$ROOT/omafit2/build/btop" "$omafit_prefix/bin/omafit2"
  if [ "$(id -u)" -eq 0 ] && [ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ]; then
    chown "$USER_NAME:" "$omafit_prefix/bin/omafit2"
  fi

  # omafit2 needs its own desktop entry, with its own app-id. Without one,
  # `omarchy-launch-or-focus-tui omafit2` finds no window to focus and falls through
  # to the only entry that exists -- `omafit.desktop`, whose Exec is the ratatui
  # fallback -- so clicking the bar cat opened the old UI no matter which binary was
  # installed. The app-id here must match the one the launcher derives from the
  # command name, or a second click opens a second window instead of focusing the
  # first.
  install -d "$omafit_prefix/share/applications"
  cat > "$omafit_prefix/share/applications/omafit2.desktop" <<DESKTOP2
[Desktop Entry]
Type=Application
Name=Omarchy Fit
Comment=The execution plane: btop++ with the omarchy-fit bundle
Exec=omafit2
Icon=utilities-system-monitor
Terminal=true
Categories=System;Monitor;
Keywords=omarchy;fit;monitor;btop;
StartupWMClass=org.omarchy.omafit2
DESKTOP2
  if [ "$(id -u)" -eq 0 ] && [ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ]; then
    chown "$USER_NAME:" "$omafit_prefix/share/applications/omafit2.desktop"
  fi
  echo "installed omafit2 (btop++ + execution plane) to $omafit_prefix/bin/omafit2"
else
  echo "note: omafit2 not built (need cmake and a C++23 compiler); omafit remains the UI"
fi

# Record the kernel the BPF objects were built against, so a later skew is
# detectable without waiting for the next upgrade to bracket it.
uname -r > /var/lib/omarchy-fit/kernel-at-build 2>/dev/null || true

echo "omarchy-fit installed; module self-check passed"
else
  echo "omarchy-fit installed; module self-check FAILED (run: python3 $LIB/verify.py)"
fi

echo "reboot the OS once so /tmp mounts from fstab"
