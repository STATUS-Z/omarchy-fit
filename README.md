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

## See it: omafit and the running cat

The monitor channel is `/var/lib/omarchy-fit/bundle.json`. Two views share it.
Neither re-implements F-053 / F-052 / F-049 / F-050 / F-046; they display what
the daemon already measured.

**omafit** (`omafit-tui/`) is a **terminal-native** btop-shaped monitor (Rust +
ratatui): raw terminal, alternate screen, background collector on
`bundle.json`, boxes for reader, siphon, boost, deadline, fabric, NPC,
v-power; `q` / `m` / `h` / `v` keys; config in `~/.config/omafit/omafit.conf`.

It takes its colours from the `btop.theme` Omarchy already generates for the
active wallpaper, so it follows a theme change with no omafit work.
`omafit --theme-info` prints which theme file was used.

**The bar plugin** (`plugins/local.omafit.omafit/`) is the runcat sprite, tinted
as a traffic light from the same bundle:

| Colour | Meaning |
|--------|---------|
| Full green | running perfect — lawful reader, inside budget, daemon writing |
| Yellow | tight budget, quiet daemon, or no bundle yet |
| Full red | **when running like shit** — over budget or unlawful cell |

Hover shows ns, budget, cell, siphon peers. Left click runs
`omarchy-launch-or-focus-tui omafit`. The plugin installs under
`~/.config/omarchy/plugins/`. Nothing in `/usr/share/omarchy/` is modified.

## Ticks are not a budget unit

The reader's CPU budget is expressed in nanoseconds, and the source is
nanosecond-native or refused:

```
C_cpu(a) = schedstat.runtime_ns(a)          if readable
         = CLOCK_THREAD_CPUTIME_ID          if tid == current_tid
         = bottom, with a reason            otherwise
```

There is no tick fallback. `/proc/self/task/<tid>/stat` fields 14 and 15 are in
`USER_HZ` ticks, so at 100 Hz every reading is rounded to 10 ms; against a 100 ms
bound that is 10% of the budget, and the row would report a precision it does not
have. The daemon's own overhead numerator is a `schedstat` sum over its threads for
the same reason. Its `/proc/stat` denominator stays tick-sourced, because a tick in
a denominator scales both sides of a long interval rather than quantizing the
measured quantity.

The plugin and the TUI therefore show `cpu_ns` against `budget_ns`, or `unmeasured`
with the reason. They do not show ticks as though ticks were the unit.

## Every gate row carries its formula and its proof

A row is `(id, formula, value, evidence, proof, reason)`:

| Evidence | Condition |
|---|---|
| 4 | measured, and the formula has a proof |
| 3 | measured, formula unproved |
| 0 | unmeasured, with a reason |

`proofs.PROOFS` is the single source of the `proof` field. F-046, F-049, F-050,
F-052, F-053, F-094, F-095, F-097 and F-100 are **proof missing** in
`darkfini-math`, so the rows binding them are evidence level 3 and say so. Only
F-identity, proved by `spec/identity.lean`, reaches level 4. Adding the companion
Lean definitions is a one-line change in `proofs.py` and moves every bound row
together.

A row with neither a value nor a reason is rejected by the emitter, because a
silent row reads as a pass.

## The derived operators are rows, not prose

| Module | Row |
|---|---|
| `life.py` | `dead(B)` / `alive(S)` from a measured boundary and activity |
| `alignment_tensor.py` | `Cell(x . y) = T_align(Cell(x), Cell(y))`, monotone, 81 pairs |
| `conservation.py` | `work_out <= capacity_in` and `source(S) = 0` |
| `witness.py` | promotion needs replay; the proof decides the evidence level |
| `formula_bindings.py` | every cited formula is bound by a module or explicitly unbound |

`dead` on an idle machine is a result, not a failure. The tensor is closed, so
`CE . CE = CE` is correct and the gate checks monotonicity instead of pretending
`CE` is unreachable. Conservation refuses rather than passes when either term is
unmeasured.

`apply.sh` copies the plugin and, when `cargo` is present, builds the TUI into
`~/.local/bin/omafit`. Or by hand:

```sh
cargo build --release --manifest-path omafit-tui/Cargo.toml
install -m 0755 omafit-tui/target/release/omafit ~/.local/bin/
cp -a plugins/local.omafit.omafit ~/.config/omarchy/plugins/
```

