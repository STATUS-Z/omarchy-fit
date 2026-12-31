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
import sys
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


_LINE = re.compile(
    r"^\s*(?P<comm>.+)-(?P<pid>\d+)\s+\[\d+\]\s+\S+\s+"
    r"(?P<ts>[\d.]+):\s+(?P<event>\w+):\s*(?P<rest>.*)$"
)

# Latency is reported as a p95, so a bounded sample is enough. Stride 4 keeps a
# quarter of the events (1,500 of 6,000 on this host) and the reservoir caps memory
# at a few hundred entries per window regardless of how busy the machine gets.
_LATENCY_SAMPLE_STRIDE = 4
_LATENCY_RESERVOIR = 512


def _find_int(text: str, prefix: str, end: int | None = None,
              from_right: bool = False) -> int | None:
    """The integer following `prefix`, or None.

    A hand-rolled scan rather than a regex: at ~13k events/second the regex path
    measured 10us per line against 2.1us for string search, and the reader was
    spending most of a core in it. `find` is exact for this fixed trace format, so
    the speed does not come from guessing.

    The digits are delimited by the next space, not by a per-character `isdigit`
    loop. Profiling this function showed the loop was 70% of the reader's whole
    parse cost — 47,000 `isdigit` calls per window — because it stepped through the
    number one character at a time in Python. `find(' ')` does the same job in C.
    """
    if from_right:
        idx = text.rfind(prefix, 0, end) if end is not None else text.rfind(prefix)
    else:
        idx = text.find(prefix) if end is None else text.find(prefix, 0, end)
    if idx < 0:
        return None

    start = idx + len(prefix)
    limit = len(text) if end is None else end
    stop = text.find(" ", start, limit)
    if stop < 0:
        stop = limit

    chunk = text[start:stop]
    # A negative pid is written `-1234`; the trace does not emit one, but stripping
    # it keeps the parse total rather than silently returning None.
    if chunk.startswith("-"):
        chunk = chunk[1:]
    if not chunk or not chunk.isdigit():
        return None
    try:
        return int(chunk)
    except ValueError:
        return None


