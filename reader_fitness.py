"""Reader architecture selection, bounded by the Darkfini formulas.

The trace reader is the one component that can quietly become the problem it
exists to measure. It parses a kernel feed, so its cost is proportional to how
much the kernel emits, and a fixed loop has no way to notice that it has grown
expensive. This module makes the reader's own architecture a decision the
formulas govern rather than a constant chosen once.

The four formulas, exactly as they appear in `darkfini-math` (F-052, F-053,
F-049, F-050, F-046), with the reader's variables bound to them:

    F(a) = (1 - E_log(a)) + lambda * [1 - L(a)/tau_2]_+          (F-052)

    a* = argmax_{a in A} F(a)                                    (F-053)
         s.t.  size(a) <= H,  acc(a) >= acc_0,  L(a) <= tau_2

    Loss(a) = bottom  if L(a) > tau_2  else 0                    (F-049)

    Retry(a) = 0  for every a past tau_2                         (F-050)

    N_max = floor(exp(tau_2 / Lambda_0))                         (F-046)

For the reader the tuple is

    a = (buffer_kb, poll_interval_ms, event_mask, self_pid_exclude,
         cpu_affinity)

and `size(a)` is the *measured* reader-thread CPU time per window, not a
declared figure. A candidate is therefore only ever selected on evidence of what
it actually cost, which is the whole point: a reader that reports its own
nominal cost can lie, and this one cannot.

Nothing here measures anything. `fitness` and `select` take already-measured
`CandidateMetrics`, so the arithmetic is separable from the sampling and can be
checked against the formula by hand. The measuring lives in `reader_budget.py`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import config

# The bottom of F-049. A sentinel rather than `None` so a recorded `Loss` is
# always the same type, and `Loss(a) is BOTTOM` is the test rather than a truth
# check that would also be true for zero.
BOTTOM = "\u22a5"  # U+22A5 UP TACK

# The multiplier on the latency term in F-052. Fixed rather than configurable:
# the formula's lambda is a property of the objective, not a tuning knob, and a
# gate that changes it can no longer claim to implement F-052.
LAMBDA = 1.0


# `Candidate` and `READER_CANDIDATES` live in `config.py`, beside the other reader
# bounds. They are re-exported here because this module is where selection happens
# and callers reasonably look for the candidate type next to `select`.
from config import Candidate, READER_CANDIDATES  # noqa: E402

# The name this module's own code and the tests use.
CANDIDATES = READER_CANDIDATES


@dataclass
class CandidateMetrics:
    """What one measured window says about one candidate.

    `cpu_ns` is the reader thread's own CPU time over the window, from
    `/proc/self/task/<tid>/stat` (utime + stime) and `schedstat` when readable.
    It is the `size(a)` of F-053 and the `C_cpu(a)` of the gate.

    `latency_ns` is read-to-decision: how long a line waits between being
    readable in trace_pipe and being classified. `log_loss` is the classification
    log-loss over the window's signatures. `accuracy` is the fraction of
    classifications that matched the workload's ground truth.
    """

    cpu_ns: int
    latency_ns: int
    log_loss: float
    accuracy: float
    processed: int = 0


@dataclass
class Workload:
    """The fixed workload a candidate is scored against.

    Held separately from the metrics because accuracy and log-loss are properties
    of the pair (candidate, workload), while CPU and latency are properties of
    the candidate alone. Keeping them apart is what lets `fitness` stay a pure
    function of numbers.
    """

    name: str = "fixed"
    events_per_window: int = 0


@dataclass
class Selection:
    """The outcome of F-053, or the reason no candidate survived it."""

    ok: bool
    candidate: Candidate | None = None
    fitness: float = 0.0
    reason: str = ""
    considered: int = 0
    rejected: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "candidate": self.candidate.describe() if self.candidate else None,
            "fitness": round(self.fitness, 6),
            "reason": self.reason,
            "considered": self.considered,
            "rejected": dict(self.rejected),
        }


def fitness(metrics: CandidateMetrics, tau_2: int | None = None) -> float:
    """F-052, exactly.

        F(a) = (1 - E_log(a)) + lambda * [1 - L(a)/tau_2]_+

    The second term is clamped at zero by `_+`, so a candidate past the latency
    cutoff scores only on its classification quality and cannot be rescued by
    being fast. That is deliberate: F-049 then discards it regardless, and
    letting the latency term go negative would rank a hopeless candidate above
    an absent one.

    tau_2 defaults to the configured cutoff rather than being required, because
    every caller in this repository uses the same one and a required argument
    invites a caller to pass a different value and silently change the formula.
    """
    if tau_2 is None:
        tau_2 = config.READER_LATENCY_CUTOFF_NS
    if tau_2 <= 0:
        raise ValueError("tau_2 must be positive; F-052 divides by it")

    head = 1.0 - metrics.log_loss
    slack = 1.0 - (metrics.latency_ns / tau_2)
    return head + LAMBDA * max(0.0, slack)


def hard_cutoff(metrics: CandidateMetrics, tau_2: int | None = None) -> bool:
    """F-049 and F-050 together: is this candidate past the cutoff?

    Returns True when `L(a) > tau_2`, which means `Loss(a) = bottom` and
    `Retry(a) = 0`. Returning a bool rather than the sentinel keeps the caller
    from accidentally treating `BOTTOM` as a number; `loss_of` below is the
    function that produces the recorded value.
    """
    if tau_2 is None:
        tau_2 = config.READER_LATENCY_CUTOFF_NS
    return metrics.latency_ns > tau_2


def loss_of(metrics: CandidateMetrics, tau_2: int | None = None) -> object:
    """F-049's `Loss(a)`: `BOTTOM` past the cutoff, `0` otherwise."""
    return BOTTOM if hard_cutoff(metrics, tau_2) else 0