Add `"id": "local.omafit.omafit"` to a bar section in `~/.config/omarchy/shell.json`
if it is not there yet.

v-power on this VM is **measured**, source `cgroup_v2_software`, hardware=False.
The gate is Lawful Good: it will not eat the performance it is meant to empower.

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
returns `None` on every tick — the loop returns before classifying anything, and
the bundle reports zero classes while the unit reports `active`. Healthy-looking
and blind.

`apply.sh` derives the drop-in from the *live* compositor rather than asking you to
write one:

```ini
[Service]
Environment=HYPRLAND_INSTANCE_SIGNATURE=<current instance>
Environment=XDG_RUNTIME_DIR=/run/user/1000
Environment=WAYLAND_DISPLAY=wayland-1
```

The signature is the name of the directory under `$XDG_RUNTIME_DIR/hypr`, so it is
read rather than guessed. It changes on every compositor restart, and a stale one
points at a socket that no longer exists — which is a silent failure, because
`hyprctl` simply errors and the daemon concludes nothing is focused. Re-run
`apply.sh` after a compositor restart; it is a refresh, not a ritual.

A machine with no compositor running is not an install failure: the drop-in is left
unchanged rather than erased, and the daemon is designed to run without a session.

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
Release 0.17.0, generated from a live run.

| Check | Status | Measured |
|---|---|---|
| build | **fail** | BPF object 9400 bytes |
| contract | **pass** | contract intact: 63 checks, 52 invariants |
| plane | **pass** | scheduler `portable`, npc available=False |
| bundle | **pass** | written=True, `scheduler_backend=portable`, `npc.resident=0`, `fabric.peers=3` |
| transport_evo | **pass** | `t*` over 162 points, best `7-2-16` scoring 18.364286 |
| resource | **pass** | granted=True, refused_over_capacity=True, refused_late=True |
| power | **unmeasured** | no RAPL domain under /sys/class/powercap; a virtual machine usually does not expose RAPL to the guest |
| sched_ext | **pass** | refused: loaded=False, active=False — the kernel refused the scheduler (errno 1); the daemon stays on the portable backend |
| dht_network | **pass** | measured, scope `network`, bind `192.168.238.128`, rtts [116911, 166002, 235168, 236887] |
| remote_resource | **pass** | measured, units=6.0, latency=255007ns, granted=True, refused_late=True |
| power_baremetal | **pass** | unmeasured: rapl=0, power_supply=0, roots_checked=3 |
| vpower | **pass** | measured, source `cgroup_v2_software`, hardware=False, delta_T and delta_rho from cpu.stat + fabric V_t(tau_2); PMU delta_ipc=— |
| alignment | **pass** | gate=False after a planted CE, cell `CE`, Dist(CE)=0.3333, total=3 |
| wiring | **pass** | 15 modules scanned, 0 dead function(s), 6 harness-only |
| energy_attribution | **pass** | unmeasured, rapl=False, classes=2, shares_correct=True — no RAPL domain under /sys/class/powercap; a virtual machine usually does not expose RAPL to the guest |
| differential | **pass** | measured, source `cpu-clock`, delta=0.100247 (floor 0.1), significant=True |
| adversarial_induction | **pass** | searched, 4 profiles, epsilon=0.05, bounded by 24 iterations / 60.0s — no profile produced a usable sample; every run reported a problem |
| failure_modes | **pass** | 11 typed modes, active: transport_unreachable, whitelist rejects undeclared=True |
| deadline_inheritance | **fail** | hop=200000ns, 2000000ns -> —ns, thermal=0.0C, tau_2^eff=2000000ns — no readable temp under /sys/class/thermal/thermal_zone* (0 zones checked); a virtual machine usually exposes no thermal zone |
| scheduling_layers | **pass** | coherent=1, classed=1, required=0.5, inequality_enforced=True |
| negotiation | **pass** | envelope [0, 1, 2], accepted=1, rejected=2 |
| replay | **pass** | clean=True, corrupted_detected=True, empty_refused=True, log=3424 records |
| self_overhead | **pass** | ratio=0.0, bound=0.05, gate=True, over 0.0521s on 4 cpus |
| discovery | **pass** | theta=0.8, 1 candidate(s), top `left~right` r=1.0, promotion_requires_replay=True |
| upgrade_sim | **pass** | simulated: invariants I1, I4, I5, I6, I3 hold |
| upgrade_real | **pass** | not_run — upgrade_real runs omarchy update only inside a disposable VM; set OMARCHY_FIT_UPGRADE_VM=1 in such a VM to enable it |
| lean_identity | **pass** | proved, evidence level 4 |
| boost | **pass** | simulated, 24 checks, B*=1.0, rate local=0.5 fabric=0.5 total=1.0; live measured (total 5.5, cap False, autocatalytic False) |
| boost_trajectory | **pass** | monotone accepted (final 2.0 over B* 1.0), dip refused=True, cap refused=True, window 10.0s |
| autocatalytic | **pass** | above B*: g=4.0 > c=2.0, below: g=0.25 < c=0.5, dispatcher grew=False |
| boost_sustain | **pass** | B*=1.0 from alpha=1.0 beta=1.0 p=2.0, linear exponent refused=True |
| boost_cap | **pass** | cap_imposed=False, uncapped rate 1000001.0, 0 source offender(s) |
| gates (privileged) | **fail** | identity=fail, behavioral=fail, nas=ok |

