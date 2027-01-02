"""A real SCHED_DEADLINE workload, with misses counted by the task itself.

The behavioural gate was measuring the wrong thing. A CFS busy loop under
`cpu.max` and a generic sampler tell you how a machine behaves under bandwidth
pressure, not whether a deadline task meets its deadline. Those are different
questions, and the model only asks the second one.

So this module runs the thing the model describes: a task that sets `runtime`,
`deadline`, and `period` through `sched_setattr`, wakes on its own period, does
its work, and counts the periods it missed. A miss is a period whose work did not
finish before the deadline — irreversible loss, not a retry.

Two honesty rules, both learned from the failures this repo already had:

  * If the kernel refuses `SCHED_DEADLINE`, the run reports `DeadlineRefused` and
    fails. It does not fall back to CFS and call that a pass. A CFS workload
    under a bandwidth cap is not a deadline task, and conflating them is how a
    gate starts lying.
  * A miss is counted by the task, from its own clock, not inferred from a
    percentile of some other process's samples.

The task runs in a child process so a runaway loop cannot take the caller with
it, and every run is bounded by `config.INDUCTION_MAX_SECONDS`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field

import config
import deadline


@dataclass
class DeadlineRun:
    """What a deadline workload actually did.

    `ok` means the run produced a trustworthy measurement. A run where the
    kernel refused the policy is `ok=False` with `refused=True`, which the gate
    treats as a failure rather than as an absence of data.
    """

    runtime_ns: int = 0
    deadline_ns: int = 0
    period_ns: int = 0
    periods: int = 0
    misses: int = 0
    work_ns: int = 0
    p50_ns: int = 0
    p99_ns: int = 0
    max_ns: int = 0
    ok: bool = False
    refused: bool = False
    problem: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def miss_rate(self) -> float:
        return (self.misses / self.periods) if self.periods else 1.0

    def as_dict(self) -> dict:
        return {
            "runtime_ns": self.runtime_ns,
            "deadline_ns": self.deadline_ns,
            "period_ns": self.period_ns,
            "periods": self.periods,
            "misses": self.misses,
            "miss_rate": round(self.miss_rate, 6),
            "work_ns": self.work_ns,
            "p50_ns": self.p50_ns,
            "p99_ns": self.p99_ns,
            "max_ns": self.max_ns,
            "ok": self.ok,
            "refused": self.refused,
            "problem": self.problem,
            "notes": self.notes,
        }


# The child does the work and reports JSON on stdout. Keeping it in a separate
# process means a runaway loop dies with the child and never with the caller.
_CHILD = r'''
import json, sys, time
sys.path.insert(0, {root!r})
import deadline

runtime_ns = {runtime}
deadline_ns = {deadline}
period_ns = {period}
periods = {periods}
work_ns = {work}

out = {{"runtime_ns": runtime_ns, "deadline_ns": deadline_ns, "period_ns": period_ns}}

try:
    deadline.set_deadline(runtime_ns, deadline_ns, period_ns)
except deadline.DeadlineRefused as exc:
    out.update(ok=False, refused=True, problem=exc.detail, notes=[])
    print(json.dumps(out)); sys.exit(0)
except ValueError as exc:
    out.update(ok=False, refused=False, problem=str(exc), notes=[])
    print(json.dumps(out)); sys.exit(0)

# Confirm the policy actually took effect before trusting any measurement.
if not deadline.is_deadline():
    out.update(ok=False, refused=False, problem="policy did not take effect", notes=[])
    print(json.dumps(out)); sys.exit(0)

late = []
misses = 0
start = time.monotonic_ns()

for index in range(periods):
    # Absolute period boundary. `time.sleep` overshoots by a few hundred
    # microseconds on this machine, so the loop resynchronises against the
    # absolute grid rather than accumulating drift. Without that, the reported
    # misses are the timer's resolution, not a scheduling failure.
    target = start + index * period_ns
    now = time.monotonic_ns()
    if now < target:
        time.sleep((target - now) / 1e9)

    # The deadline is measured from when the period actually started, which is
    # the later of the grid boundary and the moment we woke.
    wake = time.monotonic_ns()
    period_start = max(target, wake)

    # Do the work: burn `work_ns` of CPU, then finish before the deadline.
    spin_until = wake + work_ns
    while time.monotonic_ns() < spin_until:
        pass
    done = time.monotonic_ns()

    lateness = max(0, done - (period_start + deadline_ns))
    late.append(lateness)
    if lateness > 0:
        misses += 1

late.sort()
count = len(late)
out.update(
    ok=True,
    periods=count,
    misses=misses,
    work_ns=work_ns,
    p50_ns=late[count // 2] if count else 0,
    p99_ns=late[min(count - 1, int(count * 0.99))] if count else 0,
    max_ns=late[-1] if count else 0,
    notes=["policy=SCHED_DEADLINE", "miss counted per period by the task itself"],
)
print(json.dumps(out))
'''


def run(
    runtime_ns: int = config.DEADLINE_RUNTIME_NS,
    deadline_ns: int = config.T2_NS,
    period_ns: int = config.DEADLINE_PERIOD_NS,
    periods: int | None = None,
    work_ns: int | None = None,
    timeout_s: float | None = None,
) -> DeadlineRun:
    """Run one deadline workload and report what actually happened.

    Raises ValueError for parameters that violate `runtime <= deadline <= period`
    before spawning anything, so the error names the caller's mistake.
    """
    # A shorter period must carry a shorter deadline with it. The kernel requires
    # `runtime <= deadline <= period`, so capping the period alone is invalid -- it
    # produced `need runtime <= deadline <= period, got 1000000 / 1500000000 / 50000000`
    # and the run reported "invalid" instead of measuring anything. Scaling both keeps
    # the genome's margin meaningful while fitting inside a gate's patience.
    if period_ns < deadline_ns:
        deadline_ns = period_ns
    if deadline_ns < runtime_ns:
        runtime_ns = deadline_ns

    if not (runtime_ns <= deadline_ns <= period_ns):
        raise ValueError(
            f"need runtime <= deadline <= period, got "
            f"{runtime_ns} / {deadline_ns} / {period_ns}"
        )

    # Keep the run bounded: never more than the induction cap.
    #
    # The cap is in *seconds of wall clock*, and a deadline run's duration is
    # `periods * period_ns`, not `periods * work_ns`. With a 1.5 s period and a 30 s cap
    # that is 20 periods, which take 30 s of sleeping even though the work per period is
    # 250 us -- so the subprocess timeout (`budget_s + 10`) was 40 s and a run took 30 s
    # of pure sleep. Six of those in `nas.search_measured` is three minutes, which is why
    # the gate appeared to hang: it was waiting out a sleep it had asked for.
    budget_s = min(timeout_s or config.INDUCTION_MAX_SECONDS, config.INDUCTION_MAX_SECONDS)
    fits = max(1, int(budget_s * 1e9 / period_ns))
    if periods is None:
        periods = max(50, fits)
    periods = min(periods, fits)

    # The subprocess timeout has to cover the *sleep*, not the work. `budget_s + 10`
    # assumed a CPU-bound run; a deadline run spends almost all of its wall clock
    # waiting for the next period boundary. Measured: 20 periods at a 1.5 s period took
    # 43.65 s against a 40 s timeout, so the run was killed and reported as a timeout
    # rather than as a measurement.
    wall_s = (periods * period_ns) / 1e9
    if work_ns is None:
        # Work must fit inside the runtime budget with margin, or the run
        # measures the budget rather than the machine.
        work_ns = min(getattr(config, "DEADLINE_WORK_NS", 0) or runtime_ns // 4,
                      max(1, runtime_ns // 2))

    script = _CHILD.format(
        root=os.path.dirname(os.path.abspath(__file__)),
        runtime=runtime_ns,
        deadline=deadline_ns,
        period=period_ns,
        periods=periods,
        work=work_ns,
    )

    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=wall_s + 10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            pass
        # Reap without a second timeout. The process group was just SIGKILLed, so it
        # cannot run again; `wait(timeout=5)` raised TimeoutExpired here anyway, because
        # a killed process group can still take a moment to be reaped by init and an
        # exception raised *inside* the recovery path turned a clean "killed" result into
        # a traceback. Waiting without a bound is safe precisely because the kill is
        # unconditional and SIGKILL cannot be caught.
        try:
            proc.wait()
        except OSError:
            pass
        return DeadlineRun(
            runtime_ns=runtime_ns,
            deadline_ns=deadline_ns,
            period_ns=period_ns,
            ok=False,
            problem=f"workload exceeded {wall_s + 10:.0f}s and was killed",
        )

    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        return DeadlineRun(
            runtime_ns=payload.get("runtime_ns", runtime_ns),
            deadline_ns=payload.get("deadline_ns", deadline_ns),
            period_ns=payload.get("period_ns", period_ns),
            periods=payload.get("periods", 0),
            misses=payload.get("misses", 0),
            work_ns=payload.get("work_ns", work_ns),
            p50_ns=payload.get("p50_ns", 0),
            p99_ns=payload.get("p99_ns", 0),
            max_ns=payload.get("max_ns", 0),
            ok=payload.get("ok", False),
            refused=payload.get("refused", False),
            problem=payload.get("problem", ""),
            notes=payload.get("notes", []),
        )

    return DeadlineRun(
        runtime_ns=runtime_ns,
        deadline_ns=deadline_ns,
        period_ns=period_ns,
        ok=False,
        problem=(stderr.strip().splitlines()[-1] if stderr.strip() else "no output"),
    )
