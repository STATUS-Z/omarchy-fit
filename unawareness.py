"""Classical unawareness: the control plane sees metadata, never payload.

The model states one architectural rule:

    Obs(C_t) ∩ Payload(T_t) = ∅

The control plane may read a deadline, a latency, a capacity, a class id. It may
not read the bytes the coherence layer is moving. That is what keeps the control
plane "classically unaware": it can schedule around a transfer without being able
to inspect what the transfer carries.

A rule that only lives in prose is not enforced, so this module gives it two
enforceable parts:

  * `METADATA_KEYS` is the closed set of names the control plane may read from a
    transport record. Anything not in it is payload by construction.
  * `assert_disjoint` checks that a metadata view and a payload view share no
    keys, and raises when they do.

The point of a closed allow-list rather than a deny-list is that a new field is
metadata only when someone adds it here deliberately. A deny-list would silently
treat every new field as safe.
"""

from __future__ import annotations

# The complete set of names the control plane may observe from a transport or
# coherence record. These are all scalars about *shape*: timing, size, identity,
# capacity. None of them is a byte of content.
METADATA_KEYS = frozenset(
    {
        "peer",
        "deadline_ns",
        "latency_ns",
        "capacity_units",
        "class_id",
        "npc_id",
        "generation",
        "size_bytes",
        "policy_id",
        "rho",
        "kappa",
        "usable",
        "reach",
    }
)


class UnawarenessViolation(Exception):
    """The control plane was handed something it must not see."""


def metadata_view(record: dict) -> dict:
    """Project a record down to the metadata the control plane may read.

    Keys outside `METADATA_KEYS` are dropped rather than passed through, so a
    caller cannot leak payload by adding a field upstream.
    """
    return {k: v for k, v in record.items() if k in METADATA_KEYS}


def payload_view(record: dict) -> dict:
    """The complement: everything the control plane must not read."""
    return {k: v for k, v in record.items() if k not in METADATA_KEYS}


def assert_disjoint(observed: dict, payload: dict) -> None:
    """Enforce `Obs(C_t) ∩ Payload(T_t) = ∅`.

    Raises `UnawarenessViolation` naming the offending keys. Naming them is
    deliberate: a silent boolean would make a leak easy to ignore.
    """
    overlap = set(observed) & set(payload)
    if overlap:
        raise UnawarenessViolation(
            "the control plane observed payload keys: " + ", ".join(sorted(overlap))
        )


def is_metadata(key: str) -> bool:
    return key in METADATA_KEYS
