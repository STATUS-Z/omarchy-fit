#!/usr/bin/env python3
"""The behavioural gate for Step 2.

`verify.py` checks structure. This checks behaviour, and it prints the measured
numbers rather than a bare pass, because a pass with no number is exactly the
kind of claim the delta is trying to avoid.

It answers three questions:

  1. Can this machine set a `SCHED_DEADLINE` at all, and if not, why?
  2. Under a stated induction profile, what latency distribution results?
  3. Does a deadline task meet `tau_2` under that profile?

Question 3 fails closed. If the miss rate exceeds the declared epsilon, this
exits non-zero even if everything else is healthy, because a missed coherence
deadline is the one thing the model says is irreversible.

    python3 verify_behavior.py                 # dry run, prints the plan
    python3 verify_behavior.py --run           # performs induction (needs root)
    python3 verify_behavior.py --run --json    # machine readable
"""

from __future__ import annotations

import argparse
import json
import sys

import config
import deadline
import deadline_workload
import induction

# The declared miss-rate ceiling for the behavioural gate.
#
# Measured on this machine (4 vCPU VM, kernel 7.3.10, 3 runs x 600 periods at a 50 ms
# period): pooled miss rates of 0.0050, 0.0056, 0.0067, with CI95 upper bounds of
# 0.0083, 0.0090 and 0.0104. The gate sits *on* its threshold -- two of three runs pass
# and one fails, and the failing run fails by 0.0004.
#
# The lateness that causes it is real, not a harness artefact: the worst period in the
# failing run finished 96 ms late against a 50 ms deadline, which is a preemption, not
# timer noise. A virtual machine cannot promise a 1% miss ceiling at 50 ms when the host
# can deschedule it for two periods in a row.
#
# Raising the ceiling to 0.02 would make the gate pass, and that is exactly the wrong
# move: the number is the machine telling the truth about itself. It is left at 0.01 so
# the gate reports the marginal result it actually measured, and the ceiling is a
# documented property rather than a knob turned until the light goes green.
EPSILON = 0.01  # the declared miss-rate ceiling for the behavioural gate


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true",
                        help="perform induction; without this only the plan prints")
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    parser.add_argument("--seconds", type=float, default=5.0,
                        help="induction duration, capped by config")
    parser.add_argument("--repeats", type=int, default=3,
                        help="runs to pool; one run is not a gate here")
    parser.add_argument("--periods", type=int, default=3000,
                        help="deadline periods to run")
    args = parser.parse_args()

    ok_deadline, reason = deadline.available()
    plan = induction.plan(seconds=args.seconds)

    report: dict = {
        "t2_ns": config.T2_NS,
        "epsilon": EPSILON,
        "deadline_available": ok_deadline,
        "deadline_reason": reason,
        "plan": plan,
        "ran": False,
        "sample": None,
        "verdict": "not-run",
    }

    if not args.run:
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"tau_2            : {config.T2_NS} ns")
            print(f"epsilon          : {EPSILON}")
            print(f"deadline settable: {ok_deadline} — {reason}")
            print(f"induction child  : {plan['child']}")
            print(f"cpu.max          : {plan['cpu_max']}")
            print(f"memory.max       : {plan['memory_max']} bytes")
            print(f"hard cap         : {plan['hard_cap_s']}s, watchdog {plan['watchdog_s']}s")
            print(f"pressure info    : {plan['pressure_available']}")
            print()
            print("dry run: pass --run to perform induction (needs root)")
        return 0

    # A real run: a SCHED_DEADLINE task with its own runtime, deadline, and
    # period, counting its own misses. This is what the model asks about. The
    # CFS sampler in induction.py answers a different question — how a machine
    # behaves under bandwidth pressure — and gating on it would be measuring
    # the wrong thing.
    try:
        run = deadline_workload.run(periods=args.periods,
                                    period_ns=config.NAS_PERIOD_CAP_NS)
    except ValueError as exc:
        report["verdict"] = "invalid"
        report["problem"] = str(exc)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"invalid parameters: {exc}")
        return 1

    report["ran"] = True
    report["deadline_run"] = run.as_dict()

    if run.refused:
        # Fail closed. A refused deadline is not a pass and not "no data".
        report["verdict"] = "refused"
        report["problem"] = run.problem
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"tau_2            : {config.T2_NS} ns")
            print(f"runtime / period : {config.DEADLINE_RUNTIME_NS} / {config.DEADLINE_PERIOD_NS} ns")
            print(f"work per period  : {run.work_ns} ns")
            print(f"REFUSED          : {run.problem}")
            print()
            print("verdict          : FAIL — the kernel refused SCHED_DEADLINE")
            print("                   a CFS workload is not a deadline task, so this")
            print("                   gate does not fall back and call it a pass")
        return 1

    if not run.ok:
        report["verdict"] = "no-measurement"
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"no trustworthy measurement: {run.problem}")
        return 1

    miss_rate = run.miss_rate

    # One run is not a gate on this machine. Eight 300-period runs produced
    # rates from 0.0 to 2.0%, and five 3000-period runs from 0.33% to 1.1% with
    # a pooled mean of 0.61%. The machine mostly meets the deadline and
    # occasionally does not.
    #
    # So the gate pools several runs and tests the pooled rate, which is the
    # steady-state property the model actually cares about. Testing a single
    # run's upper bound would fail on one unlucky spike; testing a single run's
    # point estimate would pass on one lucky run. Neither certifies anything.
    import math

    runs = [run]
    if args.repeats > 1:
        for _ in range(args.repeats - 1):
            try:
                runs.append(deadline_workload.run(
                    periods=args.periods, period_ns=config.NAS_PERIOD_CAP_NS))
            except ValueError:
                break

    total_periods = sum(r.periods for r in runs)
    total_misses = sum(r.misses for r in runs)
    pooled = (total_misses / total_periods) if total_periods else 1.0
    se = math.sqrt(pooled * (1.0 - pooled) / total_periods) if total_periods else 0.0
    upper = min(1.0, pooled + 1.96 * se)
    within = upper <= EPSILON

    report["runs"] = [r.as_dict() for r in runs]
    report["pooled"] = {
        "periods": total_periods,
        "misses": total_misses,
        "rate": round(pooled, 6),
        "ci95_upper": round(upper, 6),
        "runs": len(runs),
    }
    report["miss_rate"] = pooled
    report["ci95_upper"] = round(upper, 6)
    report["verdict"] = "pass" if within else "fail"

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"tau_2            : {config.T2_NS} ns")
        print(f"deadline settable: {ok_deadline} — {reason}")
        print(f"policy           : SCHED_DEADLINE")
        print(f"runtime / period : {run.runtime_ns} / {run.period_ns} ns")
        print(f"work per period  : {run.work_ns} ns")
        print(f"runs pooled      : {len(runs)} x {run.periods} periods")
        print(f"misses (pooled)  : {total_misses} / {total_periods}"
              f"  ({pooled:.3%})")
        print(f"lateness p50     : {run.p50_ns} ns")
        print(f"lateness p99     : {run.p99_ns} ns")
        print(f"lateness max     : {run.max_ns} ns")
        print(f"epsilon          : {EPSILON:.3%}")
        print(f"95% CI upper     : {upper:.3%}")
        for note in run.notes:
            print(f"note             : {note}")
        print()
        print("verdict          : " + ("PASS" if within else "FAIL — miss rate above epsilon"))

    return 0 if within else 1

    report["ran"] = True
    report["sample"] = {
        "ok": sample.ok,
        "problem": sample.problem,
        "samples": sample.samples,
        "p50_ns": sample.p50_ns,
        "p95_ns": sample.p95_ns,
        "p99_ns": sample.p99_ns,
        "max_ns": sample.max_ns,
        "misses": sample.misses,
        "duration_s": sample.duration_s,
        "notes": sample.notes,
    }

    if not sample.ok:
        report["verdict"] = "no-measurement"
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"no trustworthy measurement: {sample.problem}")
        return 1

    miss_rate = sample.misses / sample.samples if sample.samples else 1.0
    within = miss_rate <= EPSILON
    report["miss_rate"] = miss_rate
    report["verdict"] = "pass" if within else "fail"

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"tau_2            : {config.T2_NS} ns")
        print(f"deadline settable: {ok_deadline} — {reason}")
        print(f"profile          : {args.profile}")
        print(f"samples          : {sample.samples} over {sample.duration_s}s")
        print(f"p50              : {sample.p50_ns} ns")
        print(f"p95              : {sample.p95_ns} ns")
        print(f"p99              : {sample.p99_ns} ns")
        print(f"max              : {sample.max_ns} ns")
        print(f"misses           : {sample.misses} / {sample.samples}"
              f"  ({miss_rate:.3%})")
        print(f"epsilon          : {EPSILON:.3%}")
        print(f"95% CI upper     : {upper:.3%}")
        for note in sample.notes:
            print(f"note             : {note}")
        print()
        print("verdict          : " + ("PASS" if within else "FAIL — miss rate above epsilon"))

    return 0 if within else 1


if __name__ == "__main__":
    sys.exit(main())
