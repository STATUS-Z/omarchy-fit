"""The upgrade bracket: what happens to measured state across a package transaction.

Omarchy routes every system mutation through a PID 1 scope via `systemd-run
--scope`, precisely because upgrading systemd reexecs both the system manager and
every user manager mid-transaction. A `pacman` left inside a user-session scope
can be SIGKILLed by that reexec and abandon the transaction halfway. So the
bracket is not a nicety; it is the difference between a completed upgrade and a
half-written package database.

The bracket:

    U : B_{t-} x U_t -> B_{t+}
    B_{t+} = Psi_U(B_{t-}, U_t)
    <B>_U  = (Pre(U), B, Post(U))
    Pre(U)  = snapshot(B) and pause(induction) and write(tx.json)
    Post(U) = resume(induction) and reattach(BPF) and reload(config)

This module is the state machine. It does not run `pacman`, does not write to
`/usr`, and never takes a lock it does not own: it *reads* `/var/lib/pacman/db.lck`
to know a transaction is in flight, and it refuses to bracket a transaction it did
not observe starting.

The six hard invariants, checked by `verify_upgrade.py`:

    I1  schema(B_{t+}) = schema(daemon)
    I2  for all p in BPF: attached(p, t+)
    I3  service(omarchy-fit, t+) = active
    I4  state_path not in {/usr, /etc/omarchy, ~/.config/omarchy}
    I5  hook_owner = /etc/pacman.d/hooks
    I6  kernel_skew(t-, t+) implies Reload(BPF, sched_ext, monitor)

Recovery is the part that matters most. Pacman **skips post-transaction hooks when
the transaction fails**, so a failed upgrade leaves the plane paused with a tx
record on disk and no post-hook to resume it:

    not Post(U) implies Recover(B) = Watchdog(B_{t-}, U_t)

The watchdog runs in the daemon's tick, not in a timer, so recovery happens on the
next tick rather than at the next boot.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

import config

# The bracket's phases. `IDLE` is the normal state; a transaction moves through
# `PRE` to `POST`, or from `PRE` to `RECOVERED` when the watchdog intervenes.
IDLE = "idle"
PRE = "pre"
POST = "post"
RECOVERED = "recovered"
FAILED = "failed"


@dataclass
class Transaction:
    """One bracketed package transaction."""

    txid: str = ""
    started: float = 0.0
    finished: float = 0.0
    phase: str = IDLE
    kernel_before: str = ""
    kernel_after: str = ""
    snapshot: str = ""
    schema: int = config.STATE_SCHEMA
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "txid": self.txid,
            "started": self.started,
            "finished": self.finished,
            "phase": self.phase,
            "kernel_before": self.kernel_before,
            "kernel_after": self.kernel_after,
            "snapshot": self.snapshot,
            "schema": self.schema,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Transaction":
        return cls(
            txid=str(raw.get("txid", "")),
            started=float(raw.get("started", 0.0)),
            finished=float(raw.get("finished", 0.0)),
            phase=str(raw.get("phase", IDLE)),
            kernel_before=str(raw.get("kernel_before", "")),
            kernel_after=str(raw.get("kernel_after", "")),
            snapshot=str(raw.get("snapshot", "")),
            schema=int(raw.get("schema", config.STATE_SCHEMA)),
            reason=str(raw.get("reason", "")),
        )

    def kernel_skew(self) -> bool:
        """`I6`'s premise: did the kernel change across the bracket?"""
        return bool(
            self.kernel_before
            and self.kernel_after
            and self.kernel_before != self.kernel_after
        )


def kernel_release() -> str:
    """The running kernel's release string, which is what skew is measured on."""
    try:
        return os.uname().release
    except OSError:
        return ""


def _write_json(path: str, payload: dict) -> tuple[bool, str]:
    """Write atomically, creating the directory. Returns `(ok, problem)`."""
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
        return True, ""
    except OSError as exc:
        return False, f"could not write {path}: {exc}"


def _read_json(path: str) -> tuple[dict | None, str]:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle), ""
    except FileNotFoundError:
        return None, f"{path} does not exist"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"could not read {path}: {exc}"