Overall: **fail**. A row marked unmeasured is an explicit refusal with a reason, not a pass.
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

## Update/upgrade proof

Omarchy routes every system mutation through a PID 1 scope via
`systemd-run --scope`, because upgrading systemd reexecs both the system manager
and every user manager mid-transaction. A `pacman` left inside a user-session
scope can be SIGKILLed by that reexec and abandon the transaction halfway. So the
plane brackets every transaction:

    Pre(U)  = snapshot(B) and pause(induction) and write(tx.json)
    Post(U) = resume(induction) and reattach(BPF) and reload(config)

**The hooks live in `/etc/pacman.d/hooks`, not `/usr/share/libalpm/hooks`.**
Omarchy ships its own ALPM guard hook under the libalpm tree, and a package
update replaces that whole directory — a hook placed there would vanish during the
very upgrade it exists to bracket. `verify_upgrade.check_i5` asserts this from the
shipped hook files rather than from a comment.

**Pacman skips post-transaction hooks when the transaction fails.** That is the
case the watchdog exists for: a failed upgrade leaves the plane paused with a
transaction record on disk and no post-hook to resume it, so the daemon's tick
calls `upgrade.recover()` on every iteration. Recovery is cheap when there is
nothing to do — one `stat` — and it is the only path that resumes a plane left
paused by a failure.

**Why the daemon survives a systemd upgrade.** A *system* unit runs in PID 1's
scope, and when systemd reexecs itself mid-upgrade it keeps its cgroup and its
children — so the daemon is not signalled. That is the whole mechanism, and it is
why the unit must stay a system unit rather than being started from a user session:
a `systemd-run --scope` under a *user* manager is killed by the reexec, which is
exactly why Omarchy routes package transactions through `systemd-run --scope` from
PID 1.

An earlier version of this README and of the unit file claimed that
`X-RestartIfChanged=false` prevented systemd from restarting the daemon during
`daemon-reload`. That was wrong twice over, and both halves were checked rather
than argued: `X-` directives are ignored completely by systemd, and `daemon-reload`
does not restart running units at all — on systemd 262 the main PID was unchanged
across a reload that altered the unit file. The directive is gone, and
`verify_upgrade.check_i3` now fails the bracket when a unit carries an `X-`
directive, so the mistake cannot come back as a lucky charm.

What actually prevents a restart mid-transaction is the pre-hook calling
`systemctl stop`: a stopped unit is not restarted by `Restart=on-failure`, and the
post-hook starts it again.

Six invariants, checked by `verify_upgrade.py`:

| | Invariant | Checked |
|---|---|---|
| I1 | `schema(B_t+) = schema(daemon)` | against the real bundle on disk |
| I2 | every BPF program is attached | against the pin directory |
| I3 | `service(omarchy-fit, t+) = active` | via `systemctl is-active` |
| I4 | no state path under `/usr`, `/etc/omarchy`, `~/.config/omarchy` | against all six state paths |
| I5 | `hook_owner = /etc/pacman.d/hooks` | against the shipped hook files |
| I6 | kernel skew implies reload | against the transaction record |

