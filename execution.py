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

    # The composition layer. Each of these is a classification or a bound over
    # state the tick already produced, so none of them adds I/O to the tick path.
    alignment: dict = field(default_factory=dict)
    energy_per_class: dict = field(default_factory=dict)
    self_overhead: dict = field(default_factory=dict)
    thermal: dict = field(default_factory=dict)
    layers: dict = field(default_factory=dict)
    negotiation: dict = field(default_factory=dict)
    upgrade: dict = field(default_factory=dict)

    # The autocatalytic boost. A `BoostState` rather than a dict so the bundle's
    # validator can read `.status` and `.rate` without a translation step.
    boost: bundle.BoostState = field(default_factory=bundle.BoostState)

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
            "alignment": dict(self.alignment),
            "energy_per_class": dict(self.energy_per_class),
            "self_overhead": dict(self.self_overhead),
            "thermal": dict(self.thermal),
            "layers": dict(self.layers),
            "negotiation": dict(self.negotiation),
            "upgrade": dict(self.upgrade),
            "boost": self.boost.as_dict(),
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

        # Per-cgroup energy attribution. This is the composition the model asks
        # for: RAPL gives a whole-package delta, `cpu.stat` gives each class's
        # share of it, and the product is a per-class joule figure that a
        # throughput-per-watt can be computed from.
        try:
            import energy

            self._energy = energy
        except Exception as exc:  # noqa: BLE001
            self._energy = None
            self._reasons["energy"] = f"{type(exc).__name__}: {exc}"

        self._started = True

        # The composition layer's long-lived state. The alignment distribution
        # accumulates across ticks, so it must outlive one, and the replay log is
        # opened once rather than per tick.
        import alignment_classifier

        self._alignment = alignment_classifier.AlignmentState()
        self._tick_index = 0

        # The upgrade state machine is loaded at startup so a transaction that is
        # still open from a previous boot is recovered before the first tick
        # writes anything.
        try:
            import upgrade

            self._upgrade = upgrade
            recovered, message = upgrade.recover()
            if recovered:
                self._reasons["upgrade_recovered"] = message
        except Exception as exc:  # noqa: BLE001
            self._upgrade = None
            self._reasons["upgrade"] = f"{type(exc).__name__}: {exc}"

        # The boost layer's long-lived state: a bounded history of (at, boost,
        # fabric, cap_imposed) samples, which the sustain estimate and the
        # trajectory gate both read. It must outlive a tick, and it is bounded so a
        # daemon that runs for months cannot grow it without limit.
        try:
            import boost

            self._boost = boost
            self._boost_history: list[dict] = []
            import dispatch

            self._dispatcher, dispatch_reason = dispatch.configured()
            if self._dispatcher is None:
                self._reasons["dispatch"] = dispatch_reason
        except Exception as exc:  # noqa: BLE001
            self._boost = None
            self._boost_history = []
            self._dispatcher = None
            self._reasons["boost"] = f"{type(exc).__name__}: {exc}"

        return self

    # ---- per tick --------------------------------------------------------

    def tick(self, weights: dict[str, int] | None = None,
             class_to_cgroup: dict[str, str] | None = None,
             deadlines: dict[int, int] | None = None,
             graph=None) -> BundleDelta:
        """Do the bounded work and return a delta.

        `weights` maps a cgroup name to its base `cpu.weight`, as the polytope
        computed it. Policy then adjusts each NPC's class on top of that base.

        `deadlines` maps a pid to a configured deadline, and `graph` is the
        coupling graph. Both are optional: without them inheritance is skipped
        with a reason rather than silently producing a deadline nobody configured.
        """
        if not self._started:
            self.start()

        started = time.monotonic()
        delta = BundleDelta(scheduler_backend=getattr(self, "_scheduler_backend", "portable"))

        self._tick_npc(delta, weights or {}, class_to_cgroup or {})
        self._tick_fabric(delta)
        self._tick_resource(delta)
        self._tick_energy(delta)
        self._tick_thermal(delta, deadlines, graph)
        self._tick_layers(delta, deadlines)
        self._tick_negotiation(delta, weights or {})
        self._tick_overhead(delta)
        self._tick_alignment(delta, weights or {})
        self._tick_upgrade(delta)
        self._tick_boost(delta, weights or {}, deadlines, graph)
        self._tick_replay(delta, weights or {})

        delta.elapsed_ms = (time.monotonic() - started) * 1000.0
        # Update rather than assign: assigning here would discard every
        # per-tick reason recorded by _tick_npc() and _tick_fabric(), which is
        # how a failure becomes invisible in bundle.json while the tick
        # reports success.
        delta.reasons.update(self._reasons)
        return delta

    def _tick_thermal(self, delta: BundleDelta, deadlines: dict[int, int] | None,
                      graph) -> None:
        """Thermal margin and deadline inheritance, both bounded reads.

        The thermal read is a handful of small files under `/sys/class/thermal`;
        the inheritance is a walk over at most `K_NEIGHBOURS` edges per pid. Neither
        can grow with the machine.
        """
        try:
            import deadline_inheritance

            reading = deadline_inheritance.thermal()
            scaled = deadline_inheritance.scaled_deadline(config.T2_NS, reading)
            delta.thermal = {
                "ok": reading.ok,
                "celsius": round(reading.celsius, 2) if reading.ok else None,
                "margin": round(reading.margin, 4),
                "tau_ns": config.T2_NS,
                "tau_effective_ns": scaled,
                "reason": reading.reason,
            }
            if not reading.ok:
                delta.reasons.setdefault("thermal", reading.reason)

            if graph is not None and deadlines:
                inherited = deadline_inheritance.inherit(deadlines, graph)
                delta.thermal["inheritance"] = inherited.as_dict()
            else:
                delta.reasons.setdefault(
                    "inheritance",
                    "no deadline set or no coupling graph supplied; nothing to inherit",
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["thermal"] = f"{type(exc).__name__}: {exc}"

    def _tick_layers(self, delta: BundleDelta, deadlines: dict[int, int] | None) -> None:
        """Two-layer separation, evaluated against the coherent set's own demand.

        The guaranteed share comes from the weights the polytope wrote: a class at
        `cpu.weight` `w` out of a total `W` holds `w / W` of the CPU. That is the
        reservation the kernel actually enforces, so it is the right number to
        compare the requirement against.
        """
        try:
            import scheduling_layers

            tasks = []
            for pid, tau in (deadlines or {}).items():
                tasks.append(scheduling_layers.Task(
                    pid=pid,
                    deadline_ns=tau,
                    runtime_ns=config.DEADLINE_RUNTIME_NS,
                    period_ns=config.DEADLINE_PERIOD_NS,
                ))

            coherent, classed = scheduling_layers.partition(tasks)
            required, problem = scheduling_layers.required_bandwidth(coherent)
            delta.layers = {
                "coherent": len(coherent),
                "classed": len(classed),
                "required": round(required, 4),
                "epsilon": config.LAYER_EPSILON,
                "reason": problem,
            }
            if problem:
                delta.reasons.setdefault("layers", problem)
        except Exception as exc:  # noqa: BLE001
            delta.reasons["layers"] = f"{type(exc).__name__}: {exc}"

    def _tick_negotiation(self, delta: BundleDelta, weights: dict[str, int]) -> None:
        """Run one negotiation round over the resident NPCs.

        The pressure driving the proposals is the coherent layer's own utilisation,
        which the layers tick already computed. Using it here is what makes
        negotiation a response to measured demand rather than to a guess.

        The policies negotiated are recorded but not applied: `policy.py` applies
        weights from the NPC map's own `policy_id`, so writing a negotiated value
        back into the map is a separate act. Recording the round without applying
        it would be dishonest if the row claimed the policy changed, so the row
        reports accepted/rejected counts and the caller can see that the map is
        still the source of truth.
        """
        if self._npc_map is None:
            delta.reasons.setdefault("negotiation", "no NPC map; nothing to negotiate")
            return
        try:
            import negotiation

            residents = self._npc_map.all()
            if not residents:
                delta.reasons.setdefault("negotiation", "no resident NPCs")
                return

            pressure = float(delta.layers.get("required", 0.0))
            result = negotiation.round_for(residents, pressure)
            delta.negotiation = result.as_dict()
        except Exception as exc:  # noqa: BLE001
            delta.reasons["negotiation"] = f"{type(exc).__name__}: {exc}"

    def _tick_boost(self, delta: BundleDelta, weights: dict[str, int],
                    deadlines: dict[int, int] | None, graph) -> None:
        """The autocatalytic draw: window, rate, spike, dispatch, loop, trajectory.

        Bounded work only. The window predicate is four field reads, the rate is one
        subprocess at most (the local probe), dispatch is a protocol call, and the
        loop and trajectory are arithmetic over a bounded history. Nothing here
        blocks, sleeps, or scans.

        The history is appended on *every* tick, including closed ones, because the
        trajectory gate needs to see a flat stretch to know it was flat. Recording
        only fired ticks would make every trajectory monotone by construction.
        """
        if self._boost is None:
            delta.reasons.setdefault("boost", self._reasons.get("boost", "not loaded"))
            return

        try:
            # The bundle the boost reads. Built from the delta's own fields plus
            # the state the tick already produced, so the boost sees what this tick
            # measured rather than what the last written bundle said.
            import bundle as bundle_module

            view = bundle_module.Bundle(
                fabric=delta.fabric,
                deadline=delta.deadline,
                alignment_distribution=delta.alignment,
                energy_per_class=delta.energy_per_class,
                upgrade_state=delta.upgrade,
            )
            # `thermal` is not a declared Bundle field; the boost reads it with
            # getattr for exactly this reason.
            view.thermal = delta.thermal

            local_probe = self._boost.probe_local()
            result = self._boost.state(
                view,
                deadlines=deadlines,
                graph=graph,
                history=self._boost_history,
                local_probe=local_probe,
            )

            # ---- dispatch, only when the window is open --------------------
            fabric_before = float(getattr(delta.fabric, "usable", 0.0) or 0.0)
            if result.status == "fired":
                import dispatch

                receipt = dispatch.dispatch(
                    critical=["crit"],
                    fabric=delta.fabric,
                    slack_ns=int(result.window.get("slack_ns", 0)),
                    dispatcher=self._dispatcher,
                )
                result.displaced = float(
                    self._boost.displaced(
                        local_competition=float(len(weights)),
                        boost_rate=self._boost.BoostRate(total=float(
                            (result.rate or {}).get("total", 0.0)
                        )),
                    )["displaced"]
                )

                # Re-evaluate with the dispatch outcome rather than patching
                # `autocatalytic` afterwards. The loop requires the fabric to grow,
                # and only the receipt knows whether it did; patching the flag here
                # meant `state()` could still return a true value that any other
                # caller would trust.
                result = self._boost.state(
                    view,
                    deadlines=deadlines,
                    graph=graph,
                    history=self._boost_history,
                    local_probe=local_probe,
                    fabric_grew=receipt.grew,
                )
                result.displaced = float(
                    self._boost.displaced(
                        local_competition=float(len(weights)),
                        boost_rate=self._boost.BoostRate(total=float(
                            (result.rate or {}).get("total", 0.0)
                        )),
                    )["displaced"]
                )
                if not receipt.ok:
                    result.reason = (result.reason + "; " if result.reason else "") + (
                        f"dispatch refused: {receipt.reason}"
                    )
                elif not receipt.grew:
                    result.reason = (result.reason + "; " if result.reason else "") + (
                        "the fabric did not grow after dispatch, so the loop is not "
                        "autocatalytic on this machine"
                    )

            # ---- history ---------------------------------------------------
            self._boost_history.append({
                "at": time.monotonic(),
                "boost": float((result.rate or {}).get("total", 0.0)),
                "fabric": fabric_before,
                "cap_imposed": bool(result.cap_imposed),
            })
            if len(self._boost_history) > config.BOOST_HISTORY_MAX:
                del self._boost_history[: len(self._boost_history) // 2]

            # The trajectory needs history, so it is evaluated after the append and
            # overwrites the pre-append verdict.
            traj = self._boost.trajectory(self._boost_history)
            result.trajectory_monotone = bool(traj["monotone"])
            if result.status == "fired" and not traj["ok"] and traj["reason"]:
                result.reason = (result.reason + "; " if result.reason else "") + traj["reason"]

            delta.boost = result
            if result.status != "fired":
                delta.reasons.setdefault(
                    "boost", result.reason or f"boost status is {result.status}"
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["boost"] = f"{type(exc).__name__}: {exc}"

    def _tick_overhead(self, delta: BundleDelta) -> None:
        """The daemon's share of machine CPU, bounded by `SELF_OVERHEAD_MAX`.

        The lifetime average is used rather than an interval measurement: the tick
        must not sleep, and the lifetime ratio is the number that would move if the
        daemon became expensive.
        """
        try:
            import self_overhead

            measured = self_overhead.measure()
            delta.self_overhead = measured.as_dict()
            if not measured.ok:
                delta.reasons.setdefault("self_overhead", measured.reason)
            elif not measured.gate():
                delta.reasons.setdefault(
                    "self_overhead",
                    f"ratio {measured.ratio:.4f} exceeds the bound "
                    f"{config.SELF_OVERHEAD_MAX}",
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["self_overhead"] = f"{type(exc).__name__}: {exc}"

    def _tick_alignment(self, delta: BundleDelta, weights: dict[str, int]) -> None:
        """Classify this tick's control writes and accumulate the distribution.

        Each weight write is a decision. It enforces the structure when the weight
        is inside the cgroup range and above the cold floor, and relaxes it when
        the polytope produced a weight outside what the kernel accepts — which
        would mean the simplex was violated and the write was clamped.
        """
        try:
            import alignment_classifier

            decisions = []
            for cgroup, weight in weights.items():
                weight = int(weight)
                inside = 1 <= weight <= 10000
                decisions.append(alignment_classifier.Decision(
                    kind="cpu.weight",
                    detail=cgroup,
                    enforces=inside,
                    relaxes=not inside,
                    # A weight at or above the hot floor keeps the class's share;
                    # below it the class is being demoted, which reduces the
                    # capacity available to admitted work.
                    delta_v=(1.0 if weight >= config.HOT_WEIGHT else -1.0),
                ))

            cells = [self._alignment.observe(d) for d in decisions]
            delta.alignment = self._alignment.as_dict()
            delta.alignment["cells"] = cells[:8]
            if not decisions:
                # No control writes means nothing to classify. Recording that is
                # the difference between "every decision was Lawful" and "no
                # decision was made", and only one of those is evidence.
                delta.reasons.setdefault(
                    "alignment", "no control writes this tick; nothing to classify"
                )
            elif not self._alignment.gate():
                delta.reasons.setdefault(
                    "alignment",
                    f"{self._alignment.chaotic_evil} Chaotic Evil decision(s) "
                    "in the distribution; the gate refuses",
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["alignment"] = f"{type(exc).__name__}: {exc}"

    def _tick_upgrade(self, delta: BundleDelta) -> None:
        """The bracket's current state, and recovery when a post-hook was skipped.

        Recovery is attempted every tick and is cheap when there is nothing to do:
        one `stat` on the transaction record. Pacman skips post-transaction hooks
        on failure, so this is the only path that resumes a plane left paused by a
        failed upgrade.
        """
        if self._upgrade is None:
            delta.reasons.setdefault("upgrade", self._reasons.get("upgrade", "not loaded"))
            return

        try:
            recovered, message = self._upgrade.recover()
            if recovered:
                delta.reasons["upgrade_recovered"] = message
            delta.upgrade = self._upgrade.bracket_state()
            if not delta.upgrade.get("phase"):
                delta.reasons.setdefault("upgrade", "no bracket state")
        except Exception as exc:  # noqa: BLE001
            delta.reasons["upgrade"] = f"{type(exc).__name__}: {exc}"

    def _tick_replay(self, delta: BundleDelta, weights: dict[str, int]) -> None:
        """Record this tick so it can be replayed, and count the log.

        The record carries the weights and the effective deadline. The policy map
        is not in it because the daemon applies policy per NPC rather than per
        class; a record without policies replays as an identity transform, which is
        exactly what the transition should produce for it.
        """
        try:
            import replay

            self._tick_index += 1
            tau = config.T2_NS
            if delta.thermal.get("tau_effective_ns"):
                tau = int(delta.thermal["tau_effective_ns"])

            # Only record ticks that wrote something. A tick with no control
            # writes has nothing to replay against, and recording it made 59 of 71
            # entries unreplayable — which read as a replay failure rate rather
            # than as an accurate count of idle ticks. The log is evidence, so it
            # holds only ticks that carry evidence.
            if not weights:
                delta.reasons.setdefault(
                    "replay",
                    "no control writes this tick; nothing to record or replay",
                )
                return

            record = replay.Record(
                tick=self._tick_index,
                weights={name: int(w) for name, w in weights.items()},
                policies={},
                tau_ns=tau,
                writes={name: int(w) for name, w in weights.items()},
            )
            if not replay.append(record):
                delta.reasons.setdefault(
                    "replay", f"could not append to {replay.LOG_PATH}"
                )
        except Exception as exc:  # noqa: BLE001
            delta.reasons["replay"] = f"{type(exc).__name__}: {exc}"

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

        if not residents:
            # The map is open and readable but holds nothing. That is a legitimate
            # state — no NPC has been spawned yet — and it must be *recorded*, not
            # returned silently: `bundle.validate()` rejects a zero `npc.resident`
            # with no reason, which is exactly what happened here. The bundle was
            # never written at all, so the daemon ran and reported nothing.
            delta.reasons.setdefault(
                "npc",
                "the NPC map is open but holds no records; no identity has been "
                "spawned since the map was created",
            )
            return

        if not weights:
            delta.reasons.setdefault(
                "npc",
                f"{len(residents)} NPC(s) resident but no class weights were "
                "supplied, so no policy could be applied",
            )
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

    def _tick_energy(self, delta: BundleDelta) -> None:
        """Attribute energy per class, or record why it cannot be attributed.

        No `work` is passed: the tick must not spend energy measuring energy, so
        this reports usage shares and, when RAPL is readable, the package total
        since the last tick. A machine without RAPL gets `shares only` with the
        interface named, which is a completed row rather than a gap.
        """
        if self._energy is None:
            delta.reasons.setdefault("energy", self._reasons.get("energy", "not loaded"))
            return
        try:
            attribution = self._energy.measure(work=None)
            delta.energy_per_class = attribution.as_dict()
            if not attribution.ok:
                delta.reasons.setdefault("energy", attribution.reason)
        except Exception as exc:  # noqa: BLE001
            delta.reasons["energy"] = f"{type(exc).__name__}: {exc}"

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
