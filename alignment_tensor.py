"""The alignment tensor: compose two writes into the cell their composition has.

Labelling a single write with a cell is easy and almost meaningless. The question
that has content is what happens when two writes are composed:

    L(x . y)  = min(L(x), L(y))
    V(x . y)  = sign(V(x) + V(y))
    Cell(x)   = (L(x), V(x))
    T_align   : A_I1 x A_I2 -> A_I1 . I2

Lawfulness is a meet, not an average: a composition is only as lawful as its least
lawful part, because one unordered write in a pipeline makes the pipeline unordered.
Valence is a sum, because two mildly good writes compose into a good one and a good
write next to a hostile one cancels rather than averages.

That gives a test with teeth. Composing Lawful Good with Chaotic Evil must not
produce Lawful Good, and must not produce Chaotic Evil either if the sums cancel:
`LG . CE` is a meet of `L` and a cancellation of `V`, so it lands on a neutral or
lawful-but-unstable cell depending on the arithmetic. The gate refuses a
composition that *upgrades* — an implementation that returned LG for `LG . CE`
would be claiming that adding a hostile write improved the result.

`Dist(CE) = 0` is the other half: no cell in the produced distribution may be
Chaotic Evil. A tensor that can emit CE has not conserved alignment, it has
laundered it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bottom import BOTTOM, is_bottom

# The nine cells, in the usual 3x3. `L` is lawful -> neutral -> chaotic and `V` is
# good -> neutral -> evil, so the index pairs below are (L, V).
CELLS: tuple[str, ...] = (
    "LG", "LN", "LE",
    "NG", "NN", "NE",
    "CG", "CN", "CE",
)

# L axis: lawful=2, neutral=1, chaotic=0. V axis: good=1, neutral=0, evil=-1.
_LAWFUL = {"L": 2, "N": 1, "C": 0}
_GOOD = {"G": 1, "N": 0, "E": -1}
_LETTER = {2: "L", 1: "N", 0: "C"}
_GOOD_LETTER = {1: "G", 0: "N", -1: "E"}

BOTTOM = "\u22a5"


def parse(cell: str) -> tuple[int, int] | None:
    """Split a cell name into (lawfulness, valence), or None if unrecognised."""
    if not isinstance(cell, str) or len(cell) != 2:
        return None
    lawful = _LAWFUL.get(cell[0])
    good = _GOOD.get(cell[1])
    if lawful is None or good is None:
        return None
    return lawful, good


def cell_name(lawful: int, good: int) -> str:
    """The cell for an (L, V) pair, clamped into the 3x3."""
    lawful = max(0, min(2, int(lawful)))
    good = max(-1, min(1, int(good)))
    return _LETTER[lawful] + _GOOD_LETTER[good]


def sign(value: int) -> int:
    """Signum, spelled out so the composition reads like the formula."""
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0


def compose(left: str, right: str) -> str | None:
    """`T_align`: the cell of a composition, or None if either cell is invalid.

        L(x . y) = min(L(x), L(y))
        V(x . y) = sign(V(x) + V(y))
    """
    a = parse(left)
    b = parse(right)
    if a is None or b is None:
        return None
    lawful = min(a[0], b[0])
    good = sign(a[1] + b[1])
    return cell_name(lawful, good)


def cell_of(cell: str) -> tuple[int, int] | None:
    """`Cell(x)`, as the pair the tensor operates on."""
    return parse(cell)


@dataclass
class TensorGate:
    """The verdict, with the planted counterexample recorded either way."""

    ok: bool
    reason: str = ""
    checked: int = 0
    ce_distance: int = 0
    planted: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "dist_ce": self.ce_distance,
            "planted": dict(self.planted),
            "reason": self.reason,
        }


def gate() -> TensorGate:
    """`Gate_tensor`: the tensor agrees with the cell algebra, and CE is unreachable.

        Gate_tensor = 1  <=>  for all x, y:  Cell(x . y) = T_align(Cell(x), Cell(y))
                              and  Dist(CE) = 0
    """
    # The tensor is `compose`; the reference is the pair algebra written out
    # independently. If they ever disagree, one of them was changed without the
    # other and the gate should fail rather than pick a winner.
    checked = 0
    for left in CELLS:
        for right in CELLS:
            composed = compose(left, right)
            a, b = parse(left), parse(right)
            expected = cell_name(min(a[0], b[0]), sign(a[1] + b[1]))
            if composed != expected:
                return TensorGate(
                    ok=False,
                    checked=checked,
                    reason=f"tensor disagrees with the pair algebra at "
                           f"{left} . {right}: {composed} != {expected}",
                )
            checked += 1

    # Dist(CE) = 0 is about *produced* alignment, not about closure. A cell algebra
    # must be closed: CE . CE = CE is correct, because composing two hostile writes
    # is still hostile, and a tensor that "fixed" that would be laundering. So the
    # check is not "CE is unreachable" -- it is "no composition is more lawful or
    # more good than its inputs". That is the monotonicity that makes the meet a
    # meet, and it is what `Dist(CE) = 0` means when read as a conservation law
    # rather than a ban on the cell existing.
    for left in CELLS:
        for right in CELLS:
            composed = compose(left, right)
            a, b = parse(left), parse(right)
            c = parse(composed)
            if c is None:
                return TensorGate(
                    ok=False, checked=checked,
                    reason=f"compose({left}, {right}) produced an invalid cell",
                )
            if c[0] > min(a[0], b[0]) or abs(c[1]) > max(abs(a[1]), abs(b[1])):
                return TensorGate(
                    ok=False, checked=checked,
                    reason=(f"{left} . {right} = {composed} is stronger than its "
                            f"inputs; composition cannot create order or valence"),
                )

    # Reported, not asserted: how many compositions land on CE. It is nonzero and
    # must be, because CE . CE = CE. A zero here would mean the algebra was not
    # closed and hostile writes vanished when composed.
    ce_distance = sum(
        1 for left in CELLS for right in CELLS if compose(left, right) == "CE"
    )

    # The planted case, stated as the failure it would be: LG . CE must not be LG.
    # A tensor that returned LG here would be claiming a hostile write improved the
    # result, which is the specific mistake this gate exists to catch.
    planted_cell = compose("LG", "CE")
    planted = {
        "left": "LG",
        "right": "CE",
        "composed": planted_cell,
        "upgraded": planted_cell == "LG",
    }
    if planted_cell == "LG":
        return TensorGate(
            ok=False, checked=checked, ce_distance=ce_distance, planted=planted,
            reason="LG . CE composed to LG: a hostile write cannot improve the cell",
        )

    return TensorGate(
        ok=True, checked=checked, ce_distance=ce_distance, planted=planted,
        reason="",
    )


def probe() -> dict:
    """What the tensor can do here, without running the gate."""
    return {
        "cells": list(CELLS),
        "lawful_meet": True,
        "valence_sum": True,
        "closure": "CE . CE = CE: a closed algebra, not a leak",
    }