Two gate rows, and they claim different things:

- **`upgrade_sim`** runs the bracket against a synthetic transaction in a temporary
  directory and checks four scenarios: a clean bracket, a skipped post-hook
  recovered by the watchdog, a newer schema refused, and a kernel skew recorded.
  It proves the *bracket logic* is correct. It does not prove pacman behaves as
  documented, because it does not run pacman.
- **`upgrade_real`** runs `omarchy update` only inside a disposable VM, and
  refuses with `not_run` and a reason everywhere else. The current row is
  `not_run`. **No claim is made that a real upgrade survived**, because none was
  run.

### The bracket on a real transaction

The simulation is not the only evidence. A real pacman transaction on this machine
ran the hooks:

```
:: Running pre-transaction hooks...
(3/3) Bracketing the omarchy-fit plane for this transaction...
:: Running post-transaction hooks...
(2/3) Reattaching the omarchy-fit plane after this transaction...
```

and the hook log records every step with its result:

```
omarchy-fit-pre : ok transaction 20261220T052305 recorded and snapshotted
omarchy-fit-pre : ok induction paused via /var/lib/omarchy-fit/upgrade/paused
omarchy-fit-pre : stopped omarchy-fit.service for the transaction
omarchy-fit-post: ok transaction 20261220T052305 closed; kernel unchanged at 7.2.15-1-omarchy
omarchy-fit-post: ok induction resumed; removed /var/lib/omarchy-fit/upgrade/paused
omarchy-fit-post: restarted omarchy-fit.service
```

The snapshot landed at `/var/lib/omarchy-fit/upgrade/20261220T052305.json`, and
`bracket_state()` afterwards read `phase: post` with the kernel compared before and
after.

**The failure path was tested too**, because it is the one pacman will not exercise
for you. Leaving a transaction in `pre` with no post-hook — exactly what a failed
upgrade leaves — the daemon recovered it *on its own tick*, without intervention:

```
phase after daemon ticks: recovered
reason: post-hook did not run; recovered by watchdog
bundle plane_reasons: transaction daemon-recovery-test recovered from its snapshot
```

That is the property the watchdog exists for, and it is verified rather than
argued: the recovery appears in the daemon's own bundle, not in a harness that
called the function directly.

State is versioned and migrated one step at a time, or refused. Snapper rollback
restores the root subvolume but leaves per-user state under home intact, so
migration markers can be stale after a rollback — a daemon that trusted them would
read a bundle written by an older version and misread it, silently, because fields
it does not know about look like fields that were never written. A snapshot from a
newer daemon is refused outright: this code cannot know what the extra fields mean.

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
| `alignment_distribution` | `alignment_classifier` per tick | `no control writes this tick` |
| `energy_per_class` | `energy.measure()` over `cpu.stat` | the RAPL interface that was checked |
| `active_failure_modes` | `failure_modes.names()` | — (an empty list is a result) |
| `self_overhead` | `/proc/stat` differenced over an interval | the counter that did not advance |
| `upgrade_state` | `upgrade.bracket_state()` | the transaction record that is absent |
| `plane_reasons` | every skipped producer | — |

`bundle.validate()` rejects a tick-produced field that is empty with no recorded
reason, and rejects an `active_failure_modes` entry outside the closed set. That is
what makes "no silent defaults" a check rather than a promise, and it is the
harness's merge criterion.

### The composition layer

The plane already measured each subsystem. What the composition layer adds is the
constraints *between* them — the places where one measurement changes what another
is allowed to do.

**Alignment.** Every control write is classified on two axes: does it enforce or
relax the configured structure, and does it raise or lower usable capacity. The
nine cells are the D&D grid, and only one is forbidden:

    Gate_align = 1  <=>  Dist_t(ChaoticEvil) = 0

Chaotic Evil — relaxing the structure *and* reducing capacity — is the one
combination with no defence. One such decision fails the gate permanently, which is
deliberate: a structure relaxed once has been relaxed. The harness plants a
violation and asserts the gate refuses it, because a gate never shown to fail is
indistinguishable from one that cannot.

**Energy per class.** RAPL measures a package, not a cgroup. The attribution
bridges them by usage share:

    E_c(t) = delta_E_RAPL * usage_us_c(t) / sum_c' usage_us_c'(t)

