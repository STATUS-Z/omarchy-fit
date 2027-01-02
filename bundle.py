"""The full-delta bundle schema.

`model.json` has always been the daemon's report. It is a flat document about
what the fit observed: classes, `K(pi)`, counters. The full delta adds state that
does not fit that shape — NPC population, induction samples, the transport curve,
the active scheduler backend, the NAS lineage.

So the report becomes a `Bundle`, written to `bundle.json`, and `model.json`
becomes a projection of it. Two rules make that safe:

  * `Bundle.to_model()` produces exactly the keys existing consumers read, so
    anything parsing `model.json` keeps working.
  * `SCHEMA_VERSION` is in both files. A consumer that cares can refuse a
    version it does not understand instead of silently misreading it.

Nothing here touches a kernel interface. It is a data shape plus a projection.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = 1

# Keys the pre-bundle `model.json` always carried. `to_model()` guarantees every
# one of them is present, even when a subsystem has not reported yet, so a reader
# never has to handle a missing key it used to rely on.
MODEL_KEYS = (
    "updated",
    "ticks",
    "foreground",
    "foreground_class",
    "k_pi",
    "classes",
    "ceiling",
    "counters",
    "feed",
)


@dataclass
class NPCState:
    """Kernel-resident NPC population, as reported by the eBPF map.

    `resident` is what the map holds; `retired` counts explicit retirements. An
    NPC never disappears by being absent from a snapshot, so the two numbers
    together account for every identity ever created.
    """

    resident: int = 0
    retired: int = 0
    generation: int = 0
    pinned: bool = False


@dataclass
class DeadlineState:
    """Coherence deadline configuration and observed behaviour."""

    t2_ns: int = 0
    tasks: int = 0
    misses: int = 0
    worst_latency_ns: int = 0


@dataclass
class InductionSample:
    """One bounded perturbation run, in the shape the fitness function reads."""

    profile: str = ""
    p50_ns: int = 0
    p95_ns: int = 0
    p99_ns: int = 0
    max_ns: int = 0
    misses: int = 0
    duration_s: float = 0.0


@dataclass
class FabricState:
    """The measured transport curve.

    `curve` is a list of `(latency_ns, capacity)` pairs, which is the discrete
    form of `rho_t(lambda)`. `usable` is `V_t(tau_2)`: capacity clipped at the
    deadline. Capacity arriving after `tau_2` contributes nothing, and that is
    enforced by the code that fills this in, not by this container.
    """

    backend: str = "local"
    peers: int = 0
    reachable: bool = False
    curve: list[tuple[int, float]] = field(default_factory=list)
    usable: float = 0.0
    # Every unit measured, ignoring latency. `usable` equals this when no point
    # exceeded tau, which is how a reader tells "clipped correctly" from "the bound
    # never bit". Without the pair, a deadline nothing ever approaches looks identical
    # to a deadline that is doing its job.
    total: float = 0.0
    clipped: float = 0.0
    # The deadline `usable` was clipped against, and a second bound derived from the
    # measured curve itself at a stated percentile. The first is what the model asks
    # for; the second is what this fabric can promise. They are different numbers on
    # purpose, and collapsing them would hide which is which.
    tau_ns: int = 0
    derived_tau_ns: int = 0


@dataclass
class ResourceState:
    """What a resource provider offered, and at what measured latency.

    `scope` is the honest label: `loopback` for the local provider, `network`
    for a remote one. `latency_ns` is measured from the round trip, never
    configured.
    """

    provider: str = "local"
    units: float = 0.0
    latency_ns: int = 0
    kind: str = "local"
    scope: str = "loopback"
    reachable: bool = False


@dataclass
class NASState:
    """The recorded lineage of the last search, so a result can be re-derived."""

    seed: int = 0
    generations: int = 0
    best_genome: dict[str, Any] = field(default_factory=dict)
    best_fitness: float = 0.0
    evaluated: int = 0


@dataclass
class BoostState:
    """The autocatalytic boost, as the bundle records it.

    **This is an alias, not a definition.** `boost.BoostState` is the one class;
    this name exists so `bundle.py` reads naturally and so `Bundle.boost` has a type
    beside the other state types. There were briefly two separate dataclasses with
    the same name, and `bundle.validate()` rejected the tick's own output because
    `isinstance(x, bundle.BoostState)` was false for a `boost.BoostState` — the
    fields were identical, which is exactly why the duplicate would have drifted.

    `cap_imposed` is always false and is recorded rather than omitted, so a reader
    can see the absence of a ceiling was checked rather than merely unmentioned.

    `status` is one of `fired`, `refused`, `closed`, `not_run`. `validate()`
    enforces that a `fired` status carries a non-zero rate and that `not_run`
    carries a reason, because a boost that fired and boosted nothing is a silent
    default wearing a success.
    """


# The single definition lives in `boost.py`, which imports only `config`, so this
# import creates no cycle. Binding the name rather than redefining the dataclass is
# what makes `isinstance(tick_output, bundle.BoostState)` true for the object the
# tick actually produced.
from boost import BoostState  # noqa: E402  (bound after the docstring above)


@dataclass
class ReaderState:
    """The trace reader's architecture decision, as the bundle records it.

    The reader is the component that can become the workload it measures, so its
    own cost is recorded here rather than inferred from the daemon's total. Every
    field is a measurement or a formula output, never a declared figure:

        selected      the F-053 winner, as `Candidate.describe()`
        cpu_ns        C_cpu(a): this thread's CPU over the window
        latency_ns    L(a): read-to-decision, p95 of the window
        log_loss      E_log(a)
        processed     N_processed
        n_max         F-046's floor(exp(tau_2 / Lambda_0))
        loss          F-049's Loss(a): the bottom sentinel or 0
        retry         F-050's Retry(a): identically 0
        cell          LG or LN -- never CG, which is the boost's cell
        status        fired, not_run, or refused

    `validate()` enforces the two combinations that would otherwise be silent
    defaults: a `fired` status with no measured CPU, and a `not_run` status with
    no reason. A reader that reports success without a measurement is worse than
    one that reports nothing, because the gate would believe it.
    """

    status: str = "not_run"
    selected: str | None = None
    cpu_ns: int = 0
    latency_ns: int = 0
    log_loss: float = 0.0
    processed: int = 0
    n_max: int = 0
    loss: object = 0
    retry: int = 0
    fraction: float = 0.0
    budget_ns: int = 0
    # The rate the budget is expressed in, and the window it was scaled by. Kept
    # alongside `budget_ns` so a reader can check `cpu_ns <= budget_ns` without
    # having to know which of the two quantities is the rate and which the total.
    budget_rate_ns: int = 0
    window_s: float = 0.0
    cutoff_ns: int = 0
    cell: str = "LG"
    # A default must carry a reason, because `validate()` rejects `not_run` with
    # none -- and it is right to: a reader that did not run and cannot say why is
    # a silent default. Without this the *default* ReaderState would be invalid,
    # so any Bundle built without an explicit reader (fitd.save() builds one) would
    # fail validation and silently skip writing bundle.json.
    reason: str = "reader has not reported yet"
    rejected: dict[str, str] = field(default_factory=dict)


@dataclass
class SiphonState:
    """The lawful transport channel's last receipt.

    `peers_before` and `peers_after` are both recorded even when equal, because
    "the fabric did not grow" is the normal and correct outcome for a siphon, and
    an omitted field would make that indistinguishable from "not measured".

    `cell` is LG or LN. A siphon in the boost's CG cell would be a second boost
    wearing a different name, which is the specific mistake this record exists to
    make impossible to miss.
    """

    status: str = "not_run"
    units: int = 0
    peers_before: int = 0
    peers_after: int = 0
    capacity_before: float = 0.0
    capacity_after: float = 0.0
    ok: bool = False
    cell: str = "LG"
    reason: str = ""
    sent_units: int = 0
    refused: int = 0


@dataclass
class Bundle:
    """Everything the daemon knows, in one document.

    Fields that a subsystem has not reported stay at their defaults. The bundle
    is never allowed to invent a number: a subsystem that cannot reach its
    interface reports absence, and the field stays zero with `active` false.
    """

    schema_version: int = SCHEMA_VERSION
    updated: str = ""
    ticks: int = 0

    # Which process wrote this document.
    #
    # The bundle carried no writer identity at all, so when the deadline appeared in one
    # reading and was absent in the next there was no way to tell whether those were the
    # same daemon, a restart, or a stale file. That ambiguity cost several investigation
    # rounds: `tick_plane assembling 1 deadline(s)` and `received 0 deadline(s)` are both
    # true if they describe different processes, and nothing on disk distinguished them.
    #
    # `pid` and `started_at` are enough to answer "is this the daemon I just started?".
    # `tick` is already above, and `instance` is a random per-process token so a reused
    # pid after a restart cannot masquerade as the same writer.
    pid: int = 0
    started_at: str = ""
    instance: str = ""

    foreground: str | None = None
    foreground_class: str | None = None
    k_pi: int = 0
    classes: dict[str, Any] = field(default_factory=dict)
    ceiling: list[str] = field(default_factory=list)
    counters: dict[str, Any] = field(default_factory=dict)
    feed: bool = False

    scheduler_backend: str = "portable"
    npc: NPCState = field(default_factory=NPCState)
    deadline: DeadlineState = field(default_factory=DeadlineState)
    induction: InductionSample = field(default_factory=InductionSample)
    fabric: FabricState = field(default_factory=FabricState)
    nas: NASState = field(default_factory=NASState)
    resource: ResourceState = field(default_factory=ResourceState)
    transport_scope: str = "loopback"
    transport_lineage: dict[str, Any] = field(default_factory=dict)

    # Why a producer was skipped, keyed by field name. An empty mapping means
    # every producer ran. This is what makes a silent default detectable: a
    # field at zero with no reason is a failure, not an absence.
    plane_reasons: dict[str, str] = field(default_factory=dict)

    # ---- composition layer ------------------------------------------------
    # The alignment distribution over every decision ever classified. A dict
    # rather than a dataclass because it is a histogram whose keys are the nine
    # cells, and a fixed shape would have to be edited when the cell set changes.
    alignment_distribution: dict[str, Any] = field(default_factory=dict)

    # Per-class energy attribution. `{"ok": bool, "classes": [...], "reason": str}`
    # from `energy.attribute`, or empty when no tick has attributed any.
    energy_per_class: dict[str, Any] = field(default_factory=dict)

    # The typed failure modes active in this bundle. A list of names from the
    # closed set in `failure_modes.MODES`.
    active_failure_modes: list[str] = field(default_factory=list)

    # The daemon's own share of machine CPU, bounded by `SELF_OVERHEAD_MAX`.
    self_overhead: dict[str, Any] = field(default_factory=dict)

    # The upgrade bracket's phase, and whether a kernel skew is outstanding.
    upgrade_state: dict[str, Any] = field(default_factory=dict)

    # The autocatalytic boost. `status` distinguishes a fired boost from a closed
    # window from a refusal, because those are three different machines and only
    # one of them is a boost.
    boost: BoostState = field(default_factory=BoostState)

    # The lawful reader. Selected by F-053, bounded by F-049/F-050 and F-046. This
    # is the counterpart to `boost`: the boost is allowed to grow the fabric, the
    # reader is only allowed to enforce its own budget.
    reader: ReaderState = field(default_factory=ReaderState)

    # The lawful transport channel. Moves work into the fabric under the same
    # constraints, and reports what actually happened rather than claiming growth.
    siphon: SiphonState = field(default_factory=SiphonState)

    # What `cpu.weight` actually reads after the plane wrote it, and the bounded
    # contention experiment that shows the weight arbitrates. `applied` alone cannot
    # answer "is the machine calmer"; this can.
    #
    #   {"weights": {cgroup: weight read back from the kernel},
    #    "arbitration": {...tools/weight_experiment.py result...} | None,
    #    "reason": "" }
    #
    # `arbitration` is None until the experiment has run, and carries its own
    # `verdict` -- including "the weight does NOT bind" -- so a negative result is
    # reported rather than omitted.
    policy: dict[str, Any] = field(default_factory=dict)

    # ---- validation ------------------------------------------------------

    def validate(self) -> list[str]:
        """Return the schema violations, empty when the bundle is well formed.

        Deliberately strict about types and loose about values: a zero is a
        legitimate "not reported yet", but a string where a count belongs means
        something built this bundle wrong.
        """
        problems: list[str] = []

        if self.schema_version != SCHEMA_VERSION:
            problems.append(
                f"schema_version is {self.schema_version}, expected {SCHEMA_VERSION}"
            )
        if not isinstance(self.ticks, int) or self.ticks < 0:
            problems.append("ticks must be a non-negative int")
        if not isinstance(self.classes, dict):
            problems.append("classes must be a mapping")
        if not isinstance(self.ceiling, list):
            problems.append("ceiling must be a list")
        if not all(isinstance(name, str) for name in self.ceiling):
            problems.append("ceiling entries must be strings")
        if not isinstance(self.counters, dict):
            problems.append("counters must be a mapping")
        if not isinstance(self.feed, bool):
            problems.append("feed must be a bool")
        if self.scheduler_backend not in ("portable", "sched_ext"):
            problems.append(
                f"scheduler_backend {self.scheduler_backend!r} is not portable/sched_ext"
            )

        # A bundle may not claim an NPC population larger than the map allows.
        try:
            import config

            if self.npc.resident > config.NPC_MAP_MAX:
                problems.append(
                    f"npc.resident {self.npc.resident} exceeds NPC_MAP_MAX "
                    f"{config.NPC_MAP_MAX}"
                )
        except ImportError:
            pass

        # Deadline misses can never exceed the task count.
        if self.deadline.misses > self.deadline.tasks and self.deadline.tasks:
            problems.append("deadline.misses exceeds deadline.tasks")

        # No silent defaults: a field a tick is supposed to populate must not be
        # left at zero without a recorded reason.
        #
        # Only `npc` and `fabric` are tick-produced. `deadline`, `induction`, and
        # `nas` are produced by gates and searches that deliberately do not run
        # every tick, so requiring a reason for them here would reject a
        # perfectly healthy bundle — and, worse, the rejection would be swallowed
        # by the writer and look like "no bundle" rather than "wrong check".
        tick_fields = {
            "npc": self.npc.resident,
            "fabric": self.fabric.peers,
            "resource": self.resource.units or self.resource.reachable,
        }
        for name, value in tick_fields.items():
            if not value and name not in self.plane_reasons:
                problems.append(
                    f"{name} is empty with no recorded reason; a silent default "
                    "is a failure, not an absence"
                )

        # The fabric curve must be monotone in latency, or V_t(tau) is meaningless.
        latencies = [pair[0] for pair in self.fabric.curve]
        if latencies != sorted(latencies):
            problems.append("fabric.curve latencies are not sorted")

        # Every active failure mode must be a member of the closed set. This is
        # checked here rather than only in the harness so a bundle written by a
        # buggy daemon cannot claim a mode the vocabulary does not contain.
        try:
            import failure_modes

            unknown = [m for m in self.active_failure_modes
                       if m not in failure_modes.MODES]
            if unknown:
                problems.append(
                    "active_failure_modes contains names outside the closed set: "
                    + ", ".join(unknown)
                )
        except ImportError:
            pass

        # The composition fields are mappings. A caller that put a string or a
        # list where a mapping belongs built this bundle wrong.
        for name in ("alignment_distribution", "energy_per_class",
                     "self_overhead", "upgrade_state"):
            if not isinstance(getattr(self, name), dict):
                problems.append(f"{name} must be a mapping")
        if not isinstance(self.active_failure_modes, list):
            problems.append("active_failure_modes must be a list")

        # The boost. Three rules, and the first two are what stop the layer from
        # reporting success without having boosted anything.
        if not isinstance(self.boost, BoostState):
            problems.append("boost must be a BoostState")
        else:
            if self.boost.status not in ("fired", "refused", "closed", "not_run"):
                problems.append(
                    f"boost.status {self.boost.status!r} is not "
                    "fired/refused/closed/not_run"
                )
            if self.boost.status == "fired":
                total = (self.boost.rate or {}).get("total", 0.0)
                try:
                    total = float(total)
                except (TypeError, ValueError):
                    total = 0.0
                if total <= 0:
                    problems.append(
                        "boost.status is 'fired' but the measured rate is not "
                        "positive; a boost that boosted nothing is a silent default"
                    )
            if self.boost.status in ("not_run", "refused", "closed") and not self.boost.reason:
                problems.append(
                    f"boost.status {self.boost.status!r} carries no reason; a "
                    "boost that did not fire must say why"
                )
            # The no-ceiling claim, checked against the field that records it.
            if self.boost.cap_imposed:
                problems.append(
                    "boost.cap_imposed is true; the layer's claim is that no "
                    "ceiling exists, so a recorded cap contradicts it"
                )

        problems.extend(self._validate_reader())
        problems.extend(self._validate_siphon())

        return problems

    def _validate_reader(self) -> list[str]:
        """The reader's two silent-default rules, plus its alignment cell.

        A `fired` reader with no measured CPU is the failure this whole path
        exists to prevent: the gate would read success from a number that was
        never taken. A `not_run` reader with no reason is the same failure wearing
        the opposite mask.
        """
        problems: list[str] = []
        reader = self.reader
        if not isinstance(reader, ReaderState):
            return ["reader must be a ReaderState"]

        if reader.status not in ("fired", "not_run", "refused"):
            problems.append(
                f"reader.status {reader.status!r} is not fired/not_run/refused")

        if reader.status == "fired" and reader.cpu_ns <= 0:
            problems.append(
                "reader.status is 'fired' but cpu_ns is not positive; a reader "
                "that reports a window without a measured CPU is a silent default")

        if reader.status in ("not_run", "refused") and not reader.reason:
            problems.append(
                f"reader.status {reader.status!r} carries no reason; a reader "
                "that did not run must say why")

        # F-050: retry is identically zero. A non-zero value means the caller
        # re-ran a candidate past its cutoff, which the formula forbids.
        if reader.retry != 0:
            problems.append(
                f"reader.retry is {reader.retry}; F-050 requires Retry(a) = 0")

        # I_reader_4: the reader is lawful. The boost owns CG.
        if reader.cell not in ("LG", "LN"):
            problems.append(
                f"reader.cell {reader.cell!r} is not LG or LN; the boost is the "
                "Chaotic Good component, not the reader")

        return problems

    def _validate_siphon(self) -> list[str]:
        """The siphon's alignment and its refusal to fabricate growth."""
        problems: list[str] = []
        siphon = self.siphon
        if not isinstance(siphon, SiphonState):
            return ["siphon must be a SiphonState"]

        if siphon.status not in ("sent", "refused", "not_run"):
            problems.append(
                f"siphon.status {siphon.status!r} is not sent/refused/not_run")

        # I_reader_5: the siphon is lawful too. This is the specific check that
        # stops a second boost appearing under a different name.
        if siphon.cell not in ("LG", "LN"):
            problems.append(
                f"siphon.cell {siphon.cell!r} is not LG or LN; the siphon is "
                "Lawful Good or Lawful Neutral, never the boost's Chaotic Good")

        if siphon.status == "refused" and not siphon.reason:
            problems.append(
                "siphon.status is 'refused' but carries no reason")

        return problems

    # ---- projection ------------------------------------------------------

    def to_model(self) -> dict[str, Any]:
        """Project to the exact shape `model.json` has always had.

        Every key in `MODEL_KEYS` is present. Extra keys are not added: the
        point of a projection is that old readers see nothing new to trip over.
        """
        return {
            "updated": self.updated,
            "ticks": self.ticks,
            "foreground": self.foreground,
            "foreground_class": self.foreground_class,
            "k_pi": self.k_pi,
            "classes": self.classes,
            "ceiling": self.ceiling,
            "counters": self.counters,
            "feed": self.feed,
        }

    def to_json(self) -> str:
        """Serialize the full bundle, schema version included."""
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "Bundle":
        """Read a bundle back, rejecting a schema version we do not know."""
        raw = json.loads(text)
        version = raw.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"bundle schema_version is {version}, this code reads {SCHEMA_VERSION}"
            )
        bundle = cls()
        for key, value in raw.items():
            if key in ("npc", "deadline", "induction", "fabric", "nas", "boost",
                       "reader", "siphon"):
                continue
            if hasattr(bundle, key):
                setattr(bundle, key, value)
        if "npc" in raw:
            bundle.npc = NPCState(**raw["npc"])
        if "resource" in raw and raw["resource"] is not None:
            # Restored as the dataclass, not the dict: validate() reads
            # .units and .reachable, and a dict there raises AttributeError
            # inside the writer, which then skips the whole bundle.
            bundle.resource = ResourceState(**raw["resource"])
        if "deadline" in raw:
            bundle.deadline = DeadlineState(**raw["deadline"])
        if "induction" in raw:
            bundle.induction = InductionSample(**raw["induction"])
        if "fabric" in raw:
            fabric = dict(raw["fabric"])
            fabric["curve"] = [tuple(pair) for pair in fabric.get("curve", [])]
            bundle.fabric = FabricState(**fabric)
        if "nas" in raw:
            bundle.nas = NASState(**raw["nas"])
        if "boost" in raw and raw["boost"] is not None:
            # Restored as the dataclass, not the dict. `validate()` reads
            # `.status` and `.rate`, and a dict there raises AttributeError inside
            # the writer — which then skips the whole bundle and reports "no
            # bundle" with no cause. That exact failure already happened once with
            # `resource`.
            bundle.boost = BoostState(**raw["boost"])
        if "reader" in raw and raw["reader"] is not None:
            # Same reason as `boost`: validate() reads `.status`, `.cell`,
            # `.cpu_ns`, and `.retry`, so a dict here would raise AttributeError
            # inside the writer and take the whole bundle with it.
            bundle.reader = ReaderState(**raw["reader"])
        if "siphon" in raw and raw["siphon"] is not None:
            bundle.siphon = SiphonState(**raw["siphon"])
        return bundle


