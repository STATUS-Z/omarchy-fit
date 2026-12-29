"""Which module binds each formula, so adoption is a row and not a claim.

    adopt_one(S, c) = add row r = (c, v, e) to H

A formula is adopted by this repository when some module binds it to executable
code and a gate row exercises that binding. Documentation that names a formula is
not adoption: prose cannot fail, so prose cannot demonstrate anything.

    ADOPTIONS = {
        F-046: reader_fitness.throughput_bound,
        F-049: reader_fitness.loss_of,
        F-050: reader_fitness.retry_of,
        F-052: reader_fitness.fitness,
        F-053: reader_fitness.select,
    }

The gate row checks the map in both directions. A formula that a gate row cites but
that no module binds is a row measuring nothing. A binding whose function does not
exist is a map entry that has drifted from the code — which is the failure mode this
module exists to catch, because a map is easy to write and never run.

This is deliberately a separate module from `reader_fitness`. If the map lived beside
the functions it describes, a rename could update both and the check would pass while
the formula IDs in the report had quietly stopped matching. Keeping the map here means
a rename has to be made in two places, and a missed one fails a gate.
"""

from __future__ import annotations

import importlib

from bottom import BOTTOM, is_bottom

# formula id -> "module.function" that binds it.
ADOPTIONS: dict[str, str] = {
    "F-046": "reader_fitness.throughput_bound",
    "F-049": "reader_fitness.loss_of",
    "F-050": "reader_fitness.retry_of",
    "F-052": "reader_fitness.fitness",
    "F-053": "reader_fitness.select",
}

# Formulas a gate row cites that are *not* bound by this repository, with the reason.
# Listed explicitly so an omission is a decision rather than an oversight.
UNBOUND: dict[str, str] = {
    "F-094": "composition formula; proved and bound in darkfini-math, not here",
    "F-095": "composition formula; bound in darkfini-math",
    "F-097": "transport formula; bound in darkfini-math",
    "F-100": "transport formula; bound in darkfini-math",
    "F-identity": "proved by spec/identity.lean; bound by the Lean file, not a Python module",
}


def resolve(binding: str):
    """Import `module.function`, or raise with a message naming what is missing."""
    module_name, _, function_name = binding.partition(".")
    if not module_name or not function_name:
        raise ValueError(f"binding {binding!r} is not of the form module.function")
    module = importlib.import_module(module_name)
    try:
        return getattr(module, function_name)
    except AttributeError as exc:
        raise AttributeError(
            f"{module_name} has no {function_name}; the ADOPTIONS map has drifted "
            f"from the code"
        ) from exc


def check(formula_ids: set[str] | None = None) -> dict:
    """Every cited formula is either bound and callable, or explicitly unbound.

    Returns a dict with the resolved bindings, the drift, and the unaccounted
    formulas. `ok` is false when a formula is cited and neither bound nor excused.
    """
    resolved: dict[str, str] = {}
    drift: dict[str, str] = {}

    for formula, binding in ADOPTIONS.items():
        try:
            target = resolve(binding)
        except (ImportError, AttributeError, ValueError) as exc:
            drift[formula] = str(exc)
            continue
        if not callable(target):
            drift[formula] = f"{binding} exists but is not callable"
            continue
        resolved[formula] = binding

    unaccounted: dict[str, str] = {}
    for formula in sorted(formula_ids or set()):
        if formula in resolved:
            continue
        if formula in drift:
            continue
        if formula in UNBOUND:
            continue
        unaccounted[formula] = "cited by a gate row but neither bound nor excused"

    return {
        "ok": not drift and not unaccounted,
        "adopted": resolved,
        "drift": drift,
        "unaccounted": unaccounted,
        "unbound": dict(UNBOUND),
    }


def probe() -> dict:
    """The map, without importing anything."""
    return {
        "formulas": sorted(ADOPTIONS),
        "bindings": dict(ADOPTIONS),
        "unbound": dict(UNBOUND),
    }
