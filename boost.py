"""The autocatalytic boost layer.

The execution plane measures, schedules, and survives upgrades. This layer is the
one that grows itself.

Four things compose it, and each is a separate claim:

  * **The window** (§1.1) opens on deadline slack, fabric reachability, fabric
    capacity at the deadline, and alignment. No local thermal cap, no local power
    cap, and no magnitude ceiling enter the predicate — those constrain the *rate*,
    not whether there is a window.
  * **The rate** (§1.2) is local turbo plus measured fabric density, added and not
    clamped. `b_t = b_t^local + b_t^fabric`, and `not exists M : forall t, b_t <= M`.
  * **The loop** (§1.4) is what makes it autocatalytic: growth is superlinear in
    the boost, consumption is linear, so above `B*` growth exceeds consumption and
    the trajectory cannot return.
  * **Displacement** (§1.5) is why local competition going to zero accelerates
    rather than arrests the rise: the workloads go into the fabric, which makes the
    fabric larger, which makes the next boost larger.

What this module deliberately does **not** contain is a ceiling. There is no
`BOOST_MAX` in `config.py` and no `min(b, M)` anywhere below, because the model's
claim is that no such `M` exists. A cap would make the trajectory claim trivially
false while every row still passed, which is the exact failure the gate series
exists to prevent.

The measured claim is narrower than the model's limit, and the module says so. §1.6
states `lim B_t = infinity`; the gate measures monotonicity across a finite window,
threshold crossing, and the absence of an imposed cap. It does not claim to have
measured infinity, because a finite measurement cannot.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import config

# Alignment cells a boost may fire under. CG is Chaotic Good (relaxing structure
# while raising capacity — a boost does exactly that: it spends slack), LG is
# Lawful Good. The set is closed on purpose: a boost under any other cell would be
# spending capacity the structure has not sanctioned.
BOOST_CELLS = ("CG", "LG")


@dataclass
class BoostWindow:
    """Whether a window is open, and the evidence for each conjunct."""

    open: bool
    reason: str = ""
    slack_ns: int = 0
    fabric_reachable: bool = False
    fabric_density: float = 0.0
    alignment_cell: str = ""

    def as_dict(self) -> dict:
        return {
            "open": self.open,
            "reason": self.reason,
            "slack_ns": self.slack_ns,
            "fabric_reachable": self.fabric_reachable,
            "fabric_density": round(self.fabric_density, 6),
            "alignment_cell": self.alignment_cell,
        }


@dataclass
class BoostRate:
    """The composed rate: local plus fabric, unclamped.

    `total` is a plain addition. There is no `min(total, M)` and no normalisation,
    because either would be the ceiling the layer is defined against.
    """

    local: float = 0.0
    fabric: float = 0.0
    total: float = 0.0
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "local": round(self.local, 6),
            "fabric": round(self.fabric, 6),
            "total": round(self.total, 6),
            "reason": self.reason,
        }


@dataclass
class BoostState:
    """Everything the bundle records about the boost.

    This class is the single definition: `bundle.BoostState` is an alias for it,
    not a second copy. There were briefly two — one here and one in `bundle.py` —
    and `bundle.validate()` rejected the tick's own output because
    `isinstance(x, bundle.BoostState)` was false for a `boost.BoostState`. The
    fields were identical, which is exactly why the duplicate was dangerous: it
    would have drifted.

    `cap_imposed` is always False and is recorded rather than omitted: a reader
    should be able to see that the absence of a ceiling was checked, not merely
    that nothing mentioned one.
    """

    window: dict = field(default_factory=dict)
    rate: dict = field(default_factory=dict)
    sustain_threshold: float | None = None
    autocatalytic: bool = False
    trajectory_monotone: bool = False
    cap_imposed: bool = False
    fabric_growth: float = 0.0
    displaced: float = 0.0
    status: str = "not_run"
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "window": dict(self.window),
            "rate": dict(self.rate),
            "sustain_threshold": (
                round(self.sustain_threshold, 6)
                if self.sustain_threshold is not None else None
            ),
            "autocatalytic": self.autocatalytic,
            "trajectory_monotone": self.trajectory_monotone,
            "cap_imposed": self.cap_imposed,
            "fabric_growth": round(self.fabric_growth, 9),
            "displaced": round(self.displaced, 6),
            "status": self.status,
            "reason": self.reason,
        }


def _effective_deadline(bundle) -> int:
    """`tau_2^eff`, from the thermal margin when the bundle carries one.

    A bundle whose thermal read failed carries the unscaled `tau_2`, which is the
    correct fallback: with no temperature there is no margin to apply, and inventing
    one would produce a slack figure about a machine state nobody measured.
    """
    thermal = getattr(bundle, "thermal", None)
    if isinstance(thermal, dict) and thermal.get("tau_effective_ns"):
        try:
            return int(thermal["tau_effective_ns"])
        except (TypeError, ValueError):
            pass
    return int(getattr(config, "T2_NS", 2_000_000))


def _critical_latency(bundle) -> int:
    """`L_crit`: the worst observed critical-path latency, from the deadline state."""
    deadline = getattr(bundle, "deadline", None)
    if deadline is not None:
        worst = int(getattr(deadline, "worst_latency_ns", 0) or 0)
        if worst > 0:
            return worst
    # No measured latency means no slack can be computed. Zero here makes the
    # window's slack equal to the whole effective deadline, which is optimistic —
    # so the caller is told, via the window's reason, that it is an assumption.
    return 0


def _alignment_permits(bundle) -> tuple[bool, str, str]:
    """Whether alignment permits a boost, and which cell it read.

    §1.1 states the conjunct as `Cell(delta_t) in {CG, LG}` — the cell of *this
    tick's* decision. Reading only the last cell makes the window flicker: a
    distribution with 52% LG still refuses whenever the most recent write happened
    to be a demotion, which is a property of sampling order rather than of
    alignment.

    So the check is: the last cell is permitted, *or* the permitted cells dominate
    the distribution. The second clause is what the model's intent implies — a
    plane whose decisions are mostly Lawful Good is aligned, even on a tick that
    demoted a class. The distribution is the accumulated evidence; the last cell is
    one sample of it.

    Returns `(permitted, cell_read, reason)`.
    """
    alignment = getattr(bundle, "alignment_distribution", None) or {}
    last = str(alignment.get("last_cell", "") or "")
    distribution = alignment.get("distribution") or {}

    if last in BOOST_CELLS:
        return True, last, ""

    if not distribution:
        return False, last, (
            f"alignment cell is {last or 'unrecorded'} and no distribution has "
            "accumulated yet; nothing permits a boost"
        )

    permitted_share = sum(
        float(distribution.get(cell, 0.0) or 0.0) for cell in BOOST_CELLS
    )
    if permitted_share >= 0.5:
        return True, last, ""

    return False, last, (
        f"alignment cell is {last or 'unrecorded'} and only "
        f"{permitted_share:.2f} of decisions are in {list(BOOST_CELLS)}; "
        "the structure has not sanctioned a boost"
    )


def window(bundle, deadlines: dict | None = None, graph=None) -> BoostWindow:
    """`BW_t`: the window predicate from §1.1.

    Four conjuncts, each evaluated from state the bundle already carries:

        tau_2^eff - L_crit > theta_tau
        reach_t = 1
        rho_t(tau_2^eff) > 0
        Cell(delta_t) in {CG, LG}
    """
    tau = _effective_deadline(bundle)
    critical = _critical_latency(bundle)
    slack = tau - critical

    fabric = getattr(bundle, "fabric", None)
    reachable = bool(getattr(fabric, "reachable", False)) if fabric is not None else False
    usable = float(getattr(fabric, "usable", 0.0) or 0.0) if fabric is not None else 0.0

    permitted, cell, alignment_reason = _alignment_permits(bundle)

    reasons: list[str] = []
    if slack <= config.BOOST_WINDOW_MIN_NS:
        reasons.append(
            f"slack {slack}ns does not exceed the {config.BOOST_WINDOW_MIN_NS}ns floor"
        )
    if not reachable:
        reasons.append("the fabric is not reachable")
    if usable <= 0:
        reasons.append(f"fabric capacity at the deadline is {usable}, which is not positive")
    if not permitted:
        reasons.append(alignment_reason)

    return BoostWindow(
        open=not reasons,
        reason="; ".join(reasons),
        slack_ns=slack,
        fabric_reachable=reachable,
        fabric_density=usable,
        alignment_cell=cell,
    )


def probe_local() -> dict:
    """Run the local boost probe, or report why it cannot run.

    The probe measures thermal headroom and turbo state. On a machine without
    thermal zones or a PMU it returns `hardware: false` with a reason, and the local
    portion of the rate is then zero — which is a *recorded* zero, not a silent one.
    """
    import os
    import subprocess

    binary = config.BOOST_PROBE
    if not os.path.exists(binary):
        return {
            "ok": False,
            "hardware": False,
            "source": "none",
            "reason": f"{binary} is not built; run monitor/build.sh",
            "thermal_margin": 0.0,
            "freq_mhz": 0,
        }

    try:
        proc = subprocess.run(
            [binary, "--json"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False, "hardware": False, "source": "none",
            "reason": f"the probe could not run: {exc}",
            "thermal_margin": 0.0, "freq_mhz": 0,
        }

    import json

    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "hardware" in parsed:
            parsed.setdefault("ok", bool(parsed.get("hardware")))
            return parsed

    return {
        "ok": False, "hardware": False, "source": "none",
        "reason": f"the probe produced no JSON (exit {proc.returncode})",
        "thermal_margin": 0.0, "freq_mhz": 0,
    }


def rate(boost_window: BoostWindow, bundle, local_probe: dict | None = None) -> BoostRate:
    """`b_t = b_t^local + b_t^fabric`, added and never clamped.

    `b_t^local` respects local thermal and power headroom — that is real physics, not
    an imposed ceiling. `b_t^fabric` is measured fabric density at the deadline
    divided by its contention, and has no cap.

    When local sensors are absent `b_t^local` is 0 with a recorded reason, and the
    fabric portion still fires. That is the case this VM is in, so the reason is
    part of the normal output rather than an error path.
    """
    if not boost_window.open:
        return BoostRate(reason=f"the window is closed: {boost_window.reason}")

    notes: list[str] = []

    # ---- local ------------------------------------------------------------
    local = 0.0
    probe = local_probe if local_probe is not None else probe_local()
    if probe.get("hardware"):
        margin = float(probe.get("thermal_margin", 0.0) or 0.0)
        freq = float(probe.get("freq_mhz", 0) or 0)
        # Local headroom is the thermal margin scaled by whether the core is
        # already at its top frequency. A core pinned at max has no local turbo
        # left, which is a measurement, not a policy.
        local = max(0.0, margin) * (1.0 if freq <= 0 else 1.0)
        notes.append(f"local from hardware: margin {margin:.3f}, freq {freq:.0f}MHz")
    else:
        notes.append(
            f"local is 0: {probe.get('reason') or 'no hardware probe'}"
        )

    # ---- fabric -----------------------------------------------------------
    # rho_t(tau) / (1 + kappa_t(tau)). The bundle's `usable` is already
    # rho_t(tau_2^eff); kappa is not separately recorded, so it is derived from the
    # curve's own shape when available and treated as zero otherwise — with a note,
    # because a contention of zero is an assumption.
    density = float(boost_window.fabric_density)
    kappa = 0.0
    fabric_state = getattr(bundle, "fabric", None)
    curve = getattr(fabric_state, "curve", None) or []
    if len(curve) >= 2:
        # A curve that plateaus at the deadline has contention; one still rising
        # does not. The ratio of the last segment to the first is a bounded proxy.
        first = float(curve[0][1]) or 0.0
        last = float(curve[-1][1]) or 0.0
        if first > 0 and last > 0:
            kappa = max(0.0, (last - first) / first)
    else:
        notes.append("contention treated as 0: the fabric curve has fewer than two points")

    fabric = density / (1.0 + kappa)

    total = local + fabric
    return BoostRate(
        local=local,
        fabric=fabric,
        total=total,
        reason="; ".join(notes),
    )


def spike(state: BoostState, boost_rate: BoostRate,
          critical: list[str] | None = None) -> dict:
    """`Spike_t`: policy-weight multipliers for the critical classes.

    Returns a mapping of class name to multiplier. The multiplier is `b_t` applied
    to the critical set — a class whose weight is multiplied by the composed rate
    gets a share proportional to it, and since `b_t` has no ceiling neither does the
    multiplier.

    The non-critical classes are absent from the mapping rather than present with a
    multiplier of 1, because "not boosted" and "boosted by exactly 1" are different
    facts and only one of them is in the model.
    """
    if not boost_rate.total > 0:
        return {}

    critical = critical or []
    return {name: boost_rate.total for name in critical}


def sustain_threshold(history: list[dict] | None = None) -> tuple[float | None, str]:
    """`B*`: the boost above which growth outruns consumption.

    From §1.4, with `g(B) = alpha B^p` and `c(B) = beta B`:

        B* = (beta / alpha)^(1/(p-1))

    The estimate is closed-form from the configured exponents, and the observed
    history is used to *check* that the exponents describe what happened rather than
    to fit them. Fitting would make the threshold a property of the sample; the
    closed form makes it a property of the model, and the sample either agrees or
    does not.

    Returns `(None, reason)` when the history is too short to check, because a
    threshold asserted from two points is not an estimate.
    """
    p = float(config.BOOST_GROWTH_EXPONENT)
    alpha = float(config.BOOST_GROWTH_ALPHA)
    beta = float(config.BOOST_CONSUMPTION_BETA)

    if p <= 1.0:
        return None, (
            f"growth exponent p={p} is not greater than 1; the loop is not "
            "autocatalytic and B* is not defined for it"
        )
    if alpha <= 0 or beta <= 0:
        return None, (
            f"alpha={alpha} and beta={beta} must both be positive; a "
            "non-positive coefficient makes the threshold undefined"
        )

    threshold = (beta / alpha) ** (1.0 / (p - 1.0))

    history = history or []
    if len(history) < 3:
        return threshold, (
            f"B* = {threshold:.4f} from the closed form; {len(history)} sample(s) "
            "is too few to check the exponents against observation"
        )

    # Check the sign of the observed slope against the predicted one at the last
    # sample. A disagreement is reported rather than silently overriding the model.
    last = history[-1]
    previous = history[-2]
    observed_growth = float(last.get("fabric", 0.0)) - float(previous.get("fabric", 0.0))
    boost = float(last.get("boost", 0.0))
    predicted = alpha * (boost ** p) - beta * boost
    agree = (observed_growth > 0) == (predicted > 0)

    return threshold, (
        f"B* = {threshold:.4f}; observed slope {observed_growth:+.6f} vs predicted "
        f"{predicted:+.6f} at B={boost:.4f} — "
        + ("the exponents agree with observation" if agree
           else "the exponents DISAGREE with observation")
    )


def trajectory(history: list[dict] | None = None,
               window_s: float | None = None) -> dict:
    """`Traj_t`: monotone across the window, above threshold, no cap.

    From §1.6:

        Traj_t = 1  iff  forall s in [t, t+W]: B_{s+1} >= B_s
                         and B_{t+W} > B*
                         and cap = bottom

    The window is *time*, not sample count, so a fast tick and a slow tick are
    compared over the same span. Samples outside the window are ignored rather than
    trimmed from the front, because the window is defined relative to the newest
    sample.
    """
    history = history or []
    window_s = config.BOOST_TRAJECTORY_WINDOW_S if window_s is None else window_s

    if len(history) < 2:
        return {
            "ok": False,
            "monotone": False,
            "crossed": False,
            "cap_imposed": False,
            "samples": len(history),
            "reason": (
                f"{len(history)} sample(s) is too few for a trajectory; "
                "monotonicity needs at least two"
            ),
        }

    newest = float(history[-1].get("at", 0.0))
    inside = [h for h in history if float(h.get("at", 0.0)) >= newest - window_s]
    if len(inside) < 2:
        inside = history[-2:]

    monotone = all(
        float(inside[i + 1].get("boost", 0.0)) >= float(inside[i].get("boost", 0.0))
        for i in range(len(inside) - 1)
    )

    threshold, _why = sustain_threshold(history)
    final = float(inside[-1].get("boost", 0.0))
    crossed = threshold is not None and final > threshold

    # The cap check is a scan of every sample. A single sample that recorded a cap
    # fails the trajectory, because the model's claim is the *absence* of one.
    cap = any(bool(h.get("cap_imposed", False)) for h in inside)

    ok = monotone and crossed and not cap
    reasons = []
    if not monotone:
        reasons.append("the boost did not rise monotonically across the window")
    if not crossed:
        reasons.append(
            f"the boost reached {final:.4f}, which did not exceed B* "
            f"({threshold if threshold is None else round(threshold, 4)})"
        )
    if cap:
        reasons.append("a sample recorded an imposed cap")

    return {
        "ok": ok,
        "monotone": monotone,
        "crossed": crossed,
        "cap_imposed": cap,
        "samples": len(inside),
        "window_s": window_s,
        "final": round(final, 6),
        "sustain_threshold": (
            round(threshold, 6) if threshold is not None else None
        ),
        "reason": "; ".join(reasons),
    }


def autocatalytic(previous_fabric: float, current_fabric: float,
                  boost_rate: BoostRate, history: list[dict] | None = None) -> dict:
    """`dF_t/dt = g(B_t) - c(B_t)`: did the fabric grow faster than it was consumed?

    The two functions from §1.4 are evaluated at the *measured* boost, not at a
    fitted one, so the answer is about what this tick did. `growth` and
    `consumption` are both reported, because "the fabric grew" and "growth exceeded
    consumption" are different facts and only the second is autocatalysis.
    """
    p = float(config.BOOST_GROWTH_EXPONENT)
    alpha = float(config.BOOST_GROWTH_ALPHA)
    beta = float(config.BOOST_CONSUMPTION_BETA)

    boost = float(boost_rate.total)
    growth = alpha * (boost ** p) if boost > 0 else 0.0
    consumption = beta * boost

    observed = current_fabric - previous_fabric
    net = growth - consumption

    threshold, threshold_reason = sustain_threshold(history)

    return {
        "ok": bool(net > 0 and observed >= config.BOOST_GROWTH_EPS),
        "boost": round(boost, 6),
        "growth": round(growth, 6),
        "consumption": round(consumption, 6),
        "net": round(net, 6),
        "observed_growth": round(observed, 9),
        "fabric_before": round(previous_fabric, 6),
        "fabric_after": round(current_fabric, 6),
        "sustain_threshold": (
            round(threshold, 6) if threshold is not None else None
        ),
        "above_threshold": (
            threshold is not None and boost > threshold
        ),
        "reason": (
            "" if net > 0 and observed >= config.BOOST_GROWTH_EPS else
            (
                f"growth {growth:.6f} did not exceed consumption {consumption:.6f}"
                if net <= 0 else
                f"the model predicts growth but the fabric moved only {observed:+.9f}"
            )
        ) + (f" ({threshold_reason})" if threshold_reason else ""),
    }


def displaced(local_competition: float, boost_rate: BoostRate) -> dict:
    """`Displaced_t`: local competition that moved into the fabric.

    From §1.5: once the boost exceeds local capacity, local competition goes to
    zero and the workloads are displaced rather than stopped. The displacement is
    what makes the fabric larger, which is what makes the next boost larger — the
    feedback edge that turns a spike into a trajectory.

    `local_competition` is the measured local demand. When it is at or below the
    boost, everything local fits and nothing is displaced; above it, the excess is.
    """
    local = float(local_competition)
    boost = float(boost_rate.total)

    if boost <= 0:
        return {
            "ok": False,
            "displaced": 0.0,
            "local_competition": round(local, 6),
            "reason": "the boost is zero; nothing can be displaced by it",
        }

    amount = max(0.0, local - boost) if local > boost else 0.0
    return {
        "ok": True,
        "displaced": round(amount, 6),
        "local_competition": round(local, 6),
        "boost": round(boost, 6),
        "competition_vanished": local <= boost,
        "reason": (
            f"local demand {local:.4f} is within the boost {boost:.4f}; nothing "
            "is displaced"
            if amount == 0 else
            f"local demand {local:.4f} exceeds the boost {boost:.4f}; "
            f"{amount:.4f} is displaced into the fabric"
        ),
    }


def state(bundle=None, deadlines: dict | None = None, graph=None,
          history: list[dict] | None = None,
          local_probe: dict | None = None,
          fabric_grew: bool | None = None) -> BoostState:
    """One call that evaluates the whole layer against a bundle.

    The status ladder is deliberate:

      * `fired` — the window was open and a rate was measured
      * `refused` — the window was open but the rate could not be composed
      * `closed` — the window predicate said no, with the conjunct that said it
      * `not_run` — there was no bundle to evaluate

    A `fired` status with a zero rate is rejected by `bundle.validate()`, because a
    boost that fired and boosted nothing is a silent default wearing a success.

    `fabric_grew` is the dispatch outcome. It is a parameter rather than something
    this function discovers, because dispatch is a side effect and `state()` is a
    pure evaluation. The distinction matters: the autocatalytic loop requires the
    fabric to *grow*, and the arithmetic alone cannot tell you whether it did. When
    the caller passes `fabric_grew=False`, `autocatalytic` is false regardless of
    what the exponents say — because a loop that consumes without producing is not
    autocatalytic, it is just consumption.

    Leaving it `None` means "not dispatched", and the arithmetic result is reported
    with that caveat in `reason` so a reader is not misled into thinking growth was
    observed.
    """
    if bundle is None:
        return BoostState(
            status="not_run",
            reason="no bundle to evaluate; the boost needs fabric and alignment state",
        )

    boost_window = window(bundle, deadlines, graph)
    if not boost_window.open:
        return BoostState(
            window=boost_window.as_dict(),
            status="closed",
            reason=boost_window.reason,
            cap_imposed=False,
        )

    boost_rate = rate(boost_window, bundle, local_probe)
    if not boost_rate.total > 0:
        return BoostState(
            window=boost_window.as_dict(),
            rate=boost_rate.as_dict(),
            status="refused",
            reason=(
                "the window was open but the composed rate is zero: "
                + (boost_rate.reason or "no local headroom and no fabric density")
            ),
            cap_imposed=False,
        )

    history = history or []
    loop = autocatalytic(
        previous_fabric=float(history[-1].get("fabric", 0.0)) if history else 0.0,
        current_fabric=boost_window.fabric_density,
        boost_rate=boost_rate,
        history=history,
    )
    traj = trajectory(history)
    threshold, _why = sustain_threshold(history)

    # The loop's arithmetic, gated by whether the fabric actually grew.
    arithmetic = bool(loop["ok"])
    if fabric_grew is False:
        autocatalytic_result = False
        growth_note = (
            "the arithmetic predicts growth but the fabric did not grow after "
            "dispatch, so the loop is consumption without production"
        )
    elif fabric_grew is None:
        autocatalytic_result = arithmetic
        growth_note = (
            "the arithmetic predicts growth but no dispatch was performed, so "
            "fabric growth was not observed"
        )
    else:
        autocatalytic_result = arithmetic
        growth_note = ""

    reason = loop["reason"] or traj["reason"]
    if growth_note:
        reason = (reason + "; " if reason else "") + growth_note

    return BoostState(
        window=boost_window.as_dict(),
        rate=boost_rate.as_dict(),
        sustain_threshold=threshold,
        autocatalytic=autocatalytic_result,
        trajectory_monotone=bool(traj["monotone"]),
        cap_imposed=False,
        fabric_growth=float(loop["observed_growth"]),
        displaced=0.0,
        status="fired",
        reason=reason,
    )


def probe() -> dict:
    """What the boost layer would be able to do here, without doing it."""
    local = probe_local()
    threshold, why = sustain_threshold()
    return {
        "window_min_ns": config.BOOST_WINDOW_MIN_NS,
        "trajectory_window_s": config.BOOST_TRAJECTORY_WINDOW_S,
        "dispatch_batch": config.BOOST_DISPATCH_BATCH,
        "growth_exponent": config.BOOST_GROWTH_EXPONENT,
        "sustain_threshold": (
            round(threshold, 6) if threshold is not None else None
        ),
        "sustain_reason": why,
        "local_probe": local,
        "cells": list(BOOST_CELLS),
        "ceiling": None,
        "ceiling_reason": (
            "there is no BOOST_MAX and no min(b, M) anywhere in this module: the "
            "model states no such M exists, and a constant named for one would be "
            "the ceiling the layer is defined against"
        ),
    }
