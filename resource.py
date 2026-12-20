"""A resource-provider protocol, and one local implementation.

The contract's draw `D_t` is capacity that arrives from the fabric. This module
defines what a provider of that capacity must look like, so a real remote
provider can be added later without the fabric changing.

It deliberately does **not** implement pooled remote memory. Returning loopback
capacity and calling it a pool would be the exact unbacked claim this repository
keeps refusing to make. What ships is:

  * `ResourceProvider`, a protocol with `advertise`, `reserve`, `release`
  * `LocalResourceProvider`, which offers this machine's own capacity and is
    honest that it is local

A remote provider — another host's CPU, another GPU's memory — becomes a third
implementation behind the same protocol. The fabric reads whichever provider it
is given, so adding one is a backend, not a rewrite.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

import config


@dataclass
class CapacityVector:
    """What a provider offers, and at what latency it becomes usable.

    `latency_ns` is not decoration: the fabric clips capacity at `tau_2`, so a
    provider that reports capacity without saying when it arrives cannot be
    scheduled against.
    """

    units: float = 0.0
    latency_ns: int = 0
    kind: str = "local"
    scope: str = "loopback"

    def as_dict(self) -> dict:
        return {
            "units": round(self.units, 4),
            "latency_ns": self.latency_ns,
            "kind": self.kind,
            "scope": self.scope,
        }


@dataclass
class Reservation:
    """A held claim on capacity, with the deadline it was made for."""

    units: float = 0.0
    deadline_ns: int = 0
    granted: bool = False
    reason: str = ""


class ResourceProvider(Protocol):
    """What any capacity provider must implement.

    Kept to three methods so a real remote provider is implementable. A larger
    protocol would make the honest implementation harder than the fake one,
    which is the wrong incentive.
    """

    def advertise(self) -> CapacityVector:
        ...

    def reserve(self, units: float, deadline_ns: int) -> Reservation:
        ...

    def release(self) -> None:
        ...


class LocalResourceProvider:
    """Offers this machine's own capacity, and says that is what it is.

    `scope` is `loopback` and `kind` is `local` because that is true. A reader
    must not be able to mistake this for pooled remote memory, so the labels are
    in the data rather than in a comment.
    """

    def __init__(self, units: float | None = None,
                 latency_ns: int = 50_000,
                 scope: str = "loopback") -> None:
        self._units = units if units is not None else max(1.0, os.cpu_count() or 1)
        self._latency_ns = latency_ns
        self._scope = scope
        self._held: float = 0.0

    def advertise(self) -> CapacityVector:
        free = max(0.0, self._units - self._held)
        return CapacityVector(
            units=free,
            latency_ns=self._latency_ns,
            kind="local",
            scope=self._scope,
        )

    def reserve(self, units: float, deadline_ns: int) -> Reservation:
        """Grant only if the capacity arrives before the deadline.

        The same clipping rule as the fabric: capacity that cannot arrive in time
        is refused, not granted with a warning.
        """
        if self._latency_ns > deadline_ns:
            return Reservation(
                units=units, deadline_ns=deadline_ns, granted=False,
                reason=(
                    f"latency {self._latency_ns}ns exceeds deadline {deadline_ns}ns"
                ),
            )
        free = max(0.0, self._units - self._held)
        if units > free:
            return Reservation(
                units=units, deadline_ns=deadline_ns, granted=False,
                reason=f"requested {units} but only {free} free",
            )
        self._held += units
        return Reservation(units=units, deadline_ns=deadline_ns, granted=True)

    def release(self) -> None:
        self._held = 0.0


def provider(name: str = "local", **kwargs) -> ResourceProvider:
    """Return the configured provider.

    An unknown name raises rather than silently returning the local one, because
    a caller asking for a remote provider must not be handed this machine's CPU
    and told it succeeded.
    """
    if name == "local":
        return LocalResourceProvider(**kwargs)
    raise ValueError(
        f"resource provider {name!r} is not implemented; only 'local' exists. "
        "A remote provider must implement ResourceProvider and is not claimed "
        "by this repository."
    )
