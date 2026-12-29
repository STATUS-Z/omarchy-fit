"""The bottom sentinel, defined once.

`BOTTOM` is the `⊥` this project uses for "no value". It is defined here and
imported everywhere else rather than re-declared per module, because re-declaring
it produced a real and silent defect: two modules each writing
`BOTTOM = "\u22a5"` get two distinct string objects, so `x is BOTTOM` is False even
though `x == BOTTOM` is True. Every proof check in the codebase used `is`, so an
unproved formula compared against another module's BOTTOM looked proved — the exact
failure the registry exists to prevent.

The lesson is not "use == instead of is". It is that a sentinel is only a sentinel
when there is one of it. Identity comparison is the right test for a sentinel; the
bug was having several.
"""

from __future__ import annotations

# U+22A5 UP TACK. The single object every module compares against.
BOTTOM: str = "\u22a5"


def is_bottom(value: object) -> bool:
    """Whether a value is the bottom sentinel.

    Spelled as a function so call sites read `is_bottom(x)` and cannot drift back to
    a fresh literal. Accepts an equal-but-distinct `⊥` too, so a value that arrived
    through JSON deserialisation is still recognised as bottom rather than being
    treated as a measurement.
    """
    return value is BOTTOM or value == BOTTOM
