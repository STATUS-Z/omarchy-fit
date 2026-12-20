"""Fabric: aggregate measured peers into the model's quantities.

`transport.py` measures one peer and gives a curve. This module is the layer the
model actually names: it turns a set of measured peers into `rho_t(lambda)`,
`kappa_t(lambda)`, and `V_t(tau)`.

The clipping rule lives here in its aggregate form. `usable_capacity` sums each
peer's capacity only up to `tau`, so capacity arriving after the deadline
contributes zero. That is invariant I6, and it is the one number a reader should
distrust if it ever rises while `tau` falls.

`rho` and `kappa` are reported per latency bucket rather than as scalars, because
the model defines them as functions of latency. Flattening them to one number
would lose the shape that makes the curve useful.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import config
import transport


@dataclass
class PeerMeasurement:
    """One peer's measured curve, plus where it came from."""

    peer: str
    curve: transport.Curve


@dataclass
class Fabric:
    """A set of measured peers, and the aggregates the model reads."""

    measurements: list[PeerMeasurement] = field(default_factory=list)

    def add(self, peer: str, curve: transport.Curve) -> None:
        self.measurements.append(PeerMeasurement(peer, curve))

    # ---- the model's quantities ------------------------------------------

    def usable_capacity(self, tau_ns: int) -> float:
        """`V_t(tau)`: capacity usable before `tau`, across every measured peer.

        Each peer's contribution is clipped independently, so a peer whose whole
        curve arrives late contributes zero rather than a partial amount. This is
        the aggregate form of invariant I6.
        """
        return sum(m.curve.usable_capacity(tau_ns) for m in self.measurements)

    def rho(self, tau_ns: int) -> float:
        """`rho_t`: capacity density per latency bucket, up to `tau`."""
        buckets: dict[int, float] = {}
        for measurement in self.measurements:
            for point in measurement.curve.points:
                if point.latency_ns <= tau_ns:
                    buckets[point.latency_ns] = buckets.get(point.latency_ns, 0.0) + point.units
        if not buckets:
            return 0.0
        return sum(buckets.values()) / len(buckets)

    def kappa(self, tau_ns: int) -> float:
        """`kappa_t`: measured contention, averaged across peers up to `tau`."""
        values = [
            m.curve.contention(tau_ns)
            for m in self.measurements
            if any(p.latency_ns <= tau_ns for p in m.curve.points)
        ]
        if not values:
            return 0.0
        return sum(values) / len(values)

    def integral(self, tau_ns: int) -> float:
        """`V_t(tau)` in the model's integral form, summed over peers."""
        return sum(m.curve.integral(tau_ns) for m in self.measurements)

    def peers(self) -> list[str]:
        return [m.peer for m in self.measurements]

    def as_dict(self, tau_ns: int) -> dict:
        """The shape `bundle.FabricState` expects."""
        return {
            "backend": config.FABRIC_BACKEND,
            "peers": len(self.measurements),
            "reachable": self.usable_capacity(tau_ns) > 0,
            # Sorted, because V_t(tau) is only meaningful over an ascending
            # curve and every consumer would otherwise have to remember to sort
            # the concatenation of per-peer curves itself.
            "curve": sorted(
                (
                    (p.latency_ns, p.units)
                    for m in self.measurements
                    for p in m.curve.points
                ),
                key=lambda pair: pair[0],
            )[: config.FABRIC_LATENCY_BUCKETS],
            "usable": self.usable_capacity(tau_ns),
        }


def measure_peers(backend=None, peers: int = 4,
                  tau_ns: int = config.T2_NS) -> Fabric:
    """Measure a handful of local peers and aggregate them.

    Bounded by `peers` so this stays cheap enough to call from a tick, and so a
    caller cannot accidentally turn a measurement into a benchmark.
    """
    chosen = backend if backend is not None else transport.backend()
    fabric = Fabric()
    for peer in chosen.discover()[: max(1, peers)]:
        fabric.add(peer, chosen.measure(peer, tau_ns))
    return fabric
