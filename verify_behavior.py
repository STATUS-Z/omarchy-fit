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
import induction

EPSILON = 0.01  # the declared miss-rate ceiling for the behavioural gate


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true",
                        help="perform induction; without this only the plan prints")
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    parser.add_argument("--seconds", type=float, default=5.0,
                        help="induction duration, capped by config")
    parser.add_argument("--profile", default="cpu-20pct",
                        help="label recorded with the sample")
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

    # A real run.
    try:
        sample = induction.measure(
            profile=args.profile,
            seconds=args.seconds,
            deadline_ns=config.T2_NS,
            allow=True,
        )
    except induction.InductionRefused as exc:
        report["verdict"] = "refused"
        report["problem"] = str(exc)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"induction refused: {exc}")
        return 1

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
        for note in sample.notes:
            print(f"note             : {note}")
        print()
        print("verdict          : " + ("PASS" if within else "FAIL — miss rate above epsilon"))

    return 0 if within else 1


if __name__ == "__main__":
    sys.exit(main())
