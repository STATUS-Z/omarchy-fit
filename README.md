# omarchy-fit

A workload fit for Omarchy: a userspace daemon that classifies what is running,
projects class demand onto a scheduling simplex, and writes cgroup controls —
plus a gated execution plane that adds kernel-resident state, a hard coherence
deadline, induced stress, a transport fabric, and a bounded evolutionary search.

Nothing here patches the Linux kernel. Every mechanism it configures is a stock
interface, and every claim it makes is either checked by a gate or labelled as
unmeasured.

## What it does

The daemon reads one kernel feed, makes one decision per tick, and writes one
control per changed value:

- **Classifies** workloads from measured syscall mixes (`sigs.py`, `taxonomy.py`)
- **Schedules** by projecting class demand onto the simplex `{w ≥ 0, Σw ≤ 0.95}`
  and writing it as `cpu.weight` (`polytope.py`)
- **Splits memory** into hot and cold using `pagemap` and `kpageflags`
  (`hierarchy.py`)
- **Tracks coupling** over `sched_switch` edges, bounded at K partners per
  process (`cgraph.py`)
- **Pre-stages** the files and mappings a class is about to touch
  (`sigs.py`, `prestage.py`)

## The five properties, and what carries each

| Property | Mechanism in this fit | What the kernel enforces |
|---|---|---|
| 1. Sparse syscall routing | `trfeed.py` narrows the tracepoint feed with `set_event_pid`; `sigs.py` attributes each syscall to a 2–3 subsystem path | `set_event_pid` — the kernel emits events only for tracked pids |
| 2. Constrained scheduling polytope | `polytope.py` projects demand onto the simplex and writes `cpu.weight` | cgroup v2 `cpu.weight`, consumed by EEVDF |
| 3. Conditional memory hierarchy | `hierarchy.py` probes one page per mapping via `pagemap` + `kpageflags` | `memory.min` on the hot cgroup |
| 4. Sparse inter-process tracking | `cgraph.py` keeps at most 8 partners per process, evicting the weakest | `sched_switch` tracepoint supplies the edges |
| 5. Speculative preemption | `sigs.py` predicts the next 4 syscalls from an order-2 n-gram; `prestage.py` warms files and mappings | `madvise(MADV_WILLNEED)` and page-cache warm-up |

`fitd.py` binds them. `taxonomy.py` is the designer: the class set is read out of
observed mixes, `K(π)` only decreases, and the ceiling is the list of classes
that actually ran.

## The execution plane

New in this release. Each piece is behind a gate, and the gate either has a
number or says it does not.

| Piece | Module | Gate |
|---|---|---|
| Bundle schema, `model.json` as a projection | `bundle.py` | contract |
| `SCHED_DEADLINE` with honest refusal | `deadline.py` | behavioral |
| A real deadline task that counts its own misses | `deadline_workload.py` | behavioral |
| Bounded induction inside a child cgroup | `induction.py` | behavioral |
| Kernel-resident NPC state in pinned BPF maps | `npc.py`, `bpf/npc.bpf.c` | identity |
| NPC policy becomes a scheduling weight | `policy.py` | policy |
| Scheduler backends with a real `sched_ext` probe | `scheduler.py` | contract |
| Transport protocol with a latency-modelled backend | `transport.py`, `fabric.py` | transport |
| A real Kademlia DHT over UDP loopback | `dht_backend.py` | dht |
| Minimum cut under a stated adversary | `reach.py` | transport |
| NAS over a bounded 432-point genome | `nas.py` | nas |
| Energy delta, or an explicit refusal | `power.py` | power |
| Control plane cannot read payload | `unawareness.py` | contract |

### Why the state lives in the kernel

An NPC keeps the same identity, generation, and memory record across a daemon
restart. That is only true if the state is not in the daemon's dictionaries, so
it is a pinned eBPF map at `/sys/fs/bpf/omarchy-fit/npcs`. Retirement is
explicit; an NPC never leaves the population by being absent from a snapshot.

