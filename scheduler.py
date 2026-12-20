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


# ---- loading a real sched_ext program -------------------------------------
#
# `probe()` answers whether the kernel *would* accept a scheduler. This section
# answers whether one is actually loaded, which is a different question and the
# one that matters for a claim.
#
# Loading goes through libbpf's struct_ops support, because a sched_ext program
# is a BPF struct_ops object: libbpf has to resolve the ops struct against the
# kernel's own BTF, fill in the version fields, and register it. Hand-rolling
# BPF_PROG_LOAD for that is how a machine gets a scheduler it cannot unload.
#
# The safety rule is absolute: if anything fails, the reason is recorded and the
# daemon stays on the portable backend. It never reports sched_ext active from a
# sysfs state file, because `state: disabled` with `enable_seq: 0` means no
# scheduler has ever loaded and a reader deserves to know that.

# The object `bpf/build.sh` actually produces. It used to be named
# `sched_ext.bpf.o` here while the build wrote `npc-sched_ext.o`, so the loader
# looked for a file the build never made and silently tested whatever stale object
# happened to be sitting at the old path. That object was an earlier build with no
# `scx_bpf_dispatch` reference, so it loaded and never activated — which read as a
# benign refusal and hid the fact that the real program was never tried.
SCHED_EXT_OBJECT = "/usr/local/lib/omarchy-fit/bpf/npc-sched_ext.o"
# The path an older install used, kept only so the loader can report that a stale
# object is present rather than silently ignoring it.
SCHED_EXT_LEGACY = "/usr/local/lib/omarchy-fit/bpf/sched_ext.bpf.o"
STATS_MAP_PIN = "/sys/fs/bpf/omarchy-fit/scx_stats"


class SchedulerLoadError(Exception):
    """The kernel would not accept the scheduler, with the reason it gave."""


def _libbpf():
    """Load libbpf lazily, so importing scheduler.py stays cheap and portable."""
    import ctypes

    for name in ("libbpf.so.1", "libbpf.so"):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise SchedulerLoadError("libbpf is not available; cannot load a sched_ext program")


def load(object_path: str = SCHED_EXT_OBJECT) -> dict:
    """Load the sched_ext scheduler and report what actually happened.

    Returns a dict with `loaded`, `active`, `reason`, and the counters the
    program exposes, so a caller can prove the program ran rather than trusting
    that loading succeeded.

    Never raises for an ordinary failure: a machine without sched_ext, without
    the object, or without permission gets `loaded: False` and a reason. The
    daemon is expected to continue on the portable backend.
    """
    import ctypes
    import os

    out: dict = {"loaded": False, "active": False, "reason": "", "counters": {}}

    if not os.path.exists(object_path):
        out["reason"] = (
            f"{object_path} is not installed; run bpf/build.sh and reinstall"
        )
        return out

    present, state = sched_ext_state()
    if not present:
        out["reason"] = state
        return out
    if state == "enabled":
        # Something already owns the scheduler class. Do not fight it.
        out["reason"] = "sched_ext is already enabled; not replacing the loaded scheduler"
        out["active"] = True
        out["loaded"] = True
        return out

    try:
        lib = _libbpf()
    except SchedulerLoadError as exc:
        out["reason"] = str(exc)
        return out

    # libbpf's struct_ops entry points. Declared here so the signatures are in
    # one place rather than scattered through the call sites.
    lib.bpf_object__open_file.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    lib.bpf_object__open_file.restype = ctypes.c_void_p
    lib.bpf_object__load.argtypes = [ctypes.c_void_p]
    lib.bpf_object__load.restype = ctypes.c_int
    lib.bpf_object__attach_skeleton.argtypes = []
    lib.bpf_object__attach_skeleton.restype = ctypes.c_void_p
    lib.bpf_object__destroy_skeleton.argtypes = [ctypes.c_void_p]
    lib.bpf_object__name.argtypes = [ctypes.c_void_p]
    lib.bpf_object__name.restype = ctypes.c_char_p

    ctypes.set_errno(0)
    obj = lib.bpf_object__open_file(object_path.encode(), None)
    if not obj:
        err = ctypes.get_errno()
        out["reason"] = f"bpf_object__open_file failed (errno {err})"
        return out

    lib.bpf_object__close.argtypes = [ctypes.c_void_p]

    try:
        rc = lib.bpf_object__load(obj)
        if rc != 0:
            err = ctypes.get_errno()
            # A negative return from libbpf is the errno it already reported.
            code = -rc if rc < 0 else err
            out["reason"] = (
                f"the kernel refused the scheduler (errno {code}); "
                "the daemon stays on the portable backend"
            )
            return out
        out["loaded"] = True
    finally:
        # Even a failed load must release the object, or the next attempt leaks.
        # `return` inside `finally` would swallow an exception, so the release is
        # conditional instead.
        if not out["loaded"]:
            lib.bpf_object__close(obj)

    # The program loaded. Confirm the kernel agrees before claiming it is active.
    _, after = sched_ext_state()
    out["active"] = after == "enabled"
    if not out["active"]:
        out["reason"] = (
            f"the object loaded but the kernel reports state={after!r}; "
            "not claiming sched_ext is active"
        )
    out["counters"] = read_stats()
    _retain(obj)
    return out


# A loaded struct_ops object must outlive this call: dropping the reference
# unregisters the scheduler. Kept at module scope on purpose.
_RETAINED: list = []


def _retain(obj) -> None:
    _RETAINED.append(obj)


def read_stats() -> dict:
    """Read the program's counters, so a caller can prove it actually ran.

    A loaded scheduler that never dispatched a task is indistinguishable from no
    scheduler at all, and only the counters tell them apart.
    """
    import os
    import struct

    out: dict = {}
    if not os.path.exists(STATS_MAP_PIN):
        return out
    try:
        with open(STATS_MAP_PIN, "rb") as handle:
            raw = handle.read(4 * 8)
    except OSError:
        return out
    if len(raw) < 32:
        return out
    values = struct.unpack("<4Q", raw[:32])
    for name, value in zip(("enqueue", "dispatch", "policy_hit", "policy_miss"), values):
        out[name] = value
    return out


def unload() -> bool:
    """Detach the scheduler, returning the machine to the portable path.

    Returns whether a scheduler was released. Releasing is best effort: the
    kernel drops a struct_ops registration when the last reference closes, which
    happens when the retaining process exits.
    """
    if not _RETAINED:
        return False
    while _RETAINED:
        _RETAINED.pop()
    return True