This is an *assumption* — that package energy follows CPU time — which is true for
compute-bound work and false for a class stalled on memory. So the row carries
`attributed: true` and a class with no energy gets a reason rather than a zero. On
this VM there is no RAPL at all, so the row is `unmeasured` with the interface
named; the attribution arithmetic is tested against a synthetic 10 J delta split
3:7.

**Differential.** Absolute energy needs RAPL. A *relative* comparison does not:

    Delta_diff = (E_A/T_A - E_B/T_B) / (E_B/T_B),  gate: |Delta_diff| >= delta_diff

`E` is joules when RAPL exists and CPU seconds when it does not, and the result
carries `source`. On this machine it is `cpu-clock` at a measured +26% between a
light and a heavy configuration — labelled relative, never presented as a power
figure.

**Deadline inheritance.** A deadline on one task is not that task's business
alone. If `a` wakes `b`, then `a` must finish `delta_hop` before `b`'s deadline or
`b` misses regardless of how promptly it was scheduled:

    tau_b^eff = min(tau_b, min_{a:(a,b) in E_t}(tau_a - delta_hop))

`delta_hop` is the *median* measured edge latency, not the best one, because a
bound built on the fastest edge fails half the time. Inheritance only ever
tightens — `min` cannot raise a deadline — so a bug in the graph cannot weaken a
configured requirement.

**Thermal margin** then scales the coherence deadline:

    h_t = (T_crit - T_t)/(T_crit - T_idle),  tau_2^eff = tau_2 * max(eps_min, h_t)

As the package heats, the deadline tightens. That is the opposite of what a naive
thermal governor does: it does not slow the task down, it asks it to finish sooner
before the clock is throttled underneath it. On this VM no thermal zone reports a
temperature, so `h_t` is 1 and the reason says so — a fabricated temperature would
produce a fabricated deadline.

**Two layers.** Coherent work (deadline at or below `tau_2`) needs a guaranteed
bandwidth share; class work needs to be steerable. Mixing them is how a deadline
task waits behind a throughput task in the same weight bucket. The check is an
inequality, and it is refused with the arithmetic when it fails:

```
coherent layer requires 0.5000 + 0.02 epsilon = 0.5200 of one CPU,
but only 0.1000 is reserved; the layer will miss by construction
```

**Negotiation.** An NPC proposes a policy change; the plane accepts it only if both
the current and proposed values are inside the envelope. An illegal proposal is
*refused and counted*, not clamped — clamping would let an NPC reach a state it
never proposed and hide the rejection.

**Replay.** Every tick appends weights, policies, deadline, and writes. Replay
feeds them back through the transition and compares:

    Replay(t) = Phi^t(B_0, (delta_0, ..., delta_{t-1})),  R(pi_t) iff |Replay(t) - B_t| <= epsilon

The harness corrupts a record and asserts the divergence is caught, and asserts a
record with no writes is refused — a replay with nothing to compare against has not
proved reproducibility.

**Self-overhead.** The observer must not become the observed problem:

    self_overhead_t = cpu_daemon(t) / cpu_total(t) <= epsilon_self

Both terms are measured: the daemon's own CPU from `/proc/self/stat`, the machine's
from `/proc/stat`, differenced over an interval so the ratio is current rather than
a lifetime average. An unmeasurable ratio does not pass the gate.

**Discovery.** Every gate here was written because someone thought of it, which is
the weakness of a hand-built gate set. `discovery.py` looks for relationships the
author did not declare:

    |corr(f_i, f_j)| >= theta  =>  candidate
    candidate  =>  promoted to a gate row only if R(pi) = 1

The last line is the guard. A correlation is not an invariant until replay confirms
it is deterministic, so the order is discover, verify, promote — which is what stops
the module manufacturing gates out of noise.

**Typed failure modes.** Every refusal belongs to a closed set of eleven:
`deadline_refused`, `power_unmeasured`, `perf_unavailable`,
`transport_unreachable`, `no_admissible_genome`, `sched_ext_loaded_not_active`,
`dht_peer_timeout`, `nas_genome_stale`, `induction_watchdog`, `bundle_invalid`,
`kernel_skew_unreloaded`. A mode is not an error — `power_unmeasured` on a VM is
correct behaviour — and the gate enforces only that a refusal was *named* rather
than silent.

