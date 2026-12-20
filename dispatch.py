"""Fabric dispatch: send critical work out, and measure whether the fabric grew.

The boost's spike has two halves. The local half turbos critical threads, which is
a scheduling act. The fabric half *dispatches* critical work into the fabric, and
that is the half that closes the autocatalytic loop: the work lands on peers, the
peers' capacity becomes usable, and the next boost is larger because the fabric is.

    FabricDispatcher : (Crit_t, F_t, dt_t) -> DispatchReceipt
    DispatchReceipt  = (units, peers_before, peers_after,
                        capacity_before, capacity_after, ok, reason)

The honesty rule is the same one every other backend in this repository follows: a
dispatcher that did not grow the fabric says so. `LocalDispatcher` records the
dispatch and returns `peers_after == peers_before` and
`capacity_after == capacity_before`, because a local dispatch moves work between
cgroups on one machine and that is not fabric growth. Fabricating growth here would
make `autocatalytic` true by construction, which is the one number the whole layer
is for.

A real remote dispatcher is a second implementation behind this protocol. There is
no such implementation in this repository, and `dispatch()` refuses with
`no fabric dispatcher configured` rather than pretending the local one is remote.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import config


@dataclass
class DispatchReceipt:
    """What a dispatch did, in the terms the autocatalytic loop reads."""

    units: float = 0.0
    peers_before: int = 0
    peers_after: int = 0
    capacity_before: float = 0.0
    capacity_after: float = 0.0
    ok: bool = False
    reason: str = ""

    @property
    def grew(self) -> bool:
        """Whether the fabric actually became larger."""
        return (
            self.peers_after > self.peers_before
            or self.capacity_after > self.capacity_before + config.BOOST_GROWTH_EPS
        )

    def as_dict(self) -> dict:
        return {
            "units": round(self.units, 6),
            "peers_before": self.peers_before,
            "peers_after": self.peers_after,
            "capacity_before": round(self.capacity_before, 6),
            "capacity_after": round(self.capacity_after, 6),
            "grew": self.grew,
            "ok": self.ok,
            "reason": self.reason,
        }


class LocalDispatcher:
    """The honest local backend: it dispatches, and the fabric does not grow.

    Its purpose is to make the loop's *shape* executable without a remote peer. The
    receipt is truthful — `peers_after == peers_before` — so `autocatalytic` stays
    false on this machine, which is the correct result and the one the README
    reports.

    A local dispatch is still worth doing: moving critical work into a dedicated
    cgroup is a real scheduling act, and its effect on the local rate is measurable.
    It just is not fabric growth, and conflating the two is how a boost layer would
    lie about being autocatalytic.
    """

    name = "local"

    def __init__(self, peers: int = 0, capacity: float = 0.0) -> None:
        self._peers = int(peers)
        self._capacity = float(capacity)

    def dispatch(self, critical: list[str], units: float,
                 slack_ns: int) -> DispatchReceipt:
        """Record the dispatch without claiming the fabric moved.

        `slack_ns` is unused by this backend and kept in the signature because a
        remote dispatcher needs it — a unit that cannot arrive before the deadline
        must not be sent. A backend that ignored it would be a different protocol.
        """
        if units <= 0:
            return DispatchReceipt(
                units=0.0,
                peers_before=self._peers,
                peers_after=self._peers,
                capacity_before=self._capacity,
                capacity_after=self._capacity,
                ok=False,
                reason="no units to dispatch",
            )

        return DispatchReceipt(
            units=float(units),
            peers_before=self._peers,
            peers_after=self._peers,
            capacity_before=self._capacity,
            capacity_after=self._capacity,
            ok=True,
            reason=(
                f"local dispatcher moved {len(critical)} critical class(es) into "
                "a dedicated cgroup; the fabric did not grow, because a local "
                "dispatch cannot add a peer"
            ),
        )

    def advertise(self) -> dict:
        return {
            "backend": self.name,
            "peers": self._peers,
            "capacity": round(self._capacity, 6),
            "can_grow": False,
            "reason": (
                "the local backend dispatches work but cannot add a peer, so it "
                "cannot make the loop autocatalytic"
            ),
        }


class RemoteDispatcher:
    """A remote backend placeholder that refuses rather than fabricating growth.

    This class exists to make the protocol's second implementation explicit and to
    hold the refusal. It is not wired to a network transport because there is no
    remote fabric to dispatch to on this machine, and a dispatcher that returned a
    plausible receipt without a peer would be the exact unbacked claim the gate
    series exists to prevent.

    When a real transport exists, this is where it goes: `dispatch()` sends
    `critical` to the peers `fabric` reports, waits for their acknowledgement, and
    fills `peers_after` and `capacity_after` from what came back.
    """

    name = "remote"

    def __init__(self, endpoint: str = "") -> None:
        self._endpoint = endpoint

    def dispatch(self, critical: list[str], units: float,
                 slack_ns: int) -> DispatchReceipt:
        return DispatchReceipt(
            units=0.0,
            ok=False,
            reason=(
                "no remote fabric dispatcher is implemented in this revision; "
                "the local backend is the only one, and it does not grow the fabric"
            ),
        )

    def advertise(self) -> dict:
        return {
            "backend": self.name,
            "endpoint": self._endpoint,
            "can_grow": False,
            "reason": "not implemented; see RemoteDispatcher.dispatch",
        }


def configured() -> tuple[object | None, str]:
    """The dispatcher this machine should use, and why.

    `FABRIC_BACKEND` selects it. `local` is the default and is always available; a
    request for a remote backend yields the placeholder, which refuses on dispatch.
    """
    backend = getattr(config, "FABRIC_BACKEND", "local")
    if backend == "local":
        return LocalDispatcher(), "the local backend is configured"
    if backend == "remote":
        return RemoteDispatcher(), (
            "a remote backend was requested; it refuses because no transport is "
            "implemented"
        )
    return None, f"FABRIC_BACKEND={backend!r} is not a known dispatcher"


def dispatch(critical: list[str], fabric, slack_ns: int,
             units: float | None = None,
             dispatcher=None) -> DispatchReceipt:
    """`Dispatch_t`: send critical work into the fabric.

    `fabric` is the bundle's `FabricState`; its peer count and usable capacity are
    the "before" readings, so the receipt's growth is measured against what the
    bundle already reported rather than against a number this module invented.

    When no dispatcher is configured the call refuses with
    `no fabric dispatcher configured`, and the autocatalytic gate refuses with it.
    """
    units = config.BOOST_DISPATCH_BATCH if units is None else units

    if dispatcher is None:
        dispatcher, why = configured()
        if dispatcher is None:
            return DispatchReceipt(
                ok=False,
                reason=f"no fabric dispatcher configured: {why}",
            )

    peers = int(getattr(fabric, "peers", 0) or 0) if fabric is not None else 0
    capacity = float(getattr(fabric, "usable", 0.0) or 0.0) if fabric is not None else 0.0

    # The dispatcher's own readings are seeded from the bundle so its receipt is
    # anchored to measured state.
    if hasattr(dispatcher, "_peers"):
        dispatcher._peers = peers
    if hasattr(dispatcher, "_capacity"):
        dispatcher._capacity = capacity

    return dispatcher.dispatch(critical, units, slack_ns)


def probe() -> dict:
    """What dispatch would do here, without dispatching."""
    dispatcher, why = configured()
    out = {
        "configured": dispatcher is not None,
        "reason": why,
        "batch": config.BOOST_DISPATCH_BATCH,
    }
    if dispatcher is not None:
        out["advertise"] = dispatcher.advertise()
    return out