### Why the deadline is hard

`deadline.py` sets `runtime`/`deadline`/`period` through `sched_setattr`. When the
kernel refuses it raises with the errno rather than falling back silently, because
a missed coherence deadline is irreversible loss, not a retry. It needs
`CAP_SYS_NICE`; unprivileged callers are told exactly that.

`deadline_workload.py` is what turns that into a measurement. It runs a real
`SCHED_DEADLINE` task that wakes on its own period, does its work, and counts the
periods it missed from its own clock. A miss is a period whose work did not finish
before the deadline.

Two rules make the gate trustworthy:

- **It fails closed.** Unprivileged, it reports `REFUSED` and exits non-zero. It
  does not fall back to a CFS workload and call that a pass, because a CFS busy
  loop under `cpu.max` answers a different question.
- **It measures the machine, not the budget.** Work is fixed at 25% of runtime.
  At 100% of runtime the task overruns ~30% of periods by construction, which
  measures the budget rather than the hardware.

The gate also counts misses the way the kernel does — from when the period
actually started. `time.sleep` overshoots by ~469 µs at p50 here, so an earlier
version was reporting the timer's resolution as misses.

### Policy steers, it does not just record

`npc.py` stores a `policy_id`. `policy.py` is where that becomes a scheduling
decision: the portable backend writes `cpu.weight` for the NPC's class cgroup, and
the three policies produce three distinct weights rather than three recorded
integers.

The first version of that mapping was wrong in a way only a test caught. It
multiplied the base weight by the policy multiplier, so with a base of 10000 (the
cgroup ceiling) every policy clamped to the same value and two different policies
produced an identical weight. The mapping is now relative to the strongest policy,
so the strongest lands at the base and weaker policies land below it.

### Why the transport is an interface first

`Transport` is a protocol with two implementations behind it. `LocalBackend`
models its latency; `dht_backend.py` measures it. Asking for a backend that does
not exist raises rather than handing back a loopback one, because a caller asking
for a remote transport must not be told a local one succeeded.

`DHTBackend` is a real Kademlia DHT: UDP peers on loopback, XOR distance over
SHA-1 sized ids, `PING`/`FIND_NODE`/`STORE`/`GET` over the wire, and every number
in its curve is a round trip it observed. Its `peer_graph()` feeds `reach.py`, so
the reachability predicate is computed from measured connectivity rather than
asserted.

What it is not: Hyphanet, and not a public network. All peers are on loopback, so
it demonstrates the protocol and the measurement path rather than distributing
across machines. Pooled remote memory would be a third backend behind the same
protocol and is not implemented.

## Install

On any Omarchy system, as root:

```sh
sudo ./apply.sh
```

That installs the modules to `/usr/local/lib/omarchy-fit/`, the daemon unit, the
induction unit, the verifiers, and the BPF object when it has been built. Reboot
once so `/tmp` mounts from fstab.

### The daemon needs the compositor environment

`fitd.py` asks `hyprctl activewindow -j` which window is focused. A system unit
starts with no session environment, so `hyprctl` fails and `foreground_pid()`
returns `None` on every tick — the loop exits before writing any model while the
unit reports `active`. `apply.sh` writes the drop-in for you:

```ini
[Service]
Environment=HYPRLAND_INSTANCE_SIGNATURE=<current instance>
Environment=XDG_RUNTIME_DIR=/run/user/1000
Environment=WAYLAND_DISPLAY=wayland-1
```

`HYPRLAND_INSTANCE_SIGNATURE` changes on every compositor restart, so re-run
`apply.sh` after one.

### Tracing needs a buffer big enough to hold events

`trfeed.py` reads `/sys/kernel/tracing/trace_pipe`. At a small
`buffer_size_kb` the kernel records `entries-written: 0/0` and the feed looks
dead even though tracepoints are firing:

```sh
sudo sh -c 'echo 4096 > /sys/kernel/tracing/buffer_size_kb'
```

