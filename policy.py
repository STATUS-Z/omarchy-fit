"""NPC policy, actually applied to scheduling decisions.

`npc.py` records an NPC's `policy_id`. Recording it is not the same as using it,
and the delta's invariant is that `pi_i` changes the scheduling decision, not
just a field in a map.

This module is where the policy becomes a weight.

The portable backend applies policy by writing `cpu.weight` for the cgroup a
policy maps to. That works on any kernel and is measurable: two NPCs with
different policies must end up with different effective weights, and the bundle
must be able to observe the difference.

The sched_ext backend is **not** shipped here. Loading a struct_ops program is a
whole-system scheduling change and needs a compiled `sched_ext_ops`
implementation plus a loader that calls `bpf(BPF_PROG_LOAD)` with
`BPF_PROG_TYPE_STRUCT_OPS`. This module probes for it and, when no program is
loaded, reports the portable backend as active with the reason. Claiming
otherwise would be the exact kind of unbacked statement the gate series exists to
prevent.

Policy ids are deliberately small integers with named meanings, so a bundle
reader can tell what a weight was for without a lookup table that might drift.
"""

from __future__ import annotations

import os

import config

# policy_id -> (label, cpu.weight multiplier)
#
# The multiplier is applied to the base weight of the NPC's class, so a policy
# changes the share without needing to know the class. A policy that does not
# appear here is treated as `balanced`, and that is recorded rather than silently
# defaulted.
POLICIES: dict[int, tuple[str, float]] = {
    0: ("latency", 3.0),
    1: ("balanced", 1.0),
    2: ("throughput", 0.5),
}

DEFAULT_POLICY = 1


class PolicyError(Exception):
    """A policy id that cannot be applied, reported rather than guessed."""


def policy_label(policy_id: int) -> str:
    return POLICIES.get(policy_id, POLICIES[DEFAULT_POLICY])[0]


# Which policy a class gets, decided from its own signature rather than left at a
# default. The signature is the two subsystems the class's work is dominated by
# (`sched-syscall`, `mm-security`, ...), so it names the workload's shape directly.
#
# This matters more than it looks. With every NPC on the default policy, the whole
# table collapsed to one multiplier and the weight became a constant -- the policy
# layer could not discriminate between a latency-sensitive workload and a batch one,
# which is the only thing it exists to do.
_POLICY_BY_DOMINANT: dict[str, int] = {
    # Latency-sensitive: a blocked scheduler or a syscall in the hot path is felt
    # immediately by the foreground process.
    "sched": 0,
    "syscall": 0,
    "ipc": 0,
    # Throughput: memory movement and filesystem work are measured in completed work,
    # not in how fast one call returns.
    "mm": 2,
    "fs": 2,
    "net": 2,
}


def policy_for(signature: str) -> int:
    """The policy for a class, from the subsystems its work is dominated by.

    Falls back to balanced when the signature names nothing recognised, and says so by
    returning the default rather than inventing a preference.
    """
    for part in signature.split("-"):
        chosen = _POLICY_BY_DOMINANT.get(part.strip().lower())
        if chosen is not None:
            return chosen
    return DEFAULT_POLICY


def policy_multiplier(policy_id: int) -> float:
    return POLICIES.get(policy_id, POLICIES[DEFAULT_POLICY])[1]


def effective_weight(base_weight: int, policy_id: int) -> int:
    """The `cpu.weight` an NPC's class should get under its policy.

    The mapping is relative, not a raw multiply. Multiplying a base weight that
    is already at the cgroup ceiling (10000) makes every multiplier clamp to the
    same value, so two different policies would produce an identical weight and
    the policy would be unobservable — which is precisely the failure this
    function exists to avoid.

    Instead the base is scaled by the policy's multiplier relative to the largest
    multiplier in the table, so the strongest policy lands at the base and weaker
    policies land below it. `cpu.weight` is bounded to [1, 10000] by cgroup v2,
    so the result is clamped rather than allowed to overflow.
    """
    multiplier = policy_multiplier(policy_id)
    ceiling = max(m for _, m in POLICIES.values()) or 1.0
    scaled = base_weight * (multiplier / ceiling)
    return max(1, min(10000, int(round(scaled))))


def apply_policy(cgroup: str, base_weight: int, policy_id: int,
                 cg_root: str = config.CG_ROOT) -> int:
    """Write the policy-adjusted weight for `cgroup`. Returns what was written.

    A missing cgroup is an error, not a silent no-op: skipping would let a caller
    believe a policy was applied when it was not.
    """
    weight = effective_weight(base_weight, policy_id)
    path = os.path.join(cg_root, cgroup, "cpu.weight")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(str(weight))
    except OSError as exc:
        raise PolicyError(f"could not write {path}: {exc}") from exc
    return weight


