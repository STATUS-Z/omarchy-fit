"""Per-cgroup energy attribution.

RAPL measures a package, not a cgroup. The model bridges the two by attributing
the package delta in proportion to each cgroup's CPU usage:

    E_c(t) = delta_E_RAPL * usage_us_c(t) / sum_{c'} usage_us_{c'}(t)
    throughput_per_watt_c = units_c / E_c
    Gate_energy = 1  <=>  for all c: E_c != bottom  or  reason_c != bottom

The attribution is an assumption, not a measurement: it says the package's energy
is spent in proportion to CPU time, which is true for compute-bound work and false
for a class that is stalled on memory. That is why every row carries
`attributed: true` and why the gate accepts a *reason* as an alternative to a
number — a machine where attribution is meaningless should say so rather than
produce a plausible-looking joule figure.

When RAPL is absent, `measure()` refuses and names the interface it checked, the
same way `power.py` does. The two modules differ in what they measure: `power.py`
answers "how many units per joule for this workload", this one answers "which
class spent the package's joules".
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import config


@dataclass
class ClassEnergy:
    """One cgroup's attributed energy, or the reason there is none."""

    cgroup: str = ""
    usage_us: int = 0
    share: float = 0.0
    energy_j: float = 0.0
    units: float = 0.0
    throughput_per_watt: float = 0.0
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "cgroup": self.cgroup,
            "usage_us": self.usage_us,
            "share": round(self.share, 4),
            "energy_j": round(self.energy_j, 6),
            "throughput_per_watt": round(self.throughput_per_watt, 4),
            "reason": self.reason,
        }


@dataclass
class Attribution:
    """The whole attribution for one window."""

    ok: bool
    package_j: float = 0.0
    total_usage_us: int = 0
    classes: list[ClassEnergy] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "package_j": round(self.package_j, 6),
            "total_usage_us": self.total_usage_us,
            "classes": [c.as_dict() for c in self.classes],
            "reason": self.reason,
        }


def usage_by_cgroup(cg_root: str = config.CG_ROOT) -> tuple[dict[str, int], str]:
    """Cumulative CPU microseconds per class cgroup.

    Same source `fitd.py` reads for demand, read here independently so attribution
    does not depend on the daemon having ticked.
    """
    out: dict[str, int] = {}
    try:
        entries = sorted(os.listdir(cg_root))
    except FileNotFoundError:
        return out, f"{cg_root} does not exist; no class cgroups to attribute"
    except OSError as exc:
        return out, f"could not list {cg_root}: {exc}"

    for name in entries:
        path = os.path.join(cg_root, name, "cpu.stat")
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("usage_usec"):
                        out[name] = int(line.split()[1])
                        break
        except (OSError, IndexError, ValueError):
            continue

    if not out:
        return out, f"no cpu.stat was readable under {cg_root}"
    return out, ""


def attribute(package_j: float, usage: dict[str, int],
              units: dict[str, float] | None = None) -> Attribution:
    """Split a package energy delta across cgroups by usage share.

    A cgroup with zero usage gets zero energy and a reason, not a zero share of a
    positive total: dividing by a total that excludes it and then reporting zero
    would look like a measurement of a class that did no work.
    """
    units = units or {}
    total = sum(usage.values())
    if total <= 0:
        return Attribution(
            ok=False,
            package_j=package_j,
            reason="no cgroup consumed CPU in this window; usage shares are undefined",
        )

    classes: list[ClassEnergy] = []
    for name, usec in sorted(usage.items()):
        share = usec / total
        energy = package_j * share
        row = ClassEnergy(cgroup=name, usage_us=usec, share=share, energy_j=energy)
        if usec <= 0:
            row.reason = "the cgroup consumed no CPU in this window"
        elif energy <= 0:
            row.reason = "attributed energy rounded to zero; the package delta was too small"
        else:
            row.units = float(units.get(name, 0.0))
            if row.units > 0:
                row.throughput_per_watt = row.units / energy
        classes.append(row)

    return Attribution(
        ok=True,
        package_j=package_j,
        total_usage_us=total,
        classes=classes,
    )


def measure(work=None, units: dict[str, float] | None = None,
            cg_root: str = config.CG_ROOT) -> Attribution:
    """Measure the package delta across `work` and attribute it per class.

    When `work` is None the current usage is attributed against a package delta of
    zero, which reports shares without energies — useful for a tick that must not
    spend energy measuring energy. That case is labelled rather than silently
    producing zeros.
    """
    import power

    usage_before, usage_problem = usage_by_cgroup(cg_root)

    if work is None:
        if usage_problem:
            return Attribution(ok=False, reason=usage_problem)
        total = sum(usage_before.values())
        if total <= 0:
            return Attribution(
                ok=False,
                reason="no CPU usage recorded yet; nothing to attribute",
            )
        classes = [
            ClassEnergy(
                cgroup=name,
                usage_us=usec,
                share=usec / total,
                reason="shares computed without an energy window; pass work to measure joules",
            )
            for name, usec in sorted(usage_before.items())
        ]
        return Attribution(
            ok=True,
            package_j=0.0,
            total_usage_us=total,
            classes=classes,
            reason="shares only; no energy window was measured",
        )

    before = power.read_energy()
    if not before.ok:
        return Attribution(ok=False, reason=before.problem)

    work()

    after = power.read_energy(before.domain)
    if not after.ok:
        return Attribution(ok=False, reason=after.problem)

    delta_uj = after.microjoules - before.microjoules
    if delta_uj < 0:
        max_range, problem = power._read_int(
            os.path.join(before.domain, "max_energy_range_uj")
        )
        if max_range is None or max_range <= 0:
            return Attribution(
                ok=False,
                reason=f"energy counter wrapped and the range is unreadable: {problem}",
            )
        delta_uj += max_range

    usage_after, problem = usage_by_cgroup(cg_root)
    if problem:
        return Attribution(ok=False, reason=problem)

    # Differencing usage over the same window as the energy is what makes the
    # attribution about this window rather than about boot.
    delta_usage = {
        name: max(0, usec - usage_before.get(name, 0))
        for name, usec in usage_after.items()
    }
    return attribute(delta_uj / 1e6, delta_usage, units)


def probe() -> dict:
    """What attribution would have to work with here."""
    import power

    usage, usage_problem = usage_by_cgroup()
    ok_rapl, rapl_reason = power.available()
    return {
        "available": ok_rapl and not usage_problem,
        "rapl": ok_rapl,
        "rapl_reason": "" if ok_rapl else rapl_reason,
        "classes": len(usage),
        "usage_problem": usage_problem,
        "cg_root": config.CG_ROOT,
    }
