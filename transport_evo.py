"""Transport evolution: the search over `t` that the contract asks for.

`nas.py` evolves the architecture genome `a`. The contract also has

    t* = argmax_{t in T_arch} V_t(tau_2)  subject to  reach_t = 1

which is a search over *transport* configurations, and until this module existed
the repository had `a*` but no `t*`.

The genome is bounded on purpose, for the same reason `nas.py`'s is: peer count,
bootstrap fanout, K-bucket size, RTT timeout, and redundancy multiply out to a
few hundred points, which is a search someone can re-run and check.

The objective is `V_t(tau_2)` under the hard predicate `reach_t = 1`, computed
from a measured peer graph. A configuration that cannot reach is not "a
lower-scoring candidate" — it is inadmissible, because `reach_t` is a predicate
and not a term in the score.

One honesty rule matters more than the rest: the evaluator measures real peers.
A genome is scored from `fabric.measure_peers()` over a real backend, so the
number is observed. When a backend cannot be started the genome is recorded as
unevaluable rather than scored zero, because zero is a score and unevaluable is
not.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import dataclass, field

import config
import reach

# The bounded transport genome. Small numbers, because each point costs real
# sockets and real round trips to evaluate.
PEER_COUNTS = (3, 5, 7)
BOOTSTRAP_FANOUT = (1, 2, 3)
K_BUCKET = (4, 8, 16)
RTT_TIMEOUT_MS = (50, 100, 250)
REDUNDANCY = (1, 2)


@dataclass(frozen=True)
class TransportGenome:
    """One point in the bounded transport search space."""

    peers: int
    fanout: int
    k_bucket: int
    rtt_timeout_ms: int
    redundancy: int

    def as_dict(self) -> dict:
        return {
            "peers": self.peers,
            "fanout": self.fanout,
            "k_bucket": self.k_bucket,
            "rtt_timeout_ms": self.rtt_timeout_ms,
            "redundancy": self.redundancy,
        }

    def label(self) -> str:
        return f"n{self.peers}-f{self.fanout}-k{self.k_bucket}-t{self.rtt_timeout_ms}-r{self.redundancy}"


@dataclass
class TransportEvaluation:
    """A genome, the curve it produced, and whether it reaches."""

    genome: TransportGenome
    usable: float = 0.0
    peers: int = 0
    rtt_p50_ns: int = 0
    cut: float = 0.0
    threshold: float = 0.0
    reachable: bool = False
    admissible: bool = False
    reason: str = ""
    score: float = 0.0


@dataclass
class TransportLineage:
    """Everything needed to re-derive a transport result."""

    seed: int
    evaluated: int = 0
    best: dict = field(default_factory=dict)
    best_score: float = 0.0
    history: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "seed": self.seed,
            "evaluated": self.evaluated,
            "best": self.best,
            "best_score": self.best_score,
            "history": self.history,
        }


def space() -> list[TransportGenome]:
    """The full bounded genome, in a deterministic order."""
    return [
        TransportGenome(*combo)
        for combo in itertools.product(
            PEER_COUNTS, BOOTSTRAP_FANOUT, K_BUCKET, RTT_TIMEOUT_MS, REDUNDANCY
        )
    ]


def evaluate(genome: TransportGenome, tau_ns: int = config.T2_NS,
             epsilon: float = config.FABRIC_EPSILON) -> TransportEvaluation:
    """Measure one transport configuration and score it.

    The backend is started with the genome's peer count and RTT budget, its
    measured peer graph is fed to `reach.reach`, and the score is `V_t(tau_2)`
    only when `reach_t = 1`.
    """
    result = TransportEvaluation(genome=genome)

    try:
        import dht_backend
        import fabric

        backend = dht_backend.DHTBackend(
            peers=genome.peers,
            rtt_budget_s=genome.rtt_timeout_ms / 1000.0,
        )
    except OSError as exc:
        result.reason = f"backend could not start: {exc}"
        return result

    try:
        measured = fabric.measure_peers(backend, peers=genome.peers, tau_ns=tau_ns)
        result.peers = len(measured.peers())
        result.usable = measured.usable_capacity(tau_ns)

        points = sorted(
            p.latency_ns for m in measured.measurements for p in m.curve.points
        )
        if points:
            result.rtt_p50_ns = points[len(points) // 2]

        graph = backend.peer_graph()
        if len(graph.nodes) < 2:
            result.reason = "peer graph has fewer than two nodes"
            return result

        verdict = reach.reach(
            graph, graph.nodes[0], graph.nodes[-1],
            adversary="node_removal", k=genome.redundancy, epsilon=epsilon,
        )
        result.cut = verdict["cut"]
        result.threshold = verdict["threshold"]
        result.reachable = verdict["reach"] == 1

        if not result.reachable:
            result.reason = (
                f"reach_t = 0: cut {result.cut:.3f} < threshold {result.threshold:.3f}"
            )
            return result

        result.admissible = True
        # Score is the usable capacity, which is what the contract maximises.
        result.score = result.usable
        return result
    except Exception as exc:  # noqa: BLE001 - unevaluable, not zero
        result.reason = f"{type(exc).__name__}: {exc}"
        return result
    finally:
        try:
            backend.close()
        except Exception:  # noqa: BLE001
            pass


def search(tau_ns: int = config.T2_NS, samples: int | None = None,
           seed: int = config.NAS_SEED) -> TransportLineage:
    """Search the bounded transport genome and record the lineage.

    `samples` bounds how many genomes are measured. Each evaluation starts real
    sockets and takes real round trips, so an unbounded search would be a
    benchmark rather than a fit.
    """
    rng = random.Random(seed)
    lineage = TransportLineage(seed=seed)

    candidates = space()
    rng.shuffle(candidates)
    if samples is not None:
        candidates = candidates[: max(1, samples)]

    best: TransportEvaluation | None = None
    rows: list[dict] = []

    for genome in candidates:
        result = evaluate(genome, tau_ns)
        lineage.evaluated += 1
        rows.append({
            "genome": genome.label(),
            "usable": round(result.usable, 4),
            "cut": round(result.cut, 4),
            "reachable": result.reachable,
            "admissible": result.admissible,
            "score": round(result.score, 4),
            "reason": result.reason,
        })
        if result.admissible and (best is None or result.score > best.score):
            best = result

    lineage.history.append({"evaluated": lineage.evaluated, "rows": rows})
    if best is not None:
        lineage.best = best.genome.as_dict()
        lineage.best_score = round(best.score, 6)
    return lineage


def select(tau_ns: int = config.T2_NS, samples: int = 4,
           seed: int = config.NAS_SEED) -> dict:
    """Pick a transport backend by the objective, or fall back with a reason.

    Returns `{backend, genome, score, reason}`. When no genome reaches, the
    caller gets `LocalBackend` and a reason that says so, rather than a transport
    that was never shown to reach.
    """
    lineage = search(tau_ns=tau_ns, samples=samples, seed=seed)
    if lineage.best:
        return {
            "backend": "dht",
            "genome": lineage.best,
            "score": lineage.best_score,
            "reason": "a genome satisfied reach_t = 1 and maximised V_t(tau_2)",
        }
    return {
        "backend": config.FABRIC_BACKEND,
        "genome": {},
        "score": 0.0,
        "reason": "no transport genome reached; keeping the configured backend",
    }
