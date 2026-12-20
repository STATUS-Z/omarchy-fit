"""Deterministic replay: any tick can be reconstructed from the log.

The daemon's claim is that its decisions are functions of observed state, not of
ambient timing. That claim is only checkable if a tick can be rebuilt from what
was recorded:

    Replay(t) = Phi^t(B_0, (delta_0, ..., delta_{t-1}))
    R(pi_t)   <=>  |Replay(t) - B_t| <= epsilon

So the daemon appends one record per tick: the inputs it saw and the outputs it
produced. Replay feeds the recorded inputs back through the same transition
function and compares.

The transition is deliberately *not* the whole daemon. Replaying a full tick
would require the kernel feed, and the feed is not reproducible. What is
reproducible is the decision layer: given the same weights, policies, and
deadlines, the same control writes must result. That is the part a reader cares
about, and it is the part a bug would break.

The log is bounded. A replay log that grows without limit is a disk leak in a
daemon that runs for months, and the model only needs the last N ticks to
demonstrate reproducibility.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

import config

LOG_PATH = os.path.join(config.STATE, "ticks.ndjson")
MAX_RECORDS = 4096


@dataclass
class Record:
    """One tick's inputs and outputs, in the shape the transition consumes."""

    tick: int = 0
    weights: dict[str, int] = field(default_factory=dict)
    policies: dict[str, int] = field(default_factory=dict)
    tau_ns: int = 0
    writes: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "tick": self.tick,
            "weights": dict(self.weights),
            "policies": dict(self.policies),
            "tau_ns": self.tau_ns,
            "writes": dict(self.writes),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Record":
        return cls(
            tick=int(raw.get("tick", 0)),
            weights={str(k): int(v) for k, v in (raw.get("weights") or {}).items()},
            policies={str(k): int(v) for k, v in (raw.get("policies") or {}).items()},
            tau_ns=int(raw.get("tau_ns", 0)),
            writes={str(k): int(v) for k, v in (raw.get("writes") or {}).items()},
        )


def transition(record: Record) -> dict[str, int]:
    """`Phi`: the control writes a record implies.

    This mirrors what `execution.py` and `policy.py` do — each class weight is
    scaled by its policy multiplier, clamped to the cgroup range — and nothing
    else. If the daemon's real write path changes, this must change with it, and
    `verify_full.py`'s replay row is what catches the divergence.
    """
    import policy

    out: dict[str, int] = {}
    for cgroup, weight in record.weights.items():
        policy_id = record.policies.get(cgroup)
        if policy_id is None:
            out[cgroup] = int(weight)
        else:
            out[cgroup] = policy.effective_weight(int(weight), int(policy_id))
    return out


def append(record: Record, path: str = LOG_PATH) -> bool:
    """Append one record, trimming the log when it exceeds its bound.

    Returns whether the append succeeded. A failure is reported rather than
    raised: the tick loop must not stop because the replay log is unwritable.
    """
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.as_dict(), sort_keys=True) + "\n")
    except OSError:
        return False

    _trim(path)
    return True


def _trim(path: str) -> None:
    """Keep the log bounded by rewriting it when it grows past the cap.

    Rewriting the whole file is O(n) and happens once per `MAX_RECORDS` ticks, so
    the amortised cost is one line of I/O per tick. A rotating pair of files
    would be cheaper but would make "replay the last N ticks" span two files for
    no benefit at this size.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return
    if len(lines) <= MAX_RECORDS:
        return
    keep = lines[-MAX_RECORDS // 2:]
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.writelines(keep)
        os.replace(tmp, path)
    except OSError:
        pass


def load(path: str = LOG_PATH) -> list[Record]:
    """Every readable record, skipping malformed lines rather than failing.

    A truncated final line is the normal consequence of a crash mid-append, so it
    is not an error; a log where *every* line is malformed is, and the caller sees
    an empty list and can say so.
    """
    records: list[Record] = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(Record.from_dict(json.loads(line)))
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
    except OSError:
        return []
    return records


@dataclass
class ReplayResult:
    """Whether a tick reconstructed, and by how much it differed."""

    ok: bool
    tick: int = 0
    compared: int = 0
    mismatches: list[str] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "tick": self.tick,
            "compared": self.compared,
            "mismatches": self.mismatches[:4],
            "reason": self.reason,
        }


def replay(record: Record, epsilon: float = config.REPLAY_EPSILON) -> ReplayResult:
    """Rebuild one tick and compare against what was recorded.

    A record with no recorded writes cannot be replayed: the transition produces
    a value but there is nothing to compare it against, and reporting that as a
    match would be the silent default this repository forbids.
    """
    if not record.writes:
        return ReplayResult(
            ok=False, tick=record.tick,
            reason=(
                "the record has no writes; a replay with nothing to compare "
                "against cannot prove reproducibility"
            ),
        )

    expected = transition(record)
    mismatches: list[str] = []
    for cgroup, want in record.writes.items():
        got = expected.get(cgroup)
        if got is None:
            mismatches.append(f"{cgroup}: recorded {want}, transition produced nothing")
            continue
        if abs(got - want) > epsilon:
            mismatches.append(f"{cgroup}: recorded {want}, replay produced {got}")

    return ReplayResult(
        ok=not mismatches,
        tick=record.tick,
        compared=len(record.writes),
        mismatches=mismatches,
        reason="" if not mismatches else f"{len(mismatches)} fields diverged",
    )


def replay_all(records: list[Record] | None = None,
               path: str = LOG_PATH) -> dict:
    """Replay every recorded tick and summarise."""
    records = records if records is not None else load(path)
    if not records:
        return {
            "ok": False,
            "ticks": 0,
            "reason": f"no tick records at {path}; the daemon has not written one",
        }

    results = [replay(record) for record in records]
    bad = [r for r in results if not r.ok]
    return {
        "ok": not bad,
        "ticks": len(results),
        "compared": sum(r.compared for r in results),
        "failed": len(bad),
        "first_failure": bad[0].as_dict() if bad else None,
    }


def probe() -> dict:
    """What a replay would have to work with."""
    records = load()
    return {
        "path": LOG_PATH,
        "records": len(records),
        "max_records": MAX_RECORDS,
        "replayable": bool(records and records[-1].writes),
    }
