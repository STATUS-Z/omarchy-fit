"""Alignment classification of every policy decision.

Each tick writes controls: a `cpu.weight`, a deadline adjustment, a bandwidth
change. This module classifies each one on two axes and refuses the tick when any
decision lands in a Chaotic Evil cell.

The axes, from the model:

    Law(delta)   the decision enforces the configured structure
    Chaos(delta) the decision relaxes it
    Good(delta)  delta V > 0
    Evil(delta)  delta V < 0

`delta V` is the change in usable capacity, measured by the caller. A decision
that raises capacity while relaxing structure is Lawful Evil — a real category,
and one the gate does *not* forbid. Only Chaotic Evil is forbidden: relaxing the
structure *and* reducing capacity is the one combination that has no defence.

The gate is a distribution, not a single sample:

    Dist_t(x) = |{s <= t : Cell(delta_s) = x}| / t
    Gate_align = 1  <=>  for all x in ChaoticEvil: Dist_t(x) = 0

so one bad decision is enough to fail, which is deliberate. A structure that is
relaxed once has been relaxed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# The nine cells. LG/NG/CG are Lawful; LN/TN/CN Neutral; LE/NE/CE Evil.
CELLS = ("LG", "NG", "CG", "LN", "TN", "CN", "LE", "NE", "CE")
CHAOTIC_EVIL = "CE"


def lawful(delta) -> bool:
    """Does this decision enforce the configured structure?"""
    return bool(getattr(delta, "enforces", False))


def chaotic(delta) -> bool:
    """Does this decision relax the configured structure?"""
    return bool(getattr(delta, "relaxes", False))


def good(delta) -> bool:
    """Did usable capacity rise? Zero change is neither, and is Neutral."""
    return float(getattr(delta, "delta_v", 0.0)) > 0.0


def evil(delta) -> bool:
    return float(getattr(delta, "delta_v", 0.0)) < 0.0


def classify(delta) -> str:
    """The cell for one decision.

    A decision that both enforces and relaxes is Chaotic: the code says it does
    two contradictory things, and treating that as Lawful would hide a bug.

    The neutral axis and neutral intent is `TN`, not `NN`. The nine-cell grid is
    the D&D alignment table, whose middle cell is named True Neutral; producing
    `NN` would put a decision in a cell the closed set does not contain, and the
    distribution would then sum to less than one.
    """
    if chaotic(delta):
        axis = "C"
    elif lawful(delta):
        axis = "L"
    else:
        axis = "N"

    if evil(delta):
        intent = "E"
    elif good(delta):
        intent = "G"
    else:
        intent = "N"

    if axis == "N" and intent == "N":
        return "TN"

    return f"{axis}{intent}"


@dataclass
class Decision:
    """One control write, with the evidence the classifier needs.

    `enforces` and `relaxes` are set by the caller from what it knows about the
    control: writing a weight that matches the polytope enforces the simplex;
    raising a weight above the budget relaxes it.
    """

    kind: str = ""
    detail: str = ""
    enforces: bool = False
    relaxes: bool = False
    delta_v: float = 0.0


@dataclass
class AlignmentState:
    """The running distribution, which is what the gate reads."""

    counts: dict[str, int] = field(default_factory=dict)
    total: int = 0
    chaotic_evil: int = 0
    last_cell: str = ""
    history: list[str] = field(default_factory=list)

    def observe(self, delta) -> str:
        cell = classify(delta)
        self.counts[cell] = self.counts.get(cell, 0) + 1
        self.total += 1
        self.last_cell = cell
        if cell == CHAOTIC_EVIL:
            self.chaotic_evil += 1
        # The history is bounded: the distribution is what matters, not a full
        # log, and an unbounded list would be a leak in a long-running daemon.
        self.history.append(cell)
        if len(self.history) > 256:
            del self.history[:128]
        return cell

    def distribution(self) -> dict[str, float]:
        if not self.total:
            return {cell: 0.0 for cell in CELLS}
        return {cell: self.counts.get(cell, 0) / self.total for cell in CELLS}

    def gate(self) -> bool:
        """`Gate_align`: true only when no Chaotic Evil decision was ever made."""
        return self.chaotic_evil == 0

    def as_dict(self) -> dict:
        return {
            "distribution": {k: round(v, 4) for k, v in self.distribution().items()},
            "total": self.total,
            "chaotic_evil": self.chaotic_evil,
            "gate": self.gate(),
            "last_cell": self.last_cell,
        }


def classify_tick(decisions: list, state: AlignmentState | None = None) -> dict:
    """Classify one tick's decisions and return the state after it.

    The tick path classifies incrementally — `AlignmentState` accumulates across
    ticks, so `execution.py` calls `observe()` per decision rather than rebuilding
    a state from scratch. This helper exists for a caller that has one batch and no
    running state, which is what a test or a replay does.
    """
    state = state or AlignmentState()
    cells = [state.observe(d) for d in decisions]
    return {"cells": cells, "state": state.as_dict()}
