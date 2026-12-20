"""Constants for the Omarchy fit.

Every number here is a structural limit, not a tuning knob that drifts.  The
daemon may only move a workload between the admitted set and the rest; it may
never invent a class it has not observed.
"""

VERSION = "0.14.0"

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
DEADLINE_NS = 2_000_000          # 2 ms default coherence deadline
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
