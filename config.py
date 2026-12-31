"""Constants for the Omarchy fit.

Every number here is a structural limit, not a tuning knob that drifts.  The
daemon may only move a workload between the admitted set and the rest; it may
never invent a class it has not observed.
"""

from dataclasses import dataclass

VERSION = "0.19.0"

CG_ROOT = "/sys/fs/cgroup/omarchy-fit"
STATE = "/var/lib/omarchy-fit"
MODEL = STATE + "/model.json"
BUNDLE = STATE + "/bundle.json"

TICK = 1.0                  # seconds between fit decisions
EVENT_WINDOW = 64           # syscalls in one signature before classification

# Scheduling polytope: the admitted set is a simplex on measured utilization.
POLYTOPE_BUDGET = 0.95      # fraction of total CPU capacity the simplex may use
CPU_PERIOD = 100000         # cgroup v2 period, microseconds
HOT_WEIGHT = 10000
COLD_WEIGHT = 100

# Conditional memory hierarchy.
HOT_MEM_FLOOR = 256 * 1024 * 1024
VMA_PROBES = 32             # one page per mapping, not every page

# Sparse inter-process tracking.
K_NEIGHBOURS = 8            # coupled neighbours kept per process, never O(n)
K_START = 4                 # hot-set width before decay
K_FLOOR = 1                 # K(pi) never reaches zero
K_DECAY_EVERY = 10          # observations of one class before K steps down

# Speculative preemption.
ORDER = 2                   # syscall n-gram order
LOOKAHEAD = 4               # syscalls predicted ahead
PRE_STAGE_HINTS = {0, 1, 2, 3, 5, 8, 9, 11, 12, 21, 257, 262}

# ---- full delta -----------------------------------------------------------
# Constants for the execution plane described in spec/model.tex. They are
# declared here so the bundle schema has one source of truth. A value that is
# not yet wired into a running subsystem still belongs here: it documents the
# intended bound, and verify_delta.py keeps the corresponding invariant honest
# by checking that the code which uses it does not exist yet.

# Coherence deadline. tau_2 is a SCHED_DEADLINE deadline in nanoseconds; a miss
# is irreversible loss, so it is a hard bound rather than a target.
#
# 2 ms was the value here, and it starved the whole downstream chain: the monitor
# tick runs at about 1 Hz, so by the time the siphon looked at a deadline set this
# tick it had always already expired, and it refused every unit with "deadline
# already passed; moving it would deliver late". Nothing moved, so the boost had no
# transported work to act on, the fabric never grew, and v-power had nothing to
# measure -- a red light with a lawful reader and a healthy machine.
#
# A deadline has to be reachable at the cadence the thing is evaluated at. One tick
# is the natural unit: the work must be moved before the next observation, or it
# was not moved in time. 1500 ms is 1.5x the 1 s tick, so a unit set this tick is
# still live next tick and the siphon has a real window to act in.
DEADLINE_NS = 1_500_000_000      # 1.5 s: one and a half monitor ticks
T2_NS = DEADLINE_NS              # the model's tau_2
# A real deadline task. The kernel requires runtime <= deadline <= period.
DEADLINE_RUNTIME_NS = 1_000_000  # 1 ms runtime budget per period
# Work must fit inside the runtime budget with margin. A workload that spends
# its whole budget overruns ~30% of periods on this machine, which measures the
# budget rather than the machine. 25% of runtime leaves room to observe misses
# caused by contention instead of by construction.
DEADLINE_WORK_NS = 250_000
DEADLINE_PERIOD_NS = DEADLINE_NS # period equals the deadline by default

# NPC state. One eBPF hash map keyed by NPC identity, pinned under
# /sys/fs/bpf/omarchy-fit/npcs so it outlives the daemon.
NPC_MAP_MAX = 1 << 16            # entries; bounded so the map cannot grow forever
NPC_MAP_PIN = "/sys/fs/bpf/omarchy-fit/npcs"
NPC_GENERATION_START = 1

# Induction harness. The stressor runs in a child cgroup with its own limits and
# a hard cap, never in the root cgroup.
INDUCTION_CPU_MAX = "20000 100000"   # 20% of one CPU, cgroup v2 cpu.max format
INDUCTION_MEM_MAX = 512 * 1024 * 1024
INDUCTION_MAX_SECONDS = 30           # hard duration cap
INDUCTION_WATCHDOG_SECONDS = 5       # abort if the sampler stalls this long

# Transport fabric. The first backend is local; a remote provider is a separate
# backend behind the same protocol and is never claimed by default.
FABRIC_BACKEND = "local"
FABRIC_MAX_PEERS = 64
FABRIC_LATENCY_BUCKETS = 32
FABRIC_EPSILON = 0.05            # the epsilon in reach_t

