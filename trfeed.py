"""Kernel tracepoint feed, restricted to the processes the fit tracks.

One trace_pipe.  /sys/kernel/tracing/set_event_pid is narrowed to the tracked
set, so the kernel emits nothing for the rest of the machine.  Two consumers:
sched_switch pairs feed the sparse coupling graph, sys_enter ids feed the
signature that the taxonomy classifies and the predictor pre-stages.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

TRACE = "/sys/kernel/tracing"
EVENTS = ("sched/sched_switch", "raw_syscalls/sys_enter")

# #region agent log
# The daemon runs with `ProtectHome=read-only`, so it cannot write under /home.
# The first version of this instrumentation pointed at the workspace log and every
# write failed silently, which looked exactly like "the code never runs". The log
# therefore goes to /var/lib/omarchy-fit, which is in ReadWritePaths.
_DEBUG_LOG = "/var/lib/omarchy-fit/debug-48c6c1.log"


def _dbg(location, message, data, hypothesis):
    """Append one NDJSON line. Never raises: a debug hook must not break the daemon."""
    try:
        with open(_DEBUG_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "sessionId": "48c6c1", "location": location, "message": message,
                "data": data, "hypothesisId": hypothesis,
                "timestamp": int(time.time() * 1000),
            }) + "\n")
    except OSError:
        pass


def _buffer_kb():
    try:
        with open(f"{TRACE}/buffer_size_kb") as handle:
            return handle.read().strip()
    except OSError:
        return "unreadable"
# #endregion

_LINE = re.compile(
    r"^\s*(?P<comm>.+)-(?P<pid>\d+)\s+\[\d+\]\s+\S+\s+"
    r"(?P<ts>[\d.]+):\s+(?P<event>\w+):\s*(?P<rest>.*)$"
)
_PREV = re.compile(r"prev_pid=(\d+)")
_NEXT = re.compile(r"next_pid=(\d+)")
_NR = re.compile(r"NR (\d+)")


def write(path, value):
    try:
        with open(path, "w") as fh:
            fh.write(str(value))
        return True
    except OSError:
        return False


class Trace:
    def __init__(self, on_switch, on_syscall):
        self.on_switch = on_switch
        self.on_syscall = on_syscall
        self.pids = ()
        self._stop = False
        self._fh = None
        self._thread = None
        self.ok = False
        # The daemon's own pids. `set_event_pid` filters by *task*, and
        # `sched_switch` fires when a tracked task switches to or from anything —
        # including this reader thread. The reader wakes ~16k times a second, so
        # every wake produced a `sched_switch` naming it, which the reader then read.
        # Measured: 41% of all feed lines were the reader observing itself, and the
        # thread accumulated 94,833 voluntary context switches in half a minute.
        # Excluding our own pids breaks the loop at the source.
        self._self_pids = {os.getpid()}
        try:
            for tid in os.listdir(f"/proc/{os.getpid()}/task"):
                self._self_pids.add(int(tid))
        except OSError:
            pass

    def _is_self(self, pid):
        return pid in self._self_pids

    def start(self):
        for event in EVENTS:
            write(f"{TRACE}/events/{event}/enable", 1)
        write(f"{TRACE}/tracing_on", 1)
        try:
            self._fh = open(f"{TRACE}/trace_pipe", "r", errors="replace")
        except OSError:
            self.ok = False
            return False
        self.ok = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def set_pids(self, pids):
        wanted = tuple(sorted({int(p) for p in pids if int(p) > 0}))
        if wanted == self.pids:
            return
        self.pids = wanted
        # #region agent log
        _dbg("trfeed.py:set_pids", "pid filter write", {
            "wanted": len(wanted), "writing_zero": not wanted,
        }, "H1")
        # #endregion
        write(f"{TRACE}/set_event_pid", 0)
        if wanted:
            write(f"{TRACE}/set_event_pid", " ".join(str(p) for p in wanted))
        # #region agent log
        try:
            _applied = open(f"{TRACE}/set_event_pid").read().strip()
        except OSError:
            _applied = "unreadable"
        _dbg("trfeed.py:set_pids:after", "pid filter applied", {
            "applied": _applied or "EMPTY(=all procs)", "wanted": len(wanted),
        }, "H1")
        # #endregion

    def narrow(self, pids):
        """Restrict the feed to `pids`, and never widen it back to the machine.

        `set_pids(())` writes 0 to `set_event_pid`, and 0 means *no filter* — the
        kernel then emits every `sys_enter` and `sched_switch` on the machine. That
        was measured at 45,745 lines per second, 99.9997% of which the reader
        parsed and discarded, burning 56-99% of a core continuously.

        So an empty set is handled separately: rather than widening the filter, the
        events are disabled. A daemon with nothing to watch should cost nothing,
        and re-enabling on the next non-empty `narrow` is one write.
        """
        wanted = tuple(sorted({int(p) for p in pids if int(p) > 0}))
        if wanted == self.pids:
            return

        previous = self.pids
        self.pids = wanted

        if not wanted:
            # #region agent log
            _dbg("trfeed.py:narrow", "narrowing to empty: disabling events", {
                "previous": len(previous),
            }, "H4")
            # #endregion
            self._set_events(0)
            return

        if not previous:
            # Coming back from empty: the events were off, so turn them on before
            # installing the filter. Order matters — enabling first means the
            # filter is already in place when the first event is emitted.
            self._set_events(1)

        write(f"{TRACE}/set_event_pid", " ".join(str(p) for p in wanted))
        # #region agent log
        try:
            _applied = open(f"{TRACE}/set_event_pid").read().strip()
        except OSError:
            _applied = "unreadable"
        _dbg("trfeed.py:narrow:after", "filter narrowed", {
            "applied": _applied or "EMPTY(=all procs)", "wanted": len(wanted),
        }, "H1")
        # #endregion

    @staticmethod
    def _set_events(on):
        for event in EVENTS:
            write(f"{TRACE}/events/{event}/enable", 1 if on else 0)

    def _run(self):
        # #region agent log
        _lines = 0
        _matched = 0
        _started = time.monotonic()
        _iterations = 0
        _dbg("trfeed.py:_run:enter", "reader thread started", {
            "fh": str(self._fh), "closed": getattr(self._fh, "closed", None),
        }, "H3")
        # #endregion
        for line in self._fh:
            # #region agent log
            _iterations += 1
            if _iterations <= 3:
                _dbg("trfeed.py:_run:iter", "loop iteration", {
                    "iteration": _iterations, "line_len": len(line),
                    "sample": line[:100].strip(),
                }, "H3")
            # #endregion
            if self._stop:
                break
            # #region agent log
            _lines += 1
            if _lines % 500 == 0:
                _elapsed = time.monotonic() - _started
                _dbg("trfeed.py:_run", "trace reader throughput", {
                    "lines": _lines, "matched": _matched,
                    "elapsed_s": round(_elapsed, 2),
                    "lines_per_s": int(_lines / _elapsed) if _elapsed > 0 else 0,
                    "buffer_kb": _buffer_kb(),
                    "sample": line[:120].strip(),
                }, "H2")
            # #endregion
            # A filter of zero pids means the kernel is emitting for the whole
            # machine. Parsing 45,000 lines a second to discard 99.9997% of them is
            # how this daemon burned a core for twenty minutes. When there is
            # nothing tracked, the reader sleeps instead of spinning.
            if not self.pids:
                time.sleep(0.05)
                continue
            m = _LINE.match(line)
            if not m:
                continue
            # #region agent log
            _matched += 1
            # #endregion
            rest = m.group("rest")
            event = m.group("event")
            try:
                if event == "sched_switch":
                    prev = _PREV.search(rest)
                    nxt = _NEXT.search(rest)
                    if prev and nxt:
                        a, b = int(prev.group(1)), int(nxt.group(1))
                        # Skip a switch that only involves this daemon. The event
                        # is emitted because *one* side is tracked, but the other
                        # side is very often this reader thread — it wakes on every
                        # event, so counting its own switches is a feedback loop.
                        if not (self._is_self(a) or self._is_self(b)):
                            self.on_switch(a, b)
                elif event == "sys_enter":
                    nr = _NR.search(rest)
                    if nr:
                        src = int(m.group("pid"))
                        if not self._is_self(src):
                            self.on_syscall(src, int(nr.group(1)))
            except (ValueError, RuntimeError):
                continue

    def stop(self):
        self._stop = True
        write(f"{TRACE}/set_event_pid", 0)
        for event in EVENTS:
            write(f"{TRACE}/events/{event}/enable", 0)
