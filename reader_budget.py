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

The source is `/proc/self/task/<tid>/stat` fields 14 and 15 (utime, stime) in
clock ticks, plus `schedstat` field 0 (time on cpu, in nanoseconds) when the file
is readable. `schedstat` is preferred where available because it is already in
nanoseconds and does not depend on `CLK_TCK`; the tick fields are the fallback
because they are always present.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import config

# `_SC_CLK_TCK`, read once. `os.sysconf` can raise on an unusual platform, and a
# budget module that dies at import is worse than one that assumes the Linux
# default of 100.
try:
    _TICKS_PER_S = os.sysconf("SC_CLK_TCK")
except (ValueError, OSError):
    _TICKS_PER_S = 100


@dataclass
class ThreadSample:
    """One reading of the reader thread's own CPU time."""

    monotonic_ns: int
    cpu_ns: int
    source: str  # "schedstat" or "proc_stat"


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
            "reason": self.reason,
        }


def _read_proc_stat(tid: int) -> int | None:
    """`utime + stime` for one thread, in nanoseconds.

    The comm field can contain spaces and parentheses, so the split starts after
    the last `)`. Fields are 1-indexed in proc(5); after that split, index 11 is
    utime and 12 is stime.
    """
    try:
        with open(f"/proc/self/task/{tid}/stat", "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    close = raw.rfind(b")")
    if close < 0:
        return None
    fields = raw[close + 1:].split()
    if len(fields) < 13:
        return None
    try:
        utime = int(fields[11])
        stime = int(fields[12])
    except (ValueError, IndexError):
        return None
    return int((utime + stime) * (1e9 / _TICKS_PER_S))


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


def sample(tid: int | None = None) -> ThreadSample | None:
    """Read the reader thread's CPU time now, or None when unreadable."""
    if tid is None:
        tid = config.READER_THREAD_TID or _current_tid()
    sched = _read_schedstat(tid)
    if sched is not None:
        return ThreadSample(time.monotonic_ns(), sched, "schedstat")
    ticks = _read_proc_stat(tid)
    if ticks is not None:
        return ThreadSample(time.monotonic_ns(), ticks, "proc_stat")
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
            reason="reader thread CPU time unreadable",
        )

    elapsed_ns = second.monotonic_ns - first.monotonic_ns
    if elapsed_ns <= 0:
        return BudgetDecision(
            ok=False, cpu_ns=0, budget_ns=budget_ns, window_s=0.0,
            reason="window has no duration",
        )

    cpu_ns = max(0, second.cpu_ns - first.cpu_ns)
    window_s = elapsed_ns / 1e9

    if cpu_ns > budget_ns:
        # F-049: Loss(a) = bottom. F-050: Retry(a) = 0. The caller must not
        # re-run this candidate inside the same window.
        return BudgetDecision(
            ok=False, cpu_ns=cpu_ns, budget_ns=budget_ns, window_s=window_s,
            loss="\u22a5", retry=0,
            reason=(f"reader used {cpu_ns}ns CPU over {window_s:.2f}s, "
                    f"budget {budget_ns}ns"),
        )

    return BudgetDecision(
        ok=True, cpu_ns=cpu_ns, budget_ns=budget_ns, window_s=window_s,
        loss=0, retry=0, reason="",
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
