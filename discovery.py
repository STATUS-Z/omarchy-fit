"""Correlation discovery: find invariants the author did not declare.

Every gate in this repository was written because someone thought of it. That is
the weakness of a hand-built gate set: it can only check what it was told to
check. This module looks for relationships between measured features that hold
strongly enough to be promoted to a gate row:

    corr(f_i, f_j) = Cov(f_i, f_j) / (sigma(f_i) * sigma(f_j))
    |corr| >= theta  =>  candidate_invariant(f_i, f_j)
    candidate_invariant(f_i, f_j) => promote to gate row if R(pi) = 1

The last line is the guard. A correlation is not an invariant until a replay
confirms the relation is deterministic rather than coincidental, so a candidate is
only promoted when `replay.replay_all()` passes. That ordering — discover, then
verify, then promote — is what stops the module from manufacturing gates out of
noise.

Two features with no variance cannot be correlated. Their standard deviation is
zero, and dividing by it produces either infinity or a NaN depending on the
language. Both are treated as "no relationship", with a reason, because a constant
feature carries no information and a gate over two constants is a tautology.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import config
import witness


@dataclass
class Candidate:
    """A feature pair whose correlation reached the threshold."""

    left: str = ""
    right: str = ""
    correlation: float = 0.0
    samples: int = 0
    promoted: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "left": self.left,
            "right": self.right,
            "correlation": round(self.correlation, 4),
            "samples": self.samples,
            "promoted": self.promoted,
            "reason": self.reason,
        }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values: list[float], mean: float) -> float:
    if len(values) < 2:
        return 0.0
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(variance)


def correlation(left: list[float], right: list[float]) -> tuple[float, str]:
    """Pearson correlation, or `(0.0, reason)` when it is undefined.

    Undefined cases are named rather than returned as zero, because zero is a
    real correlation (no linear relationship) and conflating it with "cannot be
    computed" would let a constant feature look like a discovered absence.
    """
    if len(left) != len(right):
        return 0.0, f"lengths differ: {len(left)} vs {len(right)}"
    if len(left) < config.DISCOVERY_MIN_SAMPLES:
        return 0.0, (
            f"{len(left)} samples is below the {config.DISCOVERY_MIN_SAMPLES} "
            "minimum; a correlation over fewer points is not evidence"
        )

    mean_l, mean_r = _mean(left), _mean(right)
    sd_l, sd_r = _stdev(left, mean_l), _stdev(right, mean_r)

    if sd_l == 0.0 or sd_r == 0.0:
        return 0.0, (
            "a feature is constant over the window; correlation with a constant "
            "is undefined, and a gate over constants is a tautology"
        )

    covariance = sum(
        (a - mean_l) * (b - mean_r) for a, b in zip(left, right)
    ) / (len(left) - 1)
    return covariance / (sd_l * sd_r), ""


def discover(series: dict[str, list[float]],
             theta: float = config.DISCOVERY_THETA) -> list[Candidate]:
    """Every feature pair whose absolute correlation reaches `theta`.

    Features are compared pairwise, which is O(n^2) in the number of features.
    That is acceptable because the feature set is a handful of counters, and it is
    bounded here so a caller that passes a thousand series does not turn a tick
    into a quadratic scan.
    """
    names = sorted(series)
    if len(names) > 64:
        names = names[:64]

    out: list[Candidate] = []
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            value, problem = correlation(series[left], series[right])
            if problem:
                continue
            if abs(value) >= theta:
                out.append(Candidate(
                    left=left,
                    right=right,
                    correlation=value,
                    samples=len(series[left]),
                ))
    return sorted(out, key=lambda c: -abs(c.correlation))


def promote(candidates: list[Candidate],
            replay_ok: bool,
            formula: str | None = None) -> list[Candidate]:
    """Mark candidates as gate rows, but only when replay confirms them.

    Returns new `Candidate` objects rather than mutating the input. Mutating was a
    real defect: calling `promote(..., replay_ok=False)` and then
    `promote(..., replay_ok=True)` over the same list left the first result
    reporting promoted candidates, because both results held references to the
    same objects. A function whose answer changes depending on what is called
    afterwards is not a function.

    A correlation that does not survive replay is a correlation in one run, which
    is the definition of a coincidence. The reason string records which of the two
    happened so the README row can say "no candidates" and "candidates refused"
    differently.

    Promotion is F-Discovery's rule:

        promote(c) <-> R(pi_c) = 1  and  witness(c) != bottom

    Replay is `R(pi_c)`; the witness is built here and records whether a Lean proof
    exists. A missing proof does not block promotion — a relation can be real and
    unproved — but it does mean the promoted row is evidence level 3 rather than 4,
    and the reason says so rather than leaving the gap implicit.
    """
    out: list[Candidate] = []
    for candidate in candidates:
        observed = witness.witness(candidate, replay_ok, formula)
        promoted = observed.complete
        if promoted and observed.proof_bearing:
            why = (f"|corr| {abs(candidate.correlation):.3f} >= theta, replay "
                   f"confirmed determinism, and {observed.lean_proof} proves the "
                   f"bound formula")
        elif promoted:
            why = (f"|corr| {abs(candidate.correlation):.3f} >= theta and replay "
                   f"confirmed determinism; proof missing, so this row is evidence 3")
        else:
            why = ("correlation reached theta but replay did not confirm it; a "
                   "relation seen in one run is a coincidence")
        out.append(Candidate(
            left=candidate.left,
            right=candidate.right,
            correlation=candidate.correlation,
            samples=candidate.samples,
            promoted=promoted,
            reason=why,
        ))
    return out


def observe(records: list) -> dict[str, list[float]]:
    """Build feature series from replay records.

    The features are the ones a record actually carries. Deriving them here rather
    than from the live daemon is deliberate: discovery runs in the gate, where the
    evidence is the log, so the series and the replay come from the same source
    and cannot disagree.
    """
    series: dict[str, list[float]] = {
        "tick": [],
        "tau_ns": [],
        "weight_total": [],
        "weight_max": [],
        "weight_min": [],
        "policy_total": [],
    }
    for record in records:
        weights = list(record.weights.values())
        series["tick"].append(float(record.tick))
        series["tau_ns"].append(float(record.tau_ns))
        series["weight_total"].append(float(sum(weights)))
        series["weight_max"].append(float(max(weights)) if weights else 0.0)
        series["weight_min"].append(float(min(weights)) if weights else 0.0)
        series["policy_total"].append(float(sum(record.policies.values())))
    return series


def probe() -> dict:
    """What discovery would need, and what it is allowed to promote."""
    return {
        "theta": config.DISCOVERY_THETA,
        "min_samples": config.DISCOVERY_MIN_SAMPLES,
        "promotion_requires_replay": True,
        "promotion_requires_proof": False,
        "evidence_4_requires_proof": True,
        "fixed_point": "Discovery = mu X. X | Enum | LeanProve | Witness",
    }
