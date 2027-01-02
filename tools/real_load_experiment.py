#!/usr/bin/env python3
"""Prove the fit calms a *real* workload, not a manufactured one.

`weight_experiment.py` pins two busy loops to one core and shows the kernel honours
`cpu.weight`. That proves the kernel works. It does not prove the fit does anything for
the user's actual work, because a busy loop the harness created is not a workload
anyone cares about.

This runs a real compile -- the foreground class's kind of work -- in the plane's
high-weight cgroup, puts a competing compile in a 100-weight cgroup, pins both to the
same core, and measures the CPU time each accumulated. If the fit is doing its job the
foreground compile finishes its share of the work first, and the ratio tracks the
weights the daemon wrote.

The result is reported with its own verdict, including "the fit made no difference",
because a negative result here is the most important thing this project could learn
about itself.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

CG_ROOT = "/sys/fs/cgroup/omarchy-fit"

# A compile that takes long enough to measure but not long enough to be a nuisance.
# It has to outlast `--seconds`, or the faster side finishes, stops accumulating CPU
# time, and the measurement silently becomes "who exited first" rather than "who got
# the core".
#
# Template recursion depth is bounded by the compiler's default `-ftemplate-depth`
# (900 on g++), so `Sum<8192>` failed to instantiate and every compile in the loop
# exited immediately with status 1 -- the loop then reported `exited_early` on both
# sides and four runs were discarded before the stderr was read. The depth here stays
# well under that limit; the work comes from the vector and the sort instead.
SOURCE = r"""
#include <algorithm>
#include <numeric>
#include <vector>
template <int N> struct Fib { static constexpr long v = Fib<N-1>::v + Fib<N-2>::v; };
template <> struct Fib<0> { static constexpr long v = 0; };
template <> struct Fib<1> { static constexpr long v = 1; };
template <int N> struct Sum { static constexpr long v = N + Sum<N-1>::v; };
template <> struct Sum<0> { static constexpr long v = 0; };
template <int N> constexpr long sum_to() { long t = 0; for (int i = 0; i < N; ++i) t += i * i; return t; }
int main() {
    std::vector<long> xs(1 << 21);
    std::iota(xs.begin(), xs.end(), 0L);
    std::sort(xs.begin(), xs.end(), [](long a, long b) { return a > b; });
    constexpr long k = Fib<24>::v + Sum<600>::v + sum_to<40000>();
    return static_cast<int>((k + xs[0]) & 0x7f);
}
"""


def _read_usage(cgroup: str) -> int:
    with open(os.path.join(CG_ROOT, cgroup, "cpu.stat")) as handle:
        for line in handle:
            if line.startswith("usage_usec"):
                return int(line.split()[1])
    raise RuntimeError(f"no usage_usec in {cgroup}/cpu.stat")


def _cgroups() -> dict[str, int]:
    out: dict[str, int] = {}
    for name in sorted(os.listdir(CG_ROOT)):
        path = os.path.join(CG_ROOT, name, "cpu.weight")
        if os.path.exists(path):
            with open(path) as handle:
                out[name] = int(handle.read().strip())
    return out


def _start(cgroup: str, source: str, cpu: int, workdir: str) -> subprocess.Popen:
    """Start a compile loop in `cgroup`, pinned to `cpu`.

    Uses `c++`, not `cc`. `cc` compiled the translation unit as C for one invocation
    and C++ for another depending on the file extension it saw on stdin, and the C
    build failed at link with `undefined reference to operator new` -- so the "heavy"
    process exited in 47 ms and stopped accumulating CPU time while the other kept
    running. That read as the fit hurting the foreground workload when it was the
    harness failing to keep one side alive.

    The loop runs `c++` directly with no shell in between. An earlier version wrapped
    it in `sh -c 'while :; do c++ ...; done'` and wrote the *shell's* pid to
    `cgroup.procs`, which moved only the shell: its `c++` child stayed in the parent
    cgroup and did the actual compiling unweighted. The measurements from that version
    were erratic for the obvious reason -- one side's work was weighted and the other's
    was not -- and no amount of repeating it would have produced a stable answer.

    The source is a real file and the compile repeats, so the work outlives the
    measurement window. A single translation unit finishes in about 2.4 s here, and a
    process that exits stops accumulating CPU time.
    """
    path = os.path.join(workdir, f"{cgroup}.cc")
    with open(path, "w") as handle:
        handle.write(source)
    out = os.path.join(workdir, f"{cgroup}.out")

    def loop() -> None:
        os.sched_setaffinity(0, {cpu})
        while True:
            subprocess.run(
                ["c++", "-O2", "-std=c++20", "-o", out, path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )

    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import os,sys,subprocess\n"
         f"os.sched_setaffinity(0, {{{cpu}}})\n"
         "while True:\n"
         f"    subprocess.run(['c++','-O2','-std=c++20','-o',{out!r},{path!r}],\n"
         "                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    # Move the loop process into the cgroup *before* it starts compiling, and give it a
    # moment to fork its first child so the child inherits the cgroup rather than being
    # born outside it.
    with open(os.path.join(CG_ROOT, cgroup, "cgroup.procs"), "w") as handle:
        handle.write(str(proc.pid))
    time.sleep(0.35)
    return proc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=6.0)
    parser.add_argument("--cpu", type=int, default=0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if not shutil.which("cc"):
        print("no C compiler available", file=sys.stderr)
        return 2

    groups = _cgroups()
    if len(groups) < 2:
        print(f"need at least two cgroups under {CG_ROOT}, found {len(groups)}",
              file=sys.stderr)
        return 2

    heavy = max(groups, key=lambda k: groups[k])
    light = min((k for k in groups if k != heavy), key=lambda k: groups[k])
    if groups[heavy] <= groups[light]:
        print("no weight difference between cgroups; nothing for the fit to express",
              file=sys.stderr)
        return 2

    workdir = tempfile.mkdtemp()
    before = {heavy: _read_usage(heavy), light: _read_usage(light)}
    procs = [_start(heavy, SOURCE, args.cpu, workdir),
             _start(light, SOURCE, args.cpu, workdir)]

    # Sample liveness *during* the window, not after it. Checking `proc.poll()` once the
    # processes have been killed reports "both exited" every time and rejected every run
    # as invalid -- a guard that fires on the healthy case is worse than no guard.
    exited_early: list[str] = []
    deadline = time.time() + args.seconds
    while time.time() < deadline:
        for name, proc in zip((heavy, light), procs):
            if proc.poll() is not None and name not in exited_early:
                exited_early.append(name)
        time.sleep(0.1)

    try:
        pass
    finally:
        # Kill the process *group*, not just the shell. The compile is a child of the
        # shell, so `proc.kill()` would leave a `c++` running at full weight after the
        # experiment "finished" -- a measurement that leaves load behind is worse than
        # no measurement.
        for proc in procs:
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
            # Its `c++` child is a separate process; killing the loop would leave the
            # compile running at full weight after the experiment finished.
            subprocess.run(["pkill", "-9", "-P", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    time.sleep(0.25)
    after = {heavy: _read_usage(heavy), light: _read_usage(light)}
    shutil.rmtree(workdir, ignore_errors=True)

    delta = {name: after[name] - before[name] for name in (heavy, light)}
    total = delta[heavy] + delta[light]
    share = delta[heavy] / total if total else 0.0
    predicted = groups[heavy] / (groups[heavy] + groups[light])
    error = abs(share - predicted)

    # `exited_early` was sampled during the window. A process that exits stops
    # accumulating CPU time, so its share measures how long it lived rather than how
    # much of the core it won -- the trap that produced a 0.014 share and looked like
    # the fit starving the foreground workload.
    exited = exited_early

    if exited:
        verdict = (f"invalid: {len(exited)} compile(s) finished inside the {args.seconds}s "
                   f"window, so the share measures lifetime rather than CPU won; "
                   f"raise --seconds or the workload depth")
    elif total < 100_000:
        verdict = "no contention measured; the compiles did not accumulate CPU time"
    elif error <= 0.10:
        verdict = (f"the fit calms real work: {share:.3f} of contended time vs "
                   f"{predicted:.3f} predicted from weights "
                   f"{groups[heavy]}:{groups[light]}")
    elif share > 0.55:
        verdict = (f"the fit helps but under-delivers: {share:.3f} vs {predicted:.3f} "
                   f"predicted")
    elif abs(share - 0.5) <= 0.05:
        verdict = (f"the fit made NO difference on real work: {share:.3f} is an even "
                   f"split despite weights {groups[heavy]}:{groups[light]}")
    else:
        verdict = f"inconclusive: {share:.3f} vs {predicted:.3f} predicted"

    result = {
        "workload": "compile",
        "heavy": heavy, "heavy_weight": groups[heavy], "heavy_usec": delta[heavy],
        "light": light, "light_weight": groups[light], "light_usec": delta[light],
        "share": round(share, 4), "predicted": round(predicted, 4),
        "error": round(error, 4), "cpu": args.cpu, "seconds": args.seconds,
        "exited_early": exited,
        "verdict": verdict,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"real workload: a C++ compile in each cgroup, pinned to CPU {args.cpu}")
        print(f"  {heavy} (weight {groups[heavy]}): {delta[heavy]:>10d} usec")
        print(f"  {light} (weight {groups[light]}): {delta[light]:>10d} usec")
        print(f"  share {share:.3f}  predicted {predicted:.3f}  error {error:.3f}")
        print(f"  {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
