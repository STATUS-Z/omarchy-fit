"""Scheduler backends: the portable one, and sched_ext when the kernel has it.

Two backends, one interface, and one rule: the backend that is actually active is
recorded in `bundle.json`, never assumed.

  * `portable` writes `cpu.weight` and uses `SCHED_DEADLINE` for deadline tasks.
    It works on any stock kernel.
  * `sched_ext` loads a BPF scheduler, which is a scheduler class whose behaviour
    is defined by a program. It requires `CONFIG_SCHED_CLASS_EXT` and the sysfs
    surface, which not every kernel has.

`probe()` is deliberately a real check rather than a config read. A kernel can be
built with sched_ext and still refuse to load a scheduler, and a daemon that
reported "sched_ext active" from a config flag alone would be lying about the
one field a reader would use to judge the claim.

This module does not ship a sched_ext program. Loading one is a deliberate act
with a whole-system effect, and Step 4's gate is that the probe is honest and the
fallback is identical in structure. A scheduler program is Step 4b.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import config

SCHED_EXT_ROOT = "/sys/kernel/sched_ext"


@dataclass
class Backend:
    """What the scheduler layer is actually doing, right now."""

    name: str            # "portable" or "sched_ext"
    available: bool      # whether the preferred backend can be used
    reason: str          # why, in words a reader can act on
    deadline_ok: bool = False
    sysfs_state: str = ""

    def as_dict(self) -> dict:
        return {
            "backend": self.name,
            "available": self.available,
            "reason": self.reason,
            "deadline_ok": self.deadline_ok,
            "sysfs_state": self.sysfs_state,
        }


def sched_ext_state() -> tuple[bool, str]:
    """Whether sched_ext exists on this kernel, and its current state.

    Returns `(present, state)`. Presence is the sysfs directory plus the `state`
    file; state is the kernel's own word, e.g. `disabled` or `enabled`.
    """
    if not os.path.isdir(SCHED_EXT_ROOT):
        return False, "no /sys/kernel/sched_ext"
    state_path = os.path.join(SCHED_EXT_ROOT, "state")
    try:
        with open(state_path, encoding="utf-8") as handle:
            return True, handle.read().strip()
    except OSError as exc:
        return True, f"state unreadable: {exc}"


def probe(prefer: str = "sched_ext") -> Backend:
    """Decide which backend to use, and say why.

    `prefer` is a request, not a promise. When the preferred backend is not
    usable the portable one is returned with `available=False` and a reason, so
    the caller can record the fallback rather than discover it later.
    """
    import deadline

    deadline_ok, deadline_reason = deadline.available()

    if prefer == "portable":
        return Backend(
            name="portable",
            available=True,
            reason="portable backend requested",
            deadline_ok=deadline_ok,
        )

    present, state = sched_ext_state()
    if not present:
        return Backend(
            name="portable",
            available=False,
            reason=f"sched_ext unavailable: {state}",
            deadline_ok=deadline_ok,
        )

    # Presence is not enough. Loading a scheduler needs the kernel to accept one,
    # and a kernel built with sched_ext can still refuse. The honest check is
    # whether a program is currently loaded and whether loading is possible.
    nr_rejected = 0
    try:
        with open(os.path.join(SCHED_EXT_ROOT, "nr_rejected"), encoding="utf-8") as handle:
            nr_rejected = int(handle.read().strip() or 0)
    except (OSError, ValueError):
        pass

    if state == "enabled":
        return Backend(
            name="sched_ext",
            available=True,
            reason=f"sched_ext is enabled (state={state})",
            deadline_ok=deadline_ok,
            sysfs_state=state,
        )

    return Backend(
        name="portable",
        available=False,
        reason=(
            f"sched_ext present but {state!r}; no program is loaded, so the "
            f"portable backend is active (nr_rejected={nr_rejected})"
        ),
        deadline_ok=deadline_ok,
        sysfs_state=state,
    )


def active_backend(prefer: str = "sched_ext") -> str:
    """The name of the backend in use. The value recorded in bundle.json."""
    return probe(prefer).name


def portable_apply(cgroup: str, weight: int) -> None:
    """Write a class's `cpu.weight` through the portable backend.

    Kept here rather than in `fitd.py` so both backends sit behind one surface.
    A cgroup that does not exist is an error, not a silent no-op: silently
    skipping would make a caller think a weight was applied when it was not.
    """
    path = os.path.join(config.CG_ROOT, cgroup, "cpu.weight")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(weight))


def describe() -> dict:
    """A one-call summary for the model, used by fitd.py's bundle."""
    backend = probe()
    return backend.as_dict()
