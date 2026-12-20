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


# ---- a remote provider ------------------------------------------------------
#
# `LocalResourceProvider` offers this machine's capacity and labels itself
# `scope: loopback`. That is honest but it is not a remote provider, and the
# contract's draw D_t is capacity that arrives from somewhere else.
#
# `RemoteResourceProvider` speaks a small UDP protocol to a peer that advertises
# capacity. Two rules keep it honest:
#
#   * `latency_ns` in the returned CapacityVector is **measured** from the round
#     trip, not configured. A provider that reported a hoped-for latency would
#     make V_t(tau) fiction.
#   * A peer that does not answer produces a refusal, not a zero. Zero capacity
#     is a measurement; no answer is the absence of one.
#
# The protocol is four JSON datagrams, deliberately small enough to read:
#
#   ADVERTISE -> {"op": "advertise"}
#             <- {"op": "capacity", "units": float, "kind": str, "scope": str}
#   RESERVE   -> {"op": "reserve", "units": float, "deadline_ns": int}
#             <- {"op": "reserved", "granted": bool, "reason": str}
#   RELEASE   -> {"op": "release"}
#             <- {"op": "released"}

ADVERTISE = "advertise"
RESERVE = "reserve"
RELEASE = "release"


class RemoteResourceProvider:
    """Capacity from a peer, over UDP, with a measured round-trip latency.

    The peer must implement the four datagrams above. `RemoteCapacityServer` in
    this module is a reference implementation, which is what the gate exercises:
    a real socket, a real round trip, and a measured latency.
    """

    def __init__(self, host: str, port: int, timeout_s: float = 0.25) -> None:
        self.host = host
        self.port = port
        self.timeout_s = timeout_s
        self._last_rtt_ns = 0
        self._last_scope = "network"
        self._last_kind = "remote"
        self._held = 0.0

    def _call(self, payload: dict) -> tuple[dict | None, int]:
        """One request/response, returning the reply and the measured RTT."""
        import json
        import socket
        import time

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(self.timeout_s)
            start = time.monotonic_ns()
            try:
                sock.sendto(json.dumps(payload).encode(), (self.host, self.port))
                data, _ = sock.recvfrom(65535)
            except (OSError, socket.timeout):
                return None, 0
            rtt = max(1, time.monotonic_ns() - start)
            try:
                return json.loads(data.decode()), rtt
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None, 0
        finally:
            sock.close()

    def advertise(self) -> CapacityVector:
        """Ask the peer what it offers, and measure how long the answer took."""
        reply, rtt = self._call({"op": ADVERTISE})
        if reply is None or reply.get("op") != "capacity":
            # No answer is not zero capacity. Report an empty vector and record
            # that nothing was measured, so a caller cannot mistake the two.
            self._last_rtt_ns = 0
            return CapacityVector(units=0.0, latency_ns=0, kind="remote", scope="unreachable")

        self._last_rtt_ns = rtt
        self._last_kind = str(reply.get("kind", "remote"))
        self._last_scope = str(reply.get("scope", "network"))
        return CapacityVector(
            units=float(reply.get("units", 0.0)),
            latency_ns=rtt,
            kind=self._last_kind,
            scope=self._last_scope,
        )

    def reserve(self, units: float, deadline_ns: int) -> Reservation:
        """Reserve capacity, refusing when it cannot arrive in time.

        The measured RTT is compared against the deadline before asking, because
        capacity that arrives late is not capacity — the same rule the fabric
        applies to its curve.
        """
        if self._last_rtt_ns and self._last_rtt_ns > deadline_ns:
            return Reservation(
                units=units, deadline_ns=deadline_ns, granted=False,
                reason=(
                    f"measured latency {self._last_rtt_ns}ns exceeds "
                    f"deadline {deadline_ns}ns"
                ),
            )
        reply, _ = self._call(
            {"op": RESERVE, "units": units, "deadline_ns": deadline_ns}
        )
        if reply is None:
            return Reservation(
                units=units, deadline_ns=deadline_ns, granted=False,
                reason="the provider did not answer",
            )
        granted = bool(reply.get("granted"))
        if granted:
            self._held += units
        return Reservation(
            units=units, deadline_ns=deadline_ns, granted=granted,
            reason=str(reply.get("reason", "")),
        )

    def release(self) -> None:
        self._call({"op": RELEASE})
        self._held = 0.0


class RemoteCapacityServer:
    """A reference provider peer, so the remote path can be exercised for real.

    This is deliberately a *reference*, not a claim of pooled infrastructure. It
    serves whatever capacity it is told it has, over a real socket, so the client
    above measures a real round trip. A production provider would sit in front of
    an actual resource pool; this one sits in front of a number.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0,
                 units: float = 4.0, kind: str = "remote",
                 scope: str = "network") -> None:
        import socket
        import threading

        self.units = units
        self.kind = kind
        self.scope = scope
        self._held = 0.0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((host, port))
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def address(self) -> tuple[str, int]:
        return self._sock.getsockname()

    def start(self) -> "RemoteCapacityServer":
        self._thread.start()
        return self

    def _serve(self) -> None:
        import json

        while not self._stop.is_set():
            try:
                data, peer = self._sock.recvfrom(65535)
            except OSError:
                continue
            try:
                request = json.loads(data.decode())
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            op = request.get("op")
            if op == ADVERTISE:
                reply = {
                    "op": "capacity",
                    "units": max(0.0, self.units - self._held),
                    "kind": self.kind,
                    "scope": self.scope,
                }
            elif op == RESERVE:
                wanted = float(request.get("units", 0.0))
                free = max(0.0, self.units - self._held)
                granted = wanted <= free
                if granted:
                    self._held += wanted
                reply = {
                    "op": "reserved",
                    "granted": granted,
                    "reason": "" if granted else f"only {free} free",
                }
            elif op == RELEASE:
                self._held = 0.0
                reply = {"op": "released"}
            else:
                reply = {"op": "error"}
            try:
                self._sock.sendto(json.dumps(reply).encode(), peer)
            except OSError:
                break

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