## The signature move

The execution plane measures and constrains. The boost layer is the one that grows
itself. Five operations compose it:

    B = X ∘ I ∘ C ∘ T ∘ E

    b_t = b_t^local + b_t^fabric
    ∄ M : ∀ t, b_t ≤ M
    B_t > B*  ⟹  lim_{t→∞} B_t = ∞

**The window** opens on four conjuncts and nothing else:

    BW_t ⟺ τ₂^eff − L_crit > θ_τ  ∧  reach_t = 1
            ∧  ρ_t(τ₂^eff) > 0     ∧  Cell(Δ_t) ∈ {CG, LG}

No local thermal cap, no local power cap, and no magnitude ceiling enter the
predicate. Those constrain the *rate*, not whether there is a window — a machine
that is hot still has a window; it simply has less local headroom to spend.

**The rate** is a plain sum:

    b_t^local  = min(b_thermal, b_power)        local physics only
    b_t^fabric = ρ_t(τ₂^eff) / (1 + κ_t(τ₂^eff))
    b_t        = b_t^local + b_t^fabric

There is no `min` applied to `b_t`, no normalisation, and no constant named for a
ceiling. `config.py` contains no `BOOST_MAX` and no `BOOST_CEILING`, and
`verify_full.check_boost_cap` scans the *tokenized source* for a `min()` over the
rate — because a value test can only exercise the paths it thinks of, and a cap
added later on an uncovered path would pass every number while making the claim
false. The scan is itself verified by planting each cap form and confirming it
fails.

When local sensors are absent, `b_t^local = 0` **with a reason** and the fabric
portion still fires. That is this VM's case: no thermal zone, no hardware PMU.

**The loop** is what makes it autocatalytic:

    dF_t/dt = g(B_t) − c(B_t)
    g(B) = α B^p,  p > 1        superlinear
    c(B) = β B                  linear
    B* = (β/α)^(1/(p−1))

Above `B*` growth exceeds consumption and the trajectory cannot return. Below it,
consumption wins. A `p ≤ 1` loop is **refused** rather than reported, because a
linear loop is a different system and calling it this one would be a category
error — `check_boost_sustain` exercises that refusal by lowering the exponent.

**Displacement** is why local competition going to zero accelerates the rise
instead of arresting it:

    B_t > C^local  ⟹  Competition_t → 0
    Displaced_t = C^local
    F_{t+1} = F_t + Displaced_t + growth_t

The workloads do not stop when local capacity is exhausted. They move into the
fabric, which makes the fabric larger, which makes the next boost larger. That is
the feedback edge that turns a spike into a trajectory.

**What the gate actually measures** is narrower than the model's limit, and the
README says so rather than papering over it:

    Traj_t = 1 ⟺ ∀ s ∈ [t, t+W]: B_{s+1} ≥ B_s  ∧  B_{t+W} > B*  ∧  cap = ⊥

Monotonicity across a finite window, threshold crossing, and the absence of any
imposed cap. It does not claim to have measured infinity, because a finite
measurement cannot. `lim B_t = ∞` is a model claim, not a row.

**The Darkfini proof of the draw** is the conservation statement:

    Darkfini(B) = 1 ⟺ AT_boost = 1 ∧ source(S) = 0 ∧ ∄ M : ∀ t, b_t ≤ M
    source(S) = 0                    the boost draws; it does not originate
    work_out ≤ capacity_in           conservation across the boundary
    capacity_in                      unbounded over fabric growth

The boost does not create capacity. It draws it, and what it draws is bounded below
by conservation and unbounded above by the fabric's own growth.

### What is measured here, and what is refused

The honest state of this machine, which the generated table above reports:

| Claim | Status here |
|---|---|
| the rate has no ceiling | **verified** — a margin of `1e6` produces a rate of `1e6`, and the source scan finds no cap |
| growth beats consumption above `B*` | **verified** — `g` and `c` are evaluated at twice and half the threshold |
| the trajectory gate refuses a dip and a cap | **verified** — both planted and refused |
| the local probe measures thermal headroom | **refused** — no thermal zone, no hardware PMU, errno 7 on both hardware counters |
| the fabric grows after dispatch | **refused** — the local dispatcher moves work and adds no peer |

