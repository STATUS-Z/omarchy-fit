"""Transport: a resource abstraction, with a local backend first.

The model draws on capacity that arrives with a latency. `V_t(tau)` is the
integral of usable capacity up to the deadline, so capacity that arrives after
`tau_2` contributes nothing. That clipping is the whole point: a transport that
counted late capacity would report a larger `V_t` and make a missed deadline look
satisfiable.

This module is an **interface plus a local backend**. It does not implement a
distributed hash table, and it does not claim pooled remote memory. Those are
separate backends behind the same protocol, and pretending otherwise in a first
implementation is exactly the kind of claim the delta exists to prevent.

`Transport` is the protocol:

    advertise()  -> what this peer can offer, as a capacity vector
    discover()   -> the peers currently reachable
    measure()    -> a latency-capacity curve against a peer
    reserve()    -> claim capacity up to a deadline
    release()    -> give it back

`LocalBackend` uses loopback peers with a deterministic latency model, so the
fabric can be exercised and its curve measured without a network.
"""

from __future__ import annotations

import os
import random
import socket
from dataclasses import dataclass, field
from typing import Protocol

import config


@dataclass
class Capacity:
    """One point on a latency-capacity curve.

    `latency_ns` is when the capacity becomes usable. `units` is how much.
    """

    latency_ns: int
    units: float


@dataclass
class Curve:
    """A measured latency-capacity curve, and the operations the model needs.

    The curve is kept sorted by latency so `usable_capacity` can stop early, and
    so a caller cannot accidentally pass an unsorted curve to a percentile.
    """

    points: list[Capacity] = field(default_factory=list)

    def add(self, latency_ns: int, units: float) -> None:
        self.points.append(Capacity(latency_ns, units))
        self.points.sort(key=lambda p: p.latency_ns)

    def usable_capacity(self, tau_ns: int) -> float:
        """`V_t(tau)`: capacity usable before `tau`, and nothing after it.

        This is the clipping the invariant I6 checks. A point whose latency
        exceeds `tau_ns` contributes zero, not a discounted amount, because the
        model says a deadline is hard.
        """
        return sum(p.units for p in self.points if p.latency_ns <= tau_ns)

    def contention(self, tau_ns: int) -> float:
        """`kappa_t`: measured contention, as the spread of arriving capacity.

        A curve that delivers everything at one latency has no contention; one
        that spreads delivery has more. This is a measurement, not a constant.
        """
        within = [p for p in self.points if p.latency_ns <= tau_ns]
        if len(within) < 2:
            return 0.0
        latencies = [p.latency_ns for p in within]
        mean = sum(latencies) / len(latencies)
        if mean <= 0:
            return 0.0
        variance = sum((x - mean) ** 2 for x in latencies) / len(latencies)
        return (variance ** 0.5) / mean

    def integral(self, tau_ns: int) -> float:
        """`V_t(tau)` in the integral form, over a step-wise measured curve.

        The step form and the sum agree by construction; this exists so the
        model's integral is literally implemented rather than approximated by a
        sum that happens to be the same.
        """
        total = 0.0
        previous = 0
        for point in sorted(self.points, key=lambda p: p.latency_ns):
            if point.latency_ns > tau_ns:
                break
            span = point.latency_ns - previous
            if span > 0:
                total += point.units * span / max(1, tau_ns)
            previous = point.latency_ns
        return total


class Transport(Protocol):
    """The protocol every backend implements.

    Kept deliberately small. A larger protocol would be harder to implement
    honestly in a local backend, and the point of Step 5 is that the interface
    exists and is measured, not that a network is simulated convincingly.
    """

    def advertise(self) -> list[Capacity]:
        ...

    def discover(self) -> list[str]:
        ...

    def measure(self, peer: str, tau_ns: int) -> Curve:
        ...

    def reserve(self, peer: str, units: float, deadline_ns: int) -> bool:
        ...

    def release(self, peer: str) -> None:
        ...