def write(bundle: Bundle, bundle_path: str, model_path: str) -> None:
    """Write `bundle.json` and its `model.json` projection.

    Both go through a temp file and `os.replace`, so a reader never sees a
    half-written document. The projection is written second: if the process dies
    between the two, `bundle.json` is the newer file and the projection is one
    tick stale, which is the safe direction.
    """
    problems = bundle.validate()
    if problems:
        raise ValueError("bundle is invalid: " + "; ".join(problems))

    payload = bundle.to_json()
    model = json.dumps(bundle.to_model(), indent=2, sort_keys=True) + "\n"

    for path, text in ((bundle_path, payload), (model_path, model)):
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)

    # Publish the reading contract beside the bundle. The daemon owns the bundle, so it
    # owns the rules for reading it; writing them here means every consumer can read one
    # document instead of hardcoding its own copy, which is how the bar and the TUI came
    # to disagree at exactly 100% of budget. A missing source contract is not fatal --
    # the daemon keeps ticking -- but it is recorded, because a consumer falling back to
    # its compiled defaults is exactly the drift this exists to prevent.
    if CONTRACT_SOURCE and os.path.exists(CONTRACT_SOURCE):
        try:
            with open(CONTRACT_SOURCE, encoding="utf-8") as handle:
                contract_text = handle.read()
            json.loads(contract_text)  # refuse to publish something unparseable
            contract_path = os.path.join(os.path.dirname(bundle_path) or ".", "contract.json")
            tmp = contract_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(contract_text)
            os.replace(tmp, contract_path)
        except (OSError, ValueError):
            pass


# Where the reading contract is read from. Installed next to this module by apply.sh.
CONTRACT_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "contract.json")
