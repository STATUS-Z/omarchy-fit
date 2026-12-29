"""dead(B) and alive(S): does this machine have a boundary and any activity?

A system that has stopped participating and stopped doing anything is dead. Not
failed — dead. The distinction matters because the two want opposite responses: a
failure is something to fix, and a dead boundary is something to stop claiming.

    activity(B) = 1[ control_writes > 0 or reader.processed > 0 or boost.fired = 1 ]
    boundary(S) = 1[ fabric.peers > 0 or fabric.reachable = 1 or resource.units > 0 ]
    dead(B)     <->  boundary(S) = 0  and  activity(B) = 0
    alive(S)    <->  not dead(B)

Both terms are measured from the bundle. Neither is a judgement: a laptop with no
fabric and no workloads reports `dead`, and that is a true statement about its
position in the system rather than a fault. The gate row says which term was zero,
so a reader can tell "nothing is running" from "nothing is connected".

The one thing this module must not do is treat an unreadable bundle as death. An
absent measurement is not a measurement of absence; a missing bundle means the
question was not asked, so the answer is a refusal with a reason.
"""

from __future__ import annotations

from dataclasses import dataclass

import config


@dataclass
class Life:
    """The two terms and the verdict."""

    ok: bool
    dead: bool = False
    activity: int = 0
    boundary: int = 0
    control_writes: int = 0
    reader_processed: int = 0
    boost_fired: int = 0
    fabric_peers: int = 0
    fabric_reachable: int = 0
    resource_units: float = 0.0
    reason: str = ""

    @property
    def alive(self) -> bool:
        return bool(self.ok and not self.dead)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "state": "dead" if self.dead else ("alive" if self.ok else "unmeasured"),
            "dead": self.dead,
            "alive": self.alive,
            "activity": self.activity,
            "boundary": self.boundary,
            "control_writes": self.control_writes,
            "reader_processed": self.reader_processed,
            "boost_fired": self.boost_fired,
            "fabric_peers": self.fabric_peers,
            "fabric_reachable": self.fabric_reachable,
            "resource_units": round(self.resource_units, 3),
            "reason": self.reason,
        }


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def measure(bundle: dict | None) -> Life:
    """Compute the two terms from a bundle, or refuse when it is absent."""
    if not isinstance(bundle, dict) or not bundle:
        return Life(ok=False, reason="no bundle; liveness was not measured")

    reader = bundle.get("reader") or {}
    boost = bundle.get("boost") or {}
    fabric = bundle.get("fabric") or {}
    resource = bundle.get("resource") or {}

    # `control_writes` is the daemon's own write count to the control plane. It is
    # not present in every bundle version, so an absent key is zero writes rather
    # than a missing term: a daemon that wrote nothing wrote nothing.
    control_writes = _int(bundle.get("control_writes"), 0)
    reader_processed = _int(reader.get("processed"), 0)
    boost_fired = 1 if str(boost.get("status", "")) == "fired" else 0

    activity = int(
        control_writes > 0 or reader_processed > 0 or boost_fired == 1
    )

    fabric_peers = _int(fabric.get("peers"), 0)
    fabric_reachable = 1 if fabric.get("reachable") is True else 0
    resource_units = _float(resource.get("units"), 0.0)

    boundary = int(
        fabric_peers > 0 or fabric_reachable == 1 or resource_units > 0
    )

    dead = boundary == 0 and activity == 0

    reason = ""
    if dead:
        reason = (
            "no boundary (no fabric peers, not reachable, no resource units) "
            "and no activity (no control writes, no reader events, boost not fired)"
        )

    return Life(
        ok=True,
        dead=dead,
        activity=activity,
        boundary=boundary,
        control_writes=control_writes,
        reader_processed=reader_processed,
        boost_fired=boost_fired,
        fabric_peers=fabric_peers,
        fabric_reachable=fabric_reachable,
        resource_units=resource_units,
        reason=reason,
    )


def load_bundle() -> dict | None:
    """The bundle from disk, or None. Kept separate so tests can pass a dict."""
    import json
    try:
        with open(config.BUNDLE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def probe() -> dict:
    """Whether liveness can be measured here, without measuring it."""
    bundle = load_bundle()
    if bundle is None:
        return {
            "available": False,
            "reason": f"no readable bundle at {config.BUNDLE}",
        }
    return {"available": True, "reason": "", "ticks": bundle.get("ticks")}
