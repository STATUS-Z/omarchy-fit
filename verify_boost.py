"""Verify the boost layer, deterministically or not at all.

Two modes, and the difference between them is the difference between a claim and a
measurement.

  * `boost_sim` builds a synthetic fabric-growth history and checks the window
    predicate, the rate composition, the autocatalytic accounting, the sustain
    threshold, and the trajectory gate. It is deterministic, touches no hardware,
    and is what CI runs.
  * `boost_live` runs the local probe and one real boost window. On this VM it
    returns `not_run` with a reason, because there is no thermal zone, no hardware
    PMU, and no remote dispatcher — so the local rate is zero and the fabric cannot
    grow. That refusal is the correct row.

The simulation is not a weaker live run; it is a different claim. It proves the
*algebra* — that growth beats consumption above `B*`, that the trajectory gate
refuses a dip, that no cap is imposed — and it does not prove the machine boosted.
Claiming otherwise from a simulation would be the unbacked claim the gate series
exists to prevent.
"""

from __future__ import annotations

import math

import boost
import config
import dispatch


def _bundle(**overrides):
    """A minimal bundle shaped the way the boost layer reads one.

    `thermal` is attached after construction rather than passed in: `Bundle` does
    not carry it as a declared field — the thermal read lives in the tick's delta —
    and `boost._effective_deadline` reads it with `getattr` for exactly that reason.
    Attaching it here exercises the same path the daemon uses.
    """
    import bundle

    out = bundle.Bundle(
        fabric=bundle.FabricState(
            backend="local", peers=3, reachable=True, usable=1.5,
            curve=[(1000, 0.5), (2000, 1.0), (3000, 1.5)],
        ),
        alignment_distribution={"last_cell": "LG", "gate": True},
        deadline=bundle.DeadlineState(t2_ns=config.T2_NS, tasks=1, worst_latency_ns=100_000),
    )
    out.thermal = {"ok": False, "tau_effective_ns": config.T2_NS, "reason": "no zone"}
    for key, value in overrides.items():
        setattr(out, key, value)
    return out


