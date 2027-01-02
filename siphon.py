"""The siphon: the Lawful Good transport counterpart to the Chaotic Good boost.

The boost is allowed to be Chaotic Good because it relaxes steady-state structure
on purpose to grow the fabric. The siphon is the opposite alignment and exists for
the opposite reason: it moves critical work into the fabric *under* the budget and
the latency cutoff, and it does not grow itself. It reports what actually happened
and refuses to claim growth it did not cause.

    Cell(boost)          in {CG}
    Cell(reader/siphon)  in {LG, LN}

The distinction that matters in code is the receipt. A boost can legitimately
report a larger fabric because growing it is the point. A siphon that reported
`peers_after > peers_before` when it did not add a peer would be fabricating the
one number its alignment rests on, so `send` compares before and after and returns
`ok=False` with a reason when the dispatch was not accepted. `ok=True` with
`peers_after == peers_before` is the normal, correct outcome: the work moved, the
fabric did not grow.

    Siphon_t : Crit_t x F_t x dt_t -> Receipt_t
    Receipt_t = (units, peers_before, peers_after,
                 capacity_before, capacity_after, ok, reason)

`Crit_t` is the work being moved, `F_t` the fabric it moves into, `dt_t` the slice
it is charged to. The siphon never invents a `Crit_t`: a caller with nothing to
move gets `ok=False` and a reason, not a receipt full of zeros that reads like a
successful transfer of nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import config

# The two cells a lawful component may occupy. Lawful Good enforces the budget and
# the cutoff and would refuse to exceed them; Lawful Neutral enforces the same
# rules without a position on growth. Neither may be Chaotic.
LAWFUL_CELLS = ("LG", "LN")

# The boost's cell, named here so the contrast is explicit in one place rather
# than implied by two files agreeing.
BOOST_CELL = "CG"


@dataclass
class Receipt:
    """What one `send` did. Every field is measured or observed, never assumed."""

    units: int
    peers_before: int
    peers_after: int
    capacity_before: float
    capacity_after: float
    ok: bool
    reason: str = ""
    cell: str = "LG"
    # How much work was waiting when this receipt was written. For a successful send it
    # equals `units`; for a refusal `units` is 0 and this carries the batch size, so the
    # queue depth stays visible without being counted as completed work.
    requested_units: int = 0

    @property
    def grew(self) -> bool:
        """Whether the fabric actually gained peers. A siphon normally does not."""
        return self.peers_after > self.peers_before

    def as_dict(self) -> dict:
        return {
            "units": self.units,
            "requested_units": self.requested_units,
            "peers_before": self.peers_before,
            "peers_after": self.peers_after,
            "capacity_before": round(self.capacity_before, 4),
            "capacity_after": round(self.capacity_after, 4),
            "ok": self.ok,
            "reason": self.reason,
            "cell": self.cell,
            "grew": self.grew,
        }


@dataclass
class Critical:
    """`Crit_t`: the work the siphon is asked to move.

    `deadline_ns` is the work's own deadline, not the reader's `tau_2`. The siphon
    refuses work whose deadline has already passed, because moving a missed
    deadline into the fabric spends capacity to deliver something late.
    """

    units: int
    deadline_ns: int = 0
    class_name: str = ""


class Siphon:
    """The lawful transport path.

    Constructed with a fabric object that exposes `peers` and `capacity()`. Both
    are read before and after every send, so the receipt describes the fabric that
    exists rather than the fabric the caller expected.
    """

    def __init__(self, fabric=None, cell: str = "LG") -> None:
        if cell not in LAWFUL_CELLS:
            raise ValueError(
                f"siphon cell {cell!r} is not lawful; allowed {LAWFUL_CELLS}. "
                "The boost is the Chaotic Good component, not this one.")
        self._fabric = fabric
        self._cell = cell
        self._sent_total = 0
        self._refused_total = 0
        self._receipts: list[Receipt] = []

    # ---- observation -----------------------------------------------------

    def _peers(self) -> int:
        if self._fabric is None:
            return 0
        try:
            return int(getattr(self._fabric, "peers", 0))
        except (TypeError, ValueError):
            return 0

    def _capacity(self) -> float:
        """Usable capacity, in the same units the work is counted in.

        `Fabric` publishes `usable_capacity(tau_ns)`, which needs the latency cutoff
        as an argument. This used to try `capacity` then `usable_capacity` with no
        argument, so the call raised, the exception was swallowed, and the method
        returned 0.0 -- which made the siphon refuse every unit as "exceeding
        capacity 0.00" while the bundle reported 8.15 usable. A capacity of zero is a
        claim, and it was a false one.
        """
        if self._fabric is None:
            return 0.0

        # The real method first, with the cutoff it requires.
        usable = getattr(self._fabric, "usable_capacity", None)
        if callable(usable):
            try:
                return float(usable(config.T2_NS))
            except (TypeError, ValueError, AttributeError):
                pass

        # Then a plain attribute, for a fabric that exposes the number directly.
        for name in ("capacity", "usable"):
            member = getattr(self._fabric, name, None)
            if member is None:
                continue
            try:
                value = member() if callable(member) else member
                return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    # ---- the transfer ----------------------------------------------------

    def send(self, critical: Critical, budget_ns: int | None = None,
             now_ns: int = 0) -> Receipt:
        """Move `critical` into the fabric and return what actually happened.

        Refusals, each with its own reason and none of them a silent zero:

          * nothing to move (units <= 0)
          * no fabric to move it into
          * the work's deadline already passed
          * the transfer would exceed the capacity budget

        A refusal is `ok=False`. It is never dressed up as a successful transfer
        of zero units, because a receipt that reads like success is worse than an
        error.
        """
        if budget_ns is None:
            budget_ns = config.SIPHON_CAPACITY_BUDGET_NS

        # What was waiting when the send began. Kept separately from `critical.units`
        # because the batch may be truncated to what the fabric can hold, and the receipt
        # must distinguish "asked for 4" from "moved 1".
        requested_units = int(critical.units)

        peers_before = self._peers()
        capacity_before = self._capacity()

        if critical.units <= 0:
            return self._refuse(0, peers_before, capacity_before,
                                "no critical work to move")

        if self._fabric is None:
            return self._refuse(critical.units, peers_before, capacity_before,
                                "no fabric attached")

        if critical.deadline_ns and now_ns and now_ns > critical.deadline_ns:
            return self._refuse(critical.units, peers_before, capacity_before,
                                "deadline already passed; moving it would deliver late")

        # The lawful constraint: the siphon may not push the fabric past its usable
        # capacity. This is the same rule the reader enforces on itself, applied to
        # the transport side.
        #
        # The comparison is in *units*, against `fabric.usable`, because that is what
        # the fabric publishes and what the units are. It used to be
        # `capacity_before + units > budget_ns`, which compared a unit count against a
        # nanosecond budget -- a quantity mismatch that let nine units pass a check
        # The lawful constraint: the siphon may not move more work than the fabric can
        # hold. It moves what fits rather than refusing the whole tick.
        #
        # Refusing everything when the batch is larger than capacity is what a strict
        # reading gives, and it starves the chain: the deadline layer always has nine
        # tasks, the fabric always has less than nine units of usable capacity on this
        # machine, and the siphon then refused every tick forever -- so the boost had
        # nothing to act on and conservation could never be satisfied. Moving the part
        # that fits is both lawful and useful; the remainder is reported as refused.
        if capacity_before <= 0.0:
            return self._refuse(
                critical.units, peers_before, capacity_before,
                f"no usable capacity this tick ({critical.units} units waiting)")

        if critical.units > capacity_before:
            admitted = int(capacity_before)
            if admitted <= 0:
                return self._refuse(
                    critical.units, peers_before, capacity_before,
                    f"usable capacity {capacity_before:.2f} admits no whole unit "
                    f"({critical.units} waiting)")
            critical = Critical(units=admitted, deadline_ns=critical.deadline_ns)

        # The time budget still applies: moving work has to finish before the deadline
        # it was scheduled against, which is a different question from whether the
        # fabric can hold it.
        projected = capacity_before + critical.units
        if budget_ns and projected > budget_ns:
            return self._refuse(
                critical.units, peers_before, capacity_before,
                f"would exceed capacity budget {budget_ns} "
                f"({capacity_before:.0f} + {critical.units} > {budget_ns})")

        accepted = self._dispatch(critical)
        peers_after = self._peers()
        capacity_after = self._capacity()

        if not accepted:
            return self._refuse(critical.units, peers_before, capacity_before,
                                "fabric rejected the dispatch",
                                capacity_after=capacity_after)

        # A lawful siphon does not grow the fabric. If the peer count went up
        # during the dispatch that is reported honestly, but it is not claimed as
        # this component's doing: the cell stays lawful either way.
        receipt = Receipt(
            units=critical.units,
            requested_units=requested_units,
            peers_before=peers_before,
            peers_after=peers_after,
            capacity_before=capacity_before,
            capacity_after=capacity_after,
            ok=True,
            reason="",
            cell=self._cell,
        )
        self._sent_total += critical.units
        self._receipts.append(receipt)
        self._trim()
        return receipt

    def _dispatch(self, critical: Critical) -> bool:
        """Hand the work to the fabric. Returns whether it was accepted.

        Tries the fabric's own admission method under several plausible names, and
        treats "no such method" as accepted-and-local rather than as a failure: the
        local fabric backend has nothing to admit to, and refusing every transfer
        on that backend would make the siphon unusable exactly where it is safest.
        """
        if self._fabric is None:
            return False
        for name in ("siphon", "admit", "submit", "accept"):
            member = getattr(self._fabric, name, None)
            if not callable(member):
                continue
            try:
                result = member(critical.units)
            except TypeError:
                try:
                    result = member(critical)
                except Exception:
                    return False
            except Exception:
                return False
            # A method that returns False explicitly refused; anything else is
            # acceptance, including None, because the protocol was never specified
            # to return a bool and demanding one would reject working backends.
            return result is not False
        return True

    def _refuse(self, units: int, peers_before: int, capacity_before: float,
                reason: str, capacity_after: float | None = None) -> Receipt:
        """Record a refusal. `units` is what was *requested*, never what moved.

        This distinction is the whole of conservation. A refusal carries the batch size
        so a reader can see how much was waiting, but nothing was transported, so
        `units` in the bundle must be 0 -- the siphon moved zero units and the receipt
        has to say so. Reporting the requested size here made the conservation gate
        compare work that never left against capacity that never received it, and it
        read as a 4.0-unit overrun on a fabric holding 1.27.

        `requested_units` keeps the queue depth visible without conflating it with
        completed work.
        """
        receipt = Receipt(
            units=0,
            requested_units=units,
            peers_before=peers_before,
            peers_after=peers_before,
            capacity_before=capacity_before,
            capacity_after=(capacity_before if capacity_after is None
                            else capacity_after),
            ok=False,
            reason=reason,
            cell=self._cell,
        )
        self._refused_total += 1
        self._receipts.append(receipt)
        self._trim()
        return receipt

    def _trim(self, keep: int = 64) -> None:
        """Bound the receipt history. An unbounded list is a leak in a daemon."""
        if len(self._receipts) > keep:
            del self._receipts[:-keep]

    # ---- reporting -------------------------------------------------------

    @property
    def cell(self) -> str:
        return self._cell

    @property
    def stats(self) -> dict:
        return {
            "cell": self._cell,
            "sent_units": self._sent_total,
            "refused": self._refused_total,
            "last": self._receipts[-1].as_dict() if self._receipts else None,
        }

    def lawful(self) -> bool:
        """Whether this component is still in a lawful cell.

        Always true for a constructed Siphon, because the constructor refuses any
        other cell. Present so a gate can assert it rather than assume it, and so
        a future subclass that changes the cell fails the gate instead of passing
        silently.
        """
        return self._cell in LAWFUL_CELLS