def transaction_active() -> tuple[bool, str]:
    """Whether pacman is mid-transaction, by its own lock.

    Read-only on purpose. Taking the pacman lock would deadlock the very upgrade
    this bracket exists to protect, and writing it would corrupt the package
    database. The lock's existence is the signal; its contents are not ours.
    """
    if os.path.exists(config.PACMAN_LOCK):
        return True, f"{config.PACMAN_LOCK} is held"
    return False, f"{config.PACMAN_LOCK} is not held"


def current() -> tuple[Transaction | None, str]:
    """The in-flight or last transaction record."""
    raw, problem = _read_json(config.TX_RECORD)
    if raw is None:
        return None, problem
    return Transaction.from_dict(raw), ""


def pre(txid: str = "", snapshot_path: str = "") -> tuple[bool, str]:
    """`Pre(U)`: record the transaction and snapshot the state.

    Called by the pre-transaction hook. It writes the record *before* pausing, so
    a crash between the two leaves a record the watchdog can find rather than a
    paused daemon with no explanation.
    """
    txid = txid or time.strftime("%Y%m%dT%H%M%S")
    record = Transaction(
        txid=txid,
        started=time.time(),
        phase=PRE,
        kernel_before=kernel_release(),
        snapshot=snapshot_path,
        schema=config.STATE_SCHEMA,
    )

    ok, problem = _write_json(config.TX_RECORD, record.as_dict())
    if not ok:
        return False, problem

    # The snapshot is written by upgrade_state; a failure there is reported but
    # does not undo the record, because a recorded transaction with no snapshot
    # is recoverable while an unrecorded one is not.
    try:
        import upgrade_state

        snap_ok, snap_problem = upgrade_state.snapshot(txid)
        if not snap_ok:
            return True, f"transaction recorded, but the snapshot failed: {snap_problem}"
        record.snapshot = upgrade_state.snapshot_path(txid)
        _write_json(config.TX_RECORD, record.as_dict())
    except Exception as exc:  # noqa: BLE001 - record, never lose the transaction
        return True, f"transaction recorded, but snapshotting raised: {type(exc).__name__}: {exc}"

    return True, f"transaction {txid} recorded and snapshotted"


def post(txid: str = "") -> tuple[bool, str]:
    """`Post(U)`: close the bracket and report whether the kernel moved.

    The post-hook calls this, then reloads the daemon. When the kernel changed
    across the bracket the caller must reattach BPF, which `verify_upgrade.py`
    checks as `I6`.
    """
    record, problem = current()
    if record is None:
        # A post-hook with no record means the pre-hook never ran, which happens
        # when the hook was installed mid-transaction or when pacman was invoked
        # with --no-hooks. Recording that is better than silently succeeding.
        return False, f"no transaction record to close: {problem}"

    if txid and record.txid != txid:
        return False, (
            f"transaction record is {record.txid!r}, not {txid!r}; "
            "refusing to close a transaction this hook did not open"
        )

    record.finished = time.time()
    record.phase = POST
    record.kernel_after = kernel_release()

    ok, write_problem = _write_json(config.TX_RECORD, record.as_dict())
    if not ok:
        return False, write_problem

    skew = record.kernel_skew()
    return True, (
        f"transaction {record.txid} closed; kernel "
        + (
            f"changed {record.kernel_before} -> {record.kernel_after}, "
            "BPF reattachment required"
            if skew
            else f"unchanged at {record.kernel_after}"
        )
    )