def sim() -> dict:
    """Exercise the whole layer against synthetic state.

    Six assertions, each about a property the model states:

      1. the window opens on the four conjuncts and closes on any one of them
      2. the rate is a plain sum with no cap
      3. `B*` is above 1 for the configured exponents, and growth beats consumption
         above it while consumption beats growth below it
      4. the trajectory gate accepts a monotone rise past `B*` and refuses a dip
      5. the trajectory gate refuses a recorded cap
      6. displacement is zero below the boost and positive above it
    """
    import time as _time

    checks: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        checks.append((label, ok, detail))

    # ---- 1. the window ---------------------------------------------------
    open_bundle = _bundle()
    window_open = boost.window(open_bundle)
    check(
        "window opens on all four conjuncts",
        window_open.open,
        f"slack={window_open.slack_ns}ns reach={window_open.fabric_reachable} "
        f"density={window_open.fabric_density} cell={window_open.alignment_cell}",
    )

    closed_cases = {
        "no slack": _bundle(deadline=__import__("bundle").DeadlineState(
            t2_ns=config.T2_NS, tasks=1, worst_latency_ns=config.T2_NS - 1)),
        "unreachable": _bundle(fabric=__import__("bundle").FabricState(
            backend="local", peers=3, reachable=False, usable=1.5)),
        "no density": _bundle(fabric=__import__("bundle").FabricState(
            backend="local", peers=3, reachable=True, usable=0.0)),
        # A distribution dominated by a non-permitted cell, which is the case the
        # window actually refuses. A single bad `last_cell` with a permitted
        # majority is deliberately *not* refused: the model's conjunct is about
        # alignment, and 52% LG is aligned even on a tick that demoted a class.
        "wrong cell": _bundle(alignment_distribution={
            "last_cell": "LE",
            "distribution": {"LE": 0.9, "LG": 0.1},
        }),
    }
    for label, candidate in closed_cases.items():
        result = boost.window(candidate)
        check(
            f"window closes on {label}",
            not result.open and bool(result.reason),
            result.reason[:90],
        )

    # The complement: a permitted majority with a demoting last cell stays open,
    # because reading one sample would make the window flicker on sampling order.
    majority = _bundle(alignment_distribution={
        "last_cell": "LE",
        "distribution": {"LE": 0.48, "LG": 0.52},
    })
    majority_result = boost.window(majority)
    check(
        "window stays open when permitted cells dominate the distribution",
        majority_result.open,
        f"last_cell={majority_result.alignment_cell} "
        f"open={majority_result.open} reason={majority_result.reason[:60]}",
    )

    # ---- 2. the rate -----------------------------------------------------
    synthetic_probe = {"hardware": True, "thermal_margin": 0.5, "freq_mhz": 2000}
    composed = boost.rate(window_open, open_bundle, local_probe=synthetic_probe)
    # usable=1.5, curve 0.5 -> 1.5 gives kappa = 2.0, so fabric = 1.5/3.0 = 0.5.
    expected_fabric = 1.5 / (1.0 + 2.0)
    check(
        "rate is local plus fabric, added",
        abs(composed.total - (composed.local + composed.fabric)) < 1e-9,
        f"local={composed.local:.4f} fabric={composed.fabric:.4f} "
        f"total={composed.total:.4f}",
    )
    check(
        "fabric portion is density over contention",
        abs(composed.fabric - expected_fabric) < 1e-9,
        f"expected {expected_fabric:.4f}, got {composed.fabric:.4f}",
    )

    # No ceiling: a probe reporting a large margin must produce a large total with
    # nothing clamping it. If a `min(total, M)` existed anywhere, this fails.
    huge_probe = {"hardware": True, "thermal_margin": 1e6, "freq_mhz": 2000}
    huge = boost.rate(window_open, open_bundle, local_probe=huge_probe)
    check(
        "no ceiling: a large margin is not clamped",
        huge.total > 1e5,
        f"total={huge.total:.1f} from margin 1e6 — a cap would show here",
    )

    # ---- 3. the sustain threshold and the loop ---------------------------
    threshold, why = boost.sustain_threshold()
    p = config.BOOST_GROWTH_EXPONENT
    alpha = config.BOOST_GROWTH_ALPHA
    beta = config.BOOST_CONSUMPTION_BETA
    expected = (beta / alpha) ** (1.0 / (p - 1.0))
    check(
        "sustain threshold is the closed form",
        threshold is not None and abs(threshold - expected) < 1e-9,
        f"B*={threshold}, expected {expected:.6f}; {why[:60]}",
    )

    above = boost.autocatalytic(
        previous_fabric=0.0, current_fabric=1.0,
        boost_rate=boost.BoostRate(total=expected * 2.0), history=[],
    )
    below = boost.autocatalytic(
        previous_fabric=0.0, current_fabric=1.0,
        boost_rate=boost.BoostRate(total=expected * 0.5), history=[],
    )
    check(
        "growth beats consumption above B*",
        above["growth"] > above["consumption"] and above["net"] > 0,
        f"g={above['growth']:.4f} c={above['consumption']:.4f} net={above['net']:.4f}",
    )
    check(
        "consumption beats growth below B*",
        below["growth"] < below["consumption"] and below["net"] < 0,
        f"g={below['growth']:.4f} c={below['consumption']:.4f} net={below['net']:.4f}",
    )

    # ---- 4 and 5. the trajectory ----------------------------------------
    now = _time.monotonic()
    rising = [
        {"at": now - 4.0, "boost": 0.5, "fabric": 0.1, "cap_imposed": False},
        {"at": now - 3.0, "boost": 1.0, "fabric": 0.3, "cap_imposed": False},
        {"at": now - 2.0, "boost": 1.8, "fabric": 0.7, "cap_imposed": False},
        {"at": now - 1.0, "boost": 3.0, "fabric": 1.4, "cap_imposed": False},
    ]
    rising_result = boost.trajectory(rising)
    check(
        "trajectory accepts a monotone rise past B*",
        rising_result["ok"] and rising_result["monotone"] and rising_result["crossed"],
        f"final={rising_result['final']} B*={rising_result['sustain_threshold']}",
    )

    dipped = list(rising)
    dipped[2] = {"at": now - 2.0, "boost": 0.4, "fabric": 0.6, "cap_imposed": False}
    dipped_result = boost.trajectory(dipped)
    check(
        "trajectory refuses a dip",
        not dipped_result["ok"] and not dipped_result["monotone"],
        dipped_result["reason"][:90],
    )

    capped = [dict(sample, cap_imposed=True) for sample in rising]
    capped_result = boost.trajectory(capped)
    check(
        "trajectory refuses a recorded cap",
        not capped_result["ok"] and capped_result["cap_imposed"],
        capped_result["reason"][:90],
    )

    short = boost.trajectory([{"at": now, "boost": 1.0, "fabric": 0.0}])
    check(
        "trajectory refuses too few samples",
        not short["ok"] and bool(short["reason"]),
        short["reason"][:90],
    )

    # ---- 6. displacement -------------------------------------------------
    low = boost.displaced(0.2, boost.BoostRate(total=1.0))
    high = boost.displaced(3.0, boost.BoostRate(total=1.0))
    check(
        "nothing is displaced when local demand fits",
        low["ok"] and low["displaced"] == 0.0 and low["competition_vanished"],
        low["reason"][:80],
    )
    check(
        "the excess is displaced when local demand exceeds the boost",
        high["ok"] and abs(high["displaced"] - 2.0) < 1e-9,
        high["reason"][:80],
    )

    # ---- 7. dispatch honesty --------------------------------------------
    receipt = dispatch.dispatch(["crit"], open_bundle.fabric, slack_ns=1_000_000)
    check(
        "the local dispatcher does not claim fabric growth",
        receipt.ok and not receipt.grew
        and receipt.peers_after == receipt.peers_before,
        f"grew={receipt.grew} peers {receipt.peers_before}->{receipt.peers_after}",
    )
    check(
        "the local dispatcher states why it cannot grow",
        "local" in receipt.reason.lower() and "grow" in receipt.reason.lower(),
        receipt.reason[:100],
    )

    failures = [label for label, ok, _detail in checks if not ok]
    return {
        "ok": not failures,
        "mode": "sim",
        "checks": [
            {"label": label, "ok": ok, "detail": detail}
            for label, ok, detail in checks
        ],
        "failures": failures,
        "sustain_threshold": threshold,
        "rate": composed.as_dict(),
        "trajectory": rising_result,
        "status": "simulated" if not failures else "failed",
        "reason": "" if not failures else f"{len(failures)} check(s) failed",
    }