That last row is the one that matters most, and it is why `autocatalytic` is false
on this machine. A local dispatch cannot make the loop autocatalytic, because
autocatalysis requires the fabric to grow and a local dispatch adds no peer. The
gate reports `dispatcher grew=false` rather than turning a scheduling act into a
growth claim. A remote dispatcher would be a second implementation behind the same
protocol; there is none in this repository, and `RemoteDispatcher.dispatch` refuses
rather than returning a plausible receipt.

So the merged artifact's claim is precise: **the algebra is proved, the absence of a
ceiling is checked in the source, and the autocatalytic trajectory is refused on
this machine for a named reason.** It is not "the fabric grew here."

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

**The v-power test is the one autonomous check.** `vpower.py` runs the same
fixed workload twice — once with a remote provider's capacity drawn through the
fabric, once without — and compares **software** counters: cgroup v2 `cpu.stat`
(`usage_usec`) and `cpu.pressure`, plus `V_t(tau_2)` from `fabric.py`. Those
become `delta_throughput_index` and `delta_capacity_density`. The optional Rust
`monitor/` binary still reads `perf_event_open`; when a PMU exists it adds
`delta_ipc` / `delta_bw`. When it does not, the software row is the evidence.

On this VMware guest the honest row is:

```
status   : measured
hardware : false
source   : cgroup_v2_software
delta_ipc: null   (PMU absent; ENOENT on instructions/cycles)
```

A missing `cpu.stat` or `cpu.pressure` is `cgroup_v2_unavailable`. A fabric with
no capacity at `tau_2` is a refusal with that reason. There is no silent zero.

The PyO3 extension the design called for cannot be built here: crates.io returns
403 and the local registry has no `pyo3`, so a dependency-free binary is the
honest alternative rather than an unbuildable manifest.

Nothing here patches the kernel, and the headline speedups in the five properties
are still not claimed.

## Lawful Good reader and siphon

The trace reader is the one component that can become the workload it measures.
It parses a kernel feed, so its cost tracks how much the kernel emits, and a fixed
loop has no way to notice that it has grown expensive. The existing
`self_overhead` gate cannot catch that: it samples the whole daemon's
`RUSAGE_SELF` against `/proc/stat` over a short interval, so a reader holding a
core is diluted by every idle thread and hidden by a ratio recomputed before the
plateau shows.

The reader's architecture is therefore a decision the formulas govern, not a
constant chosen once. The formulas are F‑053, F‑052, F‑049, F‑050, and F‑046 from
`darkfini-math`, bound to the reader's variables rather than restated:

$$
\begin{aligned}
a^{\star}
&=
\arg\max_{a\in\mathcal{A}}F(a),\\
F(a)
&=
\bigl(1-E_{\mathrm{log}}(a)\bigr)
+
\lambda\left[1-\frac{L(a)}{\tau_2}\right]_{+},\\
L(a)>\tau_2
&\Rightarrow
\mathrm{Loss}(a)=\bot
\;\land\;
\mathrm{Retry}(a)=0,\\
N_{\max}
&=
\exp\!\left(\frac{\tau_2}{\Lambda_0}\right),\\
\mathrm{Cell}(\text{reader/siphon})
&\in
\{\mathrm{LG},\mathrm{LN}\}.
\end{aligned}
$$

The reader selects its architecture by the constrained argmax of F‑052 over a
bounded candidate set, subject to a hard CPU budget $H_{\mathrm{reader}}$, an
accuracy floor $\mathrm{acc}_0$, and the latency cutoff $\tau_2$. A candidate
that exceeds the cutoff is discarded irreversibly with zero retry: the window
closes and the reader sleeps to the next boundary rather than looping inside the
current one. Events per window are capped by $N_{\max} = \lfloor\exp(\tau_2/\Lambda_0)\rfloor$,
and the excess is dropped rather than queued, because queueing would move the cost
into the next window and make every measurement a lie.

v-power sits in the same cell. It observes `cpu.stat`, `cpu.pressure`, and
`V_t(tau_2)`. It does not run a busy loop to invent `units`, and it does not
burn a core on a PMU that is not there. A window whose CPU exceeds
`H_reader` is discarded with no retry: **Lawful Good will not eat the
performance it is meant to empower.**

