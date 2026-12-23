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

import config
import reader_budget
import reader_fitness

TRACE = "/sys/kernel/tracing"
EVENTS = ("sched/sched_switch", "raw_syscalls/sys_enter")


def _percentile(values: list[int], pct: int) -> int:
    """Nearest-rank percentile of a list of ints. Empty list is 0.

    Used for read-to-decision latency rather than the mean, because one slow line
    in a window of thousands should not be averaged away: the cutoff is a
    guarantee about the worst read, not about the typical one.
    """
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, (pct * len(ordered)) // 100))
    return ordered[index]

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

        # ---- lawful reader state ------------------------------------------
        # The architecture is chosen by F-053, not fixed at construction. Until
        # one window has been measured there is no selection, and the reader runs
        # the first candidate as a probe rather than pretending it has evidence.
        self._candidate = None
        self._selection = None
        self._last_metrics = None
        self._window_started_ns = 0
        self._window_processed = 0
        self._window_latencies: list[int] = []
        self._window_correct = 0
        self._window_total = 0
        self._budget = None
        self._n_max = None
        self._cut_off_this_window = False
        # Metrics for every candidate measured so far, keyed by candidate. This is
        # what F-053 scores: a candidate enters the set only once it has a real
        # measurement, so selection never rests on a guess.
        self._measured: dict = {}
        # The reader's own tid, so `reader_budget` measures this thread and not
        # the daemon. Filled in at the top of `_run`.
        self._tid = 0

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

        # The reader's own tid, so `reader_budget` measures this thread rather than
        # the whole daemon. F-053's `size(a)` is this thread's CPU, and using the
        # process total would dilute a busy reader across every idle thread.
        self._tid = reader_budget._current_tid()
        config.READER_THREAD_TID = self._tid

        # F-046's bound, computed once: it depends only on constants.
        self._n_max = reader_fitness.throughput_bound()

        self._window_started_ns = time.monotonic_ns()
        first_sample = reader_budget.sample(self._tid)

        # The first candidate is a probe, not a selection. F-053 needs measured
        # metrics and there are none yet, so the reader runs a bounded candidate
        # for one window purely to produce the evidence `select` scores.
        probe = reader_fitness.CANDIDATES[0] if reader_fitness.CANDIDATES else None
        self._candidate = probe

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

            # F-049/F-050: a window that went past the cutoff is closed and the
            # reader sleeps to the next window boundary. It does not re-read, and
            # it does not retry the candidate that failed. This is the mechanism
            # that stops a busy feed from turning into a busy loop.
            if self._cut_off_this_window:
                reader_budget.pause_until_next_window(
                    self._window_started_ns, config.READER_WINDOW_S)
                self._begin_window()
                first_sample = reader_budget.sample(self._tid)
                continue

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

            # F-046: cap intake per window. A feed that outruns the bound is read
            # no further this window; the excess is dropped rather than queued,
            # because queueing it would move the cost into the next window and
            # make every measurement a lie.
            if self._window_processed >= self._n_max:
                self._finish_window(first_sample, over_throughput=True)
                reader_budget.pause_until_next_window(
                    self._window_started_ns, config.READER_WINDOW_S)
                self._begin_window()
                first_sample = reader_budget.sample(self._tid)
                continue

            rest = m.group("rest")
            event = m.group("event")
            decided_at = time.monotonic_ns()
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
                            self._record_processed(decided_at, m.group("ts"))
                elif event == "sys_enter":
                    nr = _NR.search(rest)
                    if nr:
                        src = int(m.group("pid"))
                        if not self._is_self(src):
                            self.on_syscall(src, int(nr.group(1)))
                            self._record_processed(decided_at, m.group("ts"))
            except (ValueError, RuntimeError):
                continue

            # The window is also bounded by wall clock, so a quiet feed still
            # produces a measurement rather than waiting forever for the event
            # count to fill.
            if time.monotonic_ns() - self._window_started_ns >= int(
                    config.READER_WINDOW_S * 1e9):
                self._finish_window(first_sample)
                reader_budget.pause_until_next_window(
                    self._window_started_ns, config.READER_WINDOW_S)
                self._begin_window()
                first_sample = reader_budget.sample(self._tid)

    # ---- window bookkeeping ---------------------------------------------

    def _record_processed(self, decided_at_ns: int, ts_field: str) -> None:
        """Count one classified event and record its read-to-decision latency."""
        self._window_processed += 1
        try:
            emitted_ns = int(float(ts_field) * 1e9)
        except (TypeError, ValueError):
            return
        latency = decided_at_ns - emitted_ns
        if 0 <= latency < 60_000_000_000:
            self._window_latencies.append(latency)

    def _begin_window(self) -> None:
        """Reset the window accumulators. Called after every close."""
        self._window_started_ns = time.monotonic_ns()
        self._window_processed = 0
        self._window_latencies = []
        self._window_correct = 0
        self._window_total = 0
        self._cut_off_this_window = False

    def _finish_window(self, first_sample, over_throughput: bool = False) -> None:
        """Measure the window, apply F-049/F-050, and re-select under F-053.

        Order matters and is deliberate:

          1. measure this thread's CPU over the window (C_cpu)
          2. take the latency as the p95 of what was actually observed
          3. apply F-049: over budget or past tau_2 closes the window with
             Loss = bottom and Retry = 0, and sets `_cut_off_this_window` so the
             loop sleeps rather than re-reading
          4. score the candidate with F-052 and record its metrics
          5. run F-053 over the bounded set with everything measured so far
        """
        second_sample = reader_budget.sample(self._tid)
        decision = reader_budget.decide(first_sample, second_sample)
        self._budget = decision

        latency_ns = _percentile(self._window_latencies, 95) if self._window_latencies else 0
        # The log-loss and accuracy the fitness needs. The classifier owns the
        # ground truth, so when it has not reported, the metrics are absent and
        # the candidate is not scored -- selecting on an invented accuracy is the
        # silent default this repository forbids.
        accuracy, log_loss = self._classification_quality()
        if accuracy is None:
            self._last_metrics = None
            self._selection = reader_fitness.Selection(
                ok=False,
                reason="classification accuracy not reported this window",
                considered=len(reader_fitness.CANDIDATES),
            )
            return

        metrics = reader_fitness.CandidateMetrics(
            cpu_ns=decision.cpu_ns,
            latency_ns=latency_ns,
            log_loss=log_loss,
            accuracy=accuracy,
            processed=self._window_processed,
        )
        self._last_metrics = metrics

        # F-049/F-050 on the measured window.
        past_cutoff = (reader_fitness.hard_cutoff(metrics)
                       or not decision.ok)
        if past_cutoff:
            self._cut_off_this_window = True
            self._selection = reader_fitness.Selection(
                ok=False,
                reason=(decision.reason or
                        f"latency {latency_ns}ns past cutoff "
                        f"{config.READER_LATENCY_CUTOFF_NS}ns"),
                considered=len(reader_fitness.CANDIDATES),
            )
            return

        if over_throughput:
            # F-046 closed the window. That is a cap, not a failure: the reader did
            # its bounded work and the excess was dropped. Record it and continue.
            self._cut_off_this_window = False

        # Score every candidate measured so far, then re-select.
        self._measured[self._candidate] = metrics
        self._selection = reader_fitness.select(
            reader_fitness.Workload(events_per_window=self._window_processed),
            metrics=self._measured,
        )
        if self._selection.ok and self._selection.candidate is not None:
            self._candidate = self._selection.candidate

    def _classification_quality(self) -> tuple[float | None, float]:
        """Accuracy and log-loss for this window, or None when unreported.

        The taxonomy owns the ground truth, and this module does not invent it.
        A reader that reports a fabricated accuracy would select itself into a
        candidate that looks good and classifies badly, which is the failure this
        whole path exists to prevent.
        """
        hook = getattr(self, "on_quality", None)
        if hook is None:
            return None, 0.0
        try:
            result = hook()
        except Exception:
            return None, 0.0
        if result is None:
            return None, 0.0
        accuracy, log_loss = result
        return float(accuracy), float(log_loss)

    def reader_state(self) -> dict:
        """The reader's contribution to the bundle.

        Always returns a dict with a `status`, because `bundle.validate()` rejects
        a `fired` status with no measured CPU and a `not_run` status with no
        reason. Returning an empty dict here would be a silent default.
        """
        if self._selection is None:
            return {
                "status": "not_run",
                "reason": "no window has closed yet",
                "cell": "LG",
            }

        if not self._selection.ok and self._last_metrics is None:
            return {
                "status": "not_run",
                "reason": self._selection.reason or "no candidate selected",
                "cell": "LG",
                "n_max": self._n_max,
            }

        metrics = self._last_metrics
        decision = self._budget
        return {
            "status": "fired" if metrics is not None else "not_run",
            "selected": (self._candidate.describe()
                         if self._candidate is not None else None),
            "cpu_ns": metrics.cpu_ns if metrics else 0,
            "latency_ns": metrics.latency_ns if metrics else 0,
            "log_loss": metrics.log_loss if metrics else 0.0,
            "processed": metrics.processed if metrics else 0,
            "n_max": self._n_max,
            "loss": reader_fitness.loss_of(metrics) if metrics else 0,
            "retry": reader_fitness.retry_of(metrics) if metrics else 0,
            "fraction": decision.fraction if decision else 0.0,
            "budget_ns": config.READER_CPU_BUDGET_NS,
            "cutoff_ns": config.READER_LATENCY_CUTOFF_NS,
            # The reader enforces the budget and the cutoff and does not grow, so
            # it is Lawful Good. Named explicitly rather than defaulted.
            "cell": "LG",
            "reason": "" if self._selection.ok else self._selection.reason,
            "rejected": self._selection.rejected,
        }

    def stop(self):
        self._stop = True
        write(f"{TRACE}/set_event_pid", 0)
        for event in EVENTS:
            write(f"{TRACE}/events/{event}/enable", 0)