def live() -> dict:
    """Run the local probe and one real window, or refuse with the reason.

    On a machine with no thermal zone, no hardware PMU, and no remote dispatcher,
    three things are true at once and each is reported separately: the local rate is
    zero for a named reason, the fabric portion is whatever density was measured, and
    the loop cannot be autocatalytic because the local dispatcher cannot add a peer.
    """
    local = boost.probe_local()
    probe = boost.probe()

    bundle = _bundle()
    result = boost.state(bundle, local_probe=local)

    receipt = dispatch.dispatch(["crit"], bundle.fabric, slack_ns=result.window.get("slack_ns", 0))

    measured = bool(result.rate.get("total", 0.0)) and bool(local.get("hardware"))
    reasons: list[str] = []
    if not local.get("hardware"):
        reasons.append(f"no local hardware probe: {local.get('reason', '')[:120]}")
    if not receipt.grew:
        reasons.append(
            "the fabric did not grow after dispatch, so the loop cannot be "
            "autocatalytic on this machine"
        )

    status = "measured" if measured else "not_run"
    return {
        "ok": True,
        "mode": "live",
        "status": status,
        "local_probe": local,
        "boost": result.as_dict(),
        "dispatch": receipt.as_dict(),
        "probe": {
            "window_min_ns": probe["window_min_ns"],
            "trajectory_window_s": probe["trajectory_window_s"],
            "sustain_threshold": probe["sustain_threshold"],
            "ceiling": probe["ceiling"],
        },
        "reason": "; ".join(reasons) if reasons else "",
    }


def main() -> int:
    """Run both modes and print what each found."""
    import json
    import sys

    simulated = sim()
    live_result = live()

    report = {
        "ok": simulated["ok"] and live_result["ok"],
        "sim": simulated,
        "live": live_result,
    }

    if "--json" in sys.argv:
        print(json.dumps(report, indent=2, default=str))
    else:
        for label, result in (("sim", simulated), ("live", live_result)):
            mark = "ok  " if result["ok"] else "FAIL"
            print(f"  {mark} {label} — {result['status']}"
                  + (f": {result['reason']}" if result.get("reason") else ""))
        print()
        print("verdict:", "PASS" if report["ok"] else "FAIL")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
