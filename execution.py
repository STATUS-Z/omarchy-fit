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

    # The lawful side. A `ReaderState` and a `SiphonState` for the same reason the
    # boost is typed: the validator reads `.status`, `.cell`, `.cpu_ns`, and
    # `.retry` directly, and a dict would let a missing key pass as absent.
    reader: bundle.ReaderState = field(default_factory=bundle.ReaderState)
    siphon: bundle.SiphonState = field(default_factory=bundle.SiphonState)

    # What the kernel actually holds for `cpu.weight` after policy wrote it, plus the
    # bounded arbitration experiment. See `bundle.Bundle.policy`.
    policy: dict = field(default_factory=dict)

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
        # The last arbitration experiment, or None until it has been run. Populated by
        # `run_arbitration()`; a tick must never launch it, because it deliberately
        # creates contention and a monitor that fights its own subject is not a monitor.
        self._arbitration: dict | None = None
        # What `_tick_fabric` last measured as usable, so the siphon reads the same
        # figure the bundle publishes rather than recomputing a second, different one.
        self._fabric_usable: float = 0.0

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

        # The lawful reader. Its architecture is chosen by F-053 at runtime, so
        # what is created here is only the state that outlives a tick: the measured
        # metrics per candidate, and the last selection. Nothing is measured until
        # a window closes, and until then the bundle records `not_run` with a
        # reason rather than a default.
        try:
            import reader_fitness

            self._reader_fitness = reader_fitness
            self._reader_measured: dict = {}
            self._reader_selection = None
            self._reader_last = None
            self._reader_reasons: list[str] = []
        except Exception as exc:  # noqa: BLE001
            self._reader_fitness = None
            self._reader_measured = {}
            self._reader_selection = None
            self._reader_last = None
            self._reasons["reader"] = f"{type(exc).__name__}: {exc}"

        # The lawful transport channel. Constructed with the transport when one is
        # open, so its receipts describe a real peer count rather than zero.
        #
        # `Siphon` reads `peers` and `capacity()` from whatever it is given. The
        # transport object exposes neither, so it is wrapped in a small adapter
        # rather than being passed raw: a Siphon that silently read zero peers off
        # the wrong object would report a truthful-looking receipt about nothing.
        try:
            import siphon

            class _TransportPeers:
                """Adapter giving `Siphon` the two members it reads.

                `peers` comes from the plane's tracked count, and `capacity()` is
                the transport's own figure when it publishes one. Both are read at
                call time, so a receipt reflects the fabric as it is when the send
                happens rather than when the plane started.
                """

                def __init__(self, plane):
                    self._plane = plane

                @property
                def peers(self):
                    return len(getattr(self._plane, "_transport_peers", ()) or ())

                def capacity(self):
                    """Usable capacity in units, as the bundle publishes it.

                    Three wrong versions came before this one, each returning 0.0 and
                    each reading as a verdict rather than an absence:

                      * `usable_capacity()` called with no argument, which raised;
                      * a bare `capacity` attribute, which does not exist;
                      * `usable_capacity` looked up on `LocalBackend`, which has no such
                        method -- the one on `transport.py` belongs to a different class.

                    A fourth was wrong in a subtler way and broke conservation: this
                    summed `advertise()`, while `fabric.usable` in the bundle came from
                    the *curve*. Two different arithmetic paths produced two different
                    numbers, so the siphon could send 4.0 units into a fabric the bundle
                    reported as holding 1.27, and the conservation gate caught the
                    disagreement as an overrun.

                    The fix is not to reconcile them but to have one source. The plane
                    measures the fabric once per tick in `_tick_fabric`; that measurement
                    is what the bundle publishes, so it is what the siphon must respect.
                    Reading it here makes "what the siphon may move" and "what the bundle
                    says is usable" the same number by construction, and conservation
                    becomes an identity rather than a coincidence.
                    """
                    measured = getattr(self._plane, "_fabric_usable", None)
                    if measured is not None:
                        return float(measured)

                    # No tick has measured yet. Report absence rather than a fallback
                    # figure: a siphon that invents a capacity is exactly the failure
                    # this method's history is made of.
                    return 0.0

            adapter = (_TransportPeers(self)
                       if getattr(self, "_transport", None) is not None else None)
            # Cell LG: it enforces the budget and the cutoff and does not grow.
            self._siphon = siphon.Siphon(fabric=adapter, cell="LG")
            self._siphon_last = None
        except Exception as exc:  # noqa: BLE001
            self._siphon = None
            self._siphon_last = None
            self._reasons["siphon"] = f"{type(exc).__name__}: {exc}"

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
        self._tick_deadline(delta, deadlines, graph)
        self._tick_negotiation(delta, weights or {})
        self._tick_overhead(delta)
        self._tick_alignment(delta, weights or {})
        self._tick_upgrade(delta)
        self._tick_boost(delta, weights or {}, deadlines, graph)
        # The lawful side. Both run after the boost so the fabric the siphon sees
        # is the one the boost just adjusted, and before replay so a replay sees
        # the same reader decision the live tick made.
        self._tick_reader(delta, weights or {})
        self._tick_siphon(delta)
        self._tick_replay(delta, weights or {})

        delta.elapsed_ms = (time.monotonic() - started) * 1000.0
        # Update rather than assign: assigning here would discard every
        # per-tick reason recorded by _tick_npc() and _tick_fabric(), which is
        # how a failure becomes invisible in bundle.json while the tick
        # reports success.
        delta.reasons.update(self._reasons)
        return delta

    def _tick_deadline(self, delta: BundleDelta, deadlines: dict[int, int] | None,
                       graph) -> None:
        """Publish the deadline state, and hand the inherited set to the siphon.

        This is the link that was missing. `delta.deadline` was declared with a
        default and never assigned, so `deadline.tasks` was always 0; the siphon
        reads that count to decide whether there is critical work, so it reported
        "no critical work this tick" forever, never sent a unit, and the whole
        downstream chain -- boost, fabric growth, v-power -- had nothing to act on.
        A reader can be perfectly lawful and the light still red because the thing
        that moves work was never told there was any.

        `_last_deadlines` is the same set the siphon consumes. It is written here,
        where the deadlines are actually known, rather than read through
        `getattr(self, "_last_deadlines", None)`, which silently returned None and
        made the siphon's `units <= 0` branch unreachable-by-construction.
        """
        inherited: dict[int, int] = {}
        if deadlines:
            inherited = {int(pid): int(ns) for pid, ns in deadlines.items()
                         if ns and int(ns) > 0}

        # Record what arrived, always -- not only when it was empty. The daemon logs
        # "tick_plane assembling 1 deadline(s)" while the bundle says "received 0", and
        # both are true only if they describe different ticks. Carrying the count in the
        # bundle makes every written document say which tick it is, so the disagreement
        # cannot survive another round.
        delta.reasons["deadline_received"] = (
            f"{len(deadlines or {})} deadline(s) arrived, {len(inherited)} usable")

        # Inheritance tightens a partner's deadline by the hop it takes to reach it.
        # Kept separate from the configured set so `tasks` counts what is actually
        # being enforced, not what was configured before the walk.
        if graph is not None and inherited:
            try:
                import deadline_inheritance
                walk = deadline_inheritance.inherit(inherited, graph)
                for pid, ns in walk.deadlines.items():
                    inherited.setdefault(int(pid), int(ns))
            except Exception as exc:  # noqa: BLE001 - a walk fault must not stop the tick
                delta.reasons.setdefault(
                    "inheritance", f"{type(exc).__name__}: {exc}")

        self._last_deadlines = inherited

        delta.deadline = bundle.DeadlineState(
            t2_ns=config.T2_NS,
            tasks=len(inherited),
            misses=int(getattr(self, "_deadline_misses", 0) or 0),
            worst_latency_ns=int(getattr(self, "_deadline_worst_ns", 0) or 0),
        )
        if not inherited:
            # Name what actually arrived, not just that it was empty. Four CI runs
            # reported this reason while the daemon's environment demonstrably held a
            # valid pid, and each investigation could only infer which side was wrong.
            delta.reasons.setdefault(
                "deadline",
                f"no deadline configured for any tracked pid "
                f"(received {len(deadlines or {})} deadline(s))")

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

            # `B*`, the boost above which growth outruns consumption.
            #
            # It was computed only by `verify_boost.py`, so the live bundle carried
            # `sustain_threshold: null` on every tick -- a published field that nothing
            # ever filled. The closed form is a property of the configured exponents, not
            # of the sample, so it can be reported every tick; the history is passed only
            # so the model's exponents are checked against observation when there is
            # enough of it to check.
            try:
                import boost as boost_module

                threshold, threshold_why = boost_module.sustain_threshold(
                    self._boost_history)
                result.sustain_threshold = threshold
                if threshold is None:
                    delta.reasons.setdefault("boost_threshold", threshold_why)
            except Exception as exc:  # noqa: BLE001
                delta.reasons.setdefault(
                    "boost_threshold", f"{type(exc).__name__}: {exc}")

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

    # ---- lawful reader ---------------------------------------------------

    def attach_reader(self, source) -> None:
        """Give the plane the trace reader whose cost it is to budget.

        Called once, after the daemon has built both halves. Kept as an explicit
        hand-off rather than a constructor argument because the plane is built
        before the trace: the trace's callbacks reach back into the plane's tick,
        so constructing them in the other order would need a forward reference.
        """
        self._reader_source = source

    def _tick_reader(self, delta: BundleDelta, weights: dict[str, int]) -> None:
        """Record the reader's F-053 selection and its F-049/F-050 verdict.

        Bounded work only: reading a handful of already-computed fields and, at
        most, one `select()` over the bounded candidate set. Nothing here samples
        CPU, reads trace_pipe, or sleeps -- the measuring happens on the reader
        thread over its own window, and this tick only records what that window
        produced.

        `status="not_run"` with a reason is the correct answer until a window has
        closed. A reader that has not measured itself cannot be certified under
        budget, and saying so is what keeps the gate honest.
        """
        if self._reader_fitness is None:
            delta.reasons["reader"] = self._reasons.get("reader", "not loaded")
            delta.reader = bundle.ReaderState(
                status="not_run", reason="reader_fitness not loaded", cell="LG")
            return

        source = getattr(self, "_reader_source", None)
        if source is None or not hasattr(source, "reader_state"):
            delta.reader = bundle.ReaderState(
                status="not_run",
                reason="no trace reader attached",
                cell="LG",
                budget_ns=self._reader_fitness.config.READER_CPU_BUDGET_NS,
                cutoff_ns=self._reader_fitness.config.READER_LATENCY_CUTOFF_NS,
            )
            delta.reasons.setdefault("reader", "no trace reader attached")
            return

        try:
            state = source.reader_state()
        except Exception as exc:  # noqa: BLE001
            delta.reader = bundle.ReaderState(
                status="not_run",
                reason=f"{type(exc).__name__}: {exc}",
                cell="LG",
            )
            delta.reasons["reader"] = f"{type(exc).__name__}: {exc}"
            return

        # Build the bundle record from the reader's own report. Every field is
        # carried through rather than recomputed, so the bundle cannot disagree
        # with the component that measured it.
        delta.reader = bundle.ReaderState(
            status=state.get("status", "not_run"),
            selected=state.get("selected"),
            cpu_ns=int(state.get("cpu_ns", 0) or 0),
            latency_ns=int(state.get("latency_ns", 0) or 0),
            log_loss=float(state.get("log_loss", 0.0) or 0.0),
            processed=int(state.get("processed", 0) or 0),
            n_max=int(state.get("n_max", 0) or 0),
            loss=state.get("loss", 0),
            retry=int(state.get("retry", 0) or 0),
            fraction=float(state.get("fraction", 0.0) or 0.0),
            budget_ns=int(state.get("budget_ns", 0) or 0),
            budget_rate_ns=int(state.get("budget_rate_ns", 0) or 0),
            window_s=float(state.get("window_s", 0.0) or 0.0),
            cutoff_ns=int(state.get("cutoff_ns", 0) or 0),
            cell=state.get("cell", "LG"),
            reason=state.get("reason", ""),
            rejected=state.get("rejected", {}) or {},
        )

        if delta.reader.status != "fired" and delta.reader.reason:
            delta.reasons.setdefault("reader", delta.reader.reason)

    # ---- lawful siphon ---------------------------------------------------

    def _tick_siphon(self, delta: BundleDelta) -> None:
        """Offer this tick's critical work to the fabric, and record the receipt.

        The siphon moves work; it does not create capacity. So the normal receipt
        has `peers_after == peers_before` and `ok=True`, which is exactly the
        distinction from the boost that the alignment rests on.

        When there is nothing to move, the state is `not_run` with a reason rather
        than a zeroed receipt, because a receipt of zero units reads like a
        successful transfer of nothing.
        """
        if self._siphon is None:
            delta.siphon = bundle.SiphonState(
                status="not_run",
                reason=self._reasons.get("siphon", "siphon not loaded"),
                cell="LG",
            )
            delta.reasons.setdefault("siphon", "siphon not loaded")
            return

        try:
            import siphon as siphon_module

            # The critical work this tick: the deadlines it must still meet. A
            # tick with no deadlines has nothing to move and says so.
            deadlines = getattr(self, "_last_deadlines", None) or {}
            units = len(deadlines)
            if units <= 0:
                delta.siphon = bundle.SiphonState(
                    status="not_run",
                    reason="no critical work this tick",
                    cell=self._siphon.cell,
                )
                delta.reasons.setdefault("siphon", "no critical work this tick")
                return

            # `deadlines` holds durations (how long the work has), but the siphon
            # compares against an absolute monotonic clock. Passing the duration
            # directly made every send refuse with "deadline already passed",
            # because 1.5e9 ns is always less than the monotonic clock's ~1e14.
            # Converting to an absolute instant here is what makes the comparison
            # the same kind of quantity on both sides.
            now = time.monotonic_ns()
            remaining_ns = min(deadlines.values()) if deadlines else 0
            deadline_abs_ns = (now + int(remaining_ns)) if remaining_ns else 0
            receipt = self._siphon.send(
                siphon_module.Critical(units=units, deadline_ns=deadline_abs_ns),
                now_ns=now,
            )
            self._siphon_last = receipt
            stats = self._siphon.stats
            delta.siphon = bundle.SiphonState(
                status="sent" if receipt.ok else "refused",
                units=receipt.units,
                peers_before=receipt.peers_before,
                peers_after=receipt.peers_after,
                capacity_before=receipt.capacity_before,
                capacity_after=receipt.capacity_after,
                ok=receipt.ok,
                cell=receipt.cell,
                reason=receipt.reason,
                sent_units=int(stats.get("sent_units", 0) or 0),
                refused=int(stats.get("refused", 0) or 0),
            )
            if not receipt.ok and receipt.reason:
                delta.reasons.setdefault("siphon", receipt.reason)
        except Exception as exc:  # noqa: BLE001
            delta.siphon = bundle.SiphonState(
                status="not_run",
                reason=f"{type(exc).__name__}: {exc}",
                cell="LG",
            )
            delta.reasons["siphon"] = f"{type(exc).__name__}: {exc}"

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

    def _reconcile_npcs(self, class_to_cgroup: dict[str, str]) -> tuple[int, int, str]:
        """Spawn an NPC per tracked class, retire NPCs whose class is gone.

        The population used to be empty forever: nothing in the repository ever called
        `NPCMap.spawn`, so `_tick_npc` read zero records on every tick, returned early,
        and `apply_all_weighted` -- the whole policy path -- was dead code in the live
        daemon. The bundle reported it honestly ("the NPC map is open but holds no
        records"), which is why it looked like a legitimate idle state rather than a
        missing call.

        An NPC here is an identity for a *class*, not for a process: one record per
        distinct class signature the daemon has admitted, keyed by that class's u32
        digest. That matches what the policy layer consumes -- a policy per NPC, applied
        to the NPC's class cgroup -- and it keeps the map bounded by the number of
        classes rather than by the process table.

        Returns `(spawned, retired, reason)`.
        """
        if self._npc_map is None:
            return 0, 0, self._reasons.get("npc", "not opened")

        import policy

        wanted: dict[int, str] = {}
        for signature in class_to_cgroup:
            digest = policy.class_digest(signature)
            if digest:
                wanted[digest] = signature
        if not wanted:
            return 0, 0, "no tracked classes to represent"

        try:
            existing = {int(r["id"]) for r in self._npc_map.all()}
        except Exception as exc:  # noqa: BLE001
            return 0, 0, f"snapshot failed: {type(exc).__name__}: {exc}"

        spawned = 0
        retired = 0
        errors: list[str] = []

        for digest, signature in sorted(wanted.items()):
            if digest in existing:
                continue
            try:
                self._npc_map.spawn(digest, class_id=digest,
                                    policy_id=policy.policy_for(signature))
                spawned += 1
            except (ValueError, OSError) as exc:
                # A refused spawn is recorded rather than raised: one bad class must not
                # stop the others from being represented.
                errors.append(f"{signature}: {exc}")

        # Retire NPCs whose class no longer exists. Without this the map only grows, and
        # a retired workload would keep its weight forever.
        for stale in existing - set(wanted):
            try:
                if self._npc_map.retire(stale):
                    retired += 1
            except OSError as exc:
                errors.append(f"retire {stale}: {exc}")

        reason = ""
        if errors:
            reason = "; ".join(errors[:3])
        return spawned, retired, reason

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

        spawned, retired, reconcile_reason = self._reconcile_npcs(class_to_cgroup)
        if reconcile_reason:
            delta.reasons.setdefault("npc", reconcile_reason)

        try:
            residents = self._npc_map.all()
        except Exception as exc:  # noqa: BLE001
            delta.reasons["npc"] = f"snapshot failed: {type(exc).__name__}: {exc}"
            return

        delta.npc = bundle.NPCState(
            resident=len(residents),
            retired=retired,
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
            # Policy is not applied, but the weights the plane already wrote are still
            # a fact about the machine, and the arbitration experiment still says
            # whether they arbitrate. Reporting them here keeps the calm claim visible
            # in exactly the state -- no resident workload -- where it is easiest to
            # lose track of it.
            delta.policy = self._policy_snapshot({})
            return

        if not weights:
            delta.reasons.setdefault(
                "npc",
                f"{len(residents)} NPC(s) resident but no class weights were "
                "supplied, so no policy could be applied",
            )
            # Still publish the policy block. Returning here left `policy: {}`, and the
            # contract requires `policy.weights` and `policy.arbitration` -- so a tick
            # with resident NPCs but no weights produced a bundle that failed its own
            # contract. The weights the plane already wrote are a fact about the machine
            # whether or not this tick applied any.
            delta.policy = self._policy_snapshot({})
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
            # The weights as the kernel reports them, not as they were requested. This
            # is the difference between "policy applied" and "policy took effect".
            delta.policy = self._policy_snapshot(result.get("readback", {}))
        except Exception as exc:  # noqa: BLE001
            delta.reasons["policy"] = f"{type(exc).__name__}: {exc}"

    def _policy_snapshot(self, readback: dict[str, int]) -> dict:
        """The policy block as the bundle carries it.

        `weights` is what the kernel holds. When no NPC is resident nothing new was
        written, so the kernel's current value is read directly rather than reported as
        an empty mapping -- "we did not write it" and "the weight is 100" are different
        statements and the bundle should make the second one.
        """
        weights = dict(readback)
        if not weights:
            weights = _current_weights()
        return {
            "weights": weights,
            "arbitration": self._arbitration,
            "reason": "" if weights else "no cgroup under the plane root had a weight",
        }

    def run_arbitration(self, seconds: float = 3.0) -> dict:
        """Prove the weight arbitrates, by contending for one core and measuring it.

        Deliberately *not* part of `tick()`. This creates two busy loops and pins them
        to one CPU; a monitor that manufactures contention while measuring the machine
        would be measuring itself. It runs when asked -- at install, or on an explicit
        call -- and the result is carried in the bundle from then on.

        The result is stored as-is, including a `weight does NOT bind` verdict, so a
        machine whose scheduler ignores the weight reports that instead of quietly
        showing a calm it does not have.
        """
        import os
        import sys

        tool = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "tools", "weight_experiment.py")
        if not os.path.exists(tool):
            self._arbitration = {
                "verdict": "not run: tools/weight_experiment.py is not installed",
                "ok": False,
            }
            return self._arbitration

        import json
        import subprocess

        try:
            completed = subprocess.run(
                [sys.executable, tool, "--json", "--seconds", str(seconds)],
                capture_output=True, text=True, timeout=seconds + 30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._arbitration = {
                "verdict": f"not run: {type(exc).__name__}: {exc}",
                "ok": False,
            }
            return self._arbitration

        if completed.returncode != 0:
            self._arbitration = {
                "verdict": f"not run: exit {completed.returncode}: "
                           f"{completed.stderr.strip()[:200]}",
                "ok": False,
            }
            return self._arbitration

        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            self._arbitration = {
                "verdict": f"not run: unparseable output: {exc}", "ok": False,
            }
            return self._arbitration

        result["ok"] = result.get("verdict", "").startswith("weight binds")
        self._arbitration = result
        return result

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
                total=shape["total"],
                clipped=shape["clipped"],
                tau_ns=shape["tau_ns"],
                derived_tau_ns=shape["derived_tau_ns"],
            )
            # Publish the same number to the siphon. This is the single source that makes
            # conservation an identity: the siphon may move at most what the bundle says
            # is usable, because it reads the figure the bundle is about to publish.
            self._fabric_usable = float(shape["usable"])
        except Exception as exc:  # noqa: BLE001
            self._fabric_usable = 0.0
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


def _current_weights() -> dict[str, int]:
    """Read every direct child cgroup's `cpu.weight` under the plane's root.

    Used when no NPC is resident: nothing was written this tick, but the weights the
    plane wrote earlier are still in force, and a monitor that reports an empty mapping
    there is hiding a fact rather than reporting an absence.
    """
    import os

    root = config.CG_ROOT
    out: dict[str, int] = {}
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        path = os.path.join(root, name, "cpu.weight")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                out[name] = int(handle.read().strip())
        except (OSError, ValueError):
            continue
    return out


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
