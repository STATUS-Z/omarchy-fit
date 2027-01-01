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


    # ---- resource providers ---------------------------------------------
    #
    # The contract's draw D_t is capacity that arrives from somewhere other than
    # the local transport curve. A provider contributes its own capacity at its
    # own measured latency, and the same clipping rule applies: capacity that
    # cannot arrive before tau contributes zero.

    def add_provider(self, provider) -> None:
        """Include a resource provider's capacity in this fabric."""
        self.providers = getattr(self, "providers", [])
        self.providers.append(provider)

    def provider_capacity(self, tau_ns: int) -> float:
        """`rho_t^res`: capacity offered by providers that can arrive in time.

        A provider that does not answer contributes nothing and is not counted
        as zero capacity — the distinction is recorded in `provider_scope`.
        """
        total = 0.0
        for provider in getattr(self, "providers", []):
            vector = provider.advertise()
            if vector.latency_ns and vector.latency_ns <= tau_ns:
                total += vector.units
        return total

    def provider_scope(self) -> str:
        """The most remote scope among providers, for the bundle to report."""
        scopes = set()
        for provider in getattr(self, "providers", []):
            scopes.add(provider.advertise().scope)
        if "network" in scopes:
            return "network"
        if "unreachable" in scopes:
            return "unreachable"
        return "loopback"

    def usable_capacity(self, tau_ns: int) -> float:
        """`V_t(tau)`: capacity usable before `tau`, across every measured peer.

        Each peer's contribution is clipped independently, so a peer whose whole
        curve arrives late contributes zero rather than a partial amount. This is
        the aggregate form of invariant I6.
        """
        transport = sum(m.curve.usable_capacity(tau_ns) for m in self.measurements)
        return transport + self.provider_capacity(tau_ns)

    def total_capacity(self) -> float:
        """Every unit the fabric measured, ignoring latency entirely.

        This exists to make clipping observable. `usable_capacity(tau)` equals this
        number exactly when no point exceeded tau -- which was true on every tick for
        the life of the project, because the configured deadline was 1500 ms while
        loopback delivered in single-digit milliseconds. The invariant was never
        exercised, so the difference between "clipped correctly" and "never clipped"
        could not be seen in the bundle.

        Reported beside `usable`, the pair answers "did the bound bite this tick?" in
        one subtraction.
        """
        transport = sum(
            point.units for m in self.measurements for point in m.curve.points
        )
        return transport + sum(
            provider.advertise().units for provider in getattr(self, "providers", [])
        )

    def clipped_units(self, tau_ns: int) -> float:
        """How much measured capacity arrived too late to be used.

        Zero means the deadline was not a binding constraint this tick. That is a fact
        worth publishing rather than hiding: a bound nothing ever approaches is not a
        bound, and a reader who can see the clipped amount knows immediately whether the
        fit is doing anything.
        """
        return max(0.0, self.total_capacity() - self.usable_capacity(tau_ns))

    def derived_tau_ns(self, percentile: float = 0.75) -> int:
        """A deadline the measured curve actually crosses.

        The configured `tau_2` is a property of the model, not of this machine: 1500 ms
        is a plausible deadline for work moved over a network, and loopback delivers in
        under a millisecond. Clipping against 1500 ms therefore never removes anything,
        so `V_t(tau_2)` is just the total.

        This is the other half of the picture -- a bound derived from the curve itself, at
        a stated percentile of the measured latencies. Reported beside the configured
        deadline so the difference is visible: the configured one says what the model
        asks for, the derived one says what this fabric can promise.

        The default is the 75th percentile, not the 95th. With 24 curve points a
        95th-percentile index rounds to the last element, so the derived bound *was* the
        maximum latency and `clipped` was identically zero -- a bound that can never clip
        is not a bound, which is the same defect as the 1500 ms deadline it was meant to
        expose. At the 75th percentile roughly a quarter of the measured capacity arrives
        after it, so the difference between `total` and `usable` is observable.
        """
        latencies = sorted(
            point.latency_ns for m in self.measurements for point in m.curve.points
        )
        if not latencies:
            return 0
        index = min(len(latencies) - 1, max(0, int(round(percentile * (len(latencies) - 1)))))
        return latencies[index]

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
            # The pair that makes clipping observable, both taken at the *derived* bound.
            #
            # `usable` above is clipped at the configured deadline, which on loopback is
            # 1500 ms away and never binds. Reporting `clipped` at that same tau made it
            # identically zero -- a bound that can never clip, which is the defect the
            # fields were added to expose. Clipping is measured at the bound the curve
            # actually reaches, so a non-zero `clipped` means the fabric is dropping work
            # it could have carried.
            "total": self.total_capacity(),
            "clipped": self.clipped_units(self.derived_tau_ns()),
            "tau_ns": int(tau_ns),
            "derived_tau_ns": self.derived_tau_ns(),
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