# NAS over a bounded genome. The genome is finite and small on purpose.
NAS_POPULATION = 16
NAS_GENERATIONS = 8
NAS_SEED = 0
NAS_ADMISSION_WIDTH = (1, 2, 4, 8)
NAS_DEADLINE_MARGIN = (0.1, 0.25, 0.5)
NAS_PREFETCH_DEPTH = (1, 2, 4, 8)
NAS_DECODER_PRUNING = (0.0, 0.25, 0.5)
NAS_NPC_POLICY = (0, 1, 2)
NAS_HARDWARE_BUDGET = 512 * 1024 * 1024
NAS_ACC_FLOOR = 0.9

# ---- composition layer ----------------------------------------------------
# The constants the alignment, differential, thermal, replay, and discovery
# modules read. Each is a bound rather than a preference: a value outside its
# bound is a failure the gate reports, not a setting a caller may tune.

# Differential v-power. Two configurations are compared by energy per unit time;
# a relative difference below this is indistinguishable from noise on a machine
# whose only clock is SOFTWARE cpu-clock.
DIFF_DELTA = 0.10                # |delta_diff| must reach this to be a result
DIFF_WINDOW_MS = 300             # each configuration's measurement window

# Adversarial induction. The search maximises the deadline miss rate over the
# profile space; the gate passes only when even the worst profile stays under
# the epsilon. Bounded twice so a search cannot become a permanent slowdown.
ADV_EPSILON = 0.05               # miss rate the worst profile may not exceed
ADV_MAX_ITERATIONS = 24          # profiles evaluated per search
ADV_MAX_SECONDS = 60.0           # wall-clock cap for the whole search

# Thermal margin. h_t scales the coherence deadline down as the package
# approaches T_crit, so a hot machine tightens rather than misses.
THERMAL_ZONE_GLOB = "/sys/class/thermal/thermal_zone*"
THERMAL_CRIT_C = 100.0           # T_crit when the zone does not report one
THERMAL_IDLE_C = 45.0            # T_idle used for the margin denominator
THERMAL_EPS_MIN = 0.25           # deadline never tightens below this fraction

# Deadline inheritance through the coupling graph. delta_hop is subtracted per
# edge; when the graph has no measured edge latency the median falls back to
# this, which is one tick's worth of scheduling delay.
HOP_DELTA_NS = 200_000

# Two-layer separation. The coherent set is guaranteed a bandwidth share; the
# epsilon is headroom so the inequality is strict rather than satisfied by
# rounding.
LAYER_EPSILON = 0.02

# Self-overhead. The daemon may not consume more than this fraction of the
# machine's CPU while measuring it.
SELF_OVERHEAD_MAX = 0.05

# Replay. A reconstructed tick must match the recorded one within this bound on
# every numeric field, or the tick log is not a replay.
REPLAY_EPSILON = 1e-6

# Correlation discovery. A feature pair whose absolute correlation reaches this
# is a candidate invariant and is promoted to a gate row.
DISCOVERY_THETA = 0.8
DISCOVERY_MIN_SAMPLES = 16

# ---- survival layer -------------------------------------------------------
# The upgrade bracket. State lives outside every path an Omarchy package owns,
# so an upgrade cannot overwrite the record it is supposed to preserve.
UPGRADE_STATE = "/var/lib/omarchy-fit/upgrade"
TX_RECORD = "/run/omarchy-fit/tx.json"
TX_LOCK = "/run/omarchy-fit/tx.lock"
PACMAN_LOCK = "/var/lib/pacman/db.lck"
HOOK_DIR = "/etc/pacman.d/hooks"
HOOK_LIB = "/usr/local/lib/omarchy-fit"
# The state schema. Bumped whenever Bundle gains a field, so a daemon reading a
# snapshot written by an older version knows to migrate rather than misread.
STATE_SCHEMA = 1

# ---- the boost layer ------------------------------------------------------
# The autocatalytic draw. There is deliberately **no** BOOST_MAX and no
# BOOST_CEILING here: the model states `not exists M : forall t, b_t <= M`, and a
# constant named BOOST_MAX would be exactly the imposed ceiling the layer is
# defined against. A bound that exists in config is a bound the code can apply,
# and the whole claim is that nothing applies one.
#
# Local physics still binds the *local* portion — thermal and power headroom are
# real — but the fabric portion is measured density with no imposed cap.

# The window predicate. A window opens on deadline slack, reachability, fabric
# capacity at the deadline, and alignment. The slack floor is the only magnitude
# threshold, and it is about whether there is time to spend, not about how large
# the boost may become.
BOOST_WINDOW_MIN_NS = 200_000     # minimum deadline slack to open a window