`model.json` reports `"feed": false` when the feed never started. Check the
buffer before concluding the kernel cannot trace.

### Building the BPF program

```sh
./bpf/build.sh          # generates vmlinux.h from BTF, then compiles
./bpf/build.sh --check  # report whether the toolchain is usable
```

`vmlinux.h` is generated from the running kernel's BTF rather than committed: it
is 8 MB and must match the kernel in front of you, not the one a commit author
had.

## Verifying

The one command that runs everything and reports what it measured:

```sh
sudo python3 verify_full.py --build --run --json > full_delta_report.json
```

Every row in that report is a measured value or an explicit refusal. Its merge
criterion is not "tests pass" but **no silent defaults**: a tick-produced field
that is empty without a recorded reason is a failure.

Individual gates:

```sh
python3 verify.py                 # structure, no kernel interface
python3 verify_delta.py           # the contract, and whether it is honest
python3 verify_all.py structural  # one gate at a time
python3 verify_all.py transport
python3 verify_all.py dht
python3 verify_all.py policy
python3 verify_all.py power
sudo python3 verify_all.py identity
sudo python3 verify_all.py behavioral
sudo python3 verify_all.py nas
```

`verify_all.py all` runs the unprivileged gates and reports the privileged ones
as skipped. An induction stressor should never start as a side effect of asking
for a quick check.

Each mode prints the numbers it measured. Two of them can return a pass on a
refusal, and that is deliberate: `power` reports `unmeasured` with a reason on
hardware that exposes no RAPL, and a refusal with a reason is a completed gate
where a fabricated figure would not be.

## Measured on this machine

Everything between the markers below is generated. Do not edit it by hand — run:

```sh
sudo python3 verify_full.py --build --run --readme
```

That rewrites the block from a live run, so the table cannot drift from the code.
A hand-copied table is only as good as its last paste; this one is as good as its
last run.

<!-- BEGIN GENERATED: measured -->
Release 0.12.0, generated from a live run.

| Check | Status | Measured |
|---|---|---|
| build | **skipped** | not built in this run |
| contract | **pass** | contract intact: 37 checks, 26 invariants |
| plane | **pass** | scheduler `portable`, npc available=True |
| bundle | **pass** | written=True, `scheduler_backend=portable`, `npc.resident=3`, `fabric.peers=3` |
| transport_evo | **pass** | `t*` over 162 points, best `7-2-16` scoring 19.025 |
| resource | **pass** | granted=True, refused_over_capacity=True, refused_late=True |
| power | **unmeasured** | no RAPL domain under /sys/class/powercap; a virtual machine usually does not expose RAPL to the guest |
| sched_ext | **pass** | refused: loaded=True, active=False — the object loaded but the kernel reports state='disabled'; not claiming sched_ext is active |
| dht_network | **pass** | measured, scope `network`, bind `192.168.157.129`, rtts [86698, 87131, 87947, 109228] |
| remote_resource | **pass** | measured, units=6.0, latency=241141ns, granted=True, refused_late=True |
| power_baremetal | **pass** | unmeasured: rapl=0, power_supply=0, roots_checked=3 |
| vpower | **pass** | refused, source `software:cpu-clock`, hardware=False, delta_ipc=— — no hardware PMU: the counters available are software:cpu-clock. delta_ipc needs instructions and cycles, which this machine does not expose; cpu-clock is reported instead |
| gates (privileged) | **pass** | identity=ok, behavioral=ok, nas=ok |

Overall: **pass**. A row marked unmeasured is an explicit refusal with a reason, not a pass.
<!-- END GENERATED: measured -->

### What the plane reports when it cannot measure

The distinction the harness enforces:

```
unprivileged : npc_resident=0, reasons={npc: "Permission denied: /sys/fs/bpf/omarchy-fit"}
root         : npc_resident=1
```

Zero with a recorded reason is idle. Zero without one is a failure, and
`bundle.validate()` rejects it.

