"""Sustained per-thread CPU measurement for the trace reader.

The existing `self_overhead` gate compares the daemon's `RUSAGE_SELF` against
`/proc/stat` over a short interval. That is the right measurement for the
question it asks, and the wrong one for this problem, for two reasons:

  * `RUSAGE_SELF` is the whole daemon. The reader is one thread among several, so
    a reader eating a full core is diluted by every other thread that is idle.

  * A short interval catches a spike and misses a plateau. A reader that settles
    at 90% of a core is invisible to a 50 ms ratio that keeps coming back low,
    because the ratio is recomputed before the reader has had time to show.

This module measures the reader thread specifically, over a sustained window, and
turns that into the F-049/F-050 decision. `C_cpu(a) > H_reader` means the window
is over budget: the read is discarded irreversibly and there is no retry, which
is why `pause_until_next_window` sleeps to the next window boundary instead of
looping.

Source order, and nothing else
------------------------------

    C_cpu(a) = schedstat.runtime_ns(a)          if readable
             = CLOCK_THREAD_CPUTIME_ID          if tid == current_tid
             = bottom, with a reason            otherwise

`/proc/self/task/<tid>/schedstat` field 0 is the thread's time on cpu in
nanoseconds. `CLOCK_THREAD_CPUTIME_ID` is also nanoseconds, and is exact, but it
can only be read for the *calling* thread: asking for another thread's clock is
not something the kernel exposes. So it is the second source, and it is used only
when the requested tid is the caller's own.

There is deliberately no third source. This module used to fall back to
`/proc/self/task/<tid>/stat` fields 14 and 15, which are in `USER_HZ` clock
ticks, and quantize the budget to 10 ms per tick. A budget expressed in
nanoseconds cannot be checked against a counter whose resolution is a tick: at
`H_reader = 100 ms` a one-tick error is 10% of the bound, and the row would report
a precision it does not have. A refusal with a reason is the honest answer when
neither nanosecond source is readable.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import config

# `CLOCK_THREAD_CPUTIME_ID` is not present on every platform `time` supports.
# Its absence is not an error: it means the thread-clock source is unavailable and
# `sample` refuses rather than substituting a tick counter.
_THREAD_CLOCK = getattr(time, "CLOCK_THREAD_CPUTIME_ID", None)


@dataclass
class ThreadSample:
    """One reading of the reader thread's own CPU time."""

    monotonic_ns: int
    cpu_ns: int
    source: str  # "schedstat" or "thread_clock"


@dataclass
class BudgetDecision:
    """The gate's verdict for one window.

    `loss` is F-049's `Loss(a)`: the `BOTTOM` sentinel or `0`. `retry` is F-050's
    `Retry(a)`, identically 0. `ok` is the gate, and `reason` is why it closed
    when it did.
    """

    ok: bool
    cpu_ns: int
    budget_ns: int
    window_s: float
    loss: object = 0
    retry: int = 0
    reason: str = ""
    source: str = ""

    @property
    def fraction(self) -> float:
        """CPU as a fraction of one core over the window."""
        if self.window_s <= 0:
            return 0.0
        return (self.cpu_ns / 1e9) / self.window_s

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "cpu_ns": self.cpu_ns,
            "budget_ns": self.budget_ns,
            "window_s": round(self.window_s, 3),
            "fraction": round(self.fraction, 4),
            "loss": self.loss,
            "retry": self.retry,
            "source": self.source,
            "reason": self.reason,
        }


