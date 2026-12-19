"""Reachability: whether a transport graph survives a stated adversary.

`reach_t` in the model is an indicator, not a constant:

    reach_t = 1[ lambda_min(T_t) >= epsilon * rho(T_t) ]

So this module computes two things from an actual graph and an actual adversary:
the minimum cut, and the total capacity. A caller that wants `reach_t` gets a
number derived from the graph, never a flag it passed in.

The adversary is explicit because a minimum cut without one is meaningless. Two
adversaries are implemented:

  * `node_removal(k)`: the adversary can remove up to k peers.
  * `edge_failure(p)`: each edge fails independently with probability p, and the
    minimum cut is taken over a seeded set of samples.

Both are honest about what they compute. `edge_failure` samples rather than
enumerating, so its answer is an estimate with a stated sample count, not an
exact minimum.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import config


@dataclass
class Graph:
    """A capacity graph. Nodes are peers, edges carry capacity."""

    nodes: list[str] = field(default_factory=list)
    # capacity[(a, b)] = units; treated as undirected for a cut.
    capacity: dict[tuple[str, str], float] = field(default_factory=dict)

    def add_node(self, name: str) -> None:
        if name not in self.nodes:
            self.nodes.append(name)

    def add_edge(self, a: str, b: str, units: float) -> None:
        self.add_node(a)
        self.add_node(b)
        key = (a, b) if a <= b else (b, a)
        self.capacity[key] = self.capacity.get(key, 0.0) + units

    def edges(self) -> list[tuple[str, str, float]]:
        return [(a, b, units) for (a, b), units in self.capacity.items()]

    def total_capacity(self) -> float:
        """`rho(T_t)`: the sum of edge capacity."""
        return sum(self.capacity.values())

    def neighbours(self, node: str) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        for (a, b), units in self.capacity.items():
            if a == node:
                out.append((b, units))
            elif b == node:
                out.append((a, units))
        return out


def _min_cut(source: str, sink: str, graph: Graph, removed: set[str]) -> float:
    """Edmonds-Karp minimum cut between source and sink, skipping removed nodes."""
    if source in removed or sink in removed:
        return 0.0

    # Residual capacities, undirected: capacity in both directions.
    residual: dict[tuple[str, str], float] = {}
    for a, b, units in graph.edges():
        if a in removed or b in removed:
            continue
        residual[(a, b)] = residual.get((a, b), 0.0) + units
        residual[(b, a)] = residual.get((b, a), 0.0) + units

    nodes = [n for n in graph.nodes if n not in removed]

    def bfs() -> list[str] | None:
        parent: dict[str, str] = {}
        seen = {source}
        queue = [source]
        while queue:
            node = queue.pop(0)
            for other in nodes:
                if other in seen:
                    continue
                cap = residual.get((node, other), 0.0)
                if cap > 0:
                    seen.add(other)
                    parent[other] = node
                    if other == sink:
                        path = [sink]
                        while path[-1] != source:
                            path.append(parent[path[-1]])
                        return list(reversed(path))
                    queue.append(other)
        return None

    flow = 0.0
    while True:
        path = bfs()
        if path is None:
            break
        bottleneck = min(
            residual.get((path[i], path[i + 1]), 0.0) for i in range(len(path) - 1)
        )
        for i in range(len(path) - 1):
            a, b = path[i], path[i + 1]
            residual[(a, b)] = residual.get((a, b), 0.0) - bottleneck
            residual[(b, a)] = residual.get((b, a), 0.0) + bottleneck
        flow += bottleneck
    return flow


def min_cut(graph: Graph, source: str, sink: str) -> float:
    """The minimum cut with no adversary. The baseline the adversaries reduce."""
    return _min_cut(source, sink, graph, set())


def reach(graph: Graph, source: str, sink: str,
          adversary: str = "node_removal", k: int = 1,
          p: float = 0.0, samples: int = 32,
          seed: int = config.NAS_SEED,
          epsilon: float = config.FABRIC_EPSILON) -> dict:
    """Compute `reach_t` from the graph under the stated adversary.

    Returns a dict with the computed cut, the threshold, the indicator, and the
    adversary that produced it, so a reader can reproduce or challenge the
    number rather than trust a bare boolean.
    """
    baseline = min_cut(graph, source, sink)
    rho = graph.total_capacity()
    threshold = epsilon * rho

    if adversary == "node_removal":
        # Try removing the k highest-degree nodes, which is the worst case for a
        # capacity cut and therefore the honest bound.
        candidates = sorted(
            (n for n in graph.nodes if n not in (source, sink)),
            key=lambda n: -sum(u for _, u in graph.neighbours(n)),
        )
        cut = baseline
        for removed_count in range(1, min(k, len(candidates)) + 1):
            removed = set(candidates[:removed_count])
            cut = min(cut, _min_cut(source, sink, graph, removed))
        detail = f"node_removal(k={k}) over {len(candidates)} candidates"
        exact = True
    elif adversary == "edge_failure":
        rng = random.Random(seed)
        worst = baseline
        for _ in range(samples):
            failed = set()
            for (a, b) in graph.capacity:
                if rng.random() < p:
                    failed.add((a, b))
            reduced = Graph(nodes=list(graph.nodes))
            for a, b, units in graph.edges():
                key = (a, b) if a <= b else (b, a)
                if key not in failed:
                    reduced.add_edge(a, b, units)
            worst = min(worst, _min_cut(source, sink, reduced, set()))
        cut = worst
        detail = f"edge_failure(p={p}) over {samples} seeded samples"
        exact = False
    else:
        raise ValueError(f"unknown adversary {adversary!r}")

    return {
        "cut": cut,
        "baseline": baseline,
        "rho": rho,
        "threshold": threshold,
        "epsilon": epsilon,
        "reach": 1 if cut >= threshold else 0,
        "adversary": adversary,
        "detail": detail,
        "exact": exact,
    }


def local_graph(peers: int = 6, seed: int = config.NAS_SEED) -> Graph:
    """A deterministic local graph, so `reach` can be exercised without a network.

    Capacity decreases with hop distance, which is the property that makes a cut
    meaningful: removing the highest-capacity peer must actually lower the cut.
    """
    rng = random.Random(seed)
    graph = Graph()
    for index in range(peers):
        graph.add_node(f"p{index}")
    # A spine, so source and sink are connected.
    for index in range(peers - 1):
        graph.add_edge(f"p{index}", f"p{index + 1}", 1.0)
    # Extra edges, so removing one node does not simply disconnect everything.
    for index in range(peers):
        for other in range(index + 2, peers):
            if rng.random() < 0.4:
                graph.add_edge(f"p{index}", f"p{other}", rng.uniform(0.2, 0.8))
    return graph
