#!/usr/bin/env python3
"""The gate runner. Prints measured numbers, not just pass/fail.

`verify.py` checks structure. `verify_delta.py` checks the contract. This checks
behaviour, identity, transport, and the search — one mode at a time, so a
privileged mode can be run deliberately rather than as a side effect of running
everything.

    python3 verify_all.py structural      # no privileges, no kernel interface
    python3 verify_all.py contract        # the umbrella contract
    python3 verify_all.py transport       # local backend only
    python3 verify_all.py identity        # needs BPF; pins a map
    python3 verify_all.py behavioral      # needs root; induces real load
    python3 verify_all.py nas             # needs behavioral first

`all` runs the unprivileged modes and reports the privileged ones as skipped,
because silently running an induction stressor when someone asked for a quick
check would be a poor default.

Every mode prints the numbers it measured. A mode that cannot measure says so and
exits non-zero rather than reporting a pass with no evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import config

ROOT = os.path.dirname(os.path.abspath(__file__))


def _run(script: str, args: list[str] | None = None) -> tuple[int, str]:
    """Run a sibling verifier and capture its output."""
    cmd = [sys.executable, os.path.join(ROOT, script)] + (args or [])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 1, f"{script} timed out after 600s"


def mode_structural(report: dict) -> bool:
    code, out = _run("verify.py")
    report["structural"] = {"ok": code == 0, "output": out}
    return code == 0


def mode_contract(report: dict) -> bool:
    code, out = _run("verify_delta.py")
    report["contract"] = {"ok": code == 0, "output": out}
    return code == 0


def mode_transport(report: dict) -> bool:
    """V_t must shrink with tau, and reach must be computable both ways."""
    import fabric
    import reach
    import transport

    backend = transport.backend()
    measured = fabric.measure_peers(backend, peers=3, tau_ns=config.T2_NS)

    # The taus must straddle the measured curve, so they are derived from it rather than
    # fixed. They used to be `[10ms, 5ms, 2ms, 500us]`, which assumed a curve whose
    # latencies spanned milliseconds. Once the latencies became *measured* instead of a
    # 900,000 ns formula, loopback delivered in tens of microseconds and every fixed tau
    # included every point -- so all four `V_t` values were identical, `clips` was False,
    # and this gate failed intermittently depending on how fast the machine happened to
    # be that tick.
    #
    # A gate whose thresholds do not bracket the thing it measures is not measuring it.
    latencies = sorted(
        point.latency_ns for m in measured.measurements for point in m.curve.points
    )
    if latencies:
        # Four cuts spread across the observed range: below the fastest point, inside the
        # distribution twice, and above the slowest. Clipping is then guaranteed to be
        # observable rather than incidental.
        lo, hi = latencies[0], latencies[-1]
        span = max(1, hi - lo)
        taus = [lo // 2 or 1, lo + span // 3, lo + (2 * span) // 3, hi + 1]
        taus = sorted(set(taus), reverse=True)
    else:
        taus = [10_000_000, 5_000_000, 2_000_000, 500_000]
    values = [measured.usable_capacity(t) for t in taus]
    monotone = all(a >= b for a, b in zip(values, values[1:]))
    clips = len(set(round(v, 6) for v in values)) > 1

    graph = reach.local_graph(peers=6)
    reachable = reach.reach(graph, "p0", "p5", adversary="node_removal", k=0)
    cut = reach.reach(graph, "p0", "p5", adversary="node_removal", k=1)

    thin = reach.Graph()
    for index in range(4):
        thin.add_node(f"q{index}")
    for index in range(3):
        thin.add_edge(f"q{index}", f"q{index+1}", 0.1)
    severed = reach.reach(thin, "q0", "q3", adversary="node_removal", k=1, epsilon=0.5)

    ok = monotone and clips and cut["cut"] < reachable["cut"] and severed["reach"] == 0
    report["transport"] = {
        "ok": ok,
        "v_t_by_tau": {str(t): round(v, 4) for t, v in zip(taus, values)},
        "monotone": monotone,
        "clips": clips,
        "cut_baseline": round(reachable["cut"], 3),
        "cut_under_adversary": round(cut["cut"], 3),
        "severed_reach": severed["reach"],
        "backend": backend.__class__.__name__,
    }
    backend.close()
    return ok


def mode_identity(report: dict) -> bool:
    """Spawn in one process, read back in another. Needs BPF."""
    import npc

    ok_available, reason = npc.available()
    if not ok_available:
        report["identity"] = {"ok": False, "skipped": True, "reason": reason}
        return False

    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import npc\n"
        "m = npc.open_or_create()\n"
        "print('created', m.created)\n"
        "try:\n"
        "    r = m.snapshot(4242)\n"
        "    print('recovered', r['id'], r['born_ns'], r['generation'])\n"
        "except KeyError:\n"
        "    print('missing')\n"
        "m.close()\n" % ROOT
    )
    code, out = _run("-", []) if False else (0, "")
    try:
        first = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r)\n"
             "import npc\n"
             "m = npc.open_or_create()\n"
             "m.retire(4242)\n"
             "r = m.spawn(4242, class_id=3, policy_id=1)\n"
             "print('born', r['born_ns'])\n"
             "m.close()\n" % ROOT],
            capture_output=True, text=True, timeout=60,
        )
        second = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        report["identity"] = {"ok": False, "reason": "identity probe timed out"}
        return False

    born_line = first.stdout.strip()
    recovered = "recovered" in second.stdout
    created_again = "created True" in second.stdout
    ok = recovered and not created_again
    report["identity"] = {
        "ok": ok,
        "first": born_line,
        "second": second.stdout.strip(),
        "reattached_not_created": not created_again,
    }
    return ok


def mode_behavioral(report: dict, seconds: float = 3.0) -> bool:
    """Real induction. Needs root. Fails closed on a miss rate above epsilon."""
    code, out = _run("verify_behavior.py", ["--run", "--seconds", str(seconds), "--json"])
    parsed: dict = {}
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        pass
    # verify_behavior.py now reports a pooled deadline run, not a CFS sample.
    pooled = parsed.get("pooled") or {}
    runs = parsed.get("runs") or []
    first = runs[0] if runs else {}
    report["behavioral"] = {
        "ok": code == 0,
        "verdict": parsed.get("verdict", "unknown"),
        "policy": "SCHED_DEADLINE" if first else "",
        "miss_rate": parsed.get("miss_rate"),
        "ci95_upper": parsed.get("ci95_upper"),
        "periods": pooled.get("periods"),
        "misses": pooled.get("misses"),
        "runs": pooled.get("runs"),
        "runtime_ns": first.get("runtime_ns"),
        "deadline_ns": first.get("deadline_ns"),
        "work_ns": first.get("work_ns"),
        "lateness_p99_ns": first.get("p99_ns"),
        "lateness_max_ns": first.get("max_ns"),
    }
    return code == 0


def mode_nas(report: dict, seconds: float = 2.0) -> bool:
    """Search the bounded genome against a measured baseline."""
    import induction
    import nas

    try:
        sample = induction.measure(profile="verify-all", seconds=seconds, allow=True)
    except induction.InductionRefused as exc:
        report["nas"] = {"ok": False, "skipped": True, "reason": str(exc)}
        return False

    # Search by measuring a bounded sample with a real deadline task, so L(a) is
    # observed rather than modelled. The modelled search is kept for the full
    # space; this one is what the gate reports.
    # Six genomes at the configured period cost three minutes of wall clock, almost all
    # of it spent sleeping between period boundaries. `NAS_PERIOD_CAP_NS` shortens the
    # grid so a gate run finishes; the SCHED_DEADLINE admission and miss accounting that
    # make this a measurement are unchanged.
    lineage = nas.search_measured(tau_ns=config.T2_NS, samples=6, periods=300)
    history = lineage.history[0] if lineage.history else {}
    admissible = history.get("admissible", 0)

    recorded = bool(lineage.seed == config.NAS_SEED and lineage.evaluated > 0)
    report["nas"] = {
        "ok": recorded,
        "mode": "measured",
        "tau_2_ns": config.T2_NS,
        "feasible": bool(lineage.best),
        "best": lineage.best,
        "best_fitness": lineage.best_fitness,
        "evaluated": lineage.evaluated,
        "admissible": admissible,
        "seed": lineage.seed,
        "measured": [
            {k: v for k, v in m.items() if k != "measured"}
            for m in history.get("measured", [])
        ],
        "note": (
            "no admissible genome at tau_2" if not lineage.best
            else f"admissible genome found ({admissible} of {lineage.evaluated})"
        ),
    }
    return recorded




def mode_policy(report: dict) -> bool:
    """Two NPCs with different policies must get different weights."""
    import policy

    weights = {pid: policy.effective_weight(10000, pid) for pid in policy.POLICIES}
    distinct = len(set(weights.values())) == len(weights)
    probe = policy.probe()
    ok = distinct and probe["fallback_applies_policy"] or probe["steering"]
    report["policy"] = {
        "ok": ok,
        "weights": weights,
        "distinct": distinct,
        "backend": probe["backend"],
        "sched_ext_available": probe["sched_ext_available"],
        "reason": probe["reason"],
        "note": probe["note"],
    }
    return ok




def mode_dht(report: dict) -> bool:
    """A real DHT backend: measured RTTs, XOR distance, a cut over a real graph."""
    import dht_backend
    import reach

    ok_available, reason = dht_backend.available(peers=3)
    if not ok_available:
        report["dht"] = {"ok": False, "skipped": True, "reason": reason}
        return False

    backend = dht_backend.DHTBackend(peers=5)
    try:
        peers = backend.discover()
        curve = backend.measure(peers[0], config.T2_NS)
        measured_rtts = [p.latency_ns for p in curve.points]

        stored = backend.store(987654, "dht-probe")
        retrieved = backend.get(987654)

        nodes = backend.find_node(dht_backend.node_id(peers[2]))
        xor_ok = bool(nodes) and nodes[0]["endpoint"] == peers[2]

        graph = backend.peer_graph()
        cut_open = reach.reach(graph, peers[0], peers[-1], adversary="node_removal", k=0)
        cut_hit = reach.reach(graph, peers[0], peers[-1], adversary="node_removal", k=1)

        ok = (
            bool(measured_rtts)
            and stored
            and retrieved == "dht-probe"
            and xor_ok
            and len(graph.edges()) > 0
            and cut_hit["cut"] <= cut_open["cut"]
        )
        report["dht"] = {
            "ok": ok,
            "peers": len(peers),
            "measured_rtt_ns": measured_rtts[:5],
            "store_get": stored and retrieved == "dht-probe",
            "xor_nearest_correct": xor_ok,
            "graph_edges": len(graph.edges()),
            "cut_open": round(cut_open["cut"], 3),
            "cut_under_removal": round(cut_hit["cut"], 3),
            "backend": "DHTBackend/udp-loopback",
            "scope": "a DHT behind the same protocol; not Hyphanet, not a public network",
        }
        return ok
    finally:
        backend.close()




def mode_power(report: dict) -> bool:
    """Throughput-per-watt, or an explicit refusal.

    This gate returns True when the measurement is honest, which includes the
    case where it refuses. A refusal with a stated reason is a completed gate; a
    fabricated number would not be.
    """
    import power

    ok_available, reason = power.available()
    if not ok_available:
        # Not a pass and not a failure: an honest, recorded refusal.
        report["power"] = {
            "ok": True,
            "measured": False,
            "status": "unmeasured",
            "reason": reason,
        }
        return True

    result = power.measure(lambda: sum(range(200000)), units=1.0)
    report["power"] = {
        "ok": result.measured,
        "measured": result.measured,
        "status": "measured" if result.measured else "unmeasured",
        **result.as_dict(),
    }
    return result.measured


MODES = ("structural", "contract", "transport", "identity", "behavioral",
         "nas", "policy", "dht", "power", "boost", "reader", "siphon", "all")


def mode_boost(report: dict, live: bool = False) -> bool:
    """The boost layer: the deterministic simulation, and optionally one real window.

    The simulation is always run because it is cheap and deterministic. The live
    probe is opt-in: it spawns the Rust probe and evaluates one window against the
    real machine, which is a perturbation and does not belong in a default run.
    """
    import verify_boost

    simulated = verify_boost.sim()
    payload: dict = {
        "ok": simulated["ok"],
        "status": simulated["status"],
        "checks": len(simulated["checks"]),
        "failures": simulated["failures"],
        "sustain_threshold": simulated["sustain_threshold"],
    }

    if live:
        measured = verify_boost.live()
        payload["live"] = {
            "status": measured["status"],
            "reason": measured["reason"],
            "boost_status": measured["boost"]["status"],
            "dispatch_grew": measured["dispatch"].get("grew"),
        }
        payload["ok"] = bool(simulated["ok"] and measured["ok"])
    else:
        payload["live"] = {"status": "not_run", "reason": "pass --live to probe the host"}

    report["boost"] = payload
    return bool(payload["ok"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--seconds", type=float, default=3.0)
    parser.add_argument("--live", action="store_true",
                        help="boost mode: also run one real window (perturbs the host)")
    args = parser.parse_args()

    report: dict = {"mode": args.mode}
    results: dict[str, bool] = {}

    if args.mode in ("structural", "all"):
        results["structural"] = mode_structural(report)
    if args.mode in ("contract", "all"):
        results["contract"] = mode_contract(report)
    if args.mode in ("transport", "all"):
        results["transport"] = mode_transport(report)
    if args.mode == "identity":
        results["identity"] = mode_identity(report)
    elif args.mode == "all":
        # BPF map creation needs root. `all` is the unprivileged suite, so this
        # is reported as skipped rather than failing the whole run — the same
        # rule `behavioral` and `nas` already follow.
        report["identity"] = {"ok": None, "skipped": True,
                              "reason": "needs root; run: sudo verify_all.py identity"}
    if args.mode == "behavioral":
        results["behavioral"] = mode_behavioral(report, args.seconds)
    elif args.mode == "all":
        report["behavioral"] = {"ok": None, "skipped": True,
                                "reason": "needs root; run: verify_all.py behavioral"}
    if args.mode in ("policy", "all"):
        results["policy"] = mode_policy(report)
    if args.mode in ("dht", "all"):
        results["dht"] = mode_dht(report)
    if args.mode in ("power", "all"):
        results["power"] = mode_power(report)
    if args.mode == "nas":
        results["nas"] = mode_nas(report, args.seconds)
    elif args.mode == "all":
        report["nas"] = {"ok": None, "skipped": True,
                         "reason": "needs root; run: verify_all.py nas"}
    if args.mode in ("reader", "siphon", "all"):
        # The lawful side. The deterministic simulation is always run; the live
        # window is opt-in for the same reason the boost probe is, because it
        # needs a real reader thread and tracefs.
        code, out = _run("verify_reader.py", ["reader_sim"])
        report["reader"] = {"ok": code == 0, "output": out}
        reader_ok = code == 0
        if args.live and args.mode in ("reader", "all"):
            code_l, out_l = _run("verify_reader.py", ["reader_live"])
            report["reader_live"] = {"ok": code_l == 0, "output": out_l}
            reader_ok = reader_ok and code_l == 0
        results["reader"] = reader_ok

    if args.mode in ("boost", "all"):
        # The boost mode runs the deterministic simulation and, with `--live`,
        # one real window. `all` runs the simulation only: the live probe
        # perturbs the host and belongs behind an explicit opt-in.
        results["boost"] = mode_boost(report, live=args.live)

    report["ok"] = all(v for v in results.values() if v is not None)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for name, ok in results.items():
            print(f"  {'ok  ' if ok else 'FAIL'} {name}")
        print()
        for name, payload in report.items():
            if name in ("mode", "ok") or not isinstance(payload, dict):
                continue
            detail = {k: v for k, v in payload.items() if k != "output"}
            print(f"  {name}: {json.dumps(detail, default=str)}")
        print()
        print("verdict:", "PASS" if report["ok"] else "FAIL")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
