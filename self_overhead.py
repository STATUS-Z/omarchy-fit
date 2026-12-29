"""Self-overhead: the observer must not become the observed problem.

A daemon that measures the machine while consuming it is reporting on a system it
has changed. The model bounds that:

    self_overhead_t = cpu_usage_daemon(t) / cpu_usage_total(t)
    Gate_self       = 1  <=>  self_overhead_t <= epsilon_self

Both terms are measured, not estimated. The daemon's own CPU time is a nanosecond
sum over its threads' `schedstat`:

    daemon_ns = sum over tid in /proc/self/task of schedstat.runtime_ns(tid)

The machine's total comes from `/proc/stat` — the same numbers `top` shows, so a
reader can check the ratio by hand.

The numerator is nanosecond-native on purpose. It used to be `/proc/self/stat`
fields 14 and 15, which are `utime` and `stime` in `USER_HZ` ticks; at the usual
100 Hz that rounds every reading to 10 ms. The denominator is still tick-sourced,
and that asymmetry is fine because it is a denominator: a tick there scales both
sides of a long interval rather than quantizing the quantity the bound is compared
against.

There is one subtlety that makes a naive ratio wrong. `/proc/stat` reports jiffies
since boot, and the daemon's `schedstat` sum reports time since *its* start.
Dividing the two gives a lifetime average that hides a daemon that has recently
become expensive. The ratio here is computed over an interval: two samples,
differenced. That is the number that would catch a regression.

A machine with more than one CPU needs the denominator scaled by the CPU count, or
the daemon looks half as expensive as it is on a two-core box. `/proc/stat`'s
aggregate line is already summed over CPUs, so it is in CPU-seconds and needs no
scaling — which is exactly the detail that is easy to get backwards.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import config


@dataclass
class Sample:
    """One pair of readings, taken at the same moment."""

    wall: float
    daemon_ns: int
    total_s: float


@dataclass
class Overhead:
    """The measured ratio, or the reason it is not available."""

    ok: bool
    ratio: float = 0.0
    daemon_s: float = 0.0
    total_s: float = 0.0
    interval_s: float = 0.0
    cpus: int = 0
    reason: str = ""
    source: str = ""

    def gate(self) -> bool:
        """`Gate_self`: inside the bound.

        An unmeasurable ratio does not pass. The gate is about the daemon proving
        it is cheap, and a daemon that cannot prove it has not proved it; the
        bundle records the reason so the row is still explainable.
        """
        return bool(self.ok and self.ratio <= config.SELF_OVERHEAD_MAX)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "ratio": round(self.ratio, 6),
            "daemon_s": round(self.daemon_s, 6),
            "total_s": round(self.total_s, 6),
            "interval_s": round(self.interval_s, 3),
            "cpus": self.cpus,
            "bound": config.SELF_OVERHEAD_MAX,
            "gate": self.gate(),
            "source": self.source,
            "reason": self.reason,
        }


def _daemon_ns() -> int | None:
    """This process's CPU time in nanoseconds, summed over its threads.

    `daemon_ns = sum over tid in /proc/self/task of schedstat.runtime_ns(tid)`

    Summing per-thread `schedstat` field 0 rather than reading `/proc/self/stat`
    fields 14 and 15 is what keeps the numerator nanosecond-native. Those two
    fields are `utime` and `stime` in `USER_HZ` ticks, so on the usual 100 Hz
    kernel every reading is rounded to 10 ms. A ratio whose numerator moves in
    10 ms steps and whose denominator moves in the same steps reports a resolution
    it does not have.

    Returns None, not zero, when the task directory or every `schedstat` is
    unreadable. Zero would read as "the daemon used no CPU", which is a claim; None
    is the absence of one, and `measure` turns it into a refusal with a reason.
    """
    try:
        tids = os.listdir("/proc/self/task")
    except OSError:
        return None

    total = 0
    readable = 0
    for tid in tids:
        try:
            with open(f"/proc/self/task/{tid}/schedstat", "rb") as handle:
                parts = handle.read().split()
            if not parts:
                continue
            total += int(parts[0])
            readable += 1
        except (OSError, ValueError):
            # A thread can exit between the listdir and the read. That is a
            # missing sample, not a failure: the remaining threads still sum to a
            # real number, and `readable` records how many contributed.
            continue

    return total if readable else None


def _total_seconds() -> tuple[float, str]:
    """Total CPU time used by the machine, in seconds, from `/proc/stat`.

    Sums every field of the aggregate `cpu` line except `guest`, which the kernel
    already accounts inside `user` and `nice` — adding it would double-count.
    """
    try:
        with open("/proc/stat", encoding="utf-8") as handle:
            line = handle.readline()
    except OSError as exc:
        return 0.0, f"could not read /proc/stat: {exc}"

    parts = line.split()
    if not parts or parts[0] != "cpu":
        return 0.0, (
            "/proc/stat did not start with an aggregate cpu line: "
            f"{line.strip()[:60]!r}"
        )

    try:
        values = [int(v) for v in parts[1:]]
    except ValueError as exc:
        return 0.0, f"/proc/stat aggregate line was not numeric: {exc}"

    # user nice system idle iowait irq softirq steal guest guest_nice
    keep = values[:8]
    if not keep:
        return 0.0, "/proc/stat aggregate line had no fields"

    ticks = sum(keep)
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        hz = 100
    return ticks / float(hz), ""


def _sample() -> Sample | None:
    total, problem = _total_seconds()
    if problem:
        return None
    daemon_ns = _daemon_ns()
    if daemon_ns is None:
        return None
    return Sample(wall=time.monotonic(), daemon_ns=daemon_ns, total_s=total)


def measure(interval_s: float = 0.0) -> Overhead:
    """Measure the daemon's share of machine CPU.

    The numerator is a nanosecond sum over the daemon's threads; the denominator
    is `/proc/stat`, which is tick-sourced. That asymmetry is deliberate and
    bounded: `/proc/stat` is a ratio *denominator*, so a tick of quantization there
    scales both sides of a long interval and does not become a budget unit. The
    numerator is what the bound is compared against, so it must not be quantized.

    With `interval_s` at zero the counters are read once and used as differences
    from process start: the daemon's `schedstat` sum begins at zero, and
    `/proc/stat` since boot is the machine's whole life, so the ratio is the
    lifetime average. That is cheap enough for every tick and is what the bundle
    records.

    A positive interval takes two samples and differences them, which gives the
    current ratio and is what a gate run should use. The wait is inside a
    measurement, not a delay used to sequence anything: a rate needs two points
    separated in time to exist at all.
    """
    cpus = os.cpu_count() or 1
    first = _sample()
    if first is None:
        _total, problem = _total_seconds()
        daemon_ns = _daemon_ns()
        if not problem and daemon_ns is None:
            problem = ("no readable /proc/self/task/*/schedstat; the numerator "
                       "would be a guess")
        return Overhead(
            ok=False, reason=problem or "could not sample the daemon", cpus=cpus
        )

    if interval_s > 0:
        time.sleep(interval_s)
        second = _sample()
        if second is None:
            return Overhead(
                ok=False,
                reason="could not take the second sample",
                cpus=cpus,
            )
        daemon_ns = second.daemon_ns - first.daemon_ns
        total_s = second.total_s - first.total_s
        interval = second.wall - first.wall
    else:
        daemon_ns = first.daemon_ns
        total_s = first.total_s
        interval = first.wall

    # The division happens once, here, so the stored value is seconds and every
    # consumer reads the same unit.
    daemon_s = daemon_ns / 1e9

    if total_s <= 0:
        return Overhead(
            ok=False,
            daemon_s=daemon_s,
            total_s=total_s,
            interval_s=interval,
            cpus=cpus,
            reason="machine CPU total did not advance; ratio is undefined",
        )

    return Overhead(
        ok=True,
        ratio=daemon_s / total_s,
        daemon_s=daemon_s,
        total_s=total_s,
        interval_s=interval,
        cpus=cpus,
        source="schedstat_sum",
    )


def probe() -> dict:
    """Whether the ratio can be measured here, without measuring it."""
    total, problem = _total_seconds()
    daemon_ns = _daemon_ns()
    if not problem and daemon_ns is None:
        problem = ("no readable /proc/self/task/*/schedstat; the numerator "
                   "would be a guess")
    return {
        "available": not problem,
        "reason": problem,
        "cpus": os.cpu_count() or 1,
        "bound": config.SELF_OVERHEAD_MAX,
        "total_s": round(total, 3) if not problem else None,
        "daemon_ns": daemon_ns,
        "numerator": "schedstat_sum",
    }
