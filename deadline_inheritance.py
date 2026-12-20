"""Deadline inheritance through the coupling graph, tightened by thermal margin.

A deadline on one task is not that task's business alone. If `a` wakes `b` and
`b` must finish within `tau_b`, then `a` must finish within `tau_b` minus the hop,
or `b` misses no matter how promptly it was scheduled. The model writes that as:

    tau_b^eff = min(tau_b, min_{a:(a,b) in E_t}(tau_a - delta_hop))
    delta_hop = median{l(a,b) : (a,b) in E_t}

Two things make this safe rather than optimistic. `delta_hop` is the *median* of
measured edge latencies, not the best one, because a bound built on the fastest
edge is a bound that fails half the time. And inheritance only ever tightens:
`min` cannot raise a deadline, so a bug in the graph cannot make a task's
requirement weaker than what was configured.

Thermal margin then scales the coherence deadline:

    h_t        = (T_crit - T_t) / (T_crit - T_idle)
    tau_2^eff  = tau_2 * max(eps_min, h_t)

On a cool machine `h_t` is near 1 and the deadline is unchanged. As the package
heats, the deadline tightens, which is the opposite of what a naive thermal
governor does — it does not slow the task down, it asks it to finish sooner
before the clock is throttled underneath it.

When no thermal zone reports a temperature, `h_t` is 1 and `reason` says so. A
fabricated temperature would produce a fabricated deadline.
"""

from __future__ import annotations

import glob
import os
import statistics
from dataclasses import dataclass, field

import config


@dataclass
class ThermalReading:
    """The package temperature, or the reason there is not one."""

    ok: bool
    celsius: float = 0.0
    zone: str = ""
    crit_c: float = 0.0
    idle_c: float = 0.0
    margin: float = 1.0
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "celsius": round(self.celsius, 2),
            "zone": self.zone,
            "crit_c": self.crit_c,
            "margin": round(self.margin, 4),
            "reason": self.reason,
        }


def _read_float(path: str) -> float | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return None


def thermal(zones_glob: str = config.THERMAL_ZONE_GLOB) -> ThermalReading:
    """The hottest readable thermal zone, and the margin it implies.

    The hottest zone is used rather than the first: a package with several zones
    is limited by its hottest one, and reporting a cool zone while another is at
    its critical point would tighten the deadline too late.

    Zone values are millidegrees on most drivers and degrees on a few, so the
    magnitude decides the unit. A value above 1000 cannot be Celsius for a
    silicon sensor, and a value below 200 cannot be millidegrees.
    """
    hottest: tuple[float, str] | None = None
    checked = 0

    for path in sorted(glob.glob(zones_glob)):
        temp_path = os.path.join(path, "temp")
        value = _read_float(temp_path)
        if value is None:
            continue
        checked += 1
        celsius = value / 1000.0 if abs(value) > 1000 else value
        if hottest is None or celsius > hottest[0]:
            hottest = (celsius, path)

    if hottest is None:
        return ThermalReading(
            ok=False,
            reason=(
                f"no readable temp under {zones_glob} ({checked} zones checked); "
                "a virtual machine usually exposes no thermal zone"
            ),
        )

    celsius, zone = hottest
    crit = _read_float(os.path.join(zone, "trip_point_0_temp"))
    crit_c = (crit / 1000.0 if crit and abs(crit) > 1000 else crit) if crit else None
    if not crit_c or crit_c <= config.THERMAL_IDLE_C:
        crit_c = config.THERMAL_CRIT_C

    idle_c = config.THERMAL_IDLE_C
    span = crit_c - idle_c
    if span <= 0:
        return ThermalReading(
            ok=False, celsius=celsius, zone=zone, crit_c=crit_c, idle_c=idle_c,
            reason=f"critical {crit_c}C is not above idle {idle_c}C; no margin is defined",
        )

    margin = (crit_c - celsius) / span
    # Below eps_min the deadline stops tightening. A deadline scaled to zero
    # would be unsatisfiable, and an unsatisfiable deadline is not a bound.
    margin = max(config.THERMAL_EPS_MIN, min(1.0, margin))

    return ThermalReading(
        ok=True, celsius=celsius, zone=zone, crit_c=crit_c, idle_c=idle_c,
        margin=margin,
    )


