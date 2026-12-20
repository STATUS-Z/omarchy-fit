"""Energy and throughput-per-watt, or an explicit refusal.

The README marks throughput-per-watt as `not measured`. This module is what makes
that either a number or a stated refusal, never a guess.

It reads RAPL energy counters through powercap:

    /sys/class/powercap/intel-rapl:0/energy_uj

Two properties of that interface drive the design:

  * The counter is a monotonic microjoule total that **wraps** at
    `max_energy_range_uj`. A delta that crosses a wrap is negative, and treating
    it as negative energy would produce a nonsense number. The wrap is handled
    explicitly.
  * The counter is not necessarily readable unprivileged. A permission error is
    reported as `unmeasured` with the errno, not as zero.

On a virtual machine there is usually no powercap interface at all: the host does
not expose RAPL to the guest. This module detects that and says so. A fabricated
figure for this row is the exact claim the gate series exists to prevent, so
`unmeasured` is a legitimate and expected result.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

POWERCAP = "/sys/class/powercap"
# Older kernels and some distros expose the same counters through a nested
# directory or through power_supply. Checking one path is why a machine that does
# have RAPL can still report "no domain".
POWERCAP_ROOTS = (
    "/sys/class/powercap",
    "/sys/class/powercap/intel-rapl",
    "/sys/devices/virtual/powercap/intel-rapl",
)
POWER_SUPPLY = "/sys/class/power_supply"


@dataclass
class EnergyReading:
    """One energy sample, or the reason there is not one."""

    ok: bool
    microjoules: int = 0
    domain: str = ""
    problem: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "microjoules": self.microjoules,
            "domain": self.domain,
            "problem": self.problem,
        }


@dataclass
class PowerResult:
    """A measured throughput-per-watt, or a refusal with a reason."""

    measured: bool
    throughput_per_watt: float = 0.0
    energy_j: float = 0.0
    units: float = 0.0
    seconds: float = 0.0
    domain: str = ""
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "measured": self.measured,
            "throughput_per_watt": round(self.throughput_per_watt, 6),
            "energy_j": round(self.energy_j, 6),
            "units": round(self.units, 6),
            "seconds": round(self.seconds, 3),
            "domain": self.domain,
            "reason": self.reason,
        }


def domains() -> list[str]:
    """Every RAPL domain present, by path, across all known interfaces.

    Enumerated rather than hardcoded to `intel-rapl:0`: a multi-socket host has
    one domain per package, and a host that only exposes a nested `intel-rapl`
    directory has none at the top level. A single hardcoded path would report
    "unmeasured" on hardware that measures fine.
    """
    found: list[str] = []
    seen: set[str] = set()

    for root in POWERCAP_ROOTS:
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(root, entry)
            if not os.path.isdir(path) or "rapl" not in entry:
                continue
            if not os.path.exists(os.path.join(path, "energy_uj")):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            found.append(path)

    return found


def power_supply_domains() -> list[str]:
    """Battery and mains rails that expose energy, as a last resort.

    A laptop with RAPL disabled can still report battery energy. That is a
    different measurement — whole-system, slow-moving — so it is offered
    separately rather than silently merged with RAPL.
    """
    out: list[str] = []
    try:
        entries = sorted(os.listdir(POWER_SUPPLY))
    except OSError:
        return out
    for entry in entries:
        path = os.path.join(POWER_SUPPLY, entry)
        if os.path.exists(os.path.join(path, "energy_uj")):
            out.append(path)
    return out


def all_domains() -> dict:
    """What is measurable here, by interface, so a refusal can be specific."""
    return {
        "rapl": domains(),
        "power_supply": power_supply_domains(),
        "checked": list(POWERCAP_ROOTS),
    }


def _read_int(path: str) -> tuple[int | None, str]:
    try:
        with open(path, encoding="utf-8") as handle:
            return int(handle.read().strip()), ""
    except PermissionError as exc:
        return None, f"permission denied reading {path}: {exc.strerror}"
    except (OSError, ValueError) as exc:
        return None, f"could not read {path}: {exc}"


def read_energy(domain: str | None = None) -> EnergyReading:
    """Read the current microjoule total, or explain why not."""
    candidates = [domain] if domain else domains()
    if not candidates:
        return EnergyReading(
            ok=False,
            problem=(
                "no RAPL domain under /sys/class/powercap; "
                "a virtual machine usually does not expose RAPL to the guest"
            ),
        )

    for path in candidates:
        energy_path = os.path.join(path, "energy_uj")
        value, problem = _read_int(energy_path)
        if value is not None:
            return EnergyReading(ok=True, microjoules=value, domain=path)
        # Keep the first real reason rather than overwriting it with a later one.
        if problem:
            return EnergyReading(ok=False, domain=path, problem=problem)

    return EnergyReading(ok=False, problem="no readable energy_uj in any domain")


def measure(work, units: float = 1.0, domain: str | None = None) -> PowerResult:
    """Run `work`, measure the energy it cost, and compute throughput per watt.

    `work` is a callable that does the thing whose cost is being measured. It is
    called exactly once. When energy cannot be read the work is **not** run,
    because spending CPU to produce a number that cannot be computed is worse
    than refusing.
    """
    before = read_energy(domain)
    if not before.ok:
        return PowerResult(measured=False, reason=before.problem)

    start = time.monotonic()
    work()
    seconds = time.monotonic() - start

    after = read_energy(before.domain)
    if not after.ok:
        return PowerResult(measured=False, domain=before.domain,
                           reason=after.problem, seconds=seconds)

    delta_uj = after.microjoules - before.microjoules
    if delta_uj < 0:
        # The counter wrapped. Recover the true delta using the documented range.
        max_range, problem = _read_int(os.path.join(before.domain, "max_energy_range_uj"))
        if max_range is None or max_range <= 0:
            return PowerResult(
                measured=False,
                domain=before.domain,
                reason=f"energy counter wrapped and the range is unreadable: {problem}",
                seconds=seconds,
            )
        delta_uj += max_range

    if delta_uj <= 0:
        return PowerResult(
            measured=False,
            domain=before.domain,
            reason="energy delta was zero; the counter did not advance",
            seconds=seconds,
        )

    energy_j = delta_uj / 1e6
    return PowerResult(
        measured=True,
        throughput_per_watt=units / energy_j,
        energy_j=energy_j,
        units=units,
        seconds=seconds,
        domain=before.domain,
    )


def available() -> tuple[bool, str]:
    """Whether power can be measured here, and why not when it cannot."""
    reading = read_energy()
    if reading.ok:
        return True, f"{reading.domain} readable at {reading.microjoules} uJ"
    return False, reading.problem


def attribute(work=None, units: dict[str, float] | None = None,
              cg_root: str = "") -> dict:
    """Split a package energy delta across class cgroups by usage share.

    This is the per-class half of the power row. `measure()` answers "how many
    units per joule for this workload"; this answers "which class spent the
    package's joules", which is a different question and the one the model's
    `E_c(t)` states.

    The implementation lives in `energy.py` so there is one attribution rather
    than two that can disagree, and it is re-exported here because a reader
    looking for power attribution will look in `power.py` first.

    Returns the `energy.Attribution` as a dict, including its reason when the
    attribution could not be made. A machine without RAPL gets `ok: false` with the
    interface named, never a zero dressed as a measurement.
    """
    import energy

    kwargs = {"units": units}
    if cg_root:
        kwargs["cg_root"] = cg_root
    return energy.measure(work=work, **kwargs).as_dict()