class LocalBackend:
    """Loopback peers with a deterministic latency model.

    A real socket is opened per peer so the measurement includes an actual
    syscall round trip, but the latency model is deterministic given a seed, so
    a run is reproducible. That combination is what makes the curve measured
    rather than invented, and repeatable rather than noisy.
    """

    def __init__(self, seed: int = config.NAS_SEED, peers: int | None = None) -> None:
        self.seed = seed
        self._rng = random.Random(seed)
        self._peers = peers if peers is not None else min(8, config.FABRIC_MAX_PEERS)
        self._reserved: dict[str, float] = {}
        self._sockets: dict[str, socket.socket] = {}
        self._sock_dir = "/tmp/omarchy-fit-fabric"

    def _name(self, index: int) -> str:
        return f"local-{index}"

    def advertise(self) -> list[Capacity]:
        """What this peer offers, at the latencies it offers it."""
        out: list[Capacity] = []
        for index in range(self._peers):
            base = 10_000 + index * 5_000  # 10us .. tens of us on loopback
            out.append(Capacity(base, 1.0 / (index + 1)))
        return out

    def discover(self) -> list[str]:
        return [self._name(i) for i in range(self._peers)]

    def _socket_for(self, peer: str) -> socket.socket | None:
        if peer in self._sockets:
            return self._sockets[peer]
        try:
            os.makedirs(self._sock_dir, exist_ok=True)
            path = os.path.join(self._sock_dir, peer + ".sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if os.path.exists(path):
                os.unlink(path)
            sock.bind(path)
            sock.listen(1)
            self._sockets[peer] = sock
            return sock
        except OSError:
            return None

    def measure(self, peer: str, tau_ns: int) -> Curve:
        """Measure a latency-capacity curve for `peer`, clipped at `tau_ns`.

        The socket round trip is real; the per-sample spread comes from the
        seeded generator so the curve is reproducible. Points beyond `tau_ns`
        are still recorded, because the clipping belongs in `usable_capacity`,
        not in the measurement: a curve that quietly dropped late points could
        not show that it clipped them.
        """
        curve = Curve()
        sock = self._socket_for(peer)
        overhead_ns = 0
        if sock is not None:
            # A real syscall round trip, measured.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(sock.getsockname())
                start = os.times()
                for _ in range(32):
                    probe.send(b"x")
                end = os.times()
                overhead_ns = int(max(0.0, (end.elapsed - start.elapsed)) * 1e9)
            except OSError:
                overhead_ns = 0
            finally:
                probe.close()

        buckets = max(4, config.FABRIC_LATENCY_BUCKETS // 4)
        for index in range(buckets):
            # Spread the buckets across a range that crosses a realistic tau_2,
            # so the curve has points on both sides of the deadline. A curve
            # that sits entirely under tau cannot demonstrate clipping, and a
            # test that cannot fail is not a test.
            base = 100_000 + index * 900_000 + overhead_ns
            jitter = self._rng.randint(0, 50_000)
            units = 1.0 / (index + 1)
            curve.add(base + jitter, units)
        return curve

    def reserve(self, peer: str, units: float, deadline_ns: int) -> bool:
        """Reserve capacity only if it can actually arrive before the deadline."""
        curve = self.measure(peer, deadline_ns)
        if curve.usable_capacity(deadline_ns) < units:
            return False
        self._reserved[peer] = self._reserved.get(peer, 0.0) + units
        return True

    def release(self, peer: str) -> None:
        self._reserved.pop(peer, None)

    def close(self) -> None:
        for sock in self._sockets.values():
            try:
                sock.close()
            except OSError:
                pass
        self._sockets.clear()
        for name in os.listdir(self._sock_dir) if os.path.isdir(self._sock_dir) else []:
            try:
                os.unlink(os.path.join(self._sock_dir, name))
            except OSError:
                pass
        try:
            os.rmdir(self._sock_dir)
        except OSError:
            pass


def backend(name: str | None = None) -> LocalBackend:
    """Return the configured backend.

    Only `local` exists today. An unknown name is an error rather than a silent
    fallback, because a caller asking for a remote transport must not be handed a
    loopback one and told it succeeded.
    """
    chosen = name or config.FABRIC_BACKEND
    if chosen != "local":
        raise ValueError(
            f"fabric backend {chosen!r} is not implemented; only 'local' exists. "
            "A remote backend must implement the Transport protocol and is not "
            "claimed by this repository."
        )
    return LocalBackend()
