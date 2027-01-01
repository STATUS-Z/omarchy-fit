#!/usr/bin/env python3
"""Measure whether `cpu.weight` actually arbitrates between two of our cgroups.

The plane writes `cpu.weight = 10000` on the foreground class's cgroup and leaves
the others at 100. That is a *claim*: 100:1 in favour of the foreground workload.
Until this runs, nothing in the repository shows the claim is true. Every cgroup
reporting `cpu.pressure avg10=0.00` while system pressure sat at 6.22 means the
weight was written and then had nothing to arbitrate -- which looks identical to a
weight that does not work.

So: put one busy loop in the foreground cgroup and one in a 100-weight cgroup, pin
both to the same CPU so the scheduler must choose between them, hold it for a fixed
window, and read the `cpu.stat` usage each one accumulated. If the weight binds, the
foreground cgroup gets about `10000 / (10000 + 100)` of the contended time.

The result is reported as a ratio with an explicit verdict, including the case where
the weight does nothing -- a negative result here is evidence, not a failure to
report.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

CG_ROOT = "/sys/fs/cgroup/omarchy-fit"

# A tight integer loop, so the measured time is CPU time and not syscall time.
BUSY = "x=0\nwhile True:\n    x+=1\n"


def _read_usage(cgroup: str) -> int:
    with open(os.path.join(CG_ROOT, cgroup, "cpu.stat")) as handle:
        for line in handle:
            if line.startswith("usage_usec"):
                return int(line.split()[1])
    raise RuntimeError(f"no usage_usec in {cgroup}/cpu.stat")


def _cgroups() -> list[tuple[str, int]]:
    """Every direct child cgroup of the plane's root, with its weight."""
    out = []
    for name in sorted(os.listdir(CG_ROOT)):
        path = os.path.join(CG_ROOT, name)
        weight_path = os.path.join(path, "cpu.weight")
        if os.path.isdir(path) and os.path.exists(weight_path):
            with open(weight_path) as handle:
                out.append((name, int(handle.read().strip())))
    return out


def _run_one(cgroup: str, cpu: int, seconds: float) -> subprocess.Popen:
    """Start a busy loop pinned to `cpu`, inside `cgroup`."""
    proc = subprocess.Popen(
        [sys.executable, "-c", BUSY],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=lambda: os.sched_setaffinity(0, {cpu}),
    )
    try:
        with open(os.path.join(CG_ROOT, cgroup, "cgroup.procs"), "w") as handle:
            handle.write(str(proc.pid))
    except OSError as exc:
        proc.kill()
        raise RuntimeError(f"could not place pid in {cgroup}: {exc}") from exc
    return proc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--cpu", type=int, default=0)
    parser.add_argument("--heavy", default=None, help="cgroup with the high weight")
    parser.add_argument("--light", default=None, help="cgroup with weight 100")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    groups = _cgroups()
    if not groups:
        print(f"no child cgroups under {CG_ROOT}", file=sys.stderr)
        return 2

    heavy = args.heavy or max(groups, key=lambda pair: pair[1])[0]
    heavy_weight = dict(groups)[heavy]
    light = args.light or min((g for g in groups if g[0] != heavy), key=lambda p: p[1])[0]
    light_weight = dict(groups)[light]

    if heavy_weight == light_weight:
        # An equal-weight run is a useful *control*: it must come out near 50/50. The
        # plane's cgroups are all created at 100, so this is the honest way to show the
        # measurement can produce the null result as well as the positive one.
        predicted = 0.5
    else:
        predicted = heavy_weight / (heavy_weight + light_weight)
    before = {heavy: _read_usage(heavy), light: _read_usage(light)}
    procs = [_run_one(heavy, args.cpu, args.seconds),
             _run_one(light, args.cpu, args.seconds)]
    try:
        time.sleep(args.seconds)
    finally:
        for proc in procs:
            proc.kill()
        for proc in procs:
            proc.wait(timeout=5)
    # Let the final accounting land before reading it.
    time.sleep(0.2)
    after = {heavy: _read_usage(heavy), light: _read_usage(light)}

    delta = {name: after[name] - before[name] for name in (heavy, light)}
    total = delta[heavy] + delta[light]
    share = delta[heavy] / total if total else 0.0
    error = abs(share - predicted)
    equal_weights = heavy_weight == light_weight

    if total < 100_000:
        verdict = "no contention measured; the loops did not accumulate CPU time"
    elif equal_weights:
        verdict = (f"control (equal weights): {share:.3f} of contended time, "
                   f"{'an even split as expected' if abs(share - 0.5) <= 0.05 else 'NOT an even split -- the harness is biased'}")
    elif error <= 0.10:
        verdict = f"weight binds: {share:.3f} of contended time vs {predicted:.3f} predicted"
    elif share > 0.5 + 0.05 and share < predicted - 0.10:
        verdict = (f"weight binds weakly: {share:.3f} vs {predicted:.3f} predicted "
                   f"-- the scheduler honours it but not proportionally")
    elif abs(share - 0.5) <= 0.05:
        verdict = (f"weight does NOT bind: {share:.3f} is an even split; the "
                   f"{heavy_weight}:{light_weight} weights were ignored")
    else:
        verdict = f"inconclusive: {share:.3f} vs {predicted:.3f} predicted"

    result = {
        "heavy": heavy, "heavy_weight": heavy_weight,
        "light": light, "light_weight": light_weight,
        "heavy_usec": delta[heavy], "light_usec": delta[light],
        "share": round(share, 4), "predicted": round(predicted, 4),
        "error": round(error, 4), "cpu": args.cpu, "seconds": args.seconds,
        "verdict": verdict,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"cgroups: {heavy} (weight {heavy_weight}) vs {light} (weight {light_weight})")
        print(f"pinned to CPU {args.cpu} for {args.seconds}s")
        print(f"  {heavy}: {delta[heavy]:>10d} usec")
        print(f"  {light}: {delta[light]:>10d} usec")
        print(f"  share {share:.3f}  predicted {predicted:.3f}  error {error:.3f}")
        print(f"  {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
