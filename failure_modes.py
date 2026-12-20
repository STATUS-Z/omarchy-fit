"""Typed failure modes: every refusal in the plane gets a name.

The plane refuses in eleven distinguishable ways, and before this module every
refusal was a free-text reason. Free text is readable but not checkable: a bundle
with `"reason": "..."` cannot be asserted against, and a whitelist of allowed
states cannot be enforced over strings that vary by machine.

So each refusal becomes a member of a closed set:

    F = {deadline_refused, power_unmeasured, perf_unavailable,
         transport_unreachable, no_admissible_genome,
         sched_ext_loaded_not_active, dht_peer_timeout, nas_genome_stale,
         induction_watchdog, bundle_invalid, kernel_skew_unreloaded}

    active_modes(t) = {f in F : predicate_f(B_t) = 1}

`active_modes()` is what `bundle.validate()` checks against a declared whitelist,
and what the README's `active_modes` row reports. A mode that is active but not
declared is a bundle the daemon cannot explain, which is a failure.

A mode is *not* an error. `power_unmeasured` on a VM is correct behaviour, and a
machine that reported no active modes while having no RAPL would be lying. The
distinction the gate enforces is between a refusal that was named and one that
was merely silent.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# The closed set. Order is stable so the README row and the bundle agree.
MODES = (
    "deadline_refused",
    "power_unmeasured",
    "perf_unavailable",
    "transport_unreachable",
    "no_admissible_genome",
    "sched_ext_loaded_not_active",
    "dht_peer_timeout",
    "nas_genome_stale",
    "induction_watchdog",
    "bundle_invalid",
    "kernel_skew_unreloaded",
)


@dataclass
class FailureMode:
    """One active mode, with the evidence that made its predicate true."""

    mode: str
    detail: str = ""

    def as_dict(self) -> dict:
        return {"mode": self.mode, "detail": self.detail}


def _text(bundle, key: str) -> str:
    reasons = getattr(bundle, "plane_reasons", None) or {}
    return str(reasons.get(key, ""))


def _blob(bundle) -> str:
    """Every reason string in the bundle, lowercased, for predicate matching.

    Some predicates have no dedicated field — a transport timeout arrives as a
    fabric reason, a watchdog abort as an induction problem. Matching over the
    collected reasons is how those become typed without adding a field per
    subsystem, and the cost is that a predicate can match a reason it was not
    meant for. The mode list is small and the strings are specific, so that risk
    is bounded; a stricter mapping would need a reason enum at every call site.
    """
    reasons = getattr(bundle, "plane_reasons", None) or {}
    parts = [str(v) for v in reasons.values()]
    induction = getattr(bundle, "induction", None)
    if induction is not None:
        parts.append(str(getattr(induction, "problem", "") or ""))
        parts.append(str(getattr(induction, "profile", "") or ""))
    fabric = getattr(bundle, "fabric", None)
    if fabric is not None:
        parts.append(str(getattr(fabric, "backend", "") or ""))
    return " | ".join(parts).lower()


def active_modes(bundle) -> list[FailureMode]:
    """Which typed modes the bundle's own state proves are active.

    Every predicate reads only what the bundle carries. A predicate that needed a
    fresh probe would make this function a measurement rather than a
    classification, and the gate would then depend on when it ran.
    """
    out: list[FailureMode] = []
    blob = _blob(bundle)

    # deadline_refused: the kernel would not give us SCHED_DEADLINE.
    deadline_reason = _text(bundle, "deadline")
    if "deadline" in deadline_reason.lower() and (
        "refus" in deadline_reason.lower() or "eperm" in deadline_reason.lower()
    ):
        out.append(FailureMode("deadline_refused", deadline_reason))

    # power_unmeasured: no RAPL domain, stated with the interfaces checked.
    power_reason = _text(bundle, "power")
    if power_reason and ("no rapl" in power_reason.lower()
                         or "unmeasured" in power_reason.lower()
                         or "powercap" in power_reason.lower()):
        out.append(FailureMode("power_unmeasured", power_reason))

    # perf_unavailable: no hardware PMU, so only software events count.
    perf_reason = _text(bundle, "vpower")
    if perf_reason and ("pmu" in perf_reason.lower()
                        or "enoent" in perf_reason.lower()
                        or "hardware" in perf_reason.lower()):
        out.append(FailureMode("perf_unavailable", perf_reason))

    # transport_unreachable: the fabric produced no reachable peer.
    fabric = getattr(bundle, "fabric", None)
    if fabric is not None and getattr(fabric, "peers", 0) and not getattr(fabric, "reachable", False):
        out.append(FailureMode(
            "transport_unreachable",
            f"{fabric.peers} peers discovered, none reachable",
        ))
    elif "unreachable" in blob or "timeout" in blob:
        out.append(FailureMode("transport_unreachable", _text(bundle, "fabric")))

    # no_admissible_genome: the NAS search found nothing above the floor.
    nas = getattr(bundle, "nas", None)
    if nas is not None and getattr(nas, "generations", 0) and not getattr(nas, "best_genome", None):
        out.append(FailureMode(
            "no_admissible_genome",
            f"{nas.generations} generations produced no admissible genome",
        ))
    elif "no admissible" in blob or "no_admissible" in blob:
        out.append(FailureMode("no_admissible_genome", _text(bundle, "nas")))

    # sched_ext_loaded_not_active: the object loaded, the kernel kept it disabled.
    sched_reason = _text(bundle, "scheduler_backend")
    if "loaded" in sched_reason.lower() and "state" in sched_reason.lower():
        out.append(FailureMode("sched_ext_loaded_not_active", sched_reason))
    elif "scx_bpf" in blob or "not active" in blob:
        out.append(FailureMode("sched_ext_loaded_not_active", sched_reason or blob[:120]))

    # dht_peer_timeout: a peer was discovered but did not answer in time.
    if "dht" in blob and ("timeout" in blob or "timed out" in blob):
        out.append(FailureMode("dht_peer_timeout", _text(bundle, "dht")))

    # nas_genome_stale: the recorded genome predates the current schema.
    lineage = getattr(bundle, "transport_lineage", None) or {}
    if isinstance(lineage, dict) and lineage.get("stale"):
        out.append(FailureMode("nas_genome_stale", str(lineage.get("stale"))))

    # induction_watchdog: a run aborted because the sampler stalled.
    induction = getattr(bundle, "induction", None)
    problem = str(getattr(induction, "problem", "") or "").lower()
    if "watchdog" in problem:
        out.append(FailureMode("induction_watchdog", problem))

    # bundle_invalid: validate() found a violation.
    if "invalid" in blob:
        out.append(FailureMode("bundle_invalid", _text(bundle, "bundle")))

    # kernel_skew_unreloaded: the kernel changed and the BPF objects were not
    # reloaded against the new BTF.
    upgrade = getattr(bundle, "upgrade_state", None)
    if isinstance(upgrade, dict) and upgrade.get("skew") and not upgrade.get("reloaded"):
        out.append(FailureMode("kernel_skew_unreloaded", str(upgrade.get("skew"))))
    elif "kernel skew" in blob or "kernel_skew" in blob:
        out.append(FailureMode("kernel_skew_unreloaded", blob[:120]))

    return out


def names(bundle) -> list[str]:
    """The active mode names, sorted, as the bundle and README record them."""
    return sorted({mode.mode for mode in active_modes(bundle)})


def validate(bundle, whitelist: list[str] | None = None) -> list[str]:
    """Problems with the bundle's declared failure modes.

    Two rules:

      * every active mode is a member of the closed set
      * every active mode is in the whitelist the caller declares

    The second rule is what makes the README's `active_modes` row meaningful: a
    mode that appears without being declared means the daemon hit a state the
    author did not account for, which is exactly when a human should look.
    """
    problems: list[str] = []
    active = names(bundle)

    unknown = [m for m in active if m not in MODES]
    if unknown:
        problems.append(
            "active failure modes outside the closed set: " + ", ".join(unknown)
        )

    if whitelist is not None:
        undeclared = [m for m in active if m not in whitelist]
        if undeclared:
            problems.append(
                "active failure modes not in the declared whitelist: "
                + ", ".join(undeclared)
            )

    return problems


def describe(bundle) -> dict:
    """A one-call summary for the bundle and the README row."""
    active = active_modes(bundle)
    return {
        "active": [mode.as_dict() for mode in active],
        "names": sorted({mode.mode for mode in active}),
        "closed_set": list(MODES),
        "count": len(active),
    }