def _read_schedstat(tid: int) -> int | None:
    """Time on cpu for one thread, in nanoseconds, from `schedstat`."""
    try:
        with open(f"/proc/self/task/{tid}/schedstat", "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    parts = raw.split()
    if not parts:
        return None
    try:
        return int(parts[0])
    except ValueError:
        return None


def _read_thread_clock() -> int | None:
    """The calling thread's CPU time in nanoseconds, from its own clock.

    `CLOCK_THREAD_CPUTIME_ID` counts only the calling thread, which is why this is
    only valid for `tid == current_tid`. Returns None when the platform has no
    such clock, so the caller refuses instead of inventing a number.
    """
    if _THREAD_CLOCK is None:
        return None
    try:
        return time.clock_gettime_ns(_THREAD_CLOCK)
    except (OSError, ValueError):
        return None


def _current_tid() -> int:
    """The calling thread's tid.

    `os.gettid` exists on Linux in 3.13+; `threading.get_native_id` is the
    portable spelling and returns the kernel tid on Linux. Falling back to the pid
    is wrong for a non-main thread but keeps this from raising, and a wrong tid
    yields an unreadable file rather than a wrong number.
    """
    try:
        return os.gettid()  # type: ignore[attr-defined]
    except AttributeError:
        pass
    try:
        import threading
        return threading.get_native_id()
    except Exception:  # pragma: no cover - defensive
        return os.getpid()


def sample(tid: int | None = None) -> ThreadSample | None:
    """Read the reader thread's CPU time now, or None when unreadable.

        sample(tid) = schedstat.runtime_ns(tid)   if readable
                    = thread_clock()              if tid == current_tid
                    = bottom                      otherwise
    """
    if tid is None:
        tid = config.READER_THREAD_TID or _current_tid()

    sched = _read_schedstat(tid)
    if sched is not None:
        return ThreadSample(time.monotonic_ns(), sched, "schedstat")

    # The thread clock only exists for the caller. Reading it while asking about a
    # different thread would return the caller's CPU time under another thread's
    # name, which is a wrong number rather than a refusal.
    if tid == _current_tid():
        clock = _read_thread_clock()
        if clock is not None:
            return ThreadSample(time.monotonic_ns(), clock, "thread_clock")

    return None


def decide(first: ThreadSample | None,
           second: ThreadSample | None,
           budget_ns: int | None = None) -> BudgetDecision:
    """Turn two samples into the F-049/F-050 verdict for the window between them.

    Both samples absent, or the second before the first, is not a pass: an
    unmeasured window cannot be certified under budget. It closes with a reason
    and the gate reads `not_run`, which is the honest answer and the one the
    release claim depends on.
    """
    if budget_ns is None:
        budget_ns = config.READER_CPU_BUDGET_NS

    if first is None or second is None:
        return BudgetDecision(
            ok=False, cpu_ns=0, budget_ns=budget_ns, window_s=0.0,
            reason="reader thread CPU time unreadable: no schedstat and no "
                   "thread clock for this tid",
        )

    elapsed_ns = second.monotonic_ns - first.monotonic_ns
    if elapsed_ns <= 0:
        return BudgetDecision(
            ok=False, cpu_ns=0, budget_ns=budget_ns, window_s=0.0,
            reason="window has no duration",
        )

    cpu_ns = max(0, second.cpu_ns - first.cpu_ns)
    window_s = elapsed_ns / 1e9
    source = second.source

    # The budget is a rate -- `H_reader` is "0.1 core-seconds", meaning 0.1 s of CPU
    # per second of wall time -- but `cpu_ns` is a total accumulated over the whole
    # window. Comparing them directly is comparing a total against a rate, and it
    # reports an overrun whenever the window is longer than one second.
    #
    # Measured: a 2 s window at 19% of a core accumulates 387 ms of CPU, which
    # against a 100 ms budget reads as 387% over. The reader was inside its bound
    # the whole time. Scaling the budget by the window is what makes the comparison
    # the same kind of quantity on both sides.
    window_budget_ns = int(budget_ns * window_s)

    if cpu_ns > window_budget_ns:
        # F-049: Loss(a) = bottom. F-050: Retry(a) = 0. The caller must not
        # re-run this candidate inside the same window.
        return BudgetDecision(
            ok=False, cpu_ns=cpu_ns, budget_ns=window_budget_ns, window_s=window_s,
            loss="\u22a5", retry=0, source=source,
            reason=(f"reader used {cpu_ns}ns CPU over {window_s:.2f}s, "
                    f"budget {window_budget_ns}ns "
                    f"({budget_ns}ns/s x {window_s:.2f}s)"),
        )

    return BudgetDecision(
        ok=True, cpu_ns=cpu_ns, budget_ns=window_budget_ns, window_s=window_s,
        loss=0, retry=0, source=source, reason="",
    )


def pause_until_next_window(started_ns: int,
                            window_s: float | None = None) -> float:
    """Sleep out the rest of this window. Returns the seconds actually slept.

    This is the mechanism behind F-050's zero retry. After a cutoff the reader
    must not go round again inside the same window, because doing so would spend
    the next window's budget on the current window's failure and the measurement
    would never settle. Sleeping to the boundary is what makes the next
    measurement independent of the last one.

    A window already past its end sleeps zero rather than a negative duration.
    """
    if window_s is None:
        window_s = config.READER_WINDOW_S
    remaining = (started_ns + int(window_s * 1e9) - time.monotonic_ns()) / 1e9
    if remaining <= 0:
        return 0.0
    time.sleep(remaining)
    return remaining


def probe() -> dict:
    """Which nanosecond source is readable here, without measuring a window.

    Reported so a gate row can say `refused` with a named cause instead of
    silently recording a zero.
    """
    tid = config.READER_THREAD_TID or _current_tid()
    sched = _read_schedstat(tid)
    clock = _read_thread_clock() if tid == _current_tid() else None
    source = "schedstat" if sched is not None else (
        "thread_clock" if clock is not None else "")
    return {
        "available": sched is not None or clock is not None,
        "source": source,
        "tid": tid,
        "thread_clock_present": _THREAD_CLOCK is not None,
        "reason": "" if source else (
            f"no schedstat at /proc/self/task/{tid}/schedstat and "
            f"CLOCK_THREAD_CPUTIME_ID is {'unreadable' if _THREAD_CLOCK else 'absent'}"
        ),
    }
