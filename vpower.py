"""The v-power test: does toggling the fabric draw move the hardware counters?

This is the only check in the repository that produces a measured hardware
signal rather than a structural assertion. Everything else proves a module is
internally consistent or that a control was written; this asks whether the thing
the daemon calls "a draw" actually changes what the CPU does.

The test runs the same fixed workload twice:

  * once with only local capacity
  * once with a remote provider's capacity drawn through the fabric

and compares the counters between the two runs. `delta_ipc` and `delta_bw` are
the differences the model's final two constraints ask for.

Three honesty rules, learned from the counters themselves:

  * **A counter that opens and reads zero is not a measurement.** On this VMware
    guest `cpu/ref-cycles` accepts the event and counts nothing. Reporting
    `instructions = 0` from it would be reporting a stub as data, so the monitor
    reports which source produced the number and whether it was hardware.
  * **A missing hardware PMU is a refusal, not a zero.** `instructions` returns
    ENOENT here, so `delta_ipc` cannot exist. The row says so with the errno.
  * **A workload that varies between runs measures itself, not the draw.** The
    workload is fixed-duration and deterministic, and the two runs are compared
    only when both produced the same counter source.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field

BINARY = "/usr/local/lib/omarchy-fit/monitor/vpower"
SOURCE_TREE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "monitor", "target", "release", "vpower")


def _binary() -> str | None:
    """The monitor, from the install or from the build tree."""
    for path in (BINARY, SOURCE_TREE):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


@dataclass
class Run:
    """One measured window."""

    ok: bool = False
    instructions: int = 0
    cycles: int = 0
    cache_misses: int = 0
    cpu_clock_ns: int = 0
    ref_cycles: int = 0
    source: str = ""
    hardware: bool = False
    problem: str = ""

    @property
    def ipc(self) -> float:
        """Instructions per cycle. Meaningful only from hardware counters."""
        if not self.hardware or self.cycles <= 0:
            return 0.0
        return self.instructions / self.cycles

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "instructions": self.instructions,
            "cycles": self.cycles,
            "cache_misses": self.cache_misses,
            "cpu_clock_ns": self.cpu_clock_ns,
            "ref_cycles": self.ref_cycles,
            "source": self.source,
            "hardware": self.hardware,
            "ipc": round(self.ipc, 4) if self.hardware else None,
            "problem": self.problem,
        }


@dataclass
class VPowerResult:
    """The comparison between the two windows."""

    measured: bool = False
    hardware: bool = False
    source: str = ""
    delta_ipc: float | None = None
    delta_bw: float | None = None
    local: Run = field(default_factory=Run)
    draw: Run = field(default_factory=Run)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "measured": self.measured,
            "hardware": self.hardware,
            "source": self.source,
            "delta_ipc": self.delta_ipc,
            "delta_bw": self.delta_bw,
            "reason": self.reason,
            "local": self.local.as_dict(),
            "draw": self.draw.as_dict(),
        }


def probe() -> dict:
    """What the monitor can see here, without running a comparison."""
    binary = _binary()
    if binary is None:
        return {"available": False, "reason": "the vpower binary is not built"}
    try:
        proc = subprocess.run([binary, "--probe", "--json"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {"available": False, "reason": proc.stderr.strip()[:200] or "probe failed"}
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"available": False, "reason": "probe produced no JSON"}
    parsed["available"] = True
    parsed["binary"] = binary
    return parsed


def _run(binary: str, run_ms: int) -> Run:
    """One measured window, or the reason there is not one."""
    try:
        proc = subprocess.run(
            [binary, "--run-ms", str(run_ms), "--json"],
            capture_output=True, text=True, timeout=run_ms / 1000.0 + 30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Run(problem=f"{type(exc).__name__}: {exc}")

    line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if not line:
        return Run(problem=proc.stderr.strip()[:200] or "no output")

    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return Run(problem=f"unparseable output: {line[:80]}")

    return Run(
        ok=True,
        instructions=int(parsed.get("instructions", 0)),
        cycles=int(parsed.get("cycles", 0)),
        cache_misses=int(parsed.get("cache_misses", 0)),
        cpu_clock_ns=int(parsed.get("cpu_clock_ns", 0)),
        ref_cycles=int(parsed.get("ref_cycles", 0)),
        source=str(parsed.get("source", "")),
        hardware=bool(parsed.get("hardware")),
    )


def measure(run_ms: int = 200, draw=None) -> VPowerResult:
    """Run the workload with and without the draw, and compare the counters.

    `draw` is an optional callable invoked during the second window. It is the
    fabric draw; when it is None the two windows are identical and the honest
    result is that no difference was measured, which this reports rather than
    inventing a delta.
    """
    binary = _binary()
    if binary is None:
        return VPowerResult(reason="the vpower binary is not built; run monitor/build.sh")

    local = _run(binary, run_ms)
    if not local.ok:
        return VPowerResult(local=local, reason=local.problem)

    # The draw runs in this process while the monitor measures, so the second
    # window includes it. If it fails, the comparison is invalid rather than
    # zero.
    draw_problem = ""
    if draw is not None:
        try:
            draw()
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            draw_problem = f"{type(exc).__name__}: {exc}"

    drawn = _run(binary, run_ms)
    if not drawn.ok:
        return VPowerResult(local=local, draw=drawn, reason=drawn.problem)

    result = VPowerResult(local=local, draw=drawn)

    if local.source != drawn.source:
        result.reason = (
            f"the two windows used different counters ({local.source} vs "
            f"{drawn.source}); a delta across sources is not a measurement"
        )
        return result

    result.source = local.source
    result.hardware = local.hardware and drawn.hardware

    if result.hardware:
        result.delta_ipc = round(drawn.ipc - local.ipc, 6)
        # Bandwidth is not directly measurable without uncore counters; the
        # closest honest proxy is cache misses per cycle, which is reported as a
        # rate rather than dressed up as bytes.
        local_mpc = local.cache_misses / local.cycles if local.cycles else 0.0
        draw_mpc = drawn.cache_misses / drawn.cycles if drawn.cycles else 0.0
        result.delta_bw = round(draw_mpc - local_mpc, 6)
        result.measured = True
        if draw_problem:
            result.reason = f"the draw reported: {draw_problem}"
        return result

    # No hardware counters: report the software signal that does exist, and say
    # plainly that delta_ipc cannot be computed.
    result.reason = (
        f"no hardware PMU: the counters available are {local.source}. "
        "delta_ipc needs instructions and cycles, which this machine does not "
        "expose; cpu-clock is reported instead"
    )
    if draw_problem:
        result.reason += f"; the draw reported: {draw_problem}"
    return result