### The behavioural gate is a real deadline task

It runs a `SCHED_DEADLINE` task with `runtime 1 ms`, `deadline 2 ms`, `period
2 ms`, and 250 µs of work per period, and counts the periods it missed from its
own clock. Unprivileged it fails closed rather than falling back to CFS.

Two things this measurement forced:

- A single run is not a gate. Eight 300-period runs gave 0.0–2.0%; five
  3000-period runs gave 0.33–1.1%. The gate pools three runs and tests the pooled
  rate with its confidence interval, because a gate that flips run-to-run
  certifies nothing.
- `time.sleep` overshoots by ~469 µs at p50 on this machine, so the workload
  originally reported the timer's resolution as misses. The deadline is now
  measured from when the period actually started.

`tau_2` was not raised to make this pass. The machine was asked what it can
hold, pooled over 2 × 1500 periods:

| `tau_2` | miss rate | |
|---|---|---|
| 1 ms | 2.07% | misses |
| 2 ms | 0.37% | meets |
| 4 ms | 0.00% | meets |

2 ms is the tightest deadline this machine holds, so the claim already sits at
the edge of feasibility.

### Power is refused, not fabricated

`/sys/class/powercap` is empty because this is a VMware guest. `power.py` reports
`unmeasured` with that reason. The arithmetic is still tested against a synthetic
powercap tree: a normal 2.5 J delta, a counter wrap recovering 0.5 + 1.5 = 2.0 J,
and a zero delta refused rather than divided by.

## Reading the model

`/var/lib/omarchy-fit/model.json` is the compatibility projection of
`bundle.json`. The bundle carries the full state; the projection carries exactly
the keys older readers expect.

- `classes` — each discovered signature with `count`, `last_seen`, and its cgroup
- `k_pi` — current admission width, which only falls
- `ceiling` — the sorted class list, i.e. the observed workload distribution
- `counters` — switches, coupling density, predictor hit rate, memory split,
  pre-stage totals
- `feed` — whether the tracepoint feed attached; `false` means the daemon is
  running with no syscall visibility and the model says so

A signature is the pair of subsystems a class is dominated by (`fs-mm`,
`net-sched`, …), so the number of possible classes is bounded and every class in
the file was observed on this machine.

## What the merged artifact reports

The daemon writes one `bundle.json` per tick. Every execution-plane field in it is
produced by measurement, and a field that could not be produced carries a reason
rather than a zero:

| Field | Producer | When it cannot be produced |
|---|---|---|
| `scheduler_backend` | `scheduler.probe()` | the reason `sched_ext` is inactive |
| `npc` | pinned BPF map snapshot | `Permission denied` when unprivileged |
| `fabric` | `fabric.measure_peers()` over a real backend | the exception that stopped it |
| `deadline` | `deadline_workload.py` in gate mode | not run outside a gate |
| `nas` | `nas.search_measured()` | not run outside a gate |
| `plane_reasons` | every skipped producer | — |

`bundle.validate()` rejects a tick-produced field that is empty with no recorded
reason. That is what makes "no silent defaults" a check rather than a promise, and
it is the harness's merge criterion.

### Scope, stated plainly

Each of these was a "not implemented" line. Each is now a backend with a measured
result or an enumerated refusal:

| Limitation | Now |
|---|---|
| transport was loopback only | `DHTBackend` takes `bind_host`, `advertise_host`, `bootstrap`; scope is `network` only when a peer is bound off-loopback |
| `sched_ext` probed but not shipped | `bpf/sched_ext.bpf.c` and a libbpf struct_ops loader ship. This kernel loads the object but cannot activate it — see below |
| pooled remote memory not implemented | `RemoteResourceProvider` speaks UDP, measures its own RTT, and its capacity enters `V_t`. It is a reference provider, not a claim of pooled infrastructure |
| power unmeasured on the VM | `power.py` enumerates every RAPL root and `power_supply`; this VM has none, and the refusal names what was checked |

