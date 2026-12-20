"""Constants for the Omarchy fit.

Every number here is a structural limit, not a tuning knob that drifts.  The
daemon may only move a workload between the admitted set and the rest; it may
never invent a class it has not observed.
"""

VERSION = "0.10.0"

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
