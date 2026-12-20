#!/bin/sh
# Post-transaction bracket. Installed to /usr/local/lib/omarchy-fit/.
#
# Pacman runs this only when the transaction succeeded. When it fails, pacman
# skips post-transaction hooks entirely — which is why the daemon's watchdog also
# calls `upgrade.recover()`. This hook is the happy path, not the only path.
#
# Order matters here and is the reverse of the pre-hook:
#
#   * close the transaction record, which is what makes the kernel-skew check
#     possible (the record compares the kernel before and after)
#   * resume induction
#   * reload the daemon, which reattaches BPF at startup against the new kernel
#
# The reload is a `restart`, not a `reload`. A Python daemon has no reload signal
# handler, and `systemctl reload` on a unit without `ExecReload` fails — a failure
# that would look like the bracket worked because pacman would report nothing.
set -u

LIB=/usr/local/lib/omarchy-fit
LOG_TAG="omarchy-fit-post"

log() {
  if command -v logger >/dev/null 2>&1; then
    logger -t "$LOG_TAG" -- "$*" 2>/dev/null || true
  else
    printf '%s\n' "$*" >&2
  fi
}

if [ ! -d "$LIB" ]; then
  log "library not installed at $LIB; nothing to close"
  exit 0
fi

# Close the record first, so the kernel-after value is the running kernel.
if [ -f "$LIB/upgrade.py" ]; then
  detail=$(cd "$LIB" && python3 -c '
import sys
sys.path.insert(0, ".")
import upgrade
ok, message = upgrade.post()
print(("ok " if ok else "warn ") + message)
' 2>&1) || detail="upgrade.post raised"
  log "$detail"
fi

# Resume induction only after the record is closed. If the close failed, resuming
# would let induction perturb a machine whose bracket state is unknown.
if [ -f "$LIB/upgrade.py" ]; then
  detail=$(cd "$LIB" && python3 -c '
import sys
sys.path.insert(0, ".")
import upgrade
ok, message = upgrade.resume()
print(("ok " if ok else "warn ") + message)
' 2>&1) || detail="upgrade.resume raised"
  log "$detail"
fi

# Restart, not reload: the daemon reopens its BPF objects at startup, which is
# what reattaches them against a kernel that may have moved.
if systemctl is-enabled --quiet omarchy-fit.service 2>/dev/null; then
  if systemctl restart omarchy-fit.service 2>/dev/null; then
    log "restarted omarchy-fit.service"
  else
    log "could not restart omarchy-fit.service; the watchdog will recover on its next tick"
  fi
fi

exit 0