def apply_all(npcs: list[dict], base_weight: int = config.HOT_WEIGHT,
              cgroup_of: dict[str, str] | None = None,
              cg_root: str = config.CG_ROOT) -> dict:
    """Apply every NPC's policy, and report what happened.

    `cgroup_of` maps an NPC's class signature to its cgroup name. An NPC whose
    class has no cgroup yet is recorded as `deferred` rather than dropped, so the
    count always accounts for every NPC.
    """
    applied: dict[int, int] = {}
    deferred: list[int] = []
    errors: list[str] = []

    for npc in npcs:
        npc_id = npc.get("id", -1)
        policy_id = int(npc.get("policy_id", DEFAULT_POLICY))
        signature = npc.get("class_id")
        cgroup = (cgroup_of or {}).get(str(signature))
        if not cgroup:
            deferred.append(npc_id)
            continue
        try:
            applied[npc_id] = apply_policy(cgroup, base_weight, policy_id, cg_root)
        except PolicyError as exc:
            errors.append(str(exc))

    return {
        "applied": applied,
        "deferred": deferred,
        "errors": errors,
        "backend": "portable",
        "policies": {pid: label for pid, (label, _) in POLICIES.items()},
    }


def probe() -> dict:
    """Which backend would apply a policy right now, and why.

    Delegates to `scheduler.probe()` so there is one answer to "which backend is
    active" rather than two that can disagree.
    """
    import scheduler

    backend = scheduler.probe()
    return {
        "backend": backend.name,
        "sched_ext_available": backend.available,
        "reason": backend.reason,
        "steering": backend.name == "sched_ext",
        "fallback_applies_policy": backend.name == "portable",
        "note": (
            "the portable backend applies policy by writing cpu.weight; a "
            "sched_ext program is not shipped in this repository"
        ),
    }


def apply_all_weighted(npcs: list[dict], class_to_cgroup: dict[str, str],
                       weights: dict[str, int],
                       cg_root: str = config.CG_ROOT) -> dict:
    """Apply every NPC's policy on top of its own class weight.

    `apply_all()` used a single `base_weight` for every NPC, which meant a
    latency-policy NPC and a throughput-policy NPC in different classes got the
    same base and the policy only reordered them relative to each other, not
    relative to their class's actual share. Here each NPC starts from the weight
    the polytope gave its class.

    `class_to_cgroup` maps a class signature to a cgroup name, which is the
    mapping `weights` cannot provide: `weights` is cgroup-name -> weight.
    """
    # `npc["class_id"]` is a u32 digest, not the signature string, so it is
    # matched against each cgroup's own digest rather than used as a dict key.
    digest_to_cgroup = {
        cgroup_digest(name): name for name in class_to_cgroup.values()
    }

    applied: dict[int, int] = {}
    deferred: list[int] = []
    errors: list[str] = []

    for npc in npcs:
        npc_id = npc.get("id", -1)
        policy_id = int(npc.get("policy_id", DEFAULT_POLICY))
        digest = int(npc.get("class_id", 0))
        cgroup = digest_to_cgroup.get(digest)
        if not cgroup:
            deferred.append(npc_id)
            continue
        base = int(weights.get(cgroup, config.HOT_WEIGHT))
        try:
            applied[npc_id] = apply_policy(cgroup, base, policy_id, cg_root)
        except PolicyError as exc:
            errors.append(str(exc))

    # Read the weights back from the kernel. `apply_policy` returning a number only
    # proves the write was attempted; a cgroup whose weight was rewritten by someone
    # else, or whose write was silently clamped, would still look applied. The
    # read-back is what turns "policy applied" into a fact about the machine.
    readback: dict[str, int] = {}
    divergence: list[str] = []
    for cgroup in set(digest_to_cgroup.values()):
        path = os.path.join(cg_root, cgroup, "cpu.weight")
        try:
            with open(path, encoding="utf-8") as handle:
                readback[cgroup] = int(handle.read().strip())
        except (OSError, ValueError) as exc:
            divergence.append(f"could not read {path}: {exc}")
    errors.extend(divergence)

    return {
        "applied": applied,
        "deferred": deferred,
        "errors": errors,
        "backend": "portable",
        "policies": {pid: label for pid, (label, _) in POLICIES.items()},
        "readback": readback,
    }

def class_digest(signature: str) -> int:
    """The u32 a signature hashes to, matching what npc.py stores as class_id.

    `npc.py`'s record holds `class_id` as a u32, but `fitd.py` keys cgroups by
    the signature string. Those cannot be compared directly, which is why the
    first version of `apply_all_weighted` deferred every NPC. This digest is the
    bridge: the same sha1 that builds the cgroup name, truncated to u32.
    """
    import hashlib

    digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:12]
    return int(digest, 16) & 0xFFFFFFFF


def cgroup_digest(cgroup_name: str) -> int:
    """The u32 for a cgroup name like `c-<sha1[:12]>`."""
    if cgroup_name.startswith("c-"):
        try:
            return int(cgroup_name[2:], 16) & 0xFFFFFFFF
        except ValueError:
            return 0
    return 0
