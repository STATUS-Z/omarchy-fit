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
PROOFS: dict[str, object] = {
    # The reader's four formulas plus its throughput bound. Bound to executable
    # code in `reader_fitness`, but unproved in the companion repository.
    "F-046": BOTTOM,
    "F-049": BOTTOM,
    "F-050": BOTTOM,
    "F-052": BOTTOM,
    "F-053": BOTTOM,
    # The composition and transport formulas, also unproved.
    "F-094": BOTTOM,
    "F-095": BOTTOM,
    "F-097": BOTTOM,
    "F-100": BOTTOM,
    # Proved here, by `spec/identity.lean`.
    "F-identity": IDENTITY_PROOF,
}

# The formulas whose absence of proof is a named gap rather than a surprise. The
# README and the release notes list exactly these, so "proof missing" is a stated
# position and not something a reader has to discover.
MISSING: tuple[str, ...] = (
    "F-046", "F-049", "F-050", "F-052", "F-053",
    "F-094", "F-095", "F-097", "F-100",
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

        # `ok` is a verdict, not a measurement. Falling back to it here was a hole:
        # a row carrying `ok: False` and nothing else looked like it had a value, so
        # a refusal with no explanation passed validation. Only an explicit `value`
        # counts as a measurement.
        has_explicit_value = "value" in payload
        value = payload.get("value")
        reason = payload.get("reason") or ""
        has_value = has_explicit_value and value is not None and not is_bottom(value)

        if not has_value and not reason:
            rejected[row_id] = (
                "no value and no reason: an unmeasured row must name why"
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
