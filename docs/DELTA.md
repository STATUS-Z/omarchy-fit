# The delta

What this repository is, what the full bundle adds, and the order in which the
gates have to pass before any of it may be claimed.

## What the current repository is

A userspace configuration daemon. It observes, classifies, projects, and writes
cgroup controls.

- `fitd.py` imports only userspace modules and writes `cpu.weight`,
  `memory.min`, `cgroup.procs`, tracepoint pid filters, and model JSON.
- `config.py` holds the simplex budget, K bounds, probe caps, and predictor
  constants. It has no deadline, no coherence budget, no fabric constants, and
  no NPC map sizing.
- `verify.py` runs under plain Python, touches no kernel interface, and checks
  structural properties: syscall width, simplex membership, partner-count
  bounds, `K(pi)` monotonicity.
- `cgraph.py` **observes** `sched_switch` edges and evicts the weakest partner
  on overflow. Nothing generates edges.

The README says outright that nothing patches the kernel and that the five
properties are not benchmarked. That is accurate, and it stays true until the
gates below produce numbers.

Relative to the full bundle, the current repository covers `C_t` and `P_t`
partially, `F_t` partially, and `G_t` only as an observation. It has no `N_t`,
no `T_t` as a transport fabric, and no `tau_2`.

## What the full delta adds

Each line is one sentence, and each maps to a step below.

**NPCs** add persistent kernel state: an eBPF map keyed by NPC identity, a memory
record that survives daemon restart, a policy field, and an agent-driven edge set
the scheduler consumes rather than merely observes.

**Induction** adds controlled perturbation: the daemon squeezes `cpu.max` and
`memory.max` inside an isolated cgroup, measures latency and deadline misses
under load, and verifies that the configured structure holds behaviorally, not
just structurally.

**The coherence deadline** adds a hard constraint: a task has `runtime`,
`deadline`, and `period`, and missing the deadline causes irreversible loss, not
retry. `SCHED_DEADLINE` is the per-task mechanism; cgroup bandwidth is the coarse
fallback.

**The transport fabric** adds a resource abstraction: peers expose capacity
vectors, the local system measures latency-capacity curves, and the draw is the
integral of usable capacity up to the deadline. The first implementation is a
local backend. A Hyphanet-style DHT or pooled remote memory is not a one-PR
deliverable and must not be faked.

**NAS** adds an outer loop over a bounded genome: admission width, deadline
margin, prefetch depth, decoder pruning, and NPC policy. Selection is constrained
by size, accuracy, and deadline. The 15.5x figure is an existence proof that the
feasible set can be non-empty, not a constant in the fitness function.

**Classical unawareness** adds an architectural rule: the control plane may see
deadline and transport metadata, but never the payload of the coherence layer.

## What the composition layer adds

The execution plane measures each subsystem. The composition layer adds the
constraints *between* them — the places where one measurement changes what another
is permitted to do. It adds no new measurement of the machine; it adds the algebra
that makes existing measurements constrain each other.

**Alignment classification** gives every policy decision a cell. Only Chaotic Evil
is forbidden, because it is the one combination — relax the structure *and* reduce
capacity — with no defence. The gate is over the distribution, so one instance
fails it permanently.

**Per-cgroup energy attribution** divides the RAPL package delta by `cpu.stat`
usage share. It is an assumption, labelled as one, and a class with no energy gets
a reason rather than a zero.

**Differential v-power** compares two configurations by energy per unit time, or
CPU seconds per unit time when RAPL is absent. The result carries its source, so a
relative comparison can never be read as an absolute power figure.

**Adversarial induction** maximises the deadline miss rate over an enumerated
profile space, bounded by iterations and wall clock. Stopping early reports that
the space is not exhausted, so "nothing breaks it" is distinguishable from "we
stopped looking".

**Typed failure modes** close the vocabulary of refusals at eleven names. A mode is
not an error; it is a refusal that was named instead of silent.

**Deadline inheritance** propagates a deadline backwards through the coupling graph
as `min(tau_b, tau_a - delta_hop)`, with `delta_hop` the *median* measured edge
latency. It only ever tightens, so a graph bug cannot weaken a requirement.

**Thermal margin** scales the coherence deadline by `(T_crit - T_t)/(T_crit -
T_idle)`. The deadline tightens as the package heats, which is the opposite of a
governor that slows work down: the work is asked to finish before the clock is
throttled underneath it.

**Two-layer separation** guarantees the coherent set a bandwidth share at least its
own utilisation plus epsilon, and refuses with the arithmetic when the reservation
falls short.

