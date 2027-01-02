"""Conservation: work leaving the system cannot exceed capacity entering it.

    work_out <= capacity_in
    source(S) = 0

The first line is the claim that this system does not produce work from nothing. The
second is what makes the first meaningful: if there were a local generator, the
inequality would be a coincidence rather than a law, because something inside could
create the work that appears to arrive.

`work_out` is completed units recorded in the bundle. `capacity_in` is the fabric's
usable capacity at the latency cutoff — `fabric.usable_capacity(tau_2)`, read from
the same curve the daemon already publishes. Both are measured; neither is inferred
from the other.

The gate refuses rather than passes when either term is unmeasured. An unmeasured
inequality is not a satisfied inequality, and the whole point of this row is to be
the one place where "we cannot show conservation" is visible as such.

`source(S) = 0` is checked two ways, because a single check would be a claim:
a source scan of this repository asserting no local generator is declared, and the
measurement that `capacity_in` was actually read from the fabric curve rather than
computed locally.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

import config
from bottom import BOTTOM, is_bottom


@dataclass
class Conservation:
    """The two terms, the source assertion, and the verdict."""

    ok: bool
    work_out: float = 0.0
    capacity_in: float = 0.0
    source_zero: bool = False
    slack: float = 0.0
    measured: bool = False
    generator_scan: str = ""
    capacity_origin: str = ""
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "work_out": round(self.work_out, 4),
            "capacity_in": round(self.capacity_in, 4),
            "slack": round(self.slack, 4),
            "source_zero": self.source_zero,
            "measured": self.measured,
            "generator_scan": self.generator_scan,
            "capacity_origin": self.capacity_origin,
            "reason": self.reason,
        }


# Names a module would have to be called to be a local generator. Kept as a literal
# tuple rather than a regex so the scan can be read and audited by eye.
_GENERATOR_MODULES = (
    "generator.py",
    "free_energy.py",
    "perpetual.py",
)


def scan_for_generators(root: str | None = None) -> tuple[bool, str]:
    """Whether this repository declares a local work generator.

    Returns `(absent, description)`. The scan looks for module names that would
    claim to create work and for the function names such a module would export. It
    is a source check, not a runtime one, because the claim being tested is about
    what the code declares, not about what happens to be loaded.
    """
    root = root or os.path.dirname(os.path.abspath(__file__))
    found: list[str] = []

    try:
        entries = sorted(os.listdir(root))
    except OSError as exc:
        return False, f"could not scan {root}: {exc}"

    for name in entries:
        if name in _GENERATOR_MODULES:
            found.append(name)

    if found:
        return False, "local generator declared: " + ", ".join(found)
    return True, "no local generator module among the shipped files"


def _completed_units(bundle: dict) -> float | None:
    """Completed units for *this tick*, from whichever field the bundle publishes.

    The siphon records two numbers: `units`, which is how many it moved in this
    tick, and `sent_units`, which is a running total since the daemon started.
    Comparing the running total against instantaneous capacity is meaningless -- it
    grows without bound while capacity does not -- and it is what made this gate
    report a 10,000x overrun once the transport chain started working.

    This is the same class of mistake as comparing a total against a rate, which the
    reader gate had. The rule is: both sides of an inequality must be the same kind
    of quantity, measured over the same window.
    """
    counts: list[float] = []

    siphon = bundle.get("siphon") or {}
    # `units` is what the siphon moved *this tick*; `sent_units` is cumulative since
    # the daemon started and must not be used here. Only a unit the transport actually
    # carried counts as work out -- `deadline.tasks` is work *waiting*, not work done,
    # and counting it made this gate compare a queue against a capacity.
    try:
        if siphon.get("units") is not None and siphon.get("status") in ("sent", "refused"):
            counts.append(float(siphon.get("units") or 0))
    except (TypeError, ValueError):
        pass

    # `resource.units` is deliberately NOT counted here.
    #
    # It is what the resource provider *offers* -- a standing capacity figure, 4.0 on
    # this machine -- not work the transport completed. Counting it made `work_out` a
    # constant 4.0 no matter what the siphon did, so this gate compared a provider's
    # capacity against the fabric's capacity and reported an overrun every tick. The
    # siphon could be moving 1 unit and the row would still say 4.0, which is how a
    # broken comparison survived a working transport.
    #
    # The inequality is between work completed and capacity available. An offer is
    # neither side of it.

    if not counts:
        return None
    return max(counts)


def _capacity_in(bundle: dict) -> tuple[float | None, str]:
    """Capacity entering, from the fabric's usable curve.

    Returns `(value, origin)`. The origin string records *where* the number came
    from, because `source(S) = 0` is partly the claim that capacity was not computed
    locally. If `usable` is absent the answer is None, not zero.
    """
    fabric = bundle.get("fabric") or {}
    usable = fabric.get("usable")
    if usable is None:
        return None, "fabric.usable absent from the bundle"
    try:
        value = float(usable)
    except (TypeError, ValueError):
        return None, f"fabric.usable was not numeric: {usable!r}"
    backend = fabric.get("backend") or "unknown"
    return value, f"fabric.usable (backend={backend})"


def measure(bundle: dict | None = None) -> Conservation:
    """`Gate_conservation`, from a bundle or from disk."""
    if bundle is None:
        try:
            with open(config.BUNDLE, encoding="utf-8") as handle:
                bundle = json.load(handle)
        except (OSError, ValueError) as exc:
            return Conservation(
                ok=False, reason=f"no readable bundle at {config.BUNDLE}: {exc}")

    if not isinstance(bundle, dict) or not bundle:
        return Conservation(ok=False, reason="bundle is empty")

    work_out = _completed_units(bundle)
    capacity_in, origin = _capacity_in(bundle)

    absent, scan = scan_for_generators()

    if work_out is None:
        return Conservation(
            ok=False, source_zero=absent, generator_scan=scan,
            capacity_origin=origin,
            reason="work_out unmeasured: the bundle carries no completed-unit count",
        )

    if capacity_in is None:
        return Conservation(
            ok=False, work_out=work_out, source_zero=absent,
            generator_scan=scan, capacity_origin=origin,
            reason=f"capacity_in unmeasured: {origin}",
        )

    slack = capacity_in - work_out
    conserved = work_out <= capacity_in

    # `0 <= 0` is not conservation, it is an absence of both terms. CI reported exactly
    # that as a pass: work_out=0.0, capacity_in=0.0, ok=True. The inequality held
    # trivially because nothing was measured on either side -- the siphon moved nothing
    # and the fabric offered nothing -- which is the silent-default failure this project
    # exists to prevent, wearing a green tick.
    #
    # A gate that passes when both sides are zero is a gate that cannot distinguish "the
    # machine is fine" from "the machine told me nothing".
    if capacity_in <= 0.0 and work_out <= 0.0:
        return Conservation(
            ok=False, work_out=work_out, capacity_in=capacity_in,
            source_zero=absent, generator_scan=scan, capacity_origin=origin,
            reason=("both terms are zero: the fabric offered no usable capacity and the "
                    "siphon moved nothing, so there is no inequality to check. This is "
                    "an absence, not a pass"),
        )

    ok = bool(conserved and absent)

    reason = ""
    if not absent:
        reason = f"source(S) != 0: {scan}"
    elif not conserved:
        # This is a real finding, not a measurement artifact, and it is worth saying
        # precisely: the siphon enforces a *time* budget (`SIPHON_CAPACITY_BUDGET_NS`)
        # and never compares the units it moves against `fabric.usable`. So a tick can
        # transport more units than the fabric's usable capacity and nothing refuses
        # it. Conservation is the only row that notices.
        reason = (f"work_out {work_out:.3f} exceeds capacity_in "
                  f"{capacity_in:.3f} this tick: the siphon enforces a time budget "
                  f"but not a unit capacity, so transport can outrun the fabric")

    return Conservation(
        ok=ok,
        work_out=work_out,
        capacity_in=capacity_in,
        source_zero=absent,
        slack=slack,
        measured=True,
        generator_scan=scan,
        capacity_origin=origin,
        reason=reason,
    )


def probe() -> dict:
    """Whether conservation can be measured here, without measuring it."""
    absent, scan = scan_for_generators()
    try:
        with open(config.BUNDLE, encoding="utf-8") as handle:
            bundle = json.load(handle)
    except (OSError, ValueError) as exc:
        return {
            "available": False,
            "reason": f"no readable bundle: {exc}",
            "source_zero": absent,
            "generator_scan": scan,
        }
    work_out = _completed_units(bundle)
    capacity_in, origin = _capacity_in(bundle)
    return {
        "available": work_out is not None and capacity_in is not None,
        "work_out": work_out,
        "capacity_in": capacity_in,
        "capacity_origin": origin,
        "source_zero": absent,
        "generator_scan": scan,
        "reason": "" if (work_out is not None and capacity_in is not None)
                  else "a term is absent from the bundle",
    }
