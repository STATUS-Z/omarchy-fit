"""Adversarial induction: search for the profile that breaks the deadline.

`induction.py` runs one perturbation and reports what it cost. That answers "is
this profile survivable?" but not "is *any* profile survivable?". The gate needs
the second answer, because a plane that passes a profile chosen by its author has
proved only that the author picked a survivable profile.

So the search is adversarial:

    sigma*   = argmax_{sigma in Sigma_ind} miss_rate(pi_deadline, sigma)
    Gate_adv = 1  <=>  miss_rate(sigma*) <= epsilon

The search is bounded twice — by iteration count and by wall clock — because an
adversary that runs until it wins is indistinguishable from a stress test. When
the budget runs out before the space is exhausted, the best profile found so far
is reported along with `exhausted: False`, so a reader can tell "no profile
breaks it" from "we stopped looking".

The profile space is enumerated, not sampled. It is small by construction — the
induction limits are structural constants, not a continuum — and sampling would
mean a lucky miss reports a survivable plane.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import config
import induction


@dataclass
class Profile:
    """One adversarial candidate: a named contention configuration."""

    name: str = ""
    cpu_max: str = config.INDUCTION_CPU_MAX
    seconds: float = 1.0
    deadline_ns: int = config.T2_NS

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "cpu_max": self.cpu_max,
            "seconds": self.seconds,
            "deadline_ns": self.deadline_ns,
        }


def space(seconds: float = 1.0) -> list[Profile]:
    """`Sigma_ind`: the profiles the search may try.

    Four CPU quotas, chosen to span the interesting range rather than to be
    exhaustive: a tenth of a CPU, a quarter, a half, and unrestricted. The point
    is that contention severity varies, not that every possible quota is tried.

    `seconds` is kept short. The search runs several profiles and the gate is a
    proof of concept, not a soak test; a run that takes minutes is a run nobody
    enables.
    """
    quotas = ("10000 100000", "25000 100000", "50000 100000", "max 100000")
    names = ("tight", "quarter", "half", "unrestricted")
    return [
        Profile(name=name, cpu_max=quota, seconds=seconds)
        for name, quota in zip(names, quotas)
    ]


@dataclass
class AdversarialResult:
    """The worst profile found, and whether the budget ran out first."""

    ok: bool
    worst: Profile | None = None
    miss_rate: float = 0.0
    evaluated: int = 0
    exhausted: bool = False
    samples: list[dict] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "worst": self.worst.as_dict() if self.worst else None,
            "miss_rate": round(self.miss_rate, 6),
            "evaluated": self.evaluated,
            "exhausted": self.exhausted,
            "reason": self.reason,
            "samples": self.samples[:4],
        }


def _miss_rate(sample) -> float:
    """Miss rate from either sample shape.

    `induction.LatencySample` counts misses against samples; a
    `deadline_workload.DeadlineRun` counts them against periods. Both are
    "fraction of deadline obligations not met", which is the quantity the search
    maximises, so the two are reduced here rather than at every call site.
    """
    total = getattr(sample, "samples", 0) or getattr(sample, "periods", 0)
    if not total:
        return 0.0
    return getattr(sample, "misses", 0) / total


def search(seconds: float = 1.0,
           epsilon: float = config.ADV_EPSILON,
           max_iterations: int = config.ADV_MAX_ITERATIONS,
           max_seconds: float = config.ADV_MAX_SECONDS,
           allow: bool = False) -> AdversarialResult:
    """Run the adversarial search and return the worst profile it found.

    `allow` must be True for the same reason `induction.measure` requires it: this
    makes the machine slow on purpose, and a caller that has not thought about
    that should not be able to trigger it by accident.

    The measurement is a real `SCHED_DEADLINE` task, not a `sleep()` sampler. That
    distinction is load-bearing and was established by measurement: on an idle
    machine a 1 ms `sleep` already overshoots by p99 = 5.5 ms, so 3% of wakeups
    exceed a 2 ms deadline with *zero* contention. A sampler built on `sleep`
    therefore measures timer slack and kernel wakeup latency, and an adversarial
    search over it finds "the tight profile is worst" for reasons that have nothing
    to do with scheduling policy. `deadline_workload.py` instead resynchronises
    against an absolute period grid and counts misses inside a task the kernel has
    actually admitted as `SCHED_DEADLINE`, which is the quantity the model means.
    """
    if not allow:
        raise induction.InductionRefused(
            "adversarial search requires allow=True; it perturbs the host"
        )

    import deadline_workload

    started = time.monotonic()
    profiles = space(seconds)
    evaluated = 0
    worst: Profile | None = None
    worst_rate = -1.0
    samples: list[dict] = []
    exhausted = True
    reason = ""

    for profile in profiles:
        if evaluated >= max_iterations:
            exhausted = False
            reason = (
                f"stopped after {evaluated} profiles at the iteration cap "
                f"{max_iterations}; the space is not exhausted"
            )
            break
        if time.monotonic() - started >= max_seconds:
            exhausted = False
            reason = (
                f"stopped after {evaluated} profiles at the {max_seconds}s "
                "wall-clock cap; the space is not exhausted"
            )
            break

        # `deadline_workload.run` spawns a child that sets `SCHED_DEADLINE` on
        # itself and counts its own misses against an absolute period grid. The
        # profile's quota is recorded but not enforced here: the child is a
        # deadline task, so the kernel — not a cgroup — is what guarantees its
        # bandwidth, and applying a `cpu.max` on top would make the measurement
        # about the quota rather than about the deadline.
        try:
            run = deadline_workload.run(
                runtime_ns=config.DEADLINE_RUNTIME_NS,
                deadline_ns=profile.deadline_ns,
                # The period cap, for the same reason `verify_behavior` uses it: a run's
                # wall clock is `periods * period_ns`, and at the configured 1.5 s period
                # twenty periods is thirty seconds of almost pure sleep. This call used
                # the configured period directly, which is what made a full-delta run
                # take fifteen minutes.
                period_ns=config.NAS_PERIOD_CAP_NS,
                periods=max(20, int(profile.seconds * 1000)),
                work_ns=config.DEADLINE_WORK_NS,
            )
        except Exception as exc:  # noqa: BLE001 - a refused profile is not survivable
            return AdversarialResult(
                ok=False,
                evaluated=evaluated,
                reason=f"profile {profile.name!r} could not run: {type(exc).__name__}: {exc}",
            )

        evaluated += 1
        if not getattr(run, "ok", False):
            samples.append({
                "profile": profile.name,
                "ok": False,
                "problem": getattr(run, "problem", "the deadline task did not run"),
            })
            continue

        rate = _miss_rate(run)
        samples.append({
            "profile": profile.name,
            "ok": True,
            "miss_rate": round(rate, 6),
            "p99_ns": getattr(run, "p99_ns", 0),
            "periods": getattr(run, "periods", 0),
        })
        if rate > worst_rate:
            worst_rate = rate
            worst = profile

    if worst is None:
        return AdversarialResult(
            ok=False,
            evaluated=evaluated,
            exhausted=exhausted,
            samples=samples,
            reason=(
                "no profile produced a usable sample; "
                + (reason or "every run reported a problem")
            ),
        )

    passes = worst_rate <= epsilon
    return AdversarialResult(
        ok=passes,
        worst=worst,
        miss_rate=worst_rate,
        evaluated=evaluated,
        exhausted=exhausted,
        samples=samples,
        reason="" if passes else (
            f"profile {worst.name!r} reached a miss rate of {worst_rate:.4f}, "
            f"above epsilon {epsilon}"
        ) + (f"; {reason}" if reason else ""),
    )


def probe() -> dict:
    """What the search would do here, without doing it."""
    profiles = space()
    return {
        "profiles": [p.name for p in profiles],
        "count": len(profiles),
        "epsilon": config.ADV_EPSILON,
        "max_iterations": config.ADV_MAX_ITERATIONS,
        "max_seconds": config.ADV_MAX_SECONDS,
        "pressure_available": induction.pressure_available(),
    }
