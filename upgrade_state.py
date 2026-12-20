"""State schema versioning, snapshots, and migration across an upgrade.

Snapper rollback restores the root subvolume but leaves per-user state under home
intact, so migration markers can be stale after a rollback. A daemon that trusted
them would read a bundle written by an older version and misread it — silently,
because the fields it does not know about look like fields that were never
written.

The compatibility rule:

    Compatible(d, s) <=> schema(d) = schema(s) or migrate(s, schema(d))
    migrate : State_v -> State_{v+1}
    Refuse_skew = 1 <=> not Compatible(d, s)

`migrate` is deliberately one step at a time. A jump from v1 to v5 with no v2-v4
migrations is refused rather than guessed, because the guess would have to invent
what changed in three versions nobody wrote down.

Snapshots live under `/var/lib/omarchy-fit/upgrade/<txid>.json`. That path is
outside `/usr`, `/etc/omarchy`, and `~/.config/omarchy` — invariant I4 — so an
Omarchy package update cannot overwrite the record it is supposed to preserve.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

import config

# One migration per version step. Each takes the previous document and returns
# the next. A missing entry is a refused migration, not a no-op: silently passing
# an unknown version through is how a field disappears.
MIGRATIONS: dict[int, "callable"] = {}


def migration(from_version: int):
    """Register a `State_v -> State_{v+1}` migration."""
    def register(fn):
        MIGRATIONS[from_version] = fn
        return fn
    return register


@migration(1)
def _v1_to_v2(doc: dict) -> dict:
    """v1 -> v2: the composition layer's fields.

    A v1 bundle has no alignment distribution, no per-class energy, no failure
    modes, and no self-overhead. None of those can be invented for a document
    written before they existed, so each is set to an explicit `None` rather than
    a zero: a reader can then tell "not measured" from "measured as zero".
    """
    out = dict(doc)
    out["schema_version"] = 2
    out.setdefault("alignment_distribution", None)
    out.setdefault("energy_per_class", None)
    out.setdefault("active_failure_modes", None)
    out.setdefault("self_overhead", None)
    return out


def snapshot_path(txid: str) -> str:
    return os.path.join(config.UPGRADE_STATE, f"{txid}.json")


def snapshot(txid: str, bundle_path: str = "") -> tuple[bool, str]:
    """Copy the current bundle to the upgrade snapshot for `txid`.

    The copy is a read of `bundle.json` and a write under the upgrade state. It
    does not touch the daemon, which keeps writing to its own bundle throughout —
    a snapshot taken while the daemon runs is a snapshot of one tick, and that is
    exactly what `B_{t-}` means.
    """
    source = bundle_path or config.BUNDLE
    try:
        with open(source, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return False, f"{source} does not exist; there is no state to snapshot"
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"could not read {source}: {exc}"

    target = snapshot_path(txid)
    try:
        os.makedirs(config.UPGRADE_STATE, exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, target)
    except OSError as exc:
        return False, f"could not write {target}: {exc}"

    return True, f"snapshot written to {target}"


def read_snapshot(txid: str) -> tuple[dict | None, str]:
    path = snapshot_path(txid)
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle), ""
    except FileNotFoundError:
        return None, f"no snapshot for transaction {txid} at {path}"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"could not read {path}: {exc}"


def compatible(found: int | None, expected: int | None = None) -> tuple[bool, str]:
    """`Compatible(d, s)`: same schema, or a migration path that exists.

    A document with no `schema_version` at all is treated as v0, which is the
    version before the field existed. It is migratable only if a v0 migration is
    registered, and none is: a document that predates versioning cannot be
    reliably interpreted, so refusing is the honest answer.
    """
    expected = config.STATE_SCHEMA if expected is None else expected
    if found is None:
        return False, (
            "the document has no schema_version; a pre-versioning document "
            "cannot be reliably interpreted"
        )
    if found == expected:
        return True, f"schema {found} matches"

    if found > expected:
        return False, (
            f"document schema {found} is newer than this daemon's {expected}; "
            "an older daemon must not read a newer document"
        )

    version = found
    steps = []
    while version < expected:
        if version not in MIGRATIONS:
            return False, (
                f"no migration from schema {version} to {version + 1}; "
                f"the path from {found} to {expected} is incomplete"
            )
        steps.append(version)
        version += 1

    return True, f"migratable from {found} to {expected} in {len(steps)} step(s)"


def migrate(doc: dict, expected: int | None = None) -> tuple[dict | None, str]:
    """Bring a document up to the daemon's schema, or refuse.

    Returns the migrated document. The input is not modified, so a failed
    migration cannot leave a half-updated document behind.
    """
    expected = config.STATE_SCHEMA if expected is None else expected
    found = doc.get("schema_version")
    ok, reason = compatible(found, expected)
    if not ok:
        return None, reason

    out = dict(doc)
    version = found
    while version < expected:
        out = MIGRATIONS[version](out)
        version = out.get("schema_version", version + 1)

    return out, f"migrated from {found} to {expected}"


@dataclass
class Restore:
    """The outcome of a recovery restore."""

    ok: bool
    txid: str = ""
    schema: int = 0
    migrated: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "txid": self.txid,
            "schema": self.schema,
            "migrated": self.migrated,
            "reason": self.reason,
        }


def restore(txid: str, bundle_path: str = "") -> tuple[bool, str]:
    """Restore the pre-transaction bundle, migrating it if the schema moved.

    A snapshot from an older daemon is migrated rather than refused, because that
    is the normal case after a rollback: the snapshot is old and the daemon is
    new. A snapshot from a *newer* daemon is refused, because this code cannot
    know what the extra fields mean.
    """
    doc, problem = read_snapshot(txid)
    if doc is None:
        return False, problem

    found = doc.get("schema_version")
    ok, reason = compatible(found)
    if not ok:
        return False, f"snapshot for {txid} is not compatible: {reason}"

    if found != config.STATE_SCHEMA:
        migrated, migrate_problem = migrate(doc)
        if migrated is None:
            return False, f"snapshot for {txid} could not be migrated: {migrate_problem}"
        doc = migrated

    target = bundle_path or config.BUNDLE
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        tmp = target + ".restore"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, target)
    except OSError as exc:
        return False, f"could not restore {target}: {exc}"

    return True, f"restored {txid} to {target} at schema {config.STATE_SCHEMA}"


def probe() -> dict:
    """What is on disk, and what a restore would have to work with."""
    snapshots: list[str] = []
    try:
        snapshots = sorted(
            name for name in os.listdir(config.UPGRADE_STATE)
            if name.endswith(".json")
        )
    except OSError:
        snapshots = []

    return {
        "state_dir": config.UPGRADE_STATE,
        "snapshots": snapshots[-4:],
        "count": len(snapshots),
        "schema": config.STATE_SCHEMA,
        "migrations": sorted(MIGRATIONS),
    }
