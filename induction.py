"""Induction: perturb inside a bounded child cgroup and measure what it costs.

The structural checks in `verify.py` prove the modules are internally consistent.
They cannot prove the configured structure holds *behaviourally*. This module is
how that second claim gets evidence: squeeze `cpu.max` and `memory.max` in an
isolated child cgroup, run a bounded workload, and read the latency distribution
and deadline misses that result.

Three safety rules are not negotiable, because this is the only module in the
repository that deliberately makes the machine slow:

  1. The stressor runs in a **child** cgroup with its own limits. It never writes
     limits to the root cgroup, which would throttle the whole session.
  2. Every run has a hard duration cap and a watchdog. A sampler that stalls
     aborts the run instead of hanging.
  3. `plan()` describes what a run would do without doing it, and `measure()`
     refuses to run without explicit permission.

Measured, never invented: a run that cannot read `cpu.pressure` reports that it
could not, and the sample says so. The fitness function in `nas.py` reads these
samples, so a fabricated number here would poison the whole outer loop.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field

import config

CG_ROOT = "/sys/fs/cgroup"
# A dedicated parent for induction runs, so the child can be cleaned up as a unit
# and so the limits never touch the session's own cgroups.
INDUCTION_PARENT = os.path.join(CG_ROOT, "omarchy-fit-induction")


class InductionRefused(Exception):
    """The harness will not run, and says why."""


@dataclass
class LatencySample:
    """One bounded perturbation run.

    `ok` is False when the run could not produce a trustworthy measurement. The
    numeric fields are then zero rather than guessed, and `problem` says what
    went wrong, so a caller can tell "measured zero misses" from "did not
    measure".
    """

    profile: str = ""
    p50_ns: int = 0
    p95_ns: int = 0
    p99_ns: int = 0
    max_ns: int = 0
    misses: int = 0
    duration_s: float = 0.0
    samples: int = 0
    ok: bool = False
    problem: str = ""
    notes: list[str] = field(default_factory=list)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()


def _write(path: str, value: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(value)


def pressure_available() -> bool:
    """Whether the kernel exposes cgroup v2 pressure stall information."""
    return os.path.exists(os.path.join(CG_ROOT, "cpu.pressure"))


def plan(cpu_max: str = config.INDUCTION_CPU_MAX,
         mem_max: int = config.INDUCTION_MEM_MAX,
         seconds: float = 5.0) -> dict:
    """Describe a run without performing it.

    This is what `--dry-run` prints and what the invariant I5 checks. It reads
    the current limits so the description is about this machine, not an ideal.
    """
    root_cpu = ""
    root_mem = ""
    try:
        root_cpu = _read(os.path.join(CG_ROOT, "cpu.max"))
    except OSError:
        pass
    try:
        root_mem = _read(os.path.join(CG_ROOT, "memory.max"))
    except OSError:
        pass

    return {
        "parent": INDUCTION_PARENT,
        "child": os.path.join(INDUCTION_PARENT, "run"),
        "cpu_max": cpu_max,
        "memory_max": mem_max,
        "seconds": min(seconds, config.INDUCTION_MAX_SECONDS),
        "hard_cap_s": config.INDUCTION_MAX_SECONDS,
        "watchdog_s": config.INDUCTION_WATCHDOG_SECONDS,
        "pressure_available": pressure_available(),
        "root_cpu_max": root_cpu,
        "root_memory_max": root_mem,
        "isolated": True,
        "note": "limits are written to a child cgroup, never to the root cgroup",
    }


def _percentile(sorted_values: list[int], fraction: float) -> int:
    if not sorted_values:
        return 0
    index = int(round(fraction * (len(sorted_values) - 1)))
    return sorted_values[max(0, min(index, len(sorted_values) - 1))]


def measure(
    profile: str = "default",
    cpu_max: str = config.INDUCTION_CPU_MAX,
    mem_max: int = config.INDUCTION_MEM_MAX,
    seconds: float = 5.0,
    deadline_ns: int = config.T2_NS,
    allow: bool = False,
) -> LatencySample:
    """Run one bounded perturbation and return the measured latency distribution.

    `allow` must be True. The default refuses, because a caller that forgot to
    think about it should not be able to make the machine slow by accident.

    The workload is a busy loop in a child cgroup pinned to the configured
    `cpu.max`. Latency is sampled by a parent process that sleeps a fixed
    interval and records how late it wakes: that is the coherence latency a
    deadline task would experience under this contention.
    """
    sample = LatencySample(profile=profile)

    if not allow:
        raise InductionRefused(
            "measure() requires allow=True; use plan() to inspect a run first"
        )
    if seconds <= 0 or seconds > config.INDUCTION_MAX_SECONDS:
        raise InductionRefused(
            f"seconds must be in (0, {config.INDUCTION_MAX_SECONDS}], got {seconds}"
        )
    if not pressure_available():
        sample.problem = "cgroup v2 pressure information is unavailable"
        return sample

    child = os.path.join(INDUCTION_PARENT, "run")
    started = time.monotonic()
    stressor = None

    try:
        os.makedirs(INDUCTION_PARENT, exist_ok=True)
        # A fresh child each run, so limits from a previous run cannot leak in.
        if os.path.isdir(child):
            try:
                os.rmdir(child)
            except OSError:
                pass
        os.makedirs(child, exist_ok=True)

        _write(os.path.join(INDUCTION_PARENT, "cgroup.subtree_control"), "+cpu +memory")
        _write(os.path.join(child, "cpu.max"), cpu_max)
        _write(os.path.join(child, "memory.max"), str(mem_max))

        readback = _read(os.path.join(child, "cpu.max"))
        if readback != cpu_max:
            sample.problem = f"cpu.max readback {readback!r} != {cpu_max!r}"
            return sample
        sample.notes.append(f"cpu.max={readback}")
        sample.notes.append(f"memory.max={_read(os.path.join(child, 'memory.max'))}")

        # Put this process into the child cgroup so the stressor inherits it.
        _write(os.path.join(child, "cgroup.procs"), str(os.getpid()))

        stressor = subprocess.Popen(
            ["/bin/sh", "-c", "while :; do :; done"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        latencies: list[int] = []
        misses = 0
        deadline = started + seconds
        interval = 0.001  # 1ms sampling interval
        last_progress = time.monotonic()

        while time.monotonic() < deadline:
            target = time.monotonic() + interval
            time.sleep(interval)
            woke = time.monotonic()
            lateness = int(max(0.0, woke - target) * 1e9)
            latencies.append(lateness)
            if lateness > deadline_ns:
                misses += 1
            now = time.monotonic()
            if now - last_progress > config.INDUCTION_WATCHDOG_SECONDS:
                sample.problem = "watchdog: sampler made no progress"
                break
            last_progress = now

        if not latencies:
            sample.problem = "no latency samples were collected"
            return sample

        latencies.sort()
        sample.samples = len(latencies)
        sample.p50_ns = _percentile(latencies, 0.50)
        sample.p95_ns = _percentile(latencies, 0.95)
        sample.p99_ns = _percentile(latencies, 0.99)
        sample.max_ns = latencies[-1]
        sample.misses = misses
        sample.ok = not sample.problem
        return sample

    except (OSError, ValueError) as exc:
        sample.problem = f"{type(exc).__name__}: {exc}"
        return sample
    finally:
        if stressor is not None:
            try:
                os.killpg(os.getpgid(stressor.pid), signal.SIGKILL)
            except OSError:
                pass
            stressor.wait(timeout=5)
        # Move ourselves back out before removing the child, or rmdir fails.
        try:
            _write(os.path.join(CG_ROOT, "cgroup.procs"), str(os.getpid()))
        except OSError:
            pass
        try:
            os.rmdir(child)
        except OSError:
            pass
        # Remove the parent too when it is empty. Leaving it behind would make
        # the next run inherit stale limits and would litter /sys/fs/cgroup.
        try:
            os.rmdir(INDUCTION_PARENT)
        except OSError:
            pass
        sample.duration_s = round(time.monotonic() - started, 3)


def pressure() -> dict:
    """Read the current pressure stall information, in microseconds."""
    out: dict[str, dict[str, float]] = {}
    for resource in ("cpu", "memory", "io"):
        path = os.path.join(CG_ROOT, f"{resource}.pressure")
        try:
            text = _read(path)
        except OSError:
            continue
        values: dict[str, float] = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            for item in parts[1:]:
                if "=" in item:
                    key, value = item.split("=", 1)
                    values[f"{kind}_{key}"] = float(value)
        out[resource] = values
    return out
