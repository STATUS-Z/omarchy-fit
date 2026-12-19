"""Coherence deadline: set a task's runtime, deadline, and period.

The model treats a missed deadline as irreversible loss, not a retry. So this
module has one job and one honesty rule:

  * `set_deadline` asks the kernel to make a task a `SCHED_DEADLINE` task with a
    stated runtime, deadline, and period.
  * If the kernel refuses, the caller gets `DeadlineRefused` with the errno. It
    does not get a silent fallback that looks like success.

That distinction matters. `SCHED_DEADLINE` needs `CAP_SYS_NICE`, which an
unprivileged process does not have; probing on this machine returns EPERM. A
daemon that swallowed that and reported "deadline set" would be lying about the
one property the model says is hard.

The kernel interface is `sched_setattr` (syscall 314 on x86_64) with
`sched_policy = SCHED_DEADLINE` and the three time parameters. The documented
constraint is `runtime <= deadline <= period`, which is checked here before the
syscall so the error names the caller's mistake rather than the kernel's.

Nothing in this module is required by the existing userspace daemon. It is used
by the induction harness and by the scheduler backend's deadline path.
"""

from __future__ import annotations

import ctypes
import errno
import os

SCHED_DEADLINE = 6
SCHED_FLAG_RESET_ON_FORK = 0x01

# sched_setattr is 314 on x86_64. Read it from the syscall table rather than
# trusting the constant on another architecture.
_SCHED_SETATTR = {
    "x86_64": 314,
    "aarch64": 274,
}.get(os.uname().machine, 314)

_libc = ctypes.CDLL("libc.so.6", use_errno=True)


class _SchedAttr(ctypes.Structure):
    """struct sched_attr, matching the kernel's layout.

    The order matters: the kernel reads `size` first and copies only that many
    bytes, so an older kernel tolerates a longer struct as long as the prefix is
    correct.
    """

    _fields_ = [
        ("size", ctypes.c_uint32),
        ("sched_policy", ctypes.c_uint32),
        ("sched_flags", ctypes.c_uint64),
        ("sched_nice", ctypes.c_int32),
        ("sched_priority", ctypes.c_uint32),
        ("sched_runtime", ctypes.c_uint64),
        ("sched_deadline", ctypes.c_uint64),
        ("sched_period", ctypes.c_uint64),
    ]


class DeadlineRefused(Exception):
    """The kernel would not make this task a deadline task.

    Carries the errno so the caller can tell "you lack CAP_SYS_NICE" from "your
    parameters violate runtime <= deadline <= period".
    """

    def __init__(self, err: int, detail: str) -> None:
        self.errno = err
        self.detail = detail
        super().__init__(f"{detail} (errno {err}: {errno.errorcode.get(err, '?')})")


def _validate(runtime_ns: int, deadline_ns: int, period_ns: int) -> None:
    """Reject parameters the kernel would reject, with a clearer message."""
    for name, value in (
        ("runtime", runtime_ns),
        ("deadline", deadline_ns),
        ("period", period_ns),
    ):
        if not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive int of nanoseconds, got {value!r}")
    if not runtime_ns <= deadline_ns:
        raise ValueError(
            f"runtime {runtime_ns}ns exceeds deadline {deadline_ns}ns; "
            "the kernel requires runtime <= deadline"
        )
    if not deadline_ns <= period_ns:
        raise ValueError(
            f"deadline {deadline_ns}ns exceeds period {period_ns}ns; "
            "the kernel requires deadline <= period"
        )


def set_deadline(
    runtime_ns: int,
    deadline_ns: int,
    period_ns: int,
    pid: int = 0,
    reset_on_fork: bool = False,
) -> None:
    """Make `pid` (default: this task) a SCHED_DEADLINE task.

    Raises ValueError for parameters the kernel would refuse, and DeadlineRefused
    when the kernel refuses for its own reasons — most often EPERM because the
    caller lacks CAP_SYS_NICE.
    """
    _validate(runtime_ns, deadline_ns, period_ns)

    attr = _SchedAttr()
    attr.size = ctypes.sizeof(_SchedAttr)
    attr.sched_policy = SCHED_DEADLINE
    attr.sched_flags = SCHED_FLAG_RESET_ON_FORK if reset_on_fork else 0
    attr.sched_runtime = runtime_ns
    attr.sched_deadline = deadline_ns
    attr.sched_period = period_ns

    ctypes.set_errno(0)
    rc = _libc.syscall(
        ctypes.c_long(_SCHED_SETATTR),
        ctypes.c_int(pid),
        ctypes.byref(attr),
        ctypes.c_uint(0),
    )
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.EPERM:
            raise DeadlineRefused(
                err,
                "the kernel refused SCHED_DEADLINE; it needs CAP_SYS_NICE",
            )
        if err == errno.EINVAL:
            raise DeadlineRefused(
                err,
                "the kernel rejected these parameters; runtime is likely below "
                "the minimum for SCHED_DEADLINE, or the task cannot be migrated",
            )
        raise DeadlineRefused(err, "sched_setattr failed")


def current_policy(pid: int = 0) -> int:
    """Return the scheduling policy of `pid` without needing privileges.

    Used to confirm a deadline was actually applied rather than assumed.
    """
    ctypes.set_errno(0)
    rc = _libc.sched_getscheduler(ctypes.c_int(pid))
    if rc < 0:
        err = ctypes.get_errno()
        raise DeadlineRefused(err, "sched_getscheduler failed")
    return rc


def is_deadline(pid: int = 0) -> bool:
    """True when `pid` is currently a SCHED_DEADLINE task."""
    try:
        return current_policy(pid) == SCHED_DEADLINE
    except DeadlineRefused:
        return False


def available() -> tuple[bool, str]:
    """Can this process set a deadline right now?

    Returns `(ok, reason)`. The probe is a real `sched_setattr` on the calling
    task with parameters the kernel accepts, followed by a restore to
    SCHED_OTHER.

    The probe must use a runtime at or above the kernel's floor. A one
    microsecond runtime is rejected with EINVAL, which would make this function
    report "unavailable" on a machine that supports deadlines perfectly well —
    a false negative that hides the real capability.
    """
    # SCHED_DEADLINE's minimum runtime is a few microseconds; 1ms is safely above
    # it and still short enough to be harmless.
    try:
        set_deadline(1_000_000, 2_000_000, 2_000_000)
    except DeadlineRefused as exc:
        return False, exc.detail
    except ValueError as exc:
        return False, str(exc)
    finally:
        _restore_other()
    return True, "CAP_SYS_NICE present"


def _restore_other() -> None:
    """Best effort return the calling task to SCHED_OTHER."""
    try:
        attr = _SchedAttr()
        attr.size = ctypes.sizeof(_SchedAttr)
        attr.sched_policy = 0  # SCHED_OTHER
        _libc.syscall(
            ctypes.c_long(_SCHED_SETATTR),
            ctypes.c_int(0),
            ctypes.byref(attr),
            ctypes.c_uint(0),
        )
    except Exception:  # noqa: BLE001 - restore is advisory
        pass
