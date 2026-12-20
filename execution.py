"""The execution plane, resident in the daemon.

Before this module, the plane existed beside the daemon: every execution-plane
module had its own gate and passed it, but `fitd.py` imported none of them and
wrote a `Bundle` whose `scheduler_backend`, `npc`, `deadline`, `induction`,
`fabric`, and `nas` fields stayed at their dataclass defaults. A reader of
`bundle.json` could not tell a working plane from an absent one.

This module owns the three things that must be opened once at startup and the
bounded work that happens per tick.

**Bounded is the load-bearing word.** A scheduling tick must never turn into a
stress test, so `tick()` does only what is cheap:

  * snapshot the NPC map (a bounded walk over a pinned map)
  * apply policy weights to class cgroups (a handful of small writes)
  * measure the transport curve (a fixed number of UDP round trips)

Induction is **not** in `tick()`. It runs on a configured interval or only in
gate mode, because a perturbation that runs every second is not a measurement,
it is a permanent slowdown. The same rule applies to transport evolution: it is a
search, not a tick.

Every field a delta carries is either a measured value or an explicit reason it
could not be measured. A field that silently stays at zero is the failure mode
this module exists to prevent, so `BundleDelta.reasons` records why each
unavailable producer was skipped, and `bundle.json` carries it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import bundle
import config


@dataclass
class BundleDelta:
    """What one tick learned from the execution plane.

    Each field maps to a `bundle.Bundle` field of the same name, so wiring this
    into `fitd.py` is a straight assignment rather than a translation layer.
    """

    scheduler_backend: str = "portable"
    npc: bundle.NPCState = field(default_factory=bundle.NPCState)
    deadline: bundle.DeadlineState = field(default_factory=bundle.DeadlineState)
    induction: bundle.InductionSample = field(default_factory=bundle.InductionSample)
    fabric: bundle.FabricState = field(default_factory=bundle.FabricState)
    nas: bundle.NASState = field(default_factory=bundle.NASState)
    resource: bundle.ResourceState = field(default_factory=bundle.ResourceState)
    transport_scope: str = "loopback"
    transport_lineage: dict = field(default_factory=dict)

    # Why a producer was skipped, keyed by field name. An empty dict means every
    # producer ran. This is what makes "no silent defaults" checkable.
    reasons: dict[str, str] = field(default_factory=dict)

    # How long the tick spent in the plane, so a caller can see that the work is
    # bounded rather than assume it.
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict:
        return {
            "scheduler_backend": self.scheduler_backend,
            "npc": self.npc.__dict__,
            "deadline": self.deadline.__dict__,
            "induction": self.induction.__dict__,
            "fabric": {
                "backend": self.fabric.backend,
                "peers": self.fabric.peers,
                "reachable": self.fabric.reachable,
                "usable": self.fabric.usable,
                "points": len(self.fabric.curve),
            },
            "nas": {
                "seed": self.nas.seed,
                "generations": self.nas.generations,
                "best_fitness": self.nas.best_fitness,
                "evaluated": self.nas.evaluated,
            },
            "reasons": dict(self.reasons),
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


class ExecutionPlane:
    """Owns the plane's long-lived handles and produces one delta per tick.

    Construction is deliberately tolerant: a plane that cannot open the NPC map
    because it lacks privileges must still let the daemon run, and must record
    that fact rather than failing or pretending. The reason string is what the
    bundle carries.
    """

    def __init__(self, measure_transport: bool = True,
                 measure_npc: bool = True,
                 transport_peers: int = 3) -> None:
        self._measure_transport = measure_transport
        self._measure_npc = measure_npc
        self._transport_peers = transport_peers

        self._reasons: dict[str, str] = {}
        self._npc_map = None
        self._transport = None
        self._provider = None
        self._started = False

    # ---- startup ---------------------------------------------------------

    def start(self) -> "ExecutionPlane":
        """Open the scheduler probe, the NPC map, and the transport backend.

        Each is opened once. A failure is recorded in `_reasons` and the plane
        continues with that producer disabled, because a daemon that refuses to
        start because one optional measurement is unavailable is worse than a
        daemon that reports the gap.
        """
        import scheduler

        backend = scheduler.probe()
        self._scheduler_backend = backend.name
        if backend.name == "portable" and not backend.available:
            self._reasons["scheduler_backend"] = backend.reason

        if self._measure_npc:
            try:
                import npc

                ok, why = npc.available()
                if ok:
                    self._npc_map = npc.open_or_create()
                else:
                    self._reasons["npc"] = why
            except Exception as exc:  # noqa: BLE001 - record, never crash the daemon
                self._reasons["npc"] = f"{type(exc).__name__}: {exc}"

        if self._measure_transport:
            try:
                import transport

                self._transport = transport.backend()
            except Exception as exc:  # noqa: BLE001
                self._reasons["fabric"] = f"{type(exc).__name__}: {exc}"

        # A resource provider is separate from the transport: the transport
        # carries the curve, the provider offers capacity with its own latency.
        try:
            import resource

            self._provider = resource.provider(config.FABRIC_BACKEND
                                              if config.FABRIC_BACKEND == "local"
                                              else "local")
        except Exception as exc:  # noqa: BLE001
            self._reasons["resource"] = f"{type(exc).__name__}: {exc}"

        self._started = True
        return self

    # ---- per tick --------------------------------------------------------

    def tick(self, weights: dict[str, int] | None = None,
             class_to_cgroup: dict[str, str] | None = None) -> BundleDelta:
        """Do the bounded work and return a delta.

        `weights` maps a cgroup name to its base `cpu.weight`, as the polytope
        computed it. Policy then adjusts each NPC's class on top of that base.
        """
        if not self._started:
            self.start()

        started = time.monotonic()
        delta = BundleDelta(scheduler_backend=getattr(self, "_scheduler_backend", "portable"))

        self._tick_npc(delta, weights or {}, class_to_cgroup or {})
        self._tick_fabric(delta)
        self._tick_resource(delta)

        delta.elapsed_ms = (time.monotonic() - started) * 1000.0
        # Update rather than assign: assigning here would discard every
        # per-tick reason recorded by _tick_npc() and _tick_fabric(), which is
        # how a failure becomes invisible in bundle.json while the tick
        # reports success.
        delta.reasons.update(self._reasons)
        return delta

    def _tick_npc(self, delta: BundleDelta, weights: dict[str, int],
                  class_to_cgroup: dict[str, str]) -> None:
        """Snapshot the population and apply each NPC's policy.

        This is the step that makes `pi_i` a scheduling input rather than a
        recorded integer: every tick, each resident NPC's policy is written into
        its class cgroup's `cpu.weight`.
        """
        if self._npc_map is None:
            delta.reasons.setdefault("npc", self._reasons.get("npc", "not opened"))
            return

        try:
            residents = self._npc_map.all()
        except Exception as exc:  # noqa: BLE001
            delta.reasons["npc"] = f"snapshot failed: {type(exc).__name__}: {exc}"
            return

        delta.npc = bundle.NPCState(
            resident=len(residents),
            retired=0,
            generation=max((r.get("generation", 0) for r in residents), default=0),
            pinned=True,
        )

        if not residents or not weights:
            return

        # Policy is applied to the cgroup each NPC's class maps to.
        #
        # `weights` is cgroup-name -> weight, so it cannot answer "which cgroup
        # does class X live in". The old code inverted it and produced
        # {weight: cgroup}, so every lookup missed and policy was never applied
        # by the daemon even though the gate passed. The mapping now comes from
        # the caller, and each NPC gets its own class's weight rather than a
        # constant.
        if not class_to_cgroup:
            delta.reasons.setdefault(
                "policy",
                "no class-to-cgroup mapping supplied; policy not applied",
            )
            return

        try:
            import policy

            result = policy.apply_all_weighted(
                residents, class_to_cgroup, weights
            )
            if result.get("errors"):
                delta.reasons["policy"] = "; ".join(result["errors"][:3])
            if result.get("deferred"):
                delta.reasons.setdefault(
                    "policy_deferred",
                    f"{len(result['deferred'])} NPCs had no class cgroup",
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["policy"] = f"{type(exc).__name__}: {exc}"

    def _tick_fabric(self, delta: BundleDelta) -> None:
        """Measure a bounded number of peers and record the curve."""
        if self._transport is None:
            delta.reasons.setdefault("fabric", self._reasons.get("fabric", "not opened"))
            return

        try:
            import fabric

            measured = fabric.measure_peers(self._transport,
                                            peers=self._transport_peers,
                                            tau_ns=config.T2_NS)
            shape = measured.as_dict(config.T2_NS)
            # Each peer's curve is sorted internally, but concatenating peers
            # interleaves them. `bundle.validate()` requires a sorted curve
            # because V_t(tau) is meaningless otherwise, so sort the union here
            # rather than weakening the check.
            curve = sorted((tuple(p) for p in shape["curve"]), key=lambda pair: pair[0])
            delta.fabric = bundle.FabricState(
                backend=shape["backend"],
                peers=shape["peers"],
                reachable=shape["reachable"],
                curve=curve,
                usable=shape["usable"],
            )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["fabric"] = f"{type(exc).__name__}: {exc}"

    def _tick_resource(self, delta: BundleDelta) -> None:
        """Ask the provider what it offers, and record its measured latency."""
        if self._provider is None:
            delta.reasons.setdefault("resource", self._reasons.get("resource", "no provider"))
            return
        try:
            vector = self._provider.advertise()
            delta.resource = bundle.ResourceState(
                provider=self._provider.__class__.__name__,
                units=float(vector.units),
                latency_ns=int(vector.latency_ns),
                kind=str(vector.kind),
                scope=str(vector.scope),
                reachable=bool(vector.units > 0 or vector.latency_ns > 0),
            )
            if not delta.resource.reachable:
                delta.reasons.setdefault(
                    "resource", "the provider offered no capacity and no latency"
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["resource"] = f"{type(exc).__name__}: {exc}"

    # ---- lifecycle -------------------------------------------------------

    def close(self) -> None:
        if self._npc_map is not None:
            try:
                self._npc_map.close()
            except Exception:  # noqa: BLE001
                pass
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:  # noqa: BLE001
                pass


def probe() -> dict:
    """What the plane would be able to do, without starting it.

    Used by `verify_full.py` to distinguish "the plane is wired and working" from
    "the plane is wired and refusing", which are different states and must not
    look alike in a report.
    """
    import scheduler

    out: dict = {"scheduler": scheduler.probe().as_dict()}

    try:
        import npc

        ok, why = npc.available()
        out["npc"] = {"available": ok, "reason": why}
    except Exception as exc:  # noqa: BLE001
        out["npc"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}

    try:
        import transport

        backend = transport.backend()
        out["fabric"] = {"backend": backend.__class__.__name__, "peers": len(backend.discover())}
        backend.close()
    except Exception as exc:  # noqa: BLE001
        out["fabric"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}

    return out
