"""Self-overhead: the observer must not become the observed problem.

A daemon that measures the machine while consuming it is reporting on a system it
has changed. The model bounds that:

    self_overhead_t = cpu_usage_daemon(t) / cpu_usage_total(t)
    Gate_self       = 1  <=>  self_overhead_t <= epsilon_self

Both terms are measured, not estimated. The daemon's own CPU time comes from its
`RUSAGE_SELF`, and the machine's total comes from `/proc/stat` — the same numbers
`top` shows, so a reader can check the ratio by hand.

There is one subtlety that makes a naive ratio wrong. `/proc/stat` reports jiffies
since boot, and the daemon's `RUSAGE_SELF` reports time since *its* start. Dividing
the two gives a lifetime average that hides a daemon that has recently become
expensive. The ratio here is computed over an interval: two samples, differenced.
That is the number that would catch a regression.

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
    daemon_s: float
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
            "reason": self.reason,
        }


def _daemon_seconds() -> float:
    """This process's CPU time in seconds.

    Read from `/proc/self/stat` rather than the stdlib `resource` module, because
    this repository ships a module named `resource.py` and the script directory is
    first on `sys.path` — so `import resource` here resolves to the repository's
    own provider module and `getrusage` does not exist on it. Reading the
    procfs entry avoids the shadowing entirely and needs no import.

    Fields 14 and 15 of `/proc/self/stat` are `utime` and `stime` in clock ticks.
    The comm field can contain spaces and parentheses, so the line is split after
    its closing parenthesis rather than on whitespace from the start.
    """
    try:
        with open("/proc/self/stat", encoding="utf-8") as handle:
            raw = handle.read()
    except OSError:
        return 0.0

    try:
        tail = raw[raw.rindex(")") + 2:].split()
        utime, stime = int(tail[11]), int(tail[12])
    except (ValueError, IndexError):
        return 0.0

    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        hz = 100
    return (utime + stime) / float(hz)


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
    return Sample(wall=time.monotonic(), daemon_s=_daemon_seconds(), total_s=total)


def measure(interval_s: float = 0.0) -> Overhead:
    """Measure the daemon's share of machine CPU.

    With `interval_s` at zero the counters are read once and used as differences
    from process start: `RUSAGE_SELF` begins at zero, and `/proc/stat` since boot
    is the machine's whole life, so the ratio is the lifetime average. That is
    cheap enough for every tick and is what the bundle records.

    A positive interval takes two samples and differences them, which gives the
    current ratio and is what a gate run should use. The wait is inside a
    measurement, not a delay used to sequence anything: a rate needs two points
    separated in time to exist at all.
    """
    cpus = os.cpu_count() or 1
    first = _sample()
    if first is None:
        _total, problem = _total_seconds()
        return Overhead(
            ok=False, reason=problem or "could not sample /proc/stat", cpus=cpus
        )

    if interval_s > 0:
        time.sleep(interval_s)
        second = _sample()
        if second is None:
            return Overhead(
                ok=False,
                reason="could not take the second /proc/stat sample",
                cpus=cpus,
            )
        daemon_s = second.daemon_s - first.daemon_s
        total_s = second.total_s - first.total_s
        interval = second.wall - first.wall
    else:
        daemon_s = first.daemon_s
        total_s = first.total_s
        interval = first.wall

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
    )


def probe() -> dict:
    """Whether the ratio can be measured here, without measuring it."""
    total, problem = _total_seconds()
    return {
        "available": not problem,
        "reason": problem,
        "cpus": os.cpu_count() or 1,
        "bound": config.SELF_OVERHEAD_MAX,
        "total_s": round(total, 3) if not problem else None,
    }
