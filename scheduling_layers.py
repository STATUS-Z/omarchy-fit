"""Two scheduling layers that must not interfere.

The plane has two jobs that look alike and are not:

  * **coherent work** — tasks with a hard deadline. They need a guaranteed
    bandwidth share, because a deadline task that is starved misses regardless of
    how promptly it is woken.
  * **class work** — everything without a deadline. It should get the remainder
    and be steerable by policy, because that is where throughput lives.

Mixing them is how a deadline task ends up waiting behind a throughput task in
the same weight bucket. The model separates them:

    S_coh   = {tasks with L(a) <= tau_2}
    S_class = {tasks without a hard deadline}
    bandwidth(S_coh) >= sum_{a in S_coh} runtime(a) / period(a) + epsilon

The inequality is the whole point. A coherent set whose guaranteed share is below
its own utilization is a set that will miss by construction, and no amount of
scheduling cleverness fixes it — the bandwidth has to be reserved before the work
starts.

`check()` evaluates the inequality against measured values. When a task's runtime
or period is unknown the check refuses rather than assuming, because an assumed
runtime produces an assumed bandwidth requirement, and the inequality then proves
nothing about the real system.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import config


@dataclass
class Task:
    """One task in either layer.

    `runtime_ns` and `period_ns` are the SCHED_DEADLINE parameters when the task
    has a deadline. A task in the class layer has neither, and its `weight` is
    what policy steers.
    """

    pid: int = 0
    name: str = ""
    runtime_ns: int = 0
    period_ns: int = 0
    deadline_ns: int = 0
    weight: int = 0

    @property
    def has_deadline(self) -> bool:
        return self.deadline_ns > 0 and self.runtime_ns > 0 and self.period_ns > 0

    def utilization(self) -> float:
        """This task's bandwidth demand, as a fraction of one CPU."""
        if not self.has_deadline:
            return 0.0
        return self.runtime_ns / self.period_ns


@dataclass
class Separation:
    """The two layers, and whether the bandwidth inequality holds."""

    coherent: list[Task] = field(default_factory=list)
    classed: list[Task] = field(default_factory=list)
    required: float = 0.0
    guaranteed: float = 0.0
    ok: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "coherent": len(self.coherent),
            "classed": len(self.classed),
            "required": round(self.required, 4),
            "guaranteed": round(self.guaranteed, 4),
            "ok": self.ok,
            "reason": self.reason,
        }


def partition(tasks: list[Task], tau_ns: int = config.T2_NS) -> tuple[list[Task], list[Task]]:
    """Split tasks into the coherent and class layers.

    The split is by deadline length, not by whether a deadline exists at all: a
    task with a 500ms deadline is not coherent with respect to a 2ms coherence
    bound, and putting it in the coherent layer would inflate that layer's
    required bandwidth with work that never needed the guarantee.
    """
    coherent: list[Task] = []
    classed: list[Task] = []
    for task in tasks:
        if task.has_deadline and task.deadline_ns <= tau_ns:
            coherent.append(task)
        else:
            classed.append(task)
    return coherent, classed


def required_bandwidth(coherent: list[Task]) -> tuple[float, str]:
    """`sum runtime/period` over the coherent set, or a reason it is unknown."""
    total = 0.0
    for task in coherent:
        if not task.has_deadline:
            return 0.0, (
                f"task {task.pid} ({task.name}) is in the coherent layer without "
                "runtime/period; its bandwidth requirement is unknown"
            )
        total += task.utilization()
    return total, ""


def check(tasks: list[Task], guaranteed: float,
          tau_ns: int = config.T2_NS) -> Separation:
    """Evaluate the bandwidth inequality for a task set.

    `guaranteed` is the bandwidth actually reserved for the coherent layer, as a
    fraction of one CPU. It is measured by the caller — from cgroup weights, from
    a `cpu.max` reservation, or from the deadline server's own accounting — and
    never inferred from configuration.
    """
    coherent, classed = partition(tasks, tau_ns)
    required, problem = required_bandwidth(coherent)
    if problem:
        return Separation(
            coherent=coherent, classed=classed,
            required=0.0, guaranteed=guaranteed, ok=False, reason=problem,
        )

    need = required + config.LAYER_EPSILON
    ok = guaranteed >= need
    return Separation(
        coherent=coherent,
        classed=classed,
        required=required,
        guaranteed=guaranteed,
        ok=ok,
        reason="" if ok else (
            f"coherent layer requires {required:.4f} + {config.LAYER_EPSILON} "
            f"epsilon = {need:.4f} of one CPU, but only {guaranteed:.4f} is "
            "reserved; the layer will miss by construction"
        ),
    )


def probe(tasks: list[Task] | None = None) -> dict:
    """Describe the separation without requiring a task set.

    An empty task set is a legitimate answer — a machine with no deadline tasks
    has an empty coherent layer — so this reports the boundary rather than
    refusing.
    """
    tasks = tasks or []
    coherent, classed = partition(tasks)
    return {
        "tau_ns": config.T2_NS,
        "epsilon": config.LAYER_EPSILON,
        "coherent": len(coherent),
        "classed": len(classed),
        "required": round(sum(t.utilization() for t in coherent), 4),
    }
