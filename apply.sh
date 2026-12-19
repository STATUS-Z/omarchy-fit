#!/bin/sh
# Install the fit on any Omarchy system. POSIX sh, LF line endings.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
LIB=/usr/local/lib/omarchy-fit
STATE=/var/lib/omarchy-fit
MODULES="config.py sigs.py cgraph.py taxonomy.py polytope.py hierarchy.py prestage.py trfeed.py fitd.py"

install -d "$LIB" "$STATE" /etc/omarchy-fit
for m in $MODULES; do
  install -m 0644 "$ROOT/$m" "$LIB/$m"
done
install -m 0644 "$ROOT/systemd/omarchy-fit.service" /etc/systemd/system/omarchy-fit.service
install -m 0755 "$ROOT/verify.py" "$LIB/verify.py"

# /tmp on tmpfs. Tagged so a re-run is a no-op and so removal is obvious.
#
# Only add the line when /tmp is not already tmpfs. A host that already mounts a
# larger tmpfs must keep it: replacing 3G with 1G is a regression, and a full
# /tmp takes desktop services down with it.
if findmnt -n -o FSTYPE /tmp 2>/dev/null | grep -q '^tmpfs$'; then
  echo "/tmp is already tmpfs; leaving its size alone"
elif ! grep -q 'omarchy-fit tmpfs' /etc/fstab 2>/dev/null; then
  printf '\n# omarchy-fit tmpfs\ntmpfs /tmp tmpfs rw,nosuid,nodev,noatime,size=1G,mode=1777 0 0\n' >> /etc/fstab
  mount -t tmpfs -o rw,nosuid,nodev,noatime,size=1G,mode=1777 tmpfs /tmp || true
  echo "added a 1G tmpfs for /tmp; one reboot makes fstab the authority"
fi

# The daemon asks hyprctl which window is focused, and a system unit starts with
# no session environment. Without these values foreground_pid() returns None on
# every tick and the loop exits before writing any model.
DROPIN=/etc/systemd/system/omarchy-fit.service.d
if [ ! -f "$DROPIN/20-hyprland-env.conf" ]; then
  sig=$(find /run/user/1000/hypr -maxdepth 1 -mindepth 1 -type d 2>/dev/null | head -n1)
  if [ -n "$sig" ]; then
    install -d "$DROPIN"
    {
      printf '[Service]\n'
      printf '# hyprctl needs the compositor instance and the runtime dir to find the\n'
      printf '# active window. Without these, foreground_pid() returns None every tick.\n'
      printf 'Environment=HYPRLAND_INSTANCE_SIGNATURE=%s\n' "$(basename "$sig")"
      printf 'Environment=XDG_RUNTIME_DIR=/run/user/1000\n'
      printf 'Environment=WAYLAND_DISPLAY=wayland-1\n'
    } > "$DROPIN/20-hyprland-env.conf"
    echo "wrote $DROPIN/20-hyprland-env.conf"
  else
    echo "warning: no Hyprland instance found; the fit will see no foreground window" >&2
    echo "warning: add $DROPIN/20-hyprland-env.conf by hand once Hyprland is running" >&2
  fi
fi

# Tracing records nothing if the per-CPU buffer is tiny, and the feed then looks
# dead even though tracepoints are enabled. Size it once if it is very small.
buf=$(cat /sys/kernel/tracing/buffer_size_kb 2>/dev/null || echo 0)
if [ "${buf:-0}" -lt 1024 ] 2>/dev/null; then
  echo 4096 > /sys/kernel/tracing/buffer_size_kb 2>/dev/null || true
  echo "raised the trace buffer from ${buf}KB to 4096KB"
fi

systemctl daemon-reload
systemctl enable --now omarchy-fit.service

if python3 "$LIB/verify.py" --quiet; then
  echo "omarchy-fit installed; module self-check passed"
else
  echo "omarchy-fit installed; module self-check FAILED (run: python3 $LIB/verify.py)"
fi

echo "check /var/lib/omarchy-fit/model.json: it should report \"feed\": true"
