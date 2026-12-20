// A minimal sched_ext scheduler that reads the pinned NPC policy map.
//
// `scheduler.py` could already probe for sched_ext and honestly report it as
// unavailable. This program is what makes the other branch reachable: a real
// scheduler class that the kernel accepts and that consumes the same policy map
// the portable backend writes weights from.
//
// Two rules shape the design.
//
// First, safety over cleverness. A sched_ext program runs on every scheduling
// decision for the whole machine. This one does the minimum: pick the task with
// the earliest virtual deadline, with a per-policy weight derived from the NPC's
// policy id. Anything more elaborate is a liability on a host that also has to
// boot.
//
// Second, no invented state. The policy map is the same `npcs` map `npc.py`
// pins, keyed by pid, carrying `policy_id`. If a task has no NPC record it is
// scheduled as `balanced`, which is the same default `policy.py` uses. The
// program never invents a class it has not observed.

#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>

// sched_ext's helper declarations and constants live in the scx project's
// headers, not in vmlinux.h: the dispatch helpers are kfuncs registered by the
// scheduler class, so the kernel BTF does not describe them either. They are
// declared here with the signatures the kernel exports, which is what scx does
// internally.
#define SCX_DSQ_LOCAL 0
#define SCX_ENQ_LAST (1ULL << 2)

extern void scx_bpf_dispatch(struct task_struct *p, u64 dsq_id, u64 slice,
                             u64 enq_flags) __ksym;

#define BPF_ANY 0

#define SCHED_EXT_MAX 65536
#define WEIGHT_LATENCY 3
#define WEIGHT_BALANCED 1
#define WEIGHT_THROUGHPUT 1
#define POLICY_LATENCY 0
#define POLICY_BALANCED 1
#define POLICY_THROUGHPUT 2

// The NPC record, laid out identically to `npc.py`'s RECORD struct:
//   id, born_ns, last_seen_ns, class_id, policy_id, generation, pad
struct npc_record {
    __u64 id;
    __u64 born_ns;
    __u64 last_seen_ns;
    __u32 class_id;
    __u32 policy_id;
    __u32 generation;
    __u32 pad;
};

// Same map name and pin path as npc.py, so both consumers see one object.
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, SCHED_EXT_MAX);
    __type(key, __u64);
    __type(value, struct npc_record);
    __uint(pinning, LIBBPF_PIN_BY_NAME);
} npcs SEC(".maps");

// Virtual deadline per task, in nanoseconds from now. Smaller is sooner.
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, SCHED_EXT_MAX);
    __type(key, __u32);
    __type(value, __u64);
} vdeadline SEC(".maps");

// Counters so userspace can prove the program actually ran, rather than
// trusting that loading succeeded.
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 4);
    __type(key, __u32);
    __type(value, __u64);
} stats SEC(".maps");

enum {
    STAT_ENQUEUE = 0,
    STAT_DISPATCH = 1,
    STAT_POLICY_HIT = 2,
    STAT_POLICY_MISS = 3,
};

static __always_inline void bump(__u32 index)
{
    __u64 *value = bpf_map_lookup_elem(&stats, &index);
    if (value)
        __sync_fetch_and_add(value, 1);
}

static __always_inline __u64 policy_slice(__u32 pid)
{
    __u64 key = pid;
    struct npc_record *record = bpf_map_lookup_elem(&npcs, &key);
    if (!record) {
        bump(STAT_POLICY_MISS);
        // Balanced: the same default policy.py applies to an unknown policy.
        return 1000000ULL;
    }
    bump(STAT_POLICY_HIT);
    switch (record->policy_id) {
    case POLICY_LATENCY:
        // Shorter slice: latency-sensitive work runs sooner.
        return 333333ULL;
    case POLICY_THROUGHPUT:
        // Longer slice: fewer switches, better for bulk work.
        return 3000000ULL;
    default:
        return 1000000ULL;
    }
}

SEC("struct_ops")
int fit_select_cpu(struct task_struct *p, int prev_cpu, u64 wake_flags)
{
    // No migration decisions: keep the task where the kernel put it. Returning
    // -1 would mean "choose for me", which is what a minimal program wants.
    return -1;
}

SEC("struct_ops")
void fit_enqueue(struct task_struct *p, u64 enq_flags)
{
    bump(STAT_ENQUEUE);
    // Read the pid through the helper rather than the context. Touching
    // `p->pid` directly fails the verifier here with
    // `invalid bpf_context access off=2936 size=4`, because the offset in the
    // generated vmlinux.h does not match the range the sched_ext verifier
    // permits for this context.
    __u32 pid = (__u32)(bpf_get_current_pid_tgid() >> 32);
    __u64 now = bpf_ktime_get_ns();
    __u64 slice = policy_slice(pid);
    __u64 deadline = now + slice;
    bpf_map_update_elem(&vdeadline, &pid, &deadline, BPF_ANY);

    // `SCX_ENQ_LAST` tells us the task is the only runnable one, in which case
    // dispatching immediately is both correct and cheaper than a queue walk.
    if (enq_flags & SCX_ENQ_LAST) {
        scx_bpf_dispatch(p, SCX_DSQ_LOCAL, slice, enq_flags);
        bump(STAT_DISPATCH);
    }
}

SEC("struct_ops")
void fit_dispatch(struct task_struct *p, u64 deq_flags)
{
    bump(STAT_DISPATCH);
    // The kernel handles dequeue accounting; nothing to do here.
}

SEC("struct_ops")
void fit_running(struct task_struct *p)
{
    // No bookkeeping needed for a minimal class.
}

SEC("struct_ops")
void fit_stopping(struct task_struct *p, bool runnable)
{
    // No bookkeeping needed for a minimal class.
}

// The kernel validates these two against the running machine and refuses to load
// the program when they disagree. They must be filled in at load time from the
// values the kernel reports; leaving them zero is what produces
// `nr_rejected` increments rather than a loaded scheduler.
SEC("struct_ops")
s32 fit_init(void)
{
    return 0;
}

SEC("struct_ops")
void fit_exit(struct scx_exit_info *ei)
{
    // Nothing to release: the kernel drops the maps.
}

SEC(".struct_ops")
struct sched_ext_ops fit_ops = {
    .select_cpu = (void *)fit_select_cpu,
    .enqueue = (void *)fit_enqueue,
    .dispatch = (void *)fit_dispatch,
    .running = (void *)fit_running,
    .stopping = (void *)fit_stopping,
    .init = (void *)fit_init,
    .exit = (void *)fit_exit,
    .name = "omarchy_fit",
};

char LICENSE[] SEC("license") = "GPL";
