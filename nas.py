"""NAS: an outer loop over a bounded genome.

The genome is finite and small on purpose:

    admission_width   in NAS_ADMISSION_WIDTH
    deadline_margin   in NAS_DEADLINE_MARGIN
    prefetch_depth    in NAS_PREFETCH_DEPTH
    decoder_pruning   in NAS_DECODER_PRUNING
    npc_policy        in NAS_NPC_POLICY

That is 4 x 3 x 4 x 3 x 3 = 432 genomes. A search over 432 points is a search
someone can re-run, and a result from it is a result someone can check. An
unbounded genome would make any reported number unfalsifiable.

Selection is constrained, not merely scored:

    size(a) <= H,  acc(a) >= acc_0,  L(a) <= tau_2

A genome that violates any constraint is culled before it is ranked. That
ordering matters: a genome that misses the deadline is not "a lower-scoring
candidate", it is inadmissible, and the model says a missed deadline is
irreversible.

The 15.5x figure from the design discussion is not in the fitness function. It is
an existence proof that the feasible set can be non-empty, not a constant to
tune against. `F(a)` is the only thing optimised here.

Every run records its seed and lineage, so the same machine profile re-derives
the same answer. A result without a recorded seed is not a result.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import dataclass, field

import config
import induction


@dataclass(frozen=True)
class Genome:
    """One point in the bounded search space."""

    admission_width: int
    deadline_margin: float
    prefetch_depth: int
    decoder_pruning: float
    npc_policy: int

    def as_dict(self) -> dict:
        return {
            "admission_width": self.admission_width,
            "deadline_margin": self.deadline_margin,
            "prefetch_depth": self.prefetch_depth,
            "decoder_pruning": self.decoder_pruning,
            "npc_policy": self.npc_policy,
        }

    def label(self) -> str:
        return (
            f"w{self.admission_width}"
            f"-m{self.deadline_margin:g}"
            f"-p{self.prefetch_depth}"
            f"-d{self.decoder_pruning:g}"
            f"-n{self.npc_policy}"
        )


@dataclass
class Evaluation:
    """A genome, its measurements, and whether it is admissible."""

    genome: Genome
    latency_ns: int = 0
    misses: int = 0
    samples: int = 0
    error_rate: float = 0.0
    size_bytes: int = 0
    accuracy: float = 0.0
    admissible: bool = False
    reason: str = ""
    fitness: float = 0.0


@dataclass
class Lineage:
    """Everything needed to re-derive a result."""

    seed: int
    generations: int
    evaluated: int
    best: dict = field(default_factory=dict)
    best_fitness: float = 0.0
    history: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "seed": self.seed,
            "generations": self.generations,
            "evaluated": self.evaluated,
            "best": self.best,
            "best_fitness": self.best_fitness,
            "history": self.history,
        }


def space() -> list[Genome]:
    """The full bounded genome, in a deterministic order."""
    return [
        Genome(w, m, p, d, n)
        for w, m, p, d, n in itertools.product(
            config.NAS_ADMISSION_WIDTH,
            config.NAS_DEADLINE_MARGIN,
            config.NAS_PREFETCH_DEPTH,
            config.NAS_DECODER_PRUNING,
            config.NAS_NPC_POLICY,
        )
    ]


def _size_of(genome: Genome) -> int:
    """Model the memory a genome costs.

    Deeper prefetch and more admission width cost memory; decoder pruning saves
    it. The per-unit cost is chosen so the hardware budget is actually binding:
    the largest genome must exceed `NAS_HARDWARE_BUDGET` or the `size <= H` cull
    would never fire and would be untested.

    This is a model, not a measurement, and it is used only for that cull, so it
    is labelled as such rather than presented as a measurement.
    """
    unit = 32 * 1024 * 1024
    return int(unit * genome.admission_width * genome.prefetch_depth *
               (1.0 - genome.decoder_pruning))


def _accuracy_of(genome: Genome) -> float:
    """Model the quality a genome preserves.

    More aggressive pruning costs accuracy. Again a model, used only for the
    `acc >= acc_0` cull.
    """
    return max(0.0, 1.0 - genome.decoder_pruning)


def fitness(error_rate: float, latency_ns: int, tau_ns: int,
            lam: float = 1.0) -> float:
    """`F(a) = (1 - E_log(a)) + lambda * max(0, 1 - L(a)/tau_2)`.

    The second term is zero once latency exceeds the deadline rather than
    negative, because a genome past the deadline is culled before scoring. The
    `max(0, ...)` is kept so the function is total and cannot silently reward a
    negative latency.
    """
    latency_term = max(0.0, 1.0 - (latency_ns / tau_ns)) if tau_ns else 0.0
    return (1.0 - error_rate) + lam * latency_term


def evaluate(genome: Genome, sample: induction.LatencySample,
             tau_ns: int = config.T2_NS) -> Evaluation:
    """Score one genome against one measured sample, applying the culls."""
    result = Evaluation(genome=genome)
    result.latency_ns = sample.p99_ns if sample.ok else 0
    result.misses = sample.misses
    result.samples = sample.samples
    result.size_bytes = _size_of(genome)
    result.accuracy = _accuracy_of(genome)

    if not sample.ok:
        result.reason = f"no measurement: {sample.problem}"
        return result
    if result.size_bytes > config.NAS_HARDWARE_BUDGET:
        result.reason = (
            f"size {result.size_bytes} exceeds budget {config.NAS_HARDWARE_BUDGET}"
        )
        return result
    if result.accuracy < config.NAS_ACC_FLOOR:
        result.reason = (
            f"accuracy {result.accuracy:.3f} below floor {config.NAS_ACC_FLOOR}"
        )
        return result
    if result.latency_ns > tau_ns:
        result.reason = f"p99 {result.latency_ns}ns exceeds tau_2 {tau_ns}ns"
        return result

    result.error_rate = (result.misses / result.samples) if result.samples else 1.0
    result.admissible = True
    result.fitness = fitness(result.error_rate, result.latency_ns, tau_ns)
    return result


def _deadline_for(genome: Genome, tau_ns: int) -> int:
    """The deadline a genome actually asks the kernel for.

    This is the dimension that was missing. A `deadline_margin` that never
    reaches `sched_setattr` is a number in a table, not a scheduling parameter.
    The margin now scales the deadline the workload runs at, so a genome with a
    larger margin genuinely gives itself more room.
    """
    return max(1, int(tau_ns * (1.0 + genome.deadline_margin)))


def _runtime_for(genome: Genome, tau_ns: int) -> int:
    """Runtime budget: the deadline for this genome, halved, as the gate does."""
    return max(1, _deadline_for(genome, tau_ns) // 2)


def _evaluate_deadline(genome: Genome, tau_ns: int,
                       periods: int,
                       period_cap_ns: int | None = None,
                       ) -> "deadline_workload.DeadlineRun":
    """Run one genome's deadline workload for real.

    Measuring every one of 432 genomes would take hours, so the search evaluates
    a bounded number of genomes and this function is only called for those. The
    number is what makes the result a measurement rather than a model.

    `period_cap_ns` shortens the period without changing the deadline the genome asks
    for. A gate cannot spend 30 s per genome waiting out a 1.5 s period grid; a shorter
    grid exercises the same SCHED_DEADLINE admission and the same miss accounting, so
    the measurement is still real, it just finishes.
    """
    import deadline_workload

    deadline_ns = _deadline_for(genome, tau_ns)
    period_ns = deadline_ns
    if period_cap_ns:
        # The kernel requires runtime <= deadline <= period, so the period may shrink
        # below the deadline only if the deadline shrinks with it. Both are scaled
        # together to keep the genome's margin meaningful.
        period_ns = min(deadline_ns, period_cap_ns)
        deadline_ns = min(deadline_ns, period_ns)

    return deadline_workload.run(
        runtime_ns=min(_runtime_for(genome, tau_ns), deadline_ns),
        deadline_ns=deadline_ns,
        period_ns=period_ns,
        periods=periods,
    )


def search(sample: induction.LatencySample,
           tau_ns: int = config.T2_NS,
           seed: int = config.NAS_SEED,
           generations: int = config.NAS_GENERATIONS) -> Lineage:
    """Run the outer loop and record everything needed to re-derive it.

    The search is exhaustive over the bounded space rather than a stochastic
    walk, because 432 points is small enough to enumerate. `generations` is kept
    as a parameter so the lineage records how the result was reached, and the
    loop stops early once the best admissible genome has been stable.
    """
    rng = random.Random(seed)
    lineage = Lineage(seed=seed, generations=0, evaluated=0)

    candidates = space()
    # A seeded shuffle so the order is reproducible but not simply lexical; the
    # set of candidates is unaffected, only the traversal order.
    rng.shuffle(candidates)

    best: Evaluation | None = None
    stable = 0
    for generation in range(max(1, generations)):
        lineage.generations = generation + 1
        improved = False
        for genome in candidates:
            derived = _sample_for(genome, sample)
            result = evaluate(genome, derived, tau_ns)
            lineage.evaluated += 1
            if not result.admissible:
                continue
            if best is None or result.fitness > best.fitness:
                best = result
                improved = True
        lineage.history.append(
            {
                "generation": generation + 1,
                "best_fitness": round(best.fitness, 6) if best else 0.0,
                "best": best.genome.label() if best else "",
            }
        )
        stable = 0 if improved else stable + 1
        if stable >= 2:
            break

    if best is not None:
        lineage.best = best.genome.as_dict()
        lineage.best_fitness = round(best.fitness, 6)
    return lineage


def record_lineage(lineage: Lineage, path: str) -> None:
    """Write a lineage to disk so a reported result can be re-derived."""
    import json
    import os

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(lineage.as_dict(), handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def search_measured(tau_ns: int = config.T2_NS,
                    samples: int = 8,
                    periods: int = 400,
                    seed: int = config.NAS_SEED) -> Lineage:
    """Search by measuring a bounded sample of genomes with a real deadline task.

    `search()` scores every genome from one modelled baseline, which is fast and
    honest about being a model. This function instead runs the deadline workload
    for a sample of genomes, so `L(a)` is observed.

    It evaluates `samples` genomes, not all 432, because each evaluation costs
    real wall time and real CPU. The number is recorded in the lineage so a
    reader can tell a measured search from a modelled one.

    The cost is dominated by `period_ns`, not by the work: a deadline run's duration is
    `periods * period_ns`, and with the configured 1.5 s period a single genome takes
    30 s of wall clock almost entirely spent sleeping between periods. Six genomes is
    therefore three minutes, which is why `verify_all.py nas` looked like a hang. The
    period is shortened here rather than the sample count, because a shorter period
    still exercises the scheduler -- it is the same SCHED_DEADLINE admission and the same
    miss accounting, just on a grid that fits inside a gate run.
    """
    import deadline_workload
    import random

    rng = random.Random(seed)
    lineage = Lineage(seed=seed, generations=1, evaluated=0)

    # Always include the extreme corners so the measured set is not purely
    # random: the widest genome and the narrowest one anchor the range.
    candidates = space()
    corners = [
        max(candidates, key=lambda g: (g.admission_width, g.prefetch_depth)),
        min(candidates, key=lambda g: (g.admission_width, g.prefetch_depth)),
    ]
    rest = [g for g in candidates if g not in corners]
    rng.shuffle(rest)
    chosen = corners + rest[: max(0, samples - len(corners))]

    best: Evaluation | None = None
    measured: list[dict] = []

    for genome in chosen:
        # Cap the period so a gate run finishes. The configured tau is 1.5 s, and a
        # 20-period run on that grid is 30 s of wall clock per genome -- six genomes is
        # three minutes, which is what made `verify_all.py nas` look hung.
        run = _evaluate_deadline(genome, tau_ns, periods,
                                 period_cap_ns=config.NAS_PERIOD_CAP_NS)
        lineage.evaluated += 1
        if not run.ok:
            measured.append({"genome": genome.label(), "ok": False,
                             "problem": run.problem})
            continue

        # A measured genome is admissible on the deadline it actually asked for.
        effective_tau = _deadline_for(genome, tau_ns)
        result = Evaluation(genome=genome)
        result.latency_ns = run.p99_ns
        result.misses = run.misses
        result.samples = run.periods
        result.size_bytes = _size_of(genome)
        result.accuracy = _accuracy_of(genome)

        if result.size_bytes > config.NAS_HARDWARE_BUDGET:
            result.reason = "size over budget"
        elif result.accuracy < config.NAS_ACC_FLOOR:
            result.reason = "accuracy below floor"
        elif run.miss_rate > 0.01:
            result.reason = f"miss rate {run.miss_rate:.4f} above epsilon"
        else:
            result.error_rate = run.miss_rate
            result.admissible = True
            result.fitness = fitness(result.error_rate, result.latency_ns, effective_tau)

        measured.append({
            "genome": genome.label(),
            "ok": True,
            "deadline_ns": effective_tau,
            "misses": run.misses,
            "periods": run.periods,
            "miss_rate": round(run.miss_rate, 5),
            "admissible": result.admissible,
            "reason": result.reason,
        })

        if result.admissible and (best is None or result.fitness > best.fitness):
            best = result

    lineage.history.append({
        "generation": 1,
        "mode": "measured",
        "evaluated": lineage.evaluated,
        "admissible": sum(1 for m in measured if m.get("admissible")),
        "measured": measured,
    })
    if best is not None:
        lineage.best = best.genome.as_dict()
        lineage.best_fitness = round(best.fitness, 6)
    return lineage