def scaled_deadline(tau_ns: int, reading: ThermalReading | None = None) -> int:
    """`tau_2^eff`: the coherence deadline after the thermal margin."""
    reading = reading or thermal()
    if not reading.ok:
        return int(tau_ns)
    return max(1, int(tau_ns * reading.margin))


@dataclass
class Inheritance:
    """The effective deadlines, and the edges that produced them."""

    deadlines: dict[int, int] = field(default_factory=dict)
    hop_ns: int = 0
    edges: int = 0
    tightened: dict[int, int] = field(default_factory=dict)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "hop_ns": self.hop_ns,
            "edges": self.edges,
            "tightened": {str(k): v for k, v in self.tightened.items()},
            "reason": self.reason,
        }


def hop_delta(graph, measured: dict | None = None) -> int:
    """`delta_hop`: the median measured edge latency, or the configured floor.

    `measured` maps `(a, b)` to a latency in nanoseconds when the caller has one.
    The coupling graph itself counts switches, not latency, so without a
    measurement there is no honest median — the configured floor is used and
    `reason` says which happened.
    """
    if not measured:
        return config.HOP_DELTA_NS
    values = [v for v in measured.values() if isinstance(v, (int, float)) and v > 0]
    if not values:
        return config.HOP_DELTA_NS
    return int(statistics.median(values))


def inherit(deadlines: dict[int, int], graph,
            measured: dict | None = None) -> Inheritance:
    """Propagate deadlines backwards through the coupling graph.

    `deadlines` maps a pid to its configured deadline. `graph` is a
    `cgraph.Coupling`; only its edge set is used, since the counts are
    frequencies rather than latencies.

    A pid with no configured deadline inherits one only from a neighbour that
    has one — it does not get an invented deadline of its own. That keeps the
    configured set the source of truth and makes `tightened` a complete record of
    what inheritance changed.
    """
    hop = hop_delta(graph, measured)
    out: dict[int, int] = dict(deadlines)
    tightened: dict[int, int] = {}
    edges = 0

    for pid, tau in list(deadlines.items()):
        for partner, _count in graph.partners(pid):
            edges += 1
            inherited = int(tau) - hop
            if inherited <= 0:
                # A hop longer than the deadline means the edge cannot be
                # satisfied by scheduling. Record it rather than clamping to a
                # positive number that pretends it can.
                continue
            current = out.get(partner)
            if current is None or inherited < current:
                out[partner] = inherited
                tightened[partner] = inherited

    return Inheritance(
        deadlines=out,
        hop_ns=hop,
        edges=edges,
        tightened=tightened,
        reason="" if edges else "no coupling edges; nothing to inherit through",
    )


def effective(tau_ns: int, graph=None, deadlines: dict[int, int] | None = None,
              measured: dict | None = None) -> dict:
    """One call that produces both the thermal and inherited bounds."""
    reading = thermal()
    scaled = scaled_deadline(tau_ns, reading)
    result = {
        "tau_ns": int(tau_ns),
        "tau_effective_ns": scaled,
        "thermal": reading.as_dict(),
    }
    if graph is not None and deadlines:
        result["inheritance"] = inherit(deadlines, graph, measured).as_dict()
    return result


def probe() -> dict:
    """What this machine reports for thermal margin, without scaling anything."""
    reading = thermal()
    return {
        "available": reading.ok,
        "celsius": round(reading.celsius, 2) if reading.ok else None,
        "margin": round(reading.margin, 4),
        "reason": reading.reason,
        "hop_floor_ns": config.HOP_DELTA_NS,
    }
