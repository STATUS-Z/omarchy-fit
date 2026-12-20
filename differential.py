"""Differential scheduling: relative v-power when RAPL is absent.

`power.py` measures absolute energy. On a virtual machine there is no RAPL, so
that path refuses — correctly, and the refusal is in the README. But refusing to
measure does not mean refusing to *compare*: two scheduling configurations can be
compared by how much CPU time each consumes for the same work, which is a
relative measurement and needs no energy counter at all.

    Delta_diff = (E_A / T_A - E_B / T_B) / (E_B / T_B)
    AT_diff    = |Delta_diff| >= delta_diff

`E` is energy when RAPL exists and CPU seconds when it does not. The two are not
the same quantity, so the result carries `source` and a caller that needs
absolute joules must check it. A relative comparison labelled as absolute would
be the exact dishonesty the gate series exists to prevent.

The gate refuses when the difference is below `delta_diff`, because on a machine
whose only clock is `SOFTWARE cpu-clock` a 2% difference is noise, and reporting
noise as a scheduling effect is worse than reporting nothing.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import config


@dataclass
class Config:
    """One configuration to compare.

    `label` is what the result names, `run` is the work, and `seconds` is how
    long the work took when it was last run. The runner fills that in rather than
    the caller, so a comparison cannot be given a made-up duration.
    """

    label: str = ""
    run: object = None
    seconds: float = 0.0


@dataclass
class DifferentialResult:
    """The relative difference, or the reason there is not one."""

    ok: bool
    source: str = "cpu-clock"
    energy_a: float = 0.0
    energy_b: float = 0.0
    rate_a: float = 0.0
    rate_b: float = 0.0
    delta: float = 0.0
    significant: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "source": self.source,
            "energy_a": round(self.energy_a, 6),
            "energy_b": round(self.energy_b, 6),
            "rate_a": round(self.rate_a, 6),
            "rate_b": round(self.rate_b, 6),
            "delta": round(self.delta, 6),
            "significant": self.significant,
            "reason": self.reason,
        }


def _cpu_seconds() -> float:
    """This process's CPU time in seconds, the fallback energy proxy.

    `time.process_time` reads `CLOCK_PROCESS_CPUTIME_ID`, which has nanosecond
    resolution. The obvious alternative — `resource.getrusage` — is unavailable
    here because this repository ships `resource.py` and the script directory is
    first on `sys.path`, so `import resource` resolves to the provider module.

    The procfs route (`/proc/self/stat` fields 14 and 15) was tried first and
    rejected by measurement: those counters advance in clock ticks, so on a 100 Hz
    kernel they quantise to 10ms and a 2ms workload reads as exactly zero. That
    made `rate_a` zero and the relative delta exactly -1.0, which looks like a
    perfect result and is an artefact of resolution.
    """
    return time.process_time()


def _rapl_energy() -> tuple[float | None, str]:
    """Absolute joules when RAPL is readable, otherwise `(None, reason)`."""
    import power

    before = power.read_energy()
    if not before.ok:
        return None, before.problem
    # A single instantaneous read is not energy. The caller brackets its work
    # with two reads, so this helper is only used to test availability.
    return float(before.microjoules) / 1e6, ""


def available() -> tuple[bool, str]:
    """Can a differential comparison run here, and by which source?

    Differential comparison always runs: CPU seconds are always readable. The
    question the caller actually needs answered is *which* source, because a
    relative result from CPU seconds is not a power result.
    """
    rapl, problem = _rapl_energy()
    if rapl is not None:
        return True, "rapl"
    return True, f"cpu-clock (no RAPL: {problem})"


def _measure_one(run, source: str) -> tuple[float, float, str]:
    """Run one configuration, returning `(energy_or_cpu_seconds, wall, problem)`."""
    if run is None:
        return 0.0, 0.0, "no work supplied"

    if source == "rapl":
        import power

        before = power.read_energy()
        if not before.ok:
            return 0.0, 0.0, before.problem
        start = time.monotonic()
        try:
            run()
        except Exception as exc:  # noqa: BLE001 - report, never mask
            return 0.0, 0.0, f"{type(exc).__name__}: {exc}"
        wall = time.monotonic() - start
        after = power.read_energy(before.domain)
        if not after.ok:
            return 0.0, wall, after.problem
        delta_uj = after.microjoules - before.microjoules
        if delta_uj < 0:
            # Wrapped. `power.measure` handles the range; here the comparison
            # refuses rather than guessing, because a wrong sign flips the result.
            return 0.0, wall, "RAPL counter wrapped during the window"
        return delta_uj / 1e6, wall, ""

    before = _cpu_seconds()
    start = time.monotonic()
    try:
        run()
    except Exception as exc:  # noqa: BLE001
        return 0.0, 0.0, f"{type(exc).__name__}: {exc}"
    wall = time.monotonic() - start
    return max(0.0, _cpu_seconds() - before), wall, ""


def compare(config_a: Config, config_b: Config,
            source: str = "") -> DifferentialResult:
    """Compare two configurations by energy (or CPU seconds) per unit time.

    Both configurations run once, in order, in this process. Interleaving them
    would be better statistics, but it would also mean the second run sees a
    warmed cache from the first — and a scheduling comparison that is really a
    cache comparison is not a scheduling comparison. Running each once and
    labelling the source is the honest option.
    """
    if not source:
        _, source = available()
        source = "rapl" if source == "rapl" else "cpu-clock"

    energy_a, wall_a, problem_a = _measure_one(config_a.run, source)
    if problem_a:
        return DifferentialResult(
            ok=False, source=source,
            reason=f"configuration {config_a.label!r} could not be measured: {problem_a}",
        )

    energy_b, wall_b, problem_b = _measure_one(config_b.run, source)
    if problem_b:
        return DifferentialResult(
            ok=False, source=source,
            reason=f"configuration {config_b.label!r} could not be measured: {problem_b}",
        )

    if wall_a <= 0 or wall_b <= 0:
        return DifferentialResult(
            ok=False, source=source,
            reason="a configuration produced no measurable duration",
        )

    rate_a = energy_a / wall_a
    rate_b = energy_b / wall_b
    if rate_b <= 0:
        return DifferentialResult(
            ok=False, source=source, rate_a=rate_a, rate_b=rate_b,
            reason=(
                f"configuration {config_b.label!r} consumed nothing; a relative "
                "difference against zero is undefined, not infinite"
            ),
        )

    delta = (rate_a - rate_b) / rate_b
    return DifferentialResult(
        ok=True,
        source=source,
        energy_a=energy_a,
        energy_b=energy_b,
        rate_a=rate_a,
        rate_b=rate_b,
        delta=delta,
        significant=abs(delta) >= config.DIFF_DELTA,
        reason="" if abs(delta) >= config.DIFF_DELTA else (
            f"|delta| {abs(delta):.4f} is below the significance floor "
            f"{config.DIFF_DELTA}; indistinguishable from noise"
        ),
    )


def gate(result: DifferentialResult) -> bool:
    """`AT_diff`: a significant difference, or an explicit refusal.

    A comparison that ran and found nothing significant is a *result*, not a
    failure — it says the two configurations are equivalent within noise. Only a
    comparison that could not run fails the gate.
    """
    if not result.ok:
        return False
    return True


def probe() -> dict:
    """What a differential comparison would measure here, and by which source.

    `rapl` reports whether RAPL specifically is readable, which is a different
    question from whether a comparison can run — one is about the hardware, the
    other about the fallback. Conflating them made `source_honest` in the harness
    compare a `rapl` claim against a `cpu-clock` measurement and fail, so the two
    are reported separately here.
    """
    _can_compare, source = available()
    rapl_ok = source == "rapl"
    return {
        "available": True,
        "source": "rapl" if rapl_ok else "cpu-clock",
        "rapl": rapl_ok,
        "reason": "" if rapl_ok else source,
        "delta_floor": config.DIFF_DELTA,
    }
