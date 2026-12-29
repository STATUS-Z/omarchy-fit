"""A witness is what a candidate needs before it becomes a gate.

A correlation is a claim that two features move together in one log. A witness is
the evidence that the relation is real: it survived replay, and — when the relation
binds a formula — the formula has a proof. Without a witness, promoting a candidate
adds a gate that was manufactured from a single run.

    Witness = (left, right, correlation, samples, replay_ok, lean_proof)
    promote(c) <-> R(pi_c) = 1  and  witness(c) != bottom

`lean_proof` is looked up in `proofs.PROOFS`; it is never produced here. This module
cannot prove anything and must not appear to: `lean_prove` returns a proof
*obligation* naming what would have to be proved, or a `not_run` with the reason.
Returning a fabricated proof name would defeat the entire point of the registry.

The distinction the gate row reports is between three states, and they are not
interchangeable:

    replay ok, proof present   -> promotable, evidence 4
    replay ok, proof absent    -> promotable as evidence 3, with the gap named
    replay failed              -> not promotable, whatever the proof says

A proof of the formula does not make an unreplayed correlation true. That is why
replay is checked first and independently.
"""

from __future__ import annotations

from dataclasses import dataclass

import proofs
from bottom import BOTTOM, is_bottom


@dataclass
class Witness:
    """The evidence for one candidate, in the shape the formula specifies."""

    left: str = ""
    right: str = ""
    correlation: float = 0.0
    samples: int = 0
    replay_ok: bool = False
    lean_proof: object = BOTTOM

    @property
    def complete(self) -> bool:
        """A witness exists when replay confirmed the relation.

        The proof is *not* part of this test. A relation can be real and unproved,
        and refusing it would discard true discoveries; the proof decides the
        evidence level, not the promotion.
        """
        return bool(self.replay_ok)

    @property
    def proof_bearing(self) -> bool:
        """Whether this witness can support an evidence-level-4 row."""
        return self.complete and not is_bottom(self.lean_proof)

    def as_dict(self) -> dict:
        return {
            "left": self.left,
            "right": self.right,
            "correlation": round(self.correlation, 4),
            "samples": self.samples,
            "replay_ok": self.replay_ok,
            "lean_proof": self.lean_proof,
            "complete": self.complete,
            "proof_bearing": self.proof_bearing,
        }


def witness(candidate, replay_ok: bool, formula: str | None = None) -> Witness:
    """Build a witness for one candidate.

    `replay_ok` is passed in rather than computed here so this module stays a pure
    function of evidence; `discovery` is where `replay.replay_all()` is called.
    """
    return Witness(
        left=getattr(candidate, "left", ""),
        right=getattr(candidate, "right", ""),
        correlation=float(getattr(candidate, "correlation", 0.0)),
        samples=int(getattr(candidate, "samples", 0)),
        replay_ok=bool(replay_ok),
        lean_proof=proofs.proof_of(formula),
    )


@dataclass
class Obligation:
    """What would have to be proved for a candidate to reach evidence level 4."""

    status: str
    theorem: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_dict(self) -> dict:
        return {"status": self.status, "theorem": self.theorem,
                "reason": self.reason}


def lean_prove(formula: str | None) -> Obligation:
    """The proof obligation for a formula, or `not_run` with the reason.

        lean_prove(c) = (ok, theorem)          if a Lean theorem exists
                      = (not_run, reason)      otherwise

    This never fabricates. A theorem name appears here only when `proofs.PROOFS`
    already carries one, which means a human put it there after the Lean file
    type-checked.
    """
    if not formula:
        return Obligation("not_run", reason="candidate binds no formula")

    proof = proofs.proof_of(formula)
    if is_bottom(proof):
        return Obligation(
            "not_run",
            reason=(f"{formula} is unproved in darkfini-math; the obligation is a "
                    f"Lean theorem for it, not a name invented here"),
        )
    return Obligation("ok", theorem=str(proof))


def gate_row(candidates: list, replay_ok: bool) -> dict:
    """The discovery gate row: what promotion required, and whether proof existed.

    Reports the three states separately rather than collapsing them into a pass,
    because "promoted without proof" and "promoted with proof" are different claims
    and a release that conflated them would be overstating.
    """
    witnesses = [witness(c, replay_ok) for c in candidates]
    promotable = [w for w in witnesses if w.complete]
    proved = [w for w in witnesses if w.proof_bearing]

    if not promotable:
        state = "refused"
        reason = ("replay did not confirm any candidate; a relation seen in one "
                  "run is a coincidence")
    elif proved:
        state = "promoted_proved"
        reason = ""
    else:
        state = "promoted_unproved"
        reason = ("replay confirmed the relation, but no Lean proof exists for the "
                  "bound formula; this row is evidence 3 with proof missing")

    return {
        "ok": bool(promotable),
        "state": state,
        "replay_required": True,
        "replay_ok": bool(replay_ok),
        "lean_proof_present": bool(proved),
        "candidates": len(candidates),
        "promotable": len(promotable),
        "proof_bearing": len(proved),
        "witnesses": [w.as_dict() for w in witnesses],
        "reason": reason,
    }


def probe() -> dict:
    """What promotion requires here, without promoting anything."""
    return {
        "promotion_requires_replay": True,
        "promotion_requires_proof": False,
        "evidence_4_requires_proof": True,
        "registry": proofs.probe(),
    }