**Negotiation** accepts an NPC's proposal only inside the envelope, and counts
refusals rather than clamping. Clamping would let an NPC reach a state it never
proposed.

**Deterministic replay** records each tick's inputs and outputs, and reconstructs
them through the transition. A divergence is reported; a record with no writes is
refused, because a replay with nothing to compare against has proved nothing.

**Self-overhead bounding** measures the daemon's share of machine CPU over an
interval and fails the gate when it exceeds the bound. An unmeasurable ratio does
not pass.

**Correlation discovery** promotes a feature pair to a gate row only after replay
confirms the relation is deterministic, so a gate is never manufactured from a
single run.

## What the survival layer adds

**The upgrade bracket.** Omarchy routes every mutation through a PID 1 scope
because upgrading systemd reexecs both the system manager and every user manager
mid-transaction; a `pacman` in a user-session scope can be SIGKILLed by that reexec
and abandon the transaction. The bracket snapshots and pauses before, reattaches
and reloads after.

**Hooks in `/etc/pacman.d/hooks`.** Omarchy's own ALPM guard lives under
`/usr/share/libalpm/hooks`, and a package update replaces that tree. A hook of ours
placed there would vanish during the upgrade it exists to bracket.

**Watchdog recovery.** Pacman skips post-transaction hooks on failure, so a failed
upgrade leaves the plane paused with no post-hook. The daemon's tick calls
`upgrade.recover()` every iteration; it is one `stat` when there is nothing to do.

**A system unit survives the reexec.** PID 1 keeps its cgroup and children when
systemd reexecs itself, so a system-scoped daemon is not signalled mid-upgrade. A
user-session scope *is* killed, which is why Omarchy routes transactions through
`systemd-run --scope` from PID 1. The pre-hook additionally stops the unit, so it
is not running while packages unpack, and the post-hook starts it again.

**Schema versioning.** A snapshot from an older daemon is migrated one step at a
time; one from a newer daemon is refused, because this code cannot know what its
extra fields mean.

**A real upgrade is never claimed.** `upgrade_real` runs `omarchy update` only in a
disposable VM and is `not_run` everywhere else. The current row is `not_run`.

## Model

`spec/model.tex` is the machine-readable model. It is ASCII LaTeX, readable by
MathJax and KaTeX and by a parser.

The definitions that make it executable:

| Symbol | Meaning |
|---|---|
| `tau_2` | a `SCHED_DEADLINE` deadline in nanoseconds |
| `rho_t(lambda)` | measured capacity density at latency `lambda` |
| `kappa_t(lambda)` | measured contention at `lambda` |
| `lambda_min` | minimum cut of the transport graph under the stated adversary |
| `H` | target hardware budget |
| `acc_0` | baseline accuracy or task quality |
| `L(a)` | measured latency under induction |

`15.5x` does not appear in `F(a)`. It only says the feasible set is non-empty.

## The PR series

The umbrella PR contains **only** the contract and the verification harness:
`spec/model.tex`, `spec/invariants.yaml`, this file, and `verify_delta.py`. It
changes no runtime behavior. The actualization happens in the sub-PRs, and the
umbrella is merged only after every gate is green. Merging the umbrella early
makes it a contract, not a claim.

| Step | Adds | Gate |
|---|---|---|
| 1 | `bundle.py`, new `config.py` constants, `bundle.json` | `verify.py` still passes; `bundle.json` validates |
| 2 | `deadline.py`, `induction.py`, `verify_behavior.py` | deadline miss rate under a stated profile |
| 3 | `bpf/npc.bpf.c`, `npc.py` with pinned maps | identity survives a daemon restart |
| 4 | `scheduler.py` with sched_ext probe and fallback | clean load/unload, no starvation |
| 5 | `transport.py`, `fabric.py`, `local_backend.py`, `reach.py` | `V_t(tau)` shrinks with `tau`; `reach_t` computed |
| 6 | `nas.py`, `search_space.yaml` | best genome beats baseline, seed recorded |
| 7 | `verify_all.py` with modes | numbers printed, not just pass/fail |
| 8 | `apply.sh`, BPF object install, induction unit | least privilege, bounded stressor |

## The README gate

Do not delete "What this is not" in the umbrella PR. Delete it only after
`verify_all.py` produces all four:

1. deadline-miss rate under induction,
2. throughput-per-watt before and after NAS,
3. identity persistence across a daemon restart,
4. a measured `V_t(tau)` curve.

Until those numbers exist, that note is still true. Once they exist, replace it
with "What this is" and state the scope: stock kernel plus eBPF/sched_ext, local
or simulated fabric, deadline-constrained scheduler, and no claim about physical
entanglement or unmeasured remote capacity.
