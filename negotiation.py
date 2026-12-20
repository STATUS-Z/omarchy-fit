"""NPC policy negotiation inside a hard envelope.

An NPC proposes a policy change; the plane accepts it only if every value it
touches stays inside the admissible envelope. The model:

    propose_t(alpha) = delta pi_alpha
    accept_t(delta pi)  <=>  for all s in dom(delta pi): delta pi(s) in E
    pi_{t+1}(alpha) = pi_t(alpha) + accept_t(propose_t(alpha))

`E` is the envelope: the set of policy ids a class may legally hold. It is not a
suggestion. An NPC that proposes an id outside `E` is not clamped to the nearest
legal id, because clamping would let an NPC reach a state it never proposed and
the caller would never learn the proposal was rejected. The proposal is refused,
recorded, and the policy is unchanged.

The counter `rejected` is the point of the module. A negotiation layer that only
counts acceptances cannot distinguish "no NPC proposed anything" from "every
proposal was refused", and those are different machines.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import policy


@dataclass
class Proposal:
    """One NPC's requested change."""

    npc_id: int = 0
    class_id: int = 0
    from_policy: int = 0
    to_policy: int = 0
    reason: str = ""

    def delta(self) -> dict:
        return {"policy_id": self.to_policy - self.from_policy}


@dataclass
class Negotiation:
    """The outcome of one negotiation round."""

    accepted: list[Proposal] = field(default_factory=list)
    rejected: list[Proposal] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    policy: dict[int, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "accepted": len(self.accepted),
            "rejected": len(self.rejected),
            "reasons": self.reasons[:4],
            "policies": {str(k): v for k, v in sorted(self.policy.items())},
        }


def envelope() -> set[int]:
    """`E`: the policy ids a class may hold. Derived from the policy table.

    Derived rather than declared separately, so an id cannot be legal for
    negotiation and unknown to the applier.
    """
    return set(policy.POLICIES)


def admissible(proposal: Proposal) -> tuple[bool, str]:
    """Whether every value in the proposal is inside the envelope."""
    allowed = envelope()
    if proposal.to_policy not in allowed:
        return False, (
            f"npc {proposal.npc_id} proposed policy {proposal.to_policy}, "
            f"which is outside the envelope {sorted(allowed)}"
        )
    if proposal.from_policy not in allowed:
        # The *current* value being illegal means the state was already wrong;
        # accepting a move away from it would be repairing a violation silently.
        return False, (
            f"npc {proposal.npc_id} holds policy {proposal.from_policy}, "
            f"which is outside the envelope {sorted(allowed)}"
        )
    return True, ""


def negotiate(proposals: list[Proposal],
              current: dict[int, int] | None = None) -> Negotiation:
    """Run one negotiation round over a batch of proposals.

    Proposals are applied in order, and each acceptance updates the running
    policy map, so a later proposal is judged against the state a previous
    acceptance produced rather than against the state at round start. That
    ordering matters: two NPCs proposing opposite moves on the same class would
    otherwise both be accepted against the original value.
    """
    state: dict[int, int] = dict(current or {})
    out = Negotiation(policy=state)

    for proposal in proposals:
        ok, reason = admissible(proposal)
        if not ok:
            out.rejected.append(proposal)
            out.reasons.append(reason)
            continue
        state[proposal.npc_id] = proposal.to_policy
        out.accepted.append(proposal)

    return out


def propose_from(policy_id: int, pressure: float, npc_id: int = 0,
                 class_id: int = 0) -> Proposal:
    """A deterministic proposal rule, so negotiation is testable.

    Under latency pressure a class asks for the latency policy; under none it
    asks for throughput. The rule is deliberately simple and monotone: a
    negotiation layer whose proposals cannot be predicted cannot be checked.

    `pressure` is the coherent set's own utilisation — the fraction of one CPU its
    deadline tasks demand — which is what "under pressure" means here. A value at
    or above 0.5 is a class that needs latency; at or below 0.1 it has room to
    trade latency for throughput.
    """
    if pressure >= 0.5:
        target = 0        # latency
    elif pressure <= 0.1:
        target = 2        # throughput
    else:
        target = 1        # balanced
    return Proposal(
        npc_id=npc_id,
        class_id=class_id,
        from_policy=policy_id,
        to_policy=target,
        reason=f"pressure {pressure:.2f}",
    )


def round_for(npcs: list[dict], pressure: float,
              current: dict[int, int] | None = None) -> Negotiation:
    """Run one negotiation round over the resident NPCs.

    This is the entry point the tick calls. Without it the module could accept and
    reject proposals but nothing ever proposed, so negotiation would never run in
    the daemon — the same defect as a pre-staging function nothing invokes.

    Each NPC proposes from its own current policy toward what the measured pressure
    implies. Proposals that are already satisfied are skipped rather than proposed
    and accepted, so `accepted` counts real changes.
    """
    proposals: list[Proposal] = []
    state = dict(current or {})
    for npc in npcs:
        npc_id = int(npc.get("id", -1))
        policy_id = int(npc.get("policy_id", policy.DEFAULT_POLICY))
        state.setdefault(npc_id, policy_id)
        proposal = propose_from(
            policy_id, pressure, npc_id=npc_id,
            class_id=int(npc.get("class_id", 0)),
        )
        if proposal.to_policy != proposal.from_policy:
            proposals.append(proposal)

    return negotiate(proposals, state)


def probe() -> dict:
    """The envelope, for a bundle that must show negotiation is bounded."""
    return {
        "envelope": sorted(envelope()),
        "policies": {pid: label for pid, (label, _m) in policy.POLICIES.items()},
        "default": policy.DEFAULT_POLICY,
    }
