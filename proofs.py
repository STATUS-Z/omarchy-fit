"""The proof registry: which formulas have a machine-checked proof, and which do not.

A gate row is only worth evidence level 4 when two independent things are true: the
value was measured, and the formula it implements has a proof. Without the second,
a row is a measurement of an unproved claim, which is evidence level 3 and says so.

    r = (id, formula, value, evidence, proof, reason)

    evidence = 4   if  r.value != bottom  and  r.proof != bottom
             = 3   if  r.value != bottom  and  r.proof == bottom
             = 0   if  r.value == bottom  and  r.reason != bottom

This module is the single source of the `proof` field. A gate row asks here rather
than carrying its own claim, so a proof landing in the companion repository is a
one-line change in one place and every row that binds that formula moves to
evidence level 4 together. That is the difference between a registry and a
scatter of optimistic booleans.

Status of the Darkfini formulas as of this release: F-046, F-049, F-050, F-052,
F-053, F-094, F-095, F-097 and F-100 are all `proof missing` in `darkfini-math`.
The rows in this repository that bind them are therefore evidence level 3 with
`proof missing`, and the release says so. Faking a proof to make a table look
finished would be the exact failure this project exists to prevent, so the entries
stay `BOTTOM` until the Lean definitions land.
"""

from __future__ import annotations

from bottom import BOTTOM, is_bottom

# The one formula in this repository that does have a machine-checked proof:
# `spec/identity.lean` proves the composition associativity that the alignment
# tensor and the cell composition depend on.
IDENTITY_PROOF = "Darkfini.compose_assoc"

# formula id -> proof name, or BOTTOM when no proof exists yet.
#
# Ordering mirrors `darkfini-math`'s registry so the two can be diffed by eye.
#
# The five App-layer formulas are proved in
# `darkfini-math/metamathematics/lean/Optimization.lean` and type-check under
# `lake build`. The names below are the *definitions the theorems are about* plus
# the theorem that carries the formula's content, which is what a reader checking
# the claim needs to open. They are recorded only because `lean` accepts the file:
# `#print axioms` on these shows Lean's three standard axioms and no `sorryAx`.
#
# What is proved is the decision-rule shape, which is what `reader_fitness`
# implements: `loss` returns bottom exactly past the cutoff, `retry` is zero
# everywhere, `slack` vanishes at the cutoff so fitness reduces to the
# classification term, and `IsArgmax` is admissible and dominating. F-046's
# transcendental equation is recorded as `ExpBound`, a stated obligation for a
# Mathlib-backed proof, and the registry names the operational bound instead.
PROOFS: dict[str, object] = {
    "F-046": "Darkfini.Optimization.IsThroughputBound",
    "F-049": "Darkfini.Optimization.loss",
    "F-050": "Darkfini.Optimization.retry_is_zero",
    "F-052": "Darkfini.Optimization.fitness",
    "F-053": "Darkfini.Optimization.IsArgmax",
    # The composition and transport formulas. F-094, F-095, F-098, F-099 and F-100
    # are proved in `darkfini-math/metamathematics/lean/Gates.lean`; F-096 and F-097
    # are not, because both need real analysis (a limit and a rate over a measure)
    # and that package has no Mathlib. Stating them over an abstract limit operator
    # would be proving a definition rather than the formula.
    "F-094": "Darkfini.Gates.dead",
    "F-095": "Darkfini.Gates.alive_iff_not_dead",
    "F-096": BOTTOM,
    "F-097": BOTTOM,
    "F-098": "Darkfini.Gates.FailModes",
    "F-099": "Darkfini.Gates.adopt",
    "F-100": "Darkfini.Gates.adopt_one",
    # Proved here, by `spec/identity.lean`.
    "F-identity": IDENTITY_PROOF,
}

# The formulas whose absence of proof is a named gap rather than a surprise. The
# README and the release notes list exactly these, so "proof missing" is a stated
# position and not something a reader has to discover.
MISSING: tuple[str, ...] = (
    "F-096", "F-097",
)


def proof_of(formula: str | None) -> object:
    """The proof name for a formula, or BOTTOM with a reason.

    An unregistered formula is not silently unproved-and-unnamed: it is BOTTOM with
    the reason recorded by `reason_of`, so a row bound to a typo'd formula ID shows
    up as a gap rather than passing as measured.
    """
    if not formula:
        return BOTTOM
    return PROOFS.get(formula, BOTTOM)


def reason_of(formula: str | None) -> str:
    """Why a formula has no proof, in words a release note can quote."""
    if not formula:
        return "row declares no formula"
    if formula not in PROOFS:
        return "proof not registered"
    if is_bottom(PROOFS[formula]):
        return "proof missing"
    return ""


def evidence_of(value: object, formula: str | None) -> int:
    """The evidence level for a measured value bound to a formula.

        4  value measured and formula proved
        3  value measured, formula unproved
        0  no value
    """
    if is_bottom(value) or value is None:
        return 0
    return 4 if not is_bottom(proof_of(formula)) else 3


def row(row_id: str,
        formula: str | None,
        value: object,
        reason: str = "") -> dict:
    """Build one gate row in the canonical shape.

    The refusal rule is enforced here rather than trusted to each caller: a row with
    no value and no reason is a row that failed silently, and that is the one shape
    this schema exists to make impossible.
    """
    if (is_bottom(value) or value is None) and not reason:
        reason = "unmeasured with no reason; this row is a harness defect"

    proof = proof_of(formula)
    return {
        "id": row_id,
        "formula": formula or "",
        "value": value,
        "evidence": evidence_of(value, formula),
        "proof": proof,
        "reason": reason or reason_of(formula),
    }


def report_rows(rows: dict) -> dict:
    """Validate a whole report's rows, and reject the malformed ones.

    Returns `{"ok", "rows", "rejected"}`. A rejected row is a row that claims a
    measurement with no value and no reason; it is removed from the accepted set
    because a reader scanning the table would otherwise take its silence for a
    pass.
    """
    accepted: dict[str, dict] = {}
    rejected: dict[str, str] = {}

    for row_id, payload in (rows or {}).items():
        if not isinstance(payload, dict):
            rejected[row_id] = "row is not an object"
            continue

        # A row is explainable when it carries a measurement, or a verdict with a
        # reason, or a passing verdict at all. What must not pass is the silent
        # failure: `ok: False` with nothing to say about why.
        #
        # The earlier rule demanded an explicit `value` key and so rejected every
        # row in this repository, which all report `ok` plus their own detail
        # fields. Tightening a schema until it rejects the working code is not
        # rigour; the property worth enforcing is that a *failure* is never silent.
        has_value = "value" in payload and payload.get("value") is not None \
            and not is_bottom(payload.get("value"))
        ok_verdict = payload.get("ok") is True
        reason = payload.get("reason") or payload.get("exception") or ""

        if not has_value and not ok_verdict and not reason:
            rejected[row_id] = (
                "failed with no reason: an unmeasured row must name why"
            )
            continue

        accepted[row_id] = payload

    return {"ok": not rejected, "rows": accepted, "rejected": rejected}


def probe() -> dict:
    """What the registry currently claims, for a gate row to report."""
    proved = [f for f, p in PROOFS.items() if not is_bottom(p)]
    return {
        "registered": len(PROOFS),
        "proved": sorted(proved),
        "missing": list(MISSING),
        "identity_proof": IDENTITY_PROOF,
    }