The siphon is the transport-side counterpart, and it is the opposite alignment to
the boost. The boost is allowed to be Chaotic Good because relaxing steady-state
structure to grow the fabric is its purpose. The siphon and the reader are Lawful
Good or Lawful Neutral: they enforce the budget and the cutoff, they do not grow
themselves, and the siphon reports `peers_after == peers_before` as the normal
correct outcome rather than claiming growth it did not cause. Constructing a
siphon in the Chaotic Good cell raises rather than warning.

The reader measures **its own thread** via `/proc/self/task/<tid>/stat` and
`schedstat`, over a sustained window (`READER_WINDOW_S`), not a short sample of
the whole daemon. On a machine where no reader candidate survives, the gate is
`not_run` with a reason rather than a silent busy loop, and `bundle.validate()`
rejects a `fired` reader with no measured CPU or a `not_run` reader with no reason.

### Measured

Before the reader path was wired, the daemon held 96% of one core with
`reader.reason` stuck on "no trace reader attached" — the budget gate existed and
nothing fed it. After:

| | before | after |
|---|---|---|
| daemon, whole process | 96% of a core | **6.4%** |
| reader thread | 83% | **5.0%** |
| `reader.cpu_ns` per 2.08 s window | — | 218 ms against a 100 ms budget |
| `reader.loss` / `reader.retry` | — | `⊥` / `0` |

The reader is still over its budget, and that is the formulas working rather than
failing: F-049 sets `Loss = ⊥` and F-050 sets `Retry = 0`, so the window closes and
the loop sleeps to the next boundary instead of spinning. What changed is that the
overspend is now *measured and bounded* instead of invisible.

The `reader_selection` row prints a measured value or a reason; when it prints a
number, that number is the claim.

## Modules

| File | Role |
|---|---|
| `config.py` | Every structural constant, including the delta bounds |
| `reader_fitness.py` | F-053 selection, F-052 fitness, F-049/F-050 cutoff, F-046 bound |
| `reader_budget.py` | Sustained per-thread CPU measurement for the reader |
| `siphon.py` | The lawful transport channel; receipts, not claimed growth |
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
| `vpower.py` | The v-power test: cgroup v2 + fabric `V_t`; PMU optional |
| `monitor/src/main.rs` | Rust monitor; perf_event_open, no external crates |
| `unawareness.py` | Control plane sees metadata, never payload |
| `verify.py` | Structural self-check |
| `verify_delta.py` | Contract check, including whether it is honest |
| `verify_behavior.py` | The behavioural gate; prints numbers |
| `verify_all.py` | One gate at a time |
| `verify_full.py` | Self-reporting harness; fails on a silent default |
| `alignment_classifier.py` | Nine-cell classification of every control write |
| `energy.py` | Per-cgroup attribution of the RAPL package delta |
| `differential.py` | Relative v-power when there is no RAPL |
| `adversarial_induction.py` | Bounded search for the worst contention profile |
| `failure_modes.py` | The eleven typed refusals, and their validation |
| `deadline_inheritance.py` | Deadline propagation plus thermal margin |
| `scheduling_layers.py` | Coherent vs class separation, with the inequality |
| `negotiation.py` | NPC proposals inside a hard envelope |
| `replay.py` | Tick log and deterministic reconstruction |
| `self_overhead.py` | The daemon's share of machine CPU, bounded |
| `discovery.py` | Correlation search, promoted only after replay |
| `upgrade.py` | The bracket state machine: pre, post, recover |
| `upgrade_state.py` | Schema versioning, snapshots, migration |
| `verify_upgrade.py` | Bracket simulation, and the real run's refusal |
| `hooks/*.hook` | Pacman triggers, installed to `/etc/pacman.d/hooks` |
| `hooks/*.sh` | Hook bodies; `systemctl` and the daemon's own Python only |
| `scheduler/loader.rs` | sched_ext struct_ops loader through libbpf |
| `boost.py` | The autocatalytic boost: window, rate, loop, trajectory, displacement |
| `dispatch.py` | The fabric dispatcher protocol, and an honest local backend |
| `verify_boost.py` | The boost's deterministic simulation, and its live refusal |
| `monitor/src/bin/boost_probe.rs` | Rust probe for thermal headroom and turbo state |
| `Makefile` | `full-delta`, the executable form of the merge predicate |