def retry_of(metrics: CandidateMetrics, tau_2: int | None = None) -> int:
    """F-050's `Retry(a)`.

    Identically zero. Present as a function rather than a constant so the bundle
    records a computed value and a reader of the code sees the rule stated where
    it is applied, not only in a docstring.
    """
    return 0


def throughput_bound(tau_2: int | None = None,
                     lambda_0: float | None = None) -> int:
    """F-046, exactly.

        N_max = floor(exp(tau_2 / Lambda_0))

    `Lambda_0` is the base event rate in events per nanosecond, so the exponent is
    dimensionless. A zero or negative `Lambda_0` has no bound to give and is a
    configuration error rather than a number to guess at, so it raises.
    """
    if tau_2 is None:
        tau_2 = config.READER_LATENCY_CUTOFF_NS
    if lambda_0 is None:
        lambda_0 = config.READER_LAMBDA_0
    if lambda_0 <= 0:
        raise ValueError("Lambda_0 must be positive; F-046 divides by it")
    exponent = tau_2 / lambda_0
    # `math.exp` overflows around 709.7, so anything past that is not a number to
    # compute but a bound larger than any event count: the honest answer is "no
    # effective cap", which is `sys.maxsize` rather than an OverflowError in the
    # middle of a tick. This is reachable with a small Lambda_0, and at
    # Lambda_0=1e3 with tau_2=50ms the exponent is 50_000, so it is the normal
    # case for a slow feed rather than an edge case.
    if exponent >= 709:
        return sys_maxsize()
    return int(math.floor(math.exp(exponent)))


def sys_maxsize() -> int:
    """`sys.maxsize`, imported lazily so the module has no import side effect."""
    import sys
    return sys.maxsize


def select(workload: Workload,
           budget_ns: int | None = None,
           candidates: tuple[Candidate, ...] | None = None,
           metrics: dict[Candidate, CandidateMetrics] | None = None,
           tau_2: int | None = None,
           min_accuracy: float | None = None) -> Selection:
    """F-053, exactly.

        a* = argmax_{a in A} F(a)
             s.t.  size(a) <= H,  acc(a) >= acc_0,  L(a) <= tau_2

    `size(a)` is the measured `cpu_ns`. A candidate with no measurement is not a
    candidate: it is skipped with a reason, because selecting on an unmeasured
    cost is selecting on a guess.

    Ties break toward the lower measured CPU, then toward the earlier position in
    `candidates`. The first is a real preference (equal fitness for less work is
    better); the second only makes the result deterministic, so two runs on the
    same evidence pick the same architecture.
    """
    if budget_ns is None:
        budget_ns = config.READER_CPU_BUDGET_NS
    if candidates is None:
        candidates = CANDIDATES
    if tau_2 is None:
        tau_2 = config.READER_LATENCY_CUTOFF_NS
    if min_accuracy is None:
        min_accuracy = config.READER_MIN_ACCURACY
    if metrics is None:
        metrics = {}

    if not candidates:
        return Selection(ok=False, reason="no candidates configured")

    best: Candidate | None = None
    best_fitness = float("-inf")
    best_cpu = 0
    rejected: dict[str, str] = {}

    for candidate in candidates:
        measured = metrics.get(candidate)
        if measured is None:
            rejected[candidate.describe()] = "not measured"
            continue
        if measured.cpu_ns > budget_ns:
            rejected[candidate.describe()] = (
                f"cpu {measured.cpu_ns}ns exceeds budget {budget_ns}ns")
            continue
        if measured.accuracy < min_accuracy:
            rejected[candidate.describe()] = (
                f"accuracy {measured.accuracy:.4f} below floor {min_accuracy:.4f}")
            continue
        if hard_cutoff(measured, tau_2):
            rejected[candidate.describe()] = (
                f"latency {measured.latency_ns}ns past cutoff {tau_2}ns")
            continue

        score = fitness(measured, tau_2)
        # Strictly greater, plus an explicit tie-break on measured CPU, keeps the
        # choice stable without depending on dict ordering.
        if score > best_fitness or (score == best_fitness
                                    and measured.cpu_ns < best_cpu):
            best = candidate
            best_fitness = score
            best_cpu = measured.cpu_ns

    if best is None:
        return Selection(
            ok=False,
            reason=(f"no candidate satisfied size<={budget_ns}ns, "
                    f"acc>={min_accuracy:.2f}, L<={tau_2}ns"),
            considered=len(candidates),
            rejected=rejected,
        )

    return Selection(
        ok=True,
        candidate=best,
        fitness=best_fitness,
        reason="",
        considered=len(candidates),
        rejected=rejected,
    )