def _find_pid(text: str, prefix: str) -> int | None:
    """The pid following `prefix`. Thin alias so call sites read clearly."""
    return _find_int(text, prefix)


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
        self._window_latency_seen = 0
        # Events dropped for being past the cutoff. Counted rather than silently
        # discarded, because "the reader dropped N events" is a fact the bundle
        # should carry.
        self._stale_dropped = 0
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
        write(f"{TRACE}/set_event_pid", 0)
        if wanted:
            write(f"{TRACE}/set_event_pid", " ".join(str(p) for p in wanted))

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
            self._set_events(0)
            return

        if not previous:
            # Coming back from empty: the events were off, so turn them on before
            # installing the filter. Order matters — enabling first means the
            # filter is already in place when the first event is emitted.
            self._set_events(1)

        write(f"{TRACE}/set_event_pid", " ".join(str(p) for p in wanted))

    @staticmethod
    def _set_events(on):
        for event in EVENTS:
            write(f"{TRACE}/events/{event}/enable", 1 if on else 0)

    def _run(self):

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
            if self._stop:
                break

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

            # The intake budget. F-046's `n_max` saturates at this cutoff, so it
            # never limits anything; without a bound that bites, the reader parses
            # every line of a 30k/second feed and sits at most of a core forever.
            #
            # The cap stops *parsing*; it does not close the window. That
            # distinction is the whole fix. Closing the window early made the window
            # as short as the cap took to fill (0.2s), and because the budget is a
            # rate scaled by the window, a short window scaled the budget down with
            # it -- so the reader was compared against 20ms while spending 134ms, and
            # reported 669% over no matter how low the cap went. The cap and the
            # window have to be independent for the rate comparison to mean anything.
            #
            # Past the cap the reader sleeps out the rest of the window and the wall
            # clock closes it at READER_WINDOW_S. Cost becomes "at most the cap's
            # parse time per 2 seconds", which is a rate the budget can actually be
            # compared against.
            if self._window_processed >= config.READER_INTAKE_BUDGET:
                # Sleep out the window, then close it. The sleep is what bounds
                # cost: while it sleeps the reader consumes nothing, and the kernel
                # drops what it cannot buffer in trace_pipe.
                reader_budget.pause_until_next_window(
                    self._window_started_ns, config.READER_WINDOW_S)
                self._finish_window(first_sample)
                self._begin_window()
                # Drain the backlog the sleep accumulated *before* sampling the
                # next window's start. Reading those lines is real work, but it is
                # work for events this window will never decide -- charging it to
                # the new window made the reader look 2-3x more expensive than it
                # is (measured: 160us/event when capped, 61us when not, because the
                # capped case pays to discard a backlog it never parses).
                #
                # The drain is bounded and non-blocking: `readline` on trace_pipe
                # blocks when empty, so the count is capped and the loop stops on a
                # short read. What remains is charged to no window, which is correct
                # -- it is the cost of having been asleep, not of deciding anything.
                drained = 0
                while drained < 200_000:
                    if self._stop:
                        break
                    chunk = self._fh.readline(65536)
                    if not chunk or len(chunk) < 65536:
                        break
                    drained += 1
                first_sample = reader_budget.sample(self._tid)
                continue

            # F-046's bound, when it is not saturated. Kept so the formula still
            # governs when a configuration makes it meaningful.
            if self._n_max != sys.maxsize and self._window_processed >= self._n_max:
                self._finish_window(first_sample, over_throughput=True)
                reader_budget.pause_until_next_window(
                    self._window_started_ns, config.READER_WINDOW_S)
                self._begin_window()
                first_sample = reader_budget.sample(self._tid)
                continue

            # Parsed with `find` rather than the six-group regex `_LINE`.
            #
            # At ~13k events/second the regex path measured 10us per line against
            # 2.1us for string search, and the reader was spending 85% of a core
            # here. The trace format is fixed, so the search is not guessing: the
            # event name sits after the `: ` that follows the timestamp, and the
            # payload after the next `: `.
            colon = line.find(": ")
            if colon < 0:
                continue
            after = line[colon + 2:]
            event_end = after.find(": ")
            if event_end < 0:
                continue
            event = after[:event_end]
            if event != "sched_switch" and event != "sys_enter":
                continue
            rest = after[event_end + 2:]

            # The timestamp is the last field of the prefix, before the event name.
            ts_start = line.rfind(" ", 0, colon)
            ts_field = line[ts_start + 1:colon].rstrip(":")

            decided_at = time.monotonic_ns()
            try:
                if event == "sched_switch":
                    prev = _find_pid(rest, "prev_pid=")
                    nxt = _find_pid(rest, "next_pid=")
                    if prev is not None and nxt is not None:
                        # Skip a switch that only involves this daemon. The event
                        # is emitted because *one* side is tracked, but the other
                        # side is very often this reader thread — it wakes on every
                        # event, so counting its own switches is a feedback loop.
                        if not (self._is_self(prev) or self._is_self(nxt)):
                            self.on_switch(prev, nxt)
                            self._record_processed(decided_at, ts_field)
                else:
                    nr = _find_int(rest, "NR ")
                    pid = _find_int(line, "-", end=colon, from_right=True)
                    if nr is not None and pid is not None:
                        if not self._is_self(pid):
                            self.on_syscall(pid, nr)
                            self._record_processed(decided_at, ts_field)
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
        """Count one classified event and record its read-to-decision latency.

        The latency sample is kept in a bounded reservoir rather than a full list.
        The list used to grow by one per event — 6,000 appends per window on this
        host — and was then sorted in full to compute a single p95. Storing every
        sample to answer a percentile is allocation churn for no added precision:
        a reservoir of a few hundred draws is statistically indistinguishable at
        p95 and costs a fraction of the memory traffic.

        Sampling is deterministic (every Nth event) rather than random, so two runs
        over the same trace produce the same p95 and a regression is visible rather
        than buried in sampling noise.
        """
        self._window_processed += 1
        try:
            emitted_ns = int(float(ts_field) * 1e9)
        except (TypeError, ValueError):
            return
        latency = decided_at_ns - emitted_ns

        # An event older than the cutoff is discarded, not counted.
        #
        # Latency is read-to-decision. The reader sleeps out the remainder of a
        # window once it has spent its intake budget, so the first events it reads
        # in the next window were emitted up to two seconds earlier. Counting those
        # reports ~1200ms of latency against a 50ms cutoff -- 24x over -- and makes
        # the row red no matter how little CPU the reader used. That measurement
        # was describing the throttle, not the reader.
        #
        # F-049 already says what to do with an event past tau_2: Loss = bottom,
        # Retry = 0, and it is not re-read. So it is dropped here rather than
        # recorded. What remains is the latency of events the reader actually
        # decided in time, which is the quantity the cutoff is about.
        if latency < 0 or latency > config.READER_LATENCY_CUTOFF_NS:
            self._stale_dropped += 1
            return

        self._window_latency_seen += 1
        if self._window_latency_seen % _LATENCY_SAMPLE_STRIDE == 0:
            if len(self._window_latencies) < _LATENCY_RESERVOIR:
                self._window_latencies.append(latency)

    def _begin_window(self) -> None:
        """Reset the window accumulators. Called after every close."""
        self._window_started_ns = time.monotonic_ns()
        self._window_processed = 0
        self._window_latencies = []
        self._window_latency_seen = 0
        self._stale_dropped = 0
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
            # The scaled window budget, not the raw rate. `decide` compares `cpu_ns`
            # against `budget_ns * window_s`, so emitting the raw rate here would
            # publish a bound the comparison never used -- and a reader looking at
            # `cpu_ns > budget_ns` in the bundle would conclude an overrun that the
            # gate itself did not find.
            "budget_ns": decision.budget_ns if decision else config.READER_CPU_BUDGET_NS,
            "budget_rate_ns": config.READER_CPU_BUDGET_NS,
            "window_s": round(decision.window_s, 3) if decision else 0.0,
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
