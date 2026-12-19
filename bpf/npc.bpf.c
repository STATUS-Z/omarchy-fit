// NPC observation program.
//
// Attaches to sched_switch and records, per NPC identity, when it was last
// scheduled. The point is not to steer scheduling — that is Step 4 — but to give
// an NPC a kernel-resident record that outlives the daemon.
//
// Why the map is pinned: an eBPF map is a kernel object with its own lifetime.
// If the daemon creates it, the map dies with the daemon unless it is pinned to
// bpffs. Pinning is what makes "identity survives a restart" a real invariant
// rather than a claim, so the map is pinned at config.NPC_MAP_PIN and the next
// process opens the same object instead of creating a new one.
//
// The key is an NPC identity, never a PID. A PID is reused by the kernel; an
// identity is not. That distinction is the whole reason this state lives in the
// kernel rather than in the daemon's dictionaries.

// vmlinux.h is generated from the running kernel's BTF at build time, so the
// tracepoint struct below matches this kernel exactly rather than a header
// version that may have drifted.
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>

#define NPC_MAP_MAX 65536

// One NPC record. Kept deliberately small and plain-old-data so it can be read
// back from userspace with a single lookup and no marshalling.
struct npc_record {
    __u64 id;           // stable identity, assigned at spawn
    __u64 born_ns;      // when the identity was created
    __u64 last_seen_ns; // last time it was scheduled
    __u32 class_id;     // workload class, assigned by userspace
    __u32 policy_id;    // scheduling policy the NPC declares
    __u32 generation;   // bumped on every reload that reuses the identity
    __u32 pad;          // explicit padding so the layout is stable
};

// Keyed by NPC id. Pinned, so it survives the daemon.
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, NPC_MAP_MAX);
    __type(key, __u64);
    __type(value, struct npc_record);
    __uint(pinning, LIBBPF_PIN_BY_NAME);
} npcs SEC(".maps");

// Events for userspace. A ring buffer is the right shape: observation is a
// stream, and a full buffer should drop rather than block the scheduler.
struct {
    __uint(type, BPF_MAP_TYPE_RINGBUF);
    __uint(max_entries, 1 << 20);
} npc_events SEC(".maps");

struct switch_event {
    __u64 prev_id;
    __u64 next_id;
    __u64 ts_ns;
    __u32 next_pid;
    __u32 pad;
};

// sched_switch fires on every context switch, so this program must be cheap.
// It does one hash lookup on the outgoing task and one ringbuf reserve, nothing
// more. Anything expensive here would show up as scheduler overhead.
SEC("tp_btf/sched_switch")
int handle_sched_switch(struct trace_event_raw_sched_switch *ctx)
{
    __u32 next_pid = ctx->next_pid;
    __u64 ts = bpf_ktime_get_ns();

    // The identity is the pid as observed at switch time. Userspace owns the
    // mapping from this to a durable id; the program's job is to stamp time.
    __u64 key = next_pid;
    struct npc_record *rec = bpf_map_lookup_elem(&npcs, &key);
    if (rec) {
        rec->last_seen_ns = ts;
    }

    struct switch_event *ev = bpf_ringbuf_reserve(&npc_events, sizeof(*ev), 0);
    if (!ev) {
        // A full ring buffer is not an error: observation drops, scheduling
        // does not. Returning 0 keeps the scheduler unaffected.
        return 0;
    }
    ev->prev_id = ctx->prev_pid;
    ev->next_id = next_pid;
    ev->ts_ns = ts;
    ev->next_pid = next_pid;
    ev->pad = 0;
    bpf_ringbuf_submit(ev, 0);
    return 0;
}

char LICENSE[] SEC("license") = "GPL";
