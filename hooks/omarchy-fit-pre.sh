#!/bin/sh
# Pre-transaction bracket. Installed to /usr/local/lib/omarchy-fit/.
#
# This runs as root inside pacman's own PID 1 scope, mid-transaction. Three rules
# follow from that and none of them are style preferences:
#
#   1. **Only `systemctl` and the daemon's own Python.** No `pacman`, no `sudo`,
#      no writes to /usr. A pre-hook that invokes pacman re-enters the lock it is
#      already holding and deadlocks the upgrade.
#   2. **Never fail the transaction.** A bracket that aborts an upgrade because
#      the plane could not snapshot has turned a measurement tool into an outage.
#      Every command is guarded and the exit status is always 0.
#   3. **No output on stdout.** Pacman's hook output interleaves with its own
#      progress display; a stray line corrupts it. Diagnostics go to the journal.
#
# What it does, in order:
#
#   * record the transaction and snapshot the bundle (upgrade.pre)
#   * pause induction, which perturbs the machine on purpose
#   * stop the daemon's tick from writing controls while packages are unpacking
#
# The daemon is *paused*, not stopped: `systemctl reload` is the post-hook's job,
# and stopping the unit would make the post-hook's `reload` a no-op that looked
# like success.
set -u

LIB=/usr/local/lib/omarchy-fit
LOG_TAG="omarchy-fit-pre"

log() {
  # `logger` may be absent in a minimal rescue environment; the fallback writes
  # to the journal's stderr stream, which pacman discards.
  if command -v logger >/dev/null 2>&1; then
    logger -t "$LOG_TAG" -- "$*" 2>/dev/null || true
  else
    printf '%s\n' "$*" >&2
  fi
}

# The daemon may not be installed yet (a first install runs this hook too), so a
# missing library is not an error.
if [ ! -d "$LIB" ]; then
  log "library not installed at $LIB; nothing to bracket"
  exit 0
fi

# `upgrade.pre` writes the record before pausing, so a crash between the two
# leaves a recoverable record rather than a paused plane with no explanation.
if [ -f "$LIB/upgrade.py" ]; then
  detail=$(cd "$LIB" && python3 -c '
import sys
sys.path.insert(0, ".")
import upgrade
ok, message = upgrade.pre()
print(("ok " if ok else "warn ") + message)
' 2>&1) || detail="upgrade.pre raised"
  log "$detail"
fi

# Induction perturbs the machine on purpose. Running it during an unpack makes the
# upgrade slower and the measurement meaningless.
if [ -f "$LIB/upgrade.py" ]; then
  detail=$(cd "$LIB" && python3 -c '
import sys
sys.path.insert(0, ".")
import upgrade
ok, message = upgrade.pause()
print(("ok " if ok else "warn ") + message)
' 2>&1) || detail="upgrade.pause raised"
  log "$detail"
fi

# Pause the unit if it is running. `try-restart` semantics are wrong here: the
# daemon must stay stopped until the post-hook reloads it, so `stop` is used and
# the post-hook's `start` brings it back.
if systemctl is-active --quiet omarchy-fit.service 2>/dev/null; then
  if systemctl stop omarchy-fit.service 2>/dev/null; then
    log "stopped omarchy-fit.service for the transaction"
  else
    log "could not stop omarchy-fit.service; the bracket continues"
  fi
fi

# Always succeed. See rule 2.
exit 0