def recover(force: bool = False) -> tuple[bool, str]:
    """`Recover(B)`: restore the pre-state when the post-hook never ran.

    Pacman skips post-transaction hooks on failure, so a transaction left in
    `PRE` is the normal outcome of a failed upgrade. The watchdog calls this on
    every tick; it is cheap when there is nothing to do.

    `force` closes a `PRE` record regardless of how old it is. Without it, a
    record is only recovered once the pacman lock is gone — which is the signal
    that the transaction ended, successfully or not.
    """
    record, problem = current()
    if record is None:
        return False, f"nothing to recover: {problem}"

    if record.phase != PRE:
        return False, f"transaction {record.txid} is in phase {record.phase!r}, not 'pre'"

    active, _why = transaction_active()
    if active and not force:
        # The transaction is still running. Recovering now would resume the plane
        # underneath a pacman that is still writing, which is the exact failure
        # the bracket exists to prevent.
        return False, (
            f"transaction {record.txid} is still active; not recovering under it"
        )

    record.phase = RECOVERED
    record.finished = time.time()
    record.kernel_after = kernel_release()
    record.reason = "post-hook did not run; recovered by watchdog"

    ok, write_problem = _write_json(config.TX_RECORD, record.as_dict())
    if not ok:
        return False, write_problem

    # Restore from the snapshot when one exists. A missing snapshot is reported,
    # because recovering without the recorded pre-state means the plane resumes
    # from whatever is on disk, which may be the post-transaction schema.
    try:
        import upgrade_state

        restored, restore_problem = upgrade_state.restore(record.txid)
        if not restored:
            return True, (
                f"transaction {record.txid} marked recovered, but the state was "
                f"not restored: {restore_problem}"
            )
    except Exception as exc:  # noqa: BLE001
        return True, (
            f"transaction {record.txid} marked recovered, but restoring raised: "
            f"{type(exc).__name__}: {exc}"
        )

    return True, f"transaction {record.txid} recovered from its snapshot"


def pause() -> tuple[bool, str]:
    """Stop induction for the duration of a transaction.

    Induction perturbs the machine on purpose. Running it while pacman is
    unpacking packages would make the upgrade slower and the measurement
    meaningless, and on a memory-tight machine it would contribute to the OOM
    that kills the transaction.

    The pause is a file, not a signal: the hook runs as root in a PID 1 scope and
    must not depend on the daemon being alive to receive anything.
    """
    path = os.path.join(config.UPGRADE_STATE, "paused")
    try:
        os.makedirs(config.UPGRADE_STATE, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
        return True, f"induction paused via {path}"
    except OSError as exc:
        return False, f"could not write {path}: {exc}"


def resume() -> tuple[bool, str]:
    """Allow induction again, after a transaction."""
    path = os.path.join(config.UPGRADE_STATE, "paused")
    try:
        os.unlink(path)
        return True, f"induction resumed; removed {path}"
    except FileNotFoundError:
        return True, "induction was not paused"
    except OSError as exc:
        return False, f"could not remove {path}: {exc}"


def paused() -> bool:
    return os.path.exists(os.path.join(config.UPGRADE_STATE, "paused"))


def bracket_state() -> dict:
    """The `upgrade_state` field the bundle carries.

    Everything a reader needs to tell "no upgrade has happened" from "an upgrade
    is in flight" from "an upgrade failed and was recovered".
    """
    record, problem = current()
    active, lock_reason = transaction_active()
    out = {
        "phase": record.phase if record else IDLE,
        "txid": record.txid if record else "",
        "paused": paused(),
        "pacman_active": active,
        "pacman_lock": lock_reason,
        "schema": config.STATE_SCHEMA,
        "kernel": kernel_release(),
        "skew": False,
        "reloaded": False,
        "reason": problem if record is None else "",
    }
    if record is not None:
        out["skew"] = record.kernel_skew()
        # `reloaded` is true once the post-hook closed a skewed transaction: the
        # hook reloads the daemon, which reattaches BPF at startup.
        out["reloaded"] = bool(record.phase == POST and record.kernel_skew())
        out["kernel_before"] = record.kernel_before
        out["kernel_after"] = record.kernel_after
    return out


def probe() -> dict:
    """What the bracket would do here, without doing it."""
    active, lock_reason = transaction_active()
    hook_dir = config.HOOK_DIR
    hooks = []
    try:
        hooks = sorted(
            name for name in os.listdir(hook_dir)
            if "omarchy-fit" in name and name.endswith(".hook")
        )
    except OSError:
        hooks = []

    return {
        "hook_dir": hook_dir,
        "hooks": hooks,
        "pacman_active": active,
        "pacman_lock": lock_reason,
        "paused": paused(),
        "state_dir": config.UPGRADE_STATE,
        "schema": config.STATE_SCHEMA,
        "kernel": kernel_release(),
    }