**`sched_ext` is the honest refusal.** The object loads and the kernel accepts it,
but this kernel does not resolve the `scx_bpf_dispatch` kfunc, so no scheduler can
reach `state=enabled`:

```
loaded: True | active: False
libbpf: extern (func ksym) 'scx_bpf_dispatch': not found in kernel or module BTFs
```

The row reports that rather than a green check, because a scheduler that cannot
dispatch is not a scheduler. On a kernel that exposes the kfunc, the same code
path activates it.

**The v-power test is the one autonomous check.** `monitor/` is a Rust binary with
no external crates that reads `perf_event_open` directly, and `vpower.py` runs the
same fixed workload twice — once with a remote provider's capacity drawn through
the fabric, once without — and compares the counters.

On this VMware guest it reports:

```
status   : refused
hardware : false
source   : software:cpu-clock
delta_ipc: null
reason   : no hardware PMU; delta_ipc needs instructions and cycles,
           which this machine does not expose
```

The hardware counters are genuinely absent: `instructions` returns `ENOENT` and
`cpu/ref-cycles` opens but counts zero. That second case is why the monitor tracks
which source produced a number — a naive implementation would report
`instructions = 0` and call a vPMU stub a measurement. On bare metal with a PMU
the same code path produces `delta_ipc` and a cache-miss rate.

The PyO3 extension the design called for cannot be built here: crates.io returns
403 and the local registry has no `pyo3`, so a dependency-free binary is the
honest alternative rather than an unbuildable manifest.

Nothing here patches the kernel, and the headline speedups in the five properties
are still not claimed.

## Modules

| File | Role |
|---|---|
| `config.py` | Every structural constant, including the delta bounds |
| `trfeed.py` | One `trace_pipe` reader, pid-filtered by the kernel |
| `sigs.py` | Syscall → subsystem table, per-class mix, order-2 predictor |
| `cgraph.py` | K-bounded coupling graph over `sched_switch` edges |
| `taxonomy.py` | Discovered classes, `K(π)`, ceiling |
| `polytope.py` | Simplex projection and weight mapping |
| `hierarchy.py` | Hot/cold split from `pagemap` + `kpageflags` |
| `prestage.py` | Dentries and `MADV_WILLNEED` for predicted calls |
| `fitd.py` | The loop that binds all of the above |
| `bundle.py` | Full report schema; `model.json` is its projection |
| `deadline.py` | `SCHED_DEADLINE` with honest refusal |
| `deadline_workload.py` | A real deadline task that counts its own misses |
| `induction.py` | Bounded stress in a child cgroup |
| `npc.py` | Pinned BPF map; identities that outlive the daemon |
| `policy.py` | NPC policy becomes a `cpu.weight`, not a recorded integer |
| `scheduler.py` | Backends, with a real `sched_ext` probe |
| `transport.py` | The protocol, and a latency-modelled backend |
| `dht_backend.py` | A real Kademlia DHT over UDP loopback |
| `fabric.py` | Aggregate `rho`, `kappa`, `V_t` |
| `reach.py` | Minimum cut under a stated adversary |
| `nas.py` | Bounded genome, constrained selection, recorded lineage |
| `power.py` | RAPL energy delta, or an explicit refusal |
| `execution.py` | The plane, resident in the daemon; bounded per tick |
| `transport_evo.py` | The `t*` search over transport configurations |
| `resource.py` | A capacity-provider protocol, local only |
| `vpower.py` | The v-power test: toggling the draw vs hardware counters |
| `monitor/src/main.rs` | Rust monitor; perf_event_open, no external crates |
| `unawareness.py` | Control plane sees metadata, never payload |
| `verify.py` | Structural self-check |
| `verify_delta.py` | Contract check, including whether it is honest |
| `verify_behavior.py` | The behavioural gate; prints numbers |
| `verify_all.py` | One gate at a time |
| `verify_full.py` | Self-reporting harness; fails on a silent default |