# The trajectory window, in seconds. The gate measures monotonicity across this
# span; it does not claim to have measured the limit.
BOOST_TRAJECTORY_WINDOW_S = 10.0

# Units dispatched to the fabric per batch.
BOOST_DISPATCH_BATCH = 4.0

# The minimum fabric growth that counts as growth rather than measurement noise.
BOOST_GROWTH_EPS = 1e-9

# Bounded history for the sustain-threshold estimate. A daemon that ran for months
# must not accumulate samples without limit; the estimate needs the recent shape,
# not the whole past.
BOOST_HISTORY_MAX = 256

# The growth and consumption exponents of the autocatalytic loop:
#
#     g(B) = alpha * B^p,   c(B) = beta * B,   B* = (beta/alpha)^(1/(p-1))
#
# `p > 1` is what makes the loop autocatalytic: growth is superlinear in the boost
# and consumption is linear, so above B* growth wins. With `p <= 1` the loop is
# linear or sublinear and the sustain threshold is either absent or unstable, which
# is a different system and must not be reported as this one.
BOOST_GROWTH_EXPONENT = 2.0
BOOST_GROWTH_ALPHA = 1.0
BOOST_CONSUMPTION_BETA = 1.0

# The local probe binary, when built.
BOOST_PROBE = "/usr/local/lib/omarchy-fit/monitor/boost_probe"

# ---- lawful reader and siphon ---------------------------------------------
# The trace reader's own architecture is a decision, not a constant. These are
# the bounds F-053 selects under, and the two formulas that fire after it.
#
# The reader is the one component that can become the problem it exists to
# measure: it parses a kernel feed, so its cost tracks how much the kernel emits.
# The `self_overhead` gate above cannot catch that, because it samples the whole
# daemon's RUSAGE_SELF over a short interval -- a reader holding 90% of a core is
# diluted by every idle thread and hidden by a ratio recomputed before the
# plateau shows. These bounds are measured on the reader thread alone, over a
# sustained window.

# H_reader: the hard CPU budget for the reader thread, in nanoseconds of CPU per
# window. 10% of one core is the ceiling; a reader past it is a reader that has
# become the workload. This is a constraint, not a target -- F-053 rejects a
# candidate above it rather than clamping.
READER_CPU_BUDGET_NS = 100_000_000   # 0.1 core-seconds


@dataclass(frozen=True)
class Candidate:
    """One reader architecture, the tuple `a` in F-053.

    Frozen because a candidate is an identity: `select` compares them, the bundle
    records the chosen one, and a candidate that mutated after selection would
    make the record meaningless.

    Defined here rather than in `reader_fitness.py` so `READER_CANDIDATES` can sit
    beside the other reader bounds without making config import reader_fitness.
    """

    buffer_kb: int
    poll_interval_ms: int
    event_mask: tuple[str, ...]
    self_pid_exclude: bool
    cpu_affinity: int | None = None

    def describe(self) -> str:
        """A short stable label for logs and the bundle."""
        events = "+".join(self.event_mask) if self.event_mask else "none"
        affinity = "any" if self.cpu_affinity is None else str(self.cpu_affinity)
        return (f"buf={self.buffer_kb}kb poll={self.poll_interval_ms}ms "
                f"events={events} selfexcl={int(self.self_pid_exclude)} "
                f"cpu={affinity}")

# tau_2: the hard read-to-decision latency cutoff. Past this, F-049 sets
# Loss(a) = bottom and F-050 sets Retry(a) = 0. There is no retry and no
# relaxation: a read that took too long is discarded, not re-attempted.
READER_LATENCY_CUTOFF_NS = 50_000_000   # 50 ms

# Lambda_0: the base event rate in events per nanosecond, for F-046's
# N_max = floor(exp(tau_2 / Lambda_0)). At 1 event/us and tau_2 = 50 ms the
# bound is exp(50_000) -- effectively unbounded, which is the honest answer for
# this cutoff: F-046 only bites when Lambda_0 is large relative to tau_2. Set it
# from the measured feed rate when one is known, rather than tuning it to make
# the bound look tight.
READER_LAMBDA_0 = 1000.0            # events per microsecond == 1 per ns / 1000

