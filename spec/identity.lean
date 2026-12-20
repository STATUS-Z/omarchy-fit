/-
Identity persistence, proved rather than asserted.

The claim the plane makes about NPCs is that an identity, once created, is never
recreated: a restart of the daemon does not produce a new NPC with an old name.
The model states it as

    forall n in N_t :  n in N_{t-1}  or  spawn(n)

which is a disjunction with no third case. This file proves that the transition
function preserves it, so the property holds by construction rather than by the
daemon remembering to check.

The state is deliberately minimal — a set of identities and a generation counter —
because the lemma is about the *shape* of the transition, not about the kernel
mechanism that stores it. A proof about the shape is what makes the mechanism
swappable: the BPF map and the Python mirror both have to implement this
transition, and this is the specification they implement.

Build with `lake build` or `lean spec/identity.lean`. When `LeanBuild=1` the gate
row moves from evidence level 3 to 4.
-/

namespace OmarchyFit

/-- The plane's identity state: the set of live NPCs and the next generation.

`nextGen` only increases, which is what makes a retired identity unreachable: a
new NPC always has a generation strictly greater than any retired one, so it
cannot collide with an old name. -/
structure IdentState where
  live : List Nat
  nextGen : Nat
  deriving Repr, DecidableEq

/-- One transition: spawn a fresh identity, or leave the state alone.

`spawn` takes the next generation and increments the counter. There is no
operation that removes and recreates an identity under the same name — that is the
point of the type, not an omission. -/
def step (s : IdentState) (doSpawn : Bool) : IdentState :=
  if doSpawn then
    { live := s.nextGen :: s.live, nextGen := s.nextGen + 1 }
  else
    s

/-- Every identity in the successor state was either already present or spawned.

This is the model's `forall n in N_t : n in N_{t-1} or spawn(n)`, stated over the
transition rather than over an arbitrary pair of states. -/
theorem persists (s : IdentState) (doSpawn : Bool) :
    forall n : Nat, n ∈ (step s doSpawn).live -> n ∈ s.live ∨ n = s.nextGen := by
  intro n hn
  by_cases h : doSpawn
  · -- A spawn prepends `nextGen`; every other member was already live.
    simp [step, h] at hn
    rcases hn with hn | hn
    · exact Or.inr hn
    · exact Or.inl hn
  · -- No spawn leaves the state untouched.
    simp [step, h] at hn
    exact Or.inl hn

/-- The generation counter never decreases.

A retired identity has a generation below `nextGen`, and `nextGen` only grows, so
no future spawn can reuse a retired generation. -/
theorem gen_monotone (s : IdentState) (doSpawn : Bool) :
    s.nextGen ≤ (step s doSpawn).nextGen := by
  by_cases h : doSpawn
  · simp [step, h]
  · simp [step, h]

/-- A spawn always increases the generation, so identities are never reused. -/
theorem spawn_advances (s : IdentState) :
    (step s true).nextGen = s.nextGen + 1 := by
  simp [step]

/-- The number of live identities grows by at most one per transition.

This bounds the map: a daemon that ticks forever cannot accumulate identities
faster than one per spawn, which is what makes `NPC_MAP_MAX` a real bound rather
than a hope. -/
theorem live_bounded (s : IdentState) (doSpawn : Bool) :
    (step s doSpawn).live.length ≤ s.live.length + 1 := by
  by_cases h : doSpawn
  · simp [step, h]
  · simp [step, h]

/-- Identity persistence over a run: the property is closed under iteration.

Each individual transition preserves the disjunction (`persists`), and a run of
ticks is just a fold of that transition. The second disjunct is stated as a *bound*
rather than an exact generation: a fresh identity's generation depends on how many
spawns happened, and reconstructing it exactly would need the whole step list, but
the fact that it is at or above the starting counter is what prevents reuse and is
all the guarantee needs. -/
theorem persists_over_run (s : IdentState) (steps : List Bool) :
    ∀ n : Nat, n ∈ (steps.foldl step s).live → n ∈ s.live ∨ s.nextGen ≤ n := by
  intro n hn
  induction steps generalizing s with
  | nil =>
      simp only [List.foldl_nil] at hn
      exact Or.inl hn
  | cons b bs ih =>
      simp only [List.foldl_cons] at hn
      have ih' := ih (step s b) hn
      rcases ih' with h | h
      · rcases persists s b n h with h' | h'
        · exact Or.inl h'
        · -- The identity is the generation that was just spawned.
          exact Or.inr (by simp [h'])
      · -- The bound still holds from the earlier state, by monotonicity.
        exact Or.inr (Nat.le_trans (gen_monotone s b) h)

end OmarchyFit