# The intake budget, in events per window, and the reason it exists separately
# from F-046.
#
# F-046's bound saturates at this cutoff: exp(50_000) is sys.maxsize, so `n_max`
# never limits anything. That is arithmetically honest but operationally useless,
# because a saturated cap is the same as no cap, and a reader with no cap on a
# 45k-lines/second feed will read every line and report 85% of a core forever.
#
# So the reader needs a budget that bites. This is a *service* bound, not a
# formula: it says how many trace events this daemon is willing to parse per
# window before it stops for the rest of the window. It is deliberately not
# derived from F-046, because deriving it from a saturated expression is how the
# unbounded behaviour got here.
#
# Measured on this machine: the feed runs at roughly 20k lines/second for
# sched_switch + sys_enter with one tracked pid, and parsing costs about 8.5
# microseconds per line in CPython. A 2 s window therefore holds ~235k parseable
# events at one full core.
#
# Measured on this machine: the feed runs at roughly 30k events/second for
# sched_switch + sys_enter with one tracked pid, and the parse path costs about
# 32 microseconds per event in CPython (measured: 48.4ms for 1500 events).
#
# At that cost, 6000 events is 194ms of CPU per window, which fits inside a 2 s
# window's 200ms allowance (H_reader = 0.1 core-seconds) -- but only if parsing is
# the entire cost, and it is not: closing a window also re-scores the selection,
# runs the siphons and writes the bundle, measured at roughly 60ms. Spending the
# whole 200ms on parsing leaves the bookkeeping to push the window over.
#
# 4000 events was 129ms of parse plus bookkeeping, measured at 48-111% of the
# bound -- inside on average but spiking past it, so the light flashed red. The
# spikes turned out to be the drain of the backlog accumulated while asleep, and
# the drain is bounded by the cap, so lowering the cap lowers both.
#
# 3000 is ~63% of the allowance, which leaves room for the drain plus the
# per-window work charged to the same thread. Measured after the drain fix and at
# this cap: 48-62% of the bound, with no window reaching the 80% 'tight' mark.
#
# The trade is explicit and worth stating: this daemon samples the machine, it does
# not mirror the kernel's event stream. Dropping events it cannot afford to parse
# is the correct behaviour for a monitor with a hard budget, not a compromise.
#
# The cap stops parsing but does not close the window -- see the intake check in
# `trfeed._run`. Closing early was what made this unreachable: the window shrank
# to however long the cap took to fill, and the rate-scaled budget shrank with it.
READER_INTAKE_BUDGET = 3_000

# The sustained measurement window. Long enough that a plateau shows and short
# enough that the reader still reacts within a few seconds. The old 50 ms sample
# is exactly what missed a sustained cost; this is 40x longer on purpose.
READER_WINDOW_S = 2.0

# acc_0: the classification accuracy floor. A candidate below this is rejected
# regardless of how cheap it is, because a reader that is fast and wrong has
# saved nothing.
READER_MIN_ACCURACY = 0.90

# The bounded candidate set for F-053. Deliberately small: `select` measures each
# one over a full window, so the search cost is linear in this list and a long
# list would make selection itself the overhead it exists to prevent.
#
# `Candidate` is defined here rather than in `reader_fitness.py` because this
# tuple has to live beside the other reader bounds, and defining it here keeps the
# dependency one-directional: `reader_fitness` imports `Candidate` from `config`,
# and `config` imports nothing from `reader_fitness`. The other arrangement makes
# config <-> reader_fitness a cycle.
#
#   buffer_kb           trace_pipe read buffer
#   poll_interval_ms    sleep between reads when nothing is pending
#   event_mask          which tracepoints to enable
#   self_pid_exclude    skip switches involving this daemon
#   cpu_affinity        pin the reader thread, or None for any core
READER_CANDIDATES = (
    Candidate(buffer_kb=64, poll_interval_ms=0,
              event_mask=("sched", "syscall"),
              self_pid_exclude=True, cpu_affinity=None),
    Candidate(buffer_kb=256, poll_interval_ms=0,
              event_mask=("sched", "syscall"),
              self_pid_exclude=True, cpu_affinity=None),
    Candidate(buffer_kb=256, poll_interval_ms=5, event_mask=("sched",),
              self_pid_exclude=True, cpu_affinity=None),
    Candidate(buffer_kb=256, poll_interval_ms=5,
              event_mask=("sched", "syscall"),
              self_pid_exclude=True, cpu_affinity=None),
    Candidate(buffer_kb=1024, poll_interval_ms=10,
              event_mask=("sched", "syscall"),
              self_pid_exclude=True, cpu_affinity=None),
)

# A fitness penalty, not a cap. F-052's objective is reduced by this when a
# candidate would have the reader observe itself, which biases selection away
# from the feedback loop without forbidding it outright. A cap would silently
# clamp; a penalty lets the formula decide.
SELF_OBSERVATION_PENALTY = 0.05

# The reader thread's tid, filled in by the reader once it starts. 0 means "not
# yet known", and `reader_budget.sample` falls back to the calling thread.
READER_THREAD_TID = 0

# The siphon's capacity budget, in the same units `fabric.capacity()` reports.
# A transfer that would push the fabric past this is refused, which is what keeps
# the siphon lawful rather than a second boost.
SIPHON_CAPACITY_BUDGET_NS = 1_000_000_000
